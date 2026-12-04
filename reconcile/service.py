import uuid

from . import engine
from .models import Task
from .storage import review_status, timestamp


def create_task(records, name="合成演示任务", mappings=None):
    if not records:
        raise ValueError("请先导入数据")
    sources = {r.source for r in records}
    if sources != {"bank", "ledger"}:
        raise ValueError("请分别导入银行流水与财务往来账两类数据")
    file_sources = {}
    for record in records:
        key = (record.file_hash, record.sheet)
        if key in file_sources and file_sources[key] != record.source:
            raise ValueError("同一文件的同一工作表不能重复充当不同数据来源")
        file_sources[key] = record.source
    pairs, groups = engine.run(records)
    return Task(uuid.uuid4().hex, name, records, pairs, groups,
                mappings=mappings or [], created_at=timestamp())


def record_review(task, group_id, action, actor, note):
    if group_id not in {g.id for g in task.groups}:
        raise ValueError("结果组不存在")
    if action not in ("确认", "驳回") or not actor.strip():
        raise ValueError("请选择结论并填写复核人")
    if action == "驳回" and not note.strip():
        raise ValueError("驳回时必须填写原因")
    task.reviews.append({"id": uuid.uuid4().hex, "group_id": group_id, "action": action,
                         "actor": actor.strip(), "note": note.strip(), "at": timestamp()})


def confirm_all_matched(task, actor, note="一键确认全部已匹配组（未逐组填写备注）"):
    """把所有「自动分类 = 已匹配」且还没复核的组，一次性记为人工确认。

    只动已匹配：异常差异和未匹配仍须逐组判断；已确认 / 已驳回的组不会被改写。
    每条记录仍按组写入 reviews，导出和「人工复核状态」列都能看到是谁、什么时候确认的。
    返回本次确认的组数。
    """
    actor = (actor or "").strip()
    if not actor:
        raise ValueError("请先填写复核人")
    pending = [g for g in task.groups
               if g.status == "已匹配" and review_status(task, g.id) == "待复核"]
    for group in pending:
        task.reviews.append({"id": uuid.uuid4().hex, "group_id": group.id, "action": "确认",
                             "actor": actor, "note": note, "at": timestamp(), "batch": True})
    return len(pending)


def delete_group(task, group_id, actor, note=""):
    """删除一个已经人工复核过的结果组，连同它包含的原始记录。

    用途：复核完成、确认这条数据没有问题、也不需要继续留在结果里时，把它清理掉。
    约束与取舍：
    - 只允许删除已有复核结论（确认 / 驳回）的组，避免把还没看过的记录误删；
    - 只移除该组和它的记录、核对关系，其余结果组不重新配对，已有复核结论保持原样；
    - 删除动作写进 task.reviews（group_id 留空，附被删组的信息），导出「复核记录」仍可追溯；
      被删组原来的确认 / 驳回记录也保留，不抹掉是谁在什么时候核过它。
    返回本次删除的记录条数。
    """
    actor = (actor or "").strip()
    if not actor:
        raise ValueError("请先登录后再删除")
    group = next((g for g in task.groups if g.id == group_id), None)
    if group is None:
        raise ValueError("结果组不存在，可能已被删除；请刷新结果后重试")
    status = review_status(task, group_id)
    if status == "待复核":
        raise ValueError("该结果组还没有复核结论，请先提交「确认」或「驳回」再删除")
    doomed = set(group.record_ids)
    records = [r for r in task.records if r.id not in doomed]
    pairs = [p for p in task.pairs if not doomed.intersection(p.left_ids + p.right_ids)]
    groups = engine.assemble_groups(records, pairs)
    engine.assert_coverage(records, pairs, groups)
    task.records, task.pairs, task.groups = records, pairs, groups
    task.reviews.append({"id": uuid.uuid4().hex, "group_id": "", "action": "删除结果组",
                         "actor": actor, "note": (note or "").strip(), "at": timestamp(),
                         "deleted_group": group_id, "deleted_label": group.label,
                         "deleted_status": group.status, "deleted_review": status,
                         "deleted_records": sorted(doomed)})
    return len(doomed)


def accept_candidate(task, record_id, candidate_id, actor, note):
    """Manually join one bank record with one ledger record (or the reverse)."""
    if not actor.strip() or not note.strip():
        raise ValueError("人工建立关联须填写复核人和依据")
    records = {r.id: r for r in task.records}
    if record_id not in records or candidate_id not in records:
        raise ValueError("记录不存在，请刷新结果")
    record, candidate = records[record_id], records[candidate_id]
    if {record.source, candidate.source} != {"bank", "ledger"}:
        raise ValueError("只能连接一条银行流水与一条财务往来记录")
    a = next((p for p in task.pairs
              if record_id in p.left_ids + p.right_ids and len(p.left_ids + p.right_ids) == 1), None)
    b = next((p for p in task.pairs
              if candidate_id in p.left_ids + p.right_ids and len(p.left_ids + p.right_ids) == 1), None)
    if a is None or b is None:
        raise ValueError("候选已被分配或关系不再孤立，请刷新结果；不会覆盖已有匹配")
    old_groups = {g.id for g in task.groups if record_id in g.record_ids or candidate_id in g.record_ids}
    left, right = ([record], [candidate]) if record.source == "bank" else ([candidate], [record])
    new_pair = engine.evaluate(left, right, manual=True)
    new_pairs = [p for p in task.pairs if p.id not in (a.id, b.id)] + [new_pair]
    new_groups = engine.assemble_groups(task.records, new_pairs)
    engine.assert_coverage(task.records, new_pairs, new_groups)
    task.pairs, task.groups = new_pairs, new_groups
    # Group IDs change with membership. Existing reviews remain audit history, not approvals of new groups.
    task.reviews.append({"id": uuid.uuid4().hex, "group_id": "", "action": "建立关联",
                         "actor": actor.strip(), "note": note.strip(), "at": timestamp(),
                         "bank_id": record_id if record.source == "bank" else candidate_id,
                         "candidate_id": candidate_id if record.source == "bank" else record_id,
                         "relation": engine.RELATION,
                         "invalidated_groups": sorted(old_groups)})
