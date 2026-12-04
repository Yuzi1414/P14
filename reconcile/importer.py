"""Read-only Excel import and deterministic normalization."""
import hashlib
import io
import math
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

import pandas as pd

from .models import FIELDS, SOURCES, Record

ALIASES = {
    "name": ["付款单位", "付款方", "付款人", "付款单位名称", "单位名称", "对方户名", "对方名称",
             "往来对象", "户名", "客户名称", "姓名"],
    "amount": ["金额", "付款金额", "交易金额", "入账金额", "发生额", "记账金额", "收费金额", "缴费金额"],
    "date": ["业务日期", "日期", "交易日期", "入账日期", "记账日期", "付款日期"],
    # 借贷方向：企业账用「借方 / 贷方」，银行流水用「借 / 贷」或「+ / −」符号
    "direction": ["借贷方向", "借贷标志", "借贷方", "借方贷方", "借贷标识", "借贷", "方向",
                  "收付方向", "收付标志", "收支方向", "收支标志", "交易方向", "资金方向",
                  "符号", "标识", "正负号"],
}

# 借贷 / 符号列到收付方向的换算。
# 中国银行流水不分借贷，只有 +/-；其他银行借方=支出、贷方=收入；
# 企业账（财务往来账）按财务确认的口径：借方=收入、贷方=支出。
DEBIT_WORDS = {"借方", "借", "借记", "借方发生额"}
CREDIT_WORDS = {"贷方", "贷", "贷记", "贷方发生额"}
INCOME_WORDS = {"收入", "收", "收款", "进账", "入账", "转入", "收方", "存入"}
EXPENSE_WORDS = {"支出", "支", "付款", "出账", "转出", "付方", "支取"}


def resolve_direction(source, value, signed):
    """按「借贷方向 / 符号」列判断收付方向，返回 (direction, note, warning)。

    - `+` / `-` 符号：与银行类型无关，`+` 收入、`-` 支出（中国银行流水用这一列）
    - 借方 / 贷方：企业账 借方=收入、贷方=支出；银行流水 借方=支出、贷方=收入
    - 收 / 付、收入 / 支出：直接采用
    - 没有映射或值无法识别：退回金额正负号，并写明原因

    方向决定有符号金额（收入为正、支出为负），所以它是对账依据的一部分。
    """
    raw = unicodedata.normalize("NFKC", text(value))
    raw = re.sub(r"[\s:：,，]", "", raw).lower()
    shown = text(value).strip()
    direction, note = "", ""
    if raw in {"+", "正", "正号"}:
        direction, note = "IN", "符号 +（收入）"
    elif raw in {"-", "−", "负", "负号"}:
        direction, note = "OUT", "符号 -（支出）"
    elif raw in DEBIT_WORDS:
        if source == "ledger":
            direction, note = "IN", "借方（企业账记收入）"
        else:
            direction, note = "OUT", "借方（银行记支出）"
    elif raw in CREDIT_WORDS:
        if source == "ledger":
            direction, note = "OUT", "贷方（企业账记支出）"
        else:
            direction, note = "IN", "贷方（银行记收入）"
    elif raw in INCOME_WORDS:
        direction, note = "IN", f"「{shown}」记收入"
    elif raw in EXPENSE_WORDS:
        direction, note = "OUT", f"「{shown}」记支出"
    warning = ""
    if direction and signed is not None:
        if (direction == "IN" and signed < 0) or (direction == "OUT" and signed > 0):
            warning = f"借贷方向「{shown}」与金额正负号相反，已按借贷方向取数，请复核"
    if not direction:
        if raw:
            warning = f"借贷方向「{shown}」无法识别，已按金额正负号判断"
        if signed is None:
            direction, note = "IN", "金额缺失，方向未知"
        elif signed < 0:
            direction, note = "OUT", "金额为负（支出）"
        else:
            direction, note = "IN", "金额为正（收入）"
    return direction, note, warning


def fingerprint(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _engine(filename):
    suffix = Path(filename).suffix.lower()
    if suffix not in (".xlsx", ".xls"):
        raise ValueError("仅支持 .xlsx / .xls 文件")
    return "xlrd" if suffix == ".xls" else "openpyxl"


def sheet_names(content: bytes, filename: str):
    with pd.ExcelFile(io.BytesIO(content), engine=_engine(filename)) as book:
        return book.sheet_names


def read_sheet(content: bytes, filename: str, sheet: str, header_row: int = 1):
    if header_row < 1:
        raise ValueError("表头行从 1 开始")
    frame = pd.read_excel(io.BytesIO(content), sheet_name=sheet, header=header_row - 1,
                          dtype=object, keep_default_na=False, engine=_engine(filename))
    frame.columns = [str(c).strip() for c in frame.columns]
    if len(frame.columns) != len(set(frame.columns)):
        raise ValueError("表头名称重复，请修正表头或选择正确的表头行")
    # pandas hides exact duplicate headers by appending .1; inspect actual header too.
    header = pd.read_excel(io.BytesIO(content), sheet_name=sheet, header=None,
                           nrows=header_row, dtype=object, keep_default_na=False,
                           engine=_engine(filename))
    names = [str(c).strip() for c in header.iloc[header_row - 1] if str(c).strip()]
    if len(names) != len(set(names)):
        raise ValueError("原始表头存在同名列，不能自动区分")
    # Preserve explicit numeric zero-padding such as 000000, not just text cells.
    if _engine(filename) == "openpyxl":
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            for i, cells in enumerate(book[sheet].iter_rows(min_row=header_row + 1)):
                if i >= len(frame):
                    break
                for j, cell in enumerate(cells[:len(frame.columns)]):
                    if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                        fmt = cell.number_format
                        if re.fullmatch(r"0{2,}", fmt) and float(cell.value).is_integer():
                            frame.iat[i, j] = str(int(cell.value)).zfill(len(fmt))
        finally:
            book.close()
        original_book = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
        originals = {}
        try:
            for i, cells in enumerate(original_book[sheet].iter_rows(min_row=header_row + 1)):
                if i >= len(frame):
                    break
                for j, cell in enumerate(cells[:len(frame.columns)]):
                    if cell.data_type == "f":
                        originals[(i, str(frame.columns[j]))] = cell.value
        finally:
            original_book.close()
        frame.attrs["original_formulas"] = originals
    else:
        import xlrd
        book = xlrd.open_workbook(file_contents=content, formatting_info=True)
        try:
            table = book.sheet_by_name(sheet)
            for i in range(len(frame)):
                row_index = i + header_row
                for j in range(len(frame.columns)):
                    cell = table.cell(row_index, j)
                    fmt = book.format_map[book.xf_list[cell.xf_index].format_key].format_str
                    if cell.ctype == xlrd.XL_CELL_NUMBER and re.fullmatch(r"0{2,}", fmt) and float(cell.value).is_integer():
                        frame.iat[i, j] = str(int(cell.value)).zfill(len(fmt))
        finally:
            book.release_resources()
    return frame


def _flat_name(value):
    """列名归一：全角/半角、空格、括号、标点都去掉，减少「借贷方向（借/贷）」这类差异。"""
    text_value = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"[\s()\[\]{}<>:：/、,，.。;；_\-—–+*#]+", "", text_value).lower()


def _direction_token(value):
    token = unicodedata.normalize("NFKC", str(value)).strip().lower()
    return {"＋": "+", "－": "-", "−": "-"}.get(token, token)


# 能代表收付方向的单元格取值（与 resolve_direction 的识别范围一致）
DIRECTION_TOKENS = ({"+", "-"} | DEBIT_WORDS | CREDIT_WORDS | INCOME_WORDS | EXPENSE_WORDS)
# 这些列名即使取值像方向，也不当作方向列（金额、日期、账号等）
NOT_DIRECTION_HINTS = ("金额", "发生额", "余额", "额度", "日期", "时间", "编号", "账号", "户名",
                       "名称", "摘要", "备注", "附言", "用途")
DIRECTION_NAME_HINTS = ("借贷", "收付", "收支", "方向", "符号", "标志", "标识", "进出", "存取")


def detect_direction_column(frame, columns):
    """没有标准列名时，按单元格取值识别借贷方向列。

    财务系统导出的表头五花八门（记账方向、收付类型、借贷标志、借/贷……），
    只看列名会漏；这里取样前 200 行，取值 80% 以上是 +/−、借/贷、收/付、收入/支出 的列
    才认作方向列，并优先列名本身就带「借贷 / 收付 / 方向 / 符号」的列。
    """
    sample = frame.head(200)
    best, best_score = "", 0.0
    for column in columns:
        if any(hint in _flat_name(column) for hint in NOT_DIRECTION_HINTS):
            continue
        values = [_direction_token(v) for v in sample[column].tolist()
                  if str(v).strip() and str(v).strip().lower() != "nan"]
        if not values:
            continue
        hits = sum(1 for item in values if item in DIRECTION_TOKENS)
        if hits < 3 or hits / len(values) < 0.8:
            continue
        score = hits / len(values) + (0.5 if any(h in _flat_name(column) for h in DIRECTION_NAME_HINTS) else 0)
        if score > best_score:
            best, best_score = column, score
    return best


def suggest_mapping(columns, frame=None):
    """按列名（以及可选的单元格取值）给出标准字段的建议映射。"""
    columns = list(columns)
    flat = {field: {_flat_name(name) for name in names} for field, names in ALIASES.items()}
    mapping = {field: next((c for c in columns if _flat_name(c) in flat[field]), "")
               for field in ALIASES}
    if frame is not None and not mapping.get("direction"):
        picked = detect_direction_column(frame, [c for c in columns if c not in mapping.values()])
        if picked:
            mapping["direction"] = picked
    return mapping


def text(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_amount(value):
    value = text(value).replace("，", ",").replace("−", "-")
    value = re.sub(r"[¥￥元\s]", "", value)
    if value.startswith("(") and value.endswith(")"):
        value = "-" + value[1:-1]
    if "," in value:
        if not re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?", value):
            raise ValueError("金额千分位格式错误")
        value = value.replace(",", "")
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", value):
        raise ValueError("金额缺失或不是有效数字（公式须有缓存数值）")
    try:
        with localcontext() as context:
            context.prec = max(28, len(value) + 4)
            amount = Decimal(value) * 100
            if not amount.is_finite() or amount != amount.to_integral_value():
                raise ValueError("金额精度超过分，不自动四舍五入")
            return int(amount)
    except InvalidOperation as exc:
        raise ValueError("金额无法解析") from exc


def parse_date(value):
    if not text(value):
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    value = text(value)
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d", "%Y年%m月%d日", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError("日期无法解析，请采用明确年月日格式")


def normalize(frame, source, filename, sheet, header_row, mapping, file_hash):
    if source not in SOURCES:
        raise ValueError("未知数据来源")
    if not mapping.get("amount"):
        raise ValueError("必须映射金额字段")
    if not mapping.get("name"):
        raise ValueError("必须映射付款单位字段")
    selected = [c for c in mapping.values() if c]
    if len(selected) != len(set(selected)):
        raise ValueError("同一列不能映射到多个标准字段")
    if any(c not in frame.columns for c in selected):
        raise ValueError("映射包含不存在的列")
    records = []
    for i, row in enumerate(frame.to_dict("records")):
        raw = {str(k): v if isinstance(v, str) else text(v) for k, v in row.items()}
        for column in raw:
            if (i, column) in frame.attrs.get("original_formulas", {}):
                raw[column] = frame.attrs["original_formulas"][(i, column)]
        row_no = header_row + 1 + i
        rid = hashlib.sha256(f"{source}:{file_hash}:{sheet}:{row_no}".encode()).hexdigest()[:20]
        get = lambda f: row.get(mapping.get(f, ""), "")
        record = Record(id=rid, source=source, file=Path(filename).name, sheet=sheet,
                        row=row_no, file_hash=file_hash, raw=raw)
        if not any(str(v).strip() for v in raw.values()):
            record.errors.append("空白行：保留位置，不参与自动匹配")
        record.name = text(get("name"))
        if not record.name:
            record.warnings.append("付款单位为空：无法自动对账")
        signed = None
        try:
            signed = parse_amount(get("amount"))
            record.amount_cents = abs(signed)
        except ValueError as exc:
            record.errors.append(str(exc))
        # 方向优先取「借贷方向 / 符号」列，没有该列才退回金额正负号。
        record.direction, record.direction_note, direction_warning = resolve_direction(
            source, get("direction"), signed)
        if direction_warning:
            record.warnings.append(direction_warning)
        record.currency = "CNY"
        if mapping.get("date"):
            try:
                record.date = parse_date(get("date"))
            except ValueError as exc:
                record.errors.append(str(exc))
            if not record.date:
                record.warnings.append("业务日期为空（仅作备注，不参与对账判定）")
        records.append(record)
    return records
