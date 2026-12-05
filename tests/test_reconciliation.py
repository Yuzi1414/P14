import copy
import io
import json
from collections import Counter
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

from reconcile.demo import load_demo
from reconcile.engine import assert_coverage, candidate_records, evaluate, run
from reconcile.exporter import group_rows, record_rows, workbook_bytes
from reconcile.importer import (fingerprint, guess_header_row, normalize, parse_amount, parse_date,
                                read_sheet, suggest_mapping, summary_row_count)
from reconcile.models import Record
from reconcile.service import accept_candidate, confirm_all_matched, create_task, delete_group, record_review
from reconcile.storage import Store, review_status


@pytest.fixture
def task():
    return load_demo()


def test_independent_expected_classification_and_coverage(task):
    expected = json.loads((Path(__file__).resolve().parents[1] / "samples/expected.json").read_text(encoding="utf-8"))
    summary = expected["summary"]
    counts = Counter(g.status for g in task.groups)
    assert len(task.records) == summary["records"] == 21
    assert len(task.groups) == summary["groups"] == 14
    for status in ("已匹配", "异常差异", "未匹配"):
        assert counts[status] == summary[status], status
    assert len(task.records) == sum(len(g.record_ids) for g in task.groups)
    assert_coverage(task.records, task.pairs, task.groups)
    actual = Counter((g.label, g.status) for g in task.groups)
    for item in expected["groups"]:
        assert actual[(item["label"], item["status"])] == item["count"], item
    assert all(review_status(task, g.id) == "待复核" for g in task.groups)


def test_same_amount_different_payer_is_exception_not_match():
    records = [Record(id="b", source="bank", file="b.xlsx", sheet="S", row=2, file_hash="b",
                      name="甲公司", amount_cents=10000, date="2026-10-01"),
               Record(id="l", source="ledger", file="l.xlsx", sheet="S", row=2, file_hash="l",
                      name="乙公司", amount_cents=10000, date="2026-10-01")]
    pairs, groups = run(records)
    assert groups[0].status == "异常差异"
    assert "付款单位不一致" in "；".join(groups[0].reasons)


def test_same_amount_and_payer_matches():
    records = [Record(id="b", source="bank", file="b.xlsx", sheet="S", row=2, file_hash="b",
                      name="甲公司", amount_cents=10000),
               Record(id="l", source="ledger", file="l.xlsx", sheet="S", row=2, file_hash="l",
                      name="甲公司", amount_cents=10000)]
    pairs, groups = run(records)
    assert groups[0].status == "已匹配"
    assert pairs[0].delta_cents == 0


def test_missing_payer_cannot_be_matched():
    records = [Record(id="b", source="bank", file="b.xlsx", sheet="S", row=2, file_hash="b",
                      amount_cents=70000),
               Record(id="l", source="ledger", file="l.xlsx", sheet="S", row=2, file_hash="l",
                      amount_cents=70000)]
    pairs, groups = run(records)
    assert {g.status for g in groups} == {"未匹配"}
    assert all("付款单位为空" in "；".join(g.reasons) for g in groups)


def test_signed_amounts_keep_refunds_apart():
    records = [Record(id="b", source="bank", file="b.xlsx", sheet="S", row=2, file_hash="b", name="甲",
                      amount_cents=10000, direction="IN"),
               Record(id="l", source="ledger", file="l.xlsx", sheet="S", row=2, file_hash="l", name="甲",
                      amount_cents=10000, direction="OUT")]
    pairs, groups = run(records)
    # 同单位同额但收付方向相反：不配对，单列为异常差异并写明方向相反
    assert groups[0].status == "异常差异"
    assert "收付方向相反" in "；".join(groups[0].reasons)


def test_ledger_direction_uses_enterprise_convention():
    """企业账口径：借方=收入，贷方=支出。"""
    data = workbook(["付款单位", "金额", "借贷方向"],
                    [["甲公司", "100.00", "借方"], ["乙公司", "100.00", "贷方"]])
    frame = read_sheet(data, "l.xlsx", "明细", 2)
    mapping = {"name": "付款单位", "amount": "金额", "direction": "借贷方向"}
    records = normalize(frame, "ledger", "l.xlsx", "明细", 2, mapping, fingerprint(data))
    assert [(r.direction, r.signed_cents) for r in records] == [("IN", 10000), ("OUT", -10000)]
    assert "借方" in records[0].direction_note and "收入" in records[0].direction_note
    assert "贷方" in records[1].direction_note and "支出" in records[1].direction_note


def test_bank_direction_symbol_and_credit_debit():
    """中国银行流水看 +/-；其他银行贷方=收入、借方=支出。"""
    symbol = workbook(["付款单位", "金额", "符号"], [["甲公司", "100.00", "+"], ["乙公司", "100.00", "-"]])
    frame = read_sheet(symbol, "b.xlsx", "明细", 2)
    mapping = {"name": "付款单位", "amount": "金额", "direction": "符号"}
    records = normalize(frame, "bank", "b.xlsx", "明细", 2, mapping, fingerprint(symbol))
    assert [(r.direction, r.signed_cents) for r in records] == [("IN", 10000), ("OUT", -10000)]

    debit = workbook(["付款单位", "金额", "借贷标志"],
                     [["甲公司", "100.00", "贷方"], ["乙公司", "100.00", "借方"]])
    frame = read_sheet(debit, "b2.xlsx", "明细", 2)
    mapping = {"name": "付款单位", "amount": "金额", "direction": "借贷标志"}
    records = normalize(frame, "bank", "b2.xlsx", "明细", 2, mapping, fingerprint(debit))
    assert [(r.direction, r.signed_cents) for r in records] == [("IN", 10000), ("OUT", -10000)]
    assert "贷方" in records[0].direction_note and "银行" in records[0].direction_note


def test_direction_falls_back_to_amount_sign_or_conflict():
    """没有借贷列按金额符号；借贷列与金额符号冲突时按借贷取数并提示复核。"""
    plain = workbook(["付款单位", "金额"], [["甲公司", "-100.00"]])
    frame = read_sheet(plain, "p.xlsx", "明细", 2)
    records = normalize(frame, "ledger", "p.xlsx", "明细", 2,
                        {"name": "付款单位", "amount": "金额"}, fingerprint(plain))
    assert records[0].direction == "OUT" and records[0].signed_cents == -10000
    assert records[0].direction_note == "金额为负（支出）"

    conflict = workbook(["付款单位", "金额", "借贷方向"], [["甲公司", "-100.00", "借方"]])
    frame = read_sheet(conflict, "c.xlsx", "明细", 2)
    records = normalize(frame, "ledger", "c.xlsx", "明细", 2,
                        {"name": "付款单位", "amount": "金额", "direction": "借贷方向"}, fingerprint(conflict))
    assert records[0].direction == "IN" and records[0].signed_cents == 10000
    assert any("与金额正负号相反" in item for item in records[0].warnings)

    unknown = workbook(["付款单位", "金额", "方向"], [["甲公司", "100.00", "X9"]])
    frame = read_sheet(unknown, "u.xlsx", "明细", 2)
    records = normalize(frame, "bank", "u.xlsx", "明细", 2,
                        {"name": "付款单位", "amount": "金额", "direction": "方向"}, fingerprint(unknown))
    assert records[0].direction == "IN"
    assert any("无法识别" in item for item in records[0].warnings)


def test_direction_column_detected_by_values_when_header_is_unusual():
    """表头不标准（记账方向 / 收付类型）时按单元格取值识别方向列。"""
    data = workbook(["付款单位", "金额", "记账方向"],
                    [["甲公司", "100.00", "借"], ["乙公司", "100.00", "贷"],
                     ["丙公司", "100.00", "借"], ["丁公司", "100.00", "贷"]])
    frame = read_sheet(data, "l.xlsx", "明细", 2)
    mapping = suggest_mapping(frame.columns, frame)
    assert mapping["direction"] == "记账方向"
    records = normalize(frame, "ledger", "l.xlsx", "明细", 2, mapping, fingerprint(data))
    assert [r.direction for r in records] == ["IN", "OUT", "IN", "OUT"]

    data = workbook(["付款单位", "金额", "收付类型"],
                    [["甲公司", "100.00", "收入"], ["乙公司", "100.00", "支出"],
                     ["丙公司", "100.00", "收入"], ["丁公司", "100.00", "支出"]])
    frame = read_sheet(data, "b.xlsx", "明细", 2)
    assert suggest_mapping(frame.columns, frame)["direction"] == "收付类型"


def test_direction_detection_ignores_amount_and_note_columns():
    """借方发生额/贷方发生额是金额列，摘要里的零星收付字样也不能当成方向列。"""
    data = workbook(["付款单位", "借方发生额", "贷方发生额", "摘要"],
                    [["甲公司", "100.00", "", "收款"], ["乙公司", "100.00", "", "付款"],
                     ["丙公司", "100.00", "", "收款"], ["丁公司", "100.00", "", "付款"]])
    frame = read_sheet(data, "l.xlsx", "明细", 2)
    assert suggest_mapping(frame.columns, frame)["direction"] == ""

    data = workbook(["付款单位", "金额", "摘要"],
                    [["甲公司", "100.00", "收款"], ["乙公司", "100.00", "办公费"],
                     ["丙公司", "100.00", "付款"], ["丁公司", "100.00", "房租"]])
    frame = read_sheet(data, "b.xlsx", "明细", 2)
    assert suggest_mapping(frame.columns, frame)["direction"] == ""


def test_two_column_bank_statement_uses_amount_column_direction():
    """银行「借方发生额（支取）/ 贷方发生额（收入）」两列：哪一列有金额就按哪一边。"""
    data = workbook(["交易时间", "对方户名", "借方发生额（支取）", "贷方发生额（收入）", "余额"],
                    [["20261118 13:11:07", "甲公司", "7600", "0", "620304.32"],
                     ["20261119 16:35:13", "乙公司", "0", "15621", "575916.32"],
                     ["20261120 17:23:45", "", "1", "0", "575916.31"]])
    frame = read_sheet(data, "b.xlsx", "明细", 2)
    mapping = suggest_mapping(frame.columns, frame, "bank")
    assert mapping["name"] == "对方户名"
    assert mapping["amount"] == "贷方发生额（收入）"
    assert mapping["amount_out"] == "借方发生额（支取）"
    assert mapping["date"] == "交易时间"
    records = normalize(frame, "bank", "b.xlsx", "明细", 2, mapping, fingerprint(data))
    assert [(r.direction, r.signed_cents) for r in records] == \
        [("OUT", -760000), ("IN", 1562100), ("OUT", -100)]
    assert "借方发生额（支取）" in records[0].direction_note
    assert records[0].date == "2026-11-18"


def test_two_column_ledger_keeps_enterprise_direction():
    """企业账的借方发生额是收入、贷方发生额是支出，不能被当银行口径反过来。"""
    data = workbook(["业务日期", "往来单位", "借方发生额", "贷方发生额"],
                    [["2026-11-02", "甲公司", "100.00", "0"],
                     ["2026-11-03", "乙公司", "0", "50.00"]])
    frame = read_sheet(data, "l.xlsx", "明细", 2)
    mapping = suggest_mapping(frame.columns, frame, "ledger")
    assert mapping["amount"] == "借方发生额"
    assert mapping["amount_out"] == "贷方发生额"
    records = normalize(frame, "ledger", "l.xlsx", "明细", 2, mapping, fingerprint(data))
    assert [(r.direction, r.signed_cents) for r in records] == [("IN", 10000), ("OUT", -5000)]


def test_two_column_amount_filled_on_both_sides_is_an_error():
    data = workbook(["付款单位", "借方发生额", "贷方发生额"], [["甲公司", "100.00", "100.00"]])
    frame = read_sheet(data, "b.xlsx", "明细", 2)
    mapping = {"name": "付款单位", "amount": "贷方发生额", "amount_out": "借方发生额"}
    records = normalize(frame, "bank", "b.xlsx", "明细", 2, mapping, fingerprint(data))
    assert records[0].amount_cents is None
    assert any("同时填了收入与支出" in item for item in records[0].errors)


def test_two_column_without_income_column_stays_expense():
    data = workbook(["付款单位", "借方发生额"], [["甲公司", "100.00"], ["乙公司", ""]])
    frame = read_sheet(data, "b.xlsx", "明细", 2)
    mapping = {"name": "付款单位", "amount_out": "借方发生额"}
    records = normalize(frame, "bank", "b.xlsx", "明细", 2, mapping, fingerprint(data))
    assert records[0].direction == "OUT" and records[0].signed_cents == -10000
    assert records[1].amount_cents == 0 and records[1].warnings


def test_date_parsing_accepts_datetime_compact_format():
    assert parse_date("20261118 13:11:07") == "2026-11-18"
    assert parse_date("2026-11-18 13:11:07") == "2026-11-18"


def test_header_row_guess_and_summary_warning():
    """银行导出的表前面常有标题、账号、起止日期几行：自动找表头，并提示末尾合计行。"""
    from openpyxl import Workbook
    book = Workbook()
    ws = book.active
    ws.title = "明细"
    ws.append(["杭州皮猫逗逗商贸有限公司", "", "", "", "", 46296])
    ws.append(["银行", "", "对公", "", "", ""])
    ws.append(["日期", "", "对方户名", "借方金额（收入）", "贷方金额（支出）", "借方余额（结存）"])
    ws.append(["", "摘要", "", "", "", 189011.61])
    ws.append(["12日", "转取", "杭州汇联物业管理有限公司", "", 3624.36, 185387.25])
    ws.append(["22日", "公共缴费", "待报解预算收入－国库信息处理系统扣税", "", 12809.02, 172576.43])
    ws.append(["合计", "", 16566.06, "", "", ""])
    out = io.BytesIO()
    book.save(out)
    data = out.getvalue()
    assert guess_header_row(data, "皮猫.xlsx", "明细") == 3
    frame = read_sheet(data, "皮猫.xlsx", "明细", 3)
    assert list(frame.columns)[2] == "对方户名"
    assert summary_row_count(frame) == 1
    # 简单表（表头就在第 1 行）不要被误判
    plain = Workbook()
    plain.active.append(["付款单位", "金额"])
    plain.active.append(["甲公司", "100.00"])
    buf = io.BytesIO()
    plain.save(buf)
    assert guess_header_row(buf.getvalue(), "s.xlsx", "Sheet") == 1


def test_non_transaction_rows_are_skipped_and_counted():
    """摘要子表头、合计行、说明行不算交易，跳过并记录行号。"""
    from openpyxl import Workbook
    book = Workbook()
    ws = book.active
    ws.title = "明细"
    ws.append(["日期", "摘要", "对方户名", "借方金额（收入）", "贷方金额（支出）"])
    ws.append(["", "摘要", "", "", ""])
    ws.append(["12日", "转取", "杭州汇联物业管理有限公司", "", 3624.36])
    ws.append(["", "", 16566.06, "", ""])
    ws.append(["", "说明文字", "", "", ""])
    out = io.BytesIO()
    book.save(out)
    data = out.getvalue()
    frame = read_sheet(data, "a.xlsx", "明细", 1)
    skipped = []
    records = normalize(frame, "ledger", "a.xlsx", "明细", 1,
                        {"name": "对方户名", "amount": "借方金额（收入）", "amount_out": "贷方金额（支出）"},
                        fingerprint(data), skipped)
    assert len(records) == 1 and records[0].name == "杭州汇联物业管理有限公司"
    assert skipped == [2, 4, 5]


def test_trailing_total_rows_are_skipped():
    """表尾「只有金额、没有付款单位和日期」的合计行（及其前面的空行）要跳过。"""
    from openpyxl import Workbook
    book = Workbook()
    ws = book.active
    ws.title = "明细"
    ws.append(["日期", "对方户名", "借方金额（收入）", "贷方金额（支出）"])
    ws.append(["2026-10-12", "杭州汇联物业管理有限公司", "", 3624.36])
    ws.append(["2026-10-22", "待报解预算收入－国库信息处理系统扣税", "", 12809.02])
    ws.append(["", "", "", ""])
    ws.append(["", "", "", 16566.06])
    out = io.BytesIO()
    book.save(out)
    data = out.getvalue()
    frame = read_sheet(data, "a.xlsx", "明细", 1)
    skipped = []
    records = normalize(frame, "ledger", "a.xlsx", "明细", 1,
                        {"name": "对方户名", "date": "日期",
                         "amount": "借方金额（收入）", "amount_out": "贷方金额（支出）"},
                        fingerprint(data), skipped)
    assert len(records) == 2
    assert sum(r.signed_cents for r in records) == -1643338
    assert skipped == [4, 5]


def test_demo_samples_carry_direction_columns(task):
    """合成样例带「符号 / 借贷方向」列，两类方向都能演示。"""
    assert {r.direction for r in task.records} == {"IN", "OUT"}
    assert all(r.direction_note for r in task.records)
    assert any("符号" in r.direction_note for r in task.records if r.source == "bank")
    assert any("借方" in r.direction_note for r in task.records if r.source == "ledger")
    assert task.rules["basis"] == ["payer_name", "amount", "direction"]


@pytest.mark.parametrize("value,cents", [("￥1,234.56",123456), ("(100.00)",-10000), ("0.01",1), ("0.100",10), ("−1.00",-100)])
def test_money_exact(value,cents):
    assert parse_amount(value) == cents


@pytest.mark.parametrize("value", ["1.001", "12,34", "NaN", "Infinity", "=1+1", "", "1e8"])
def test_invalid_money_is_not_rounded(value):
    with pytest.raises(ValueError):
        parse_amount(value)


def test_date_formats():
    assert parse_date("2026年10月01日") == "2026-10-01"
    with pytest.raises(ValueError):
        parse_date("10/01/26")


def workbook(headers, rows, numeric_padding=False):
    book = Workbook()
    ws = book.active
    ws.title = "明细"
    ws.append(["抬头"])
    ws.append(headers)
    for row in rows:
        ws.append(row)
    if numeric_padding:
        ws["A3"].number_format = "000000"
    book.create_sheet("其他")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_multisheet_header_padding_and_bad_rows():
    data = workbook(["付款单位","金额","日期"], [[123,"1,000.00","2026/10/01"], ["000002","BAD","2026/10/01"], [None,None,None], ["000004","20","2026/10/01"]], True)
    frame = read_sheet(data, "test.xlsx", "明细", 2)
    records = normalize(frame, "bank", "test.xlsx", "明细", 2, suggest_mapping(frame.columns), fingerprint(data))
    assert records[0].name == "000123"
    assert records[0].row == 3
    assert records[1].amount_cents is None and records[1].errors
    assert len(records) == 4 and records[2].errors


def test_xls_numeric_padding():
    import xlwt
    book = xlwt.Workbook()
    ws = book.add_sheet("明细")
    ws.write(0, 0, "付款单位")
    ws.write(0, 1, "金额")
    ws.write(1, 0, 123, xlwt.easyxf(num_format_str="000000"))
    ws.write(1, 1, 100)
    out = io.BytesIO()
    book.save(out)
    frame = read_sheet(out.getvalue(), "old.xls", "明细")
    assert frame.iloc[0,0] == "000123"


def test_duplicate_header_rejected():
    with pytest.raises(ValueError, match="同名"):
        read_sheet(workbook(["金额","金额"], [[1,2]]), "test.xlsx", "明细", 2)


def test_formula_original_preserved_but_uncached_amount_rejected():
    data = workbook(["付款单位","金额"], [["甲公司","=1+1"]])
    frame = read_sheet(data, "formulas.xlsx", "明细", 2)
    records = normalize(frame,"bank","formulas.xlsx","明细",2,suggest_mapping(frame.columns),fingerprint(data))
    assert records[0].raw["金额"] == "=1+1"
    assert records[0].amount_cents is None and records[0].errors


def test_payer_and_amount_are_required():
    data = workbook(["金额"], [["100"]])
    frame = read_sheet(data, "test.xlsx", "明细", 2)
    with pytest.raises(ValueError, match="付款单位"):
        normalize(frame, "bank", "test.xlsx", "明细", 2, suggest_mapping(frame.columns), fingerprint(data))


def test_same_sheet_cannot_impersonate_two_sources():
    r=Record(id="bank",source="bank",file="same.xlsx",file_hash="same",sheet="S",row=2,name="甲",amount_cents=100)
    with pytest.raises(ValueError, match="不同数据来源"):
        create_task([r,Record(id="ledger",source="ledger",file="same.xlsx",file_hash="same",sheet="S",row=3,name="甲",amount_cents=100)])


def test_repeat_import_does_not_duplicate(task):
    with pytest.raises(ValueError, match="标识重复"):
        create_task(task.records + [copy.deepcopy(task.records[0])])


def test_review_persists_and_does_not_hide_difference(task, tmp_path):
    group = next(g for g in task.groups if g.label == "远山教育咨询有限公司 · 3200.00")
    record_review(task, group.id, "确认", "演示复核员", "确认付款单位名称不同")
    db = Store(tmp_path / "task.db")
    db.save(task)
    restored = Store(tmp_path / "task.db").load()
    assert review_status(restored, group.id) == "已确认"
    assert next(g for g in restored.groups if g.id == group.id).status == "异常差异"
    with pytest.raises(ValueError, match="原因"):
        record_review(restored, group.id, "驳回", "人", "")


def _matched(task):
    return [g for g in task.groups if g.status == "已匹配"]


def test_batch_confirm_only_matched_and_pending(task):
    """一键确认只处理「已匹配 + 待复核」，异常差异和未匹配保持原样。"""
    assert len(_matched(task)) == 6
    confirmed = confirm_all_matched(task, "演示复核员")
    assert confirmed == 6
    assert all(review_status(task, g.id) == "已确认" for g in _matched(task))
    assert all(review_status(task, g.id) == "待复核" for g in task.groups if g.status != "已匹配")
    # 再点一次不会重复写入
    assert confirm_all_matched(task, "演示复核员") == 0
    assert sum(item["action"] == "确认" for item in task.reviews) == 6
    # 备注统一写清楚是批量确认，导出时能区分逐组确认
    assert {item["note"] for item in task.reviews} == {"一键确认全部已匹配组（未逐组填写备注）"}
    assert all(item["batch"] for item in task.reviews)


def test_batch_confirm_keeps_rejected_groups(task):
    """已驳回的已匹配组不会被批量确认覆盖。"""
    rejected = _matched(task)[0]
    record_review(task, rejected.id, "驳回", "复核员", "付款单位口径待财务确认")
    assert confirm_all_matched(task, "复核员") == 5
    assert review_status(task, rejected.id) == "已驳回"


def test_batch_confirm_requires_actor(task):
    with pytest.raises(ValueError, match="复核人"):
        confirm_all_matched(task, "   ")


def test_batch_confirm_persists(task, tmp_path):
    confirm_all_matched(task, "复核员")
    db = Store(tmp_path / "task.db")
    db.save(task)
    restored = Store(tmp_path / "task.db").load()
    assert all(review_status(restored, g.id) == "已确认" for g in _matched(restored))
    assert any(item.get("batch") for item in restored.reviews)


def test_delete_reviewed_group_keeps_the_other_groups(task):
    """复核后删除一条结果组：只移除该组和它的记录，其它组不重新配对。"""
    group = next(g for g in task.groups if g.status == "未匹配")
    record_review(task, group.id, "确认", "复核员", "确认这条不需要保留")
    before = {g.id: (g.status, tuple(g.record_ids), tuple(g.pair_ids))
              for g in task.groups if g.id != group.id}
    removed = delete_group(task, group.id, "复核员")
    assert removed == len(group.record_ids)
    assert group.id not in {g.id for g in task.groups}
    assert not set(group.record_ids) & {r.id for r in task.records}
    assert {g.id: (g.status, tuple(g.record_ids), tuple(g.pair_ids)) for g in task.groups} == before
    assert_coverage(task.records, task.pairs, task.groups)
    # 删除动作留痕，被删组原来的确认记录也保留，导出里能追溯
    entry = task.reviews[-1]
    assert entry["action"] == "删除结果组" and entry["deleted_group"] == group.id
    assert entry["deleted_status"] == "未匹配" and entry["deleted_review"] == "已确认"
    assert entry["deleted_records"] == sorted(group.record_ids)
    assert review_status(task, group.id) == "已确认"


def test_delete_requires_review_conclusion(task):
    group = next(g for g in task.groups if g.status == "异常差异")
    with pytest.raises(ValueError, match="复核结论"):
        delete_group(task, group.id, "复核员")
    assert group.id in {g.id for g in task.groups}


def test_delete_requires_actor_and_existing_group(task):
    group = next(g for g in task.groups if g.status == "未匹配")
    record_review(task, group.id, "驳回", "复核员", "分类口径待确认")
    with pytest.raises(ValueError, match="先登录"):
        delete_group(task, group.id, "   ")
    with pytest.raises(ValueError, match="不存在"):
        delete_group(task, "g_missing", "复核员")


def test_delete_batch_confirmed_matched_group(task):
    confirm_all_matched(task, "复核员")
    group = next(g for g in task.groups if g.status == "已匹配")
    delete_group(task, group.id, "复核员")
    assert group.id not in {g.id for g in task.groups}
    assert_coverage(task.records, task.pairs, task.groups)


def test_delete_last_group_leaves_an_empty_task(task, tmp_path):
    for group in list(task.groups):
        record_review(task, group.id, "确认", "复核员", "清理演示")
        delete_group(task, group.id, "复核员")
    assert task.records == [] and task.pairs == [] and task.groups == []
    db = Store(tmp_path / "task.db")
    db.save(task)
    restored = Store(tmp_path / "task.db").load()
    assert restored.records == [] and restored.groups == []
    assert sum(item["action"] == "删除结果组" for item in restored.reviews) == 14


def test_candidate_manual_link_from_either_side(task):
    bank = next(r for r in task.records if r.source == "bank" and r.name == "云帆物流有限公司")
    ledger = next(r for r in task.records if r.source == "ledger" and r.name == "明德物业管理有限公司")
    assert ledger.id in {r.id for _, r in candidate_records(task, bank.id)}
    assert bank.id in {r.id for _, r in candidate_records(task, ledger.id)}
    accept_candidate(task, bank.id, ledger.id, "人", "核对原始单据")
    group = next(g for g in task.groups if bank.id in g.record_ids)
    assert group.status == "异常差异"  # amount differs, so the mismatch stays visible
    assert_coverage(task.records, task.pairs, task.groups)
    with pytest.raises(ValueError, match="已被分配"):
        accept_candidate(task, bank.id, ledger.id, "人", "重复")


def test_manual_link_can_confirm_a_true_match(task):
    bank = next(r for r in task.records if r.source == "bank" and r.name == "云帆物流有限公司")
    ledger = next(r for r in task.records if r.source == "ledger" and r.name == "明德物业管理有限公司")
    ledger.name = bank.name
    ledger.amount_cents = bank.amount_cents
    accept_candidate(task, bank.id, ledger.id, "人", "人工确认同一笔")
    pair = next(p for p in task.pairs if p.manual)
    assert pair.status == "已匹配" and pair.delta_cents == 0
    assert next(g for g in task.groups if bank.id in g.record_ids).status == "已匹配"


def test_identical_amounts_alone_do_not_match(task):
    # 同额但付款单位不同：只列为异常差异，不自动认定一致。
    assert next(g.status for g in task.groups if g.label == "远山教育咨询有限公司 · 3200.00") == "异常差异"
    # 付款单位缺失：同额也不自动配对。
    assert sum(g.label == "付款单位缺失 · 700.00" for g in task.groups) == 2


def test_export_roundtrip_and_formula_safety(task):
    task.records[0].name = '=HYPERLINK("https://example.com")'
    task.records[0].raw["付款单位"] = task.records[0].name
    task.reviews.append({"id":"note","group_id":"","action":"备注","actor":"+1+1","note":"=2+2","at":"now"})
    book = load_workbook(io.BytesIO(workbook_bytes(task)), data_only=False)
    assert {"汇总","已匹配","未匹配","异常差异","数据质量问题","复核记录","AI使用记录","标准化数据","原始数据"} <= set(book.sheetnames)
    assert book["标准化数据"].max_row == len(task.records)+1
    assert book["已匹配"].max_row == 7
    for ws in book:
        for row in ws:
            assert all(c.data_type != "f" for c in row)
    assert any(c.value == "=2+2" for row in book["复核记录"] for c in row)


def test_group_rows_have_two_party_columns(task):
    row = group_rows(task)[0]
    assert {"付款单位", "金额(元)", "差额(元)", "自动分类", "收付方向"} <= set(row)
    assert "银行-收费差额(元)" not in row


def test_rows_show_direction_basis(task):
    """收付方向与方向依据随记录、结果组一起展示，导出也带上。"""
    record = next(r for r in record_rows(task) if r["来源"] == "银行流水")
    assert record["收付方向"] in ("收入", "支出")
    assert record["方向依据"]
    assert all(g["收付方向"] in ("收入", "支出", "") for g in group_rows(task))
    book = load_workbook(io.BytesIO(workbook_bytes(task)))
    header = [c.value for c in book["标准化数据"][1]]
    assert {"收付方向", "方向依据"} <= set(header)


def test_export_long_text_preserved_in_segments(task):
    large = "长内容" * 20000
    task.records[0].raw["附注"] = large
    book = load_workbook(io.BytesIO(workbook_bytes(task)))
    segments = list(book["长文本"].values)
    content_index = segments[0].index("内容")
    combined = "".join(row[content_index] for row in segments[1:])
    assert large in combined
    assert all(len(c.value) <= 32767 for ws in book for row in ws for c in row if isinstance(c.value,str))
