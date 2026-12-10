"""候选费用的双向核对、决定和最终占用校验。"""
from decimal import Decimal

from sqlalchemy import select, or_

from ..db import models as M
from . import dedup
from .invoice_usage import available

DECISIONS = {"include", "exclude", "defer"}
LABELS = {"matched": "已匹配", "payment_only": "缺行程", "trip_only": "缺支付截图",
          "ambiguous": "匹配有歧义", "unparsed": "金额或时间待补",
          "suspected_duplicate": "疑似重复支付", "already_used": "对应行程已报销或排除"}


def included(item):
    return item.evidence is None or item.evidence.decision == "include"


def selected(batch):
    return [it for it in batch.items if included(it)]


def pending(batch):
    return [it for it in batch.items if it.evidence and it.evidence.decision == "pending"]


def ensure_editable(batch, *, session=None):
    if session is not None:
        from .batch_lifecycle import lock_batch
        lock_batch(session, batch)
    if batch.status == M.B_VOID:
        raise ValueError("该草稿已作废，不能修改或出表，请重新整理材料")
    if batch.status == M.B_DONE:
        raise ValueError("该批次已出表，不能再修改已报销的条目")
    if batch.status not in M.B_EDITABLE:
        raise ValueError("当前批次状态不允许修改或出表")


def decide(session, batch, seqs, decision):
    ensure_editable(batch, session=session)
    if decision not in DECISIONS:
        raise ValueError("决定必须为 include、exclude 或 defer")
    wanted = set(seqs)
    items = [it for it in batch.items if it.seq in wanted]
    if len(items) != len(wanted):
        raise ValueError("包含不存在的条目序号")
    if decision == "include":
        resulting = [it for it in batch.items if included(it) or it.seq in wanted]
        payment_ids = {it.document_id for it in resulting if it.document_id}
        for it in resulting:
            if it.evidence and not it.document_id and payment_ids.intersection(
                    it.evidence.facts.get("possible_payments") or []):
                raise ValueError("行程与支付可能为同一笔，请先配对或排除重复候选")
    for it in items:
        for key in resources(session, it):
            exclusion = session.get(M.ReviewExclusion, key)
            if decision == "exclude" and not exclusion:
                session.add(M.ReviewExclusion(key=key, batch_id=batch.id))
            elif decision != "exclude" and exclusion and exclusion.batch_id == batch.id:
                session.delete(exclusion)
        if it.evidence is None:
            it.evidence = M.ItemEvidence(kind="payment_only", decision=decision, facts={})
        else:
            if decision == "include" and it.evidence.kind == "ambiguous":
                # 用户只确认报销，不猜定有歧义的行程关联。
                it.evidence.facts = {**it.evidence.facts, "ambiguity_acknowledged": True}
            it.evidence.decision = decision
        session.flush()
    batch.datasheet_path = None
    session.flush()


def correct_trip(session, batch, seq, amount, occurred_at):
    ensure_editable(batch, session=session)
    item = next((it for it in batch.items if it.seq == seq), None)
    if not item or item.document_id or not item.evidence:
        raise ValueError("支付金额或时间请在原件详情订正；此入口仅供人工订正行程条目")
    if amount is not None and (not Decimal(str(amount)).is_finite() or amount < 0):
        raise ValueError("请输入有效的非负金额")
    if occurred_at is not None and occurred_at.tzinfo:
        from zoneinfo import ZoneInfo
        from ..config import settings
        occurred_at = occurred_at.astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None)
    ev = item.evidence
    ev.facts = {**ev.facts, "original_amount": ev.facts.get("original_amount", str(item.amount)),
                "original_time": ev.facts.get("original_time", str(item.occurred_at)),
                "corrected_by_user": True}
    item.amount, item.occurred_at = amount, occurred_at
    ev.kind = "trip_only" if amount is not None and occurred_at is not None else "unparsed"
    batch.datasheet_path = None
    session.flush()


def pair(session, batch, payment_seq, trip_seq):
    ensure_editable(batch, session=session)
    by_seq = {it.seq: it for it in batch.items}
    pay, trip = by_seq.get(payment_seq), by_seq.get(trip_seq)
    if not pay or not trip or not pay.document_id or trip.document_id or not trip.evidence:
        raise ValueError("请指定一笔支付和一条仅有行程的候选序号")
    ev = trip.evidence
    if not ev.trip_key:
        raise ValueError("该候选没有可关联的行程")
    if pay.invoice_document_id and trip.invoice_document_id and pay.invoice_document_id != trip.invoice_document_id:
        raise ValueError("双方已关联不同发票，请先核对发票关系，不能直接覆盖")
    if not pay.invoice_document_id and trip.invoice_document_id:
        pay.invoice_document_id = trip.invoice_document_id
        pay.invoice_amount = trip.invoice_amount
        pay.voucher_type = trip.voucher_type
    if pay.evidence is None:
        pay.evidence = M.ItemEvidence(kind="matched", decision="include", facts={})
    pay.evidence.kind, pay.evidence.decision = "matched", "include"
    pay.evidence.itinerary_document_id, pay.evidence.trip_key = ev.itinerary_document_id, ev.trip_key
    pay.evidence.facts = {**ev.facts, "amount_source": "payment", "pair_confirmed": True}
    ev.decision, ev.facts = "exclude", {**ev.facts, "linked_to": payment_seq}
    for key in resources(session, pay):
        exclusion = session.get(M.ReviewExclusion, key)
        if exclusion and exclusion.batch_id == batch.id:
            session.delete(exclusion)
    batch.datasheet_path = None
    session.flush()


def refresh_sources(session, batch):
    """后台订正原件后，草稿使用最新金额与时间，不保留失效的识别快照。"""
    for it in batch.items:
        if it.document_id:
            doc = session.get(M.Document, it.document_id, populate_existing=True)
            if it.amount != doc.amount or it.occurred_at != doc.occurred_at:
                batch.datasheet_path = None
                if it.evidence and it.evidence.trip_key and not it.evidence.facts.get("pair_confirmed"):
                    it.evidence.facts = {**it.evidence.facts, "source_changed": True}
            it.amount, it.occurred_at = doc.amount, doc.occurred_at
    session.flush()


def resources(session, item):
    keys = set()
    if item.document:
        root = dedup.canonical_id(session, item.document_id)
        doc = session.get(M.Document, root)
        keys.add(f"payment:{root}")
        key = dedup.order_key(doc)
        if key:
            keys.add(key)
    if item.evidence and item.evidence.trip_key:
        keys.add(item.evidence.trip_key)
    return keys


def validate(session, batch, *, people=False):
    if batch.status == M.B_VOID:
        return ["该草稿已作废，不能出表，请重新整理材料"]
    dedup.sync(session)
    if batch.status != M.B_DONE:
        refresh_sources(session, batch)
    errors = []
    if pending(batch):
        errors.append("还有待核对条目，请逐笔选择纳入、排除或暂缓")
    items = selected(batch)
    if not items:
        errors.append("没有已纳入的报销条目")
    seen = set()
    trip_keys = set()
    old_ids = session.scalars(select(M.ExpenseItem.document_id).join(M.Batch).outerjoin(
        M.ItemEvidence, M.ItemEvidence.item_id == M.ExpenseItem.id).where(
        M.Batch.status == M.B_DONE, M.Batch.id != batch.id,
        M.ExpenseItem.document_id.is_not(None),
        or_(M.ItemEvidence.item_id.is_(None), M.ItemEvidence.decision == "include")))
    finished_roots = {dedup.canonical_id(session, did) for did in old_ids}
    for it in items:
        prefix = f"第 {it.seq} 笔"
        if it.amount is None or not Decimal(str(it.amount)).is_finite() or it.amount < 0:
            errors.append(prefix + "缺少有效金额")
        if it.occurred_at is None:
            errors.append(prefix + "缺少消费时间")
        if not (it.detail and it.category):
            errors.append(prefix + "缺少费用明细或类别")
        if it.evidence:
            if it.evidence.facts.get("source_changed"):
                errors.append(prefix + "的支付信息已变，请重新整理以核对行程关系")
            for key in it.evidence.facts.get("blocked_resources", []):
                claim = session.get(M.ReimbursementClaim, key)
                if session.get(M.ReviewExclusion, key) or (claim and claim.batch_id != batch.id):
                    errors.append(prefix + "对应的行程已报销或排除，不能重复纳入")
        if it.evidence and it.evidence.trip_key:
            if it.evidence.trip_key in trip_keys:
                errors.append(prefix + "与本批其他条目引用同一趟行程")
            trip_keys.add(it.evidence.trip_key)
        if it.evidence and not it.document_id:
            possible = set(it.evidence.facts.get("possible_payments") or [])
            if possible & {row.document_id for row in items if row.document_id}:
                errors.append(prefix + "可能与已纳入的支付重复，请先配对或排除其中一笔")
        if it.document_id:
            root = dedup.canonical_id(session, it.document_id)
            if root in seen:
                errors.append(prefix + "与本批其他条目为同一笔支付")
            seen.add(root)
            if dedup.problems(session, root):
                errors.append(prefix + "存在相同订单号的冲突原件，请在文件详情复核")
            doc = session.get(M.Document, root)
            if doc.status in (M.ST_USED, M.ST_EXCLUDED) and batch.status != M.B_DONE:
                errors.append(prefix + "的支付凭证已报销或已排除")
            # 旧版本已完成的批次没有 claim，按订单主凭证回查兼容。
            if root in finished_roots:
                errors.append(prefix + "的支付已在其他批次报销")
        for key in resources(session, it):
            if session.get(M.ReviewExclusion, key):
                errors.append(prefix + "已明确排除，请先撤销排除决定")
            claim = session.get(M.ReimbursementClaim, key)
            if claim and claim.batch_id != batch.id:
                errors.append(prefix + f"的凭证已被批次 #{claim.batch_id} 使用")
        if it.invoice_document_id:
            invoice = it.invoice
            if it.invoice_amount is None or it.invoice_amount < 0:
                errors.append(prefix + "的发票分摊金额无效")
            elif it.amount is not None and it.invoice_amount > it.amount:
                errors.append(prefix + "的发票分摊超过实付金额，请复核")
    invoice_totals = {}
    for it in items:
        if it.invoice_document_id and it.invoice_amount is not None:
            invoice_totals[it.invoice_document_id] = invoice_totals.get(
                it.invoice_document_id, Decimal(0)) + Decimal(str(it.invoice_amount))
    for doc_id, total in invoice_totals.items():
        invoice = session.get(M.Document, doc_id)
        if invoice.amount is None or total > Decimal(str(invoice.amount)):
            errors.append(f"发票 #{doc_id} 分摊金额超过票面金额或票面金额缺失")
        if batch.status != M.B_DONE and total > available(session, invoice):
            errors.append(f"发票 #{doc_id} 剩余额度不足，已有其他批次使用")
    if people:
        from .export import PH_NAME
        if not batch.requester or batch.requester == PH_NAME:
            errors.append("需求人")
        if not batch.handler or batch.handler == PH_NAME:
            errors.append("经办人")
    return list(dict.fromkeys(errors))
