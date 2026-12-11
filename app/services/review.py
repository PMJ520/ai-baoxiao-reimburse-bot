"""候选费用的双向核对、决定和最终占用校验。"""
from decimal import Decimal
from datetime import datetime

from sqlalchemy import select, or_

from ..db import models as M
from . import dedup
from .invoice_usage import available
from ..pipeline import matcher as MT

DECISIONS = {"include", "exclude", "defer"}
LABELS = {"matched": "已匹配", "payment_only": "缺行程", "trip_only": "缺支付截图",
          "ambiguous": "匹配有歧义", "unparsed": "金额或时间待补",
          "suspected_duplicate": "疑似重复支付", "already_used": "对应行程已报销或排除",
          "amount_mismatch": "疑似同一行程，金额不同待核对"}


def match_note(evidence):
    facts = evidence.facts if evidence else {}
    if not facts.get("amount_difference"):
        return ""
    return (f"支付 {facts['payment_amount']:.2f} 元；行程 {facts['trip_amount']:.2f} 元；"
            f"差额 {facts['amount_difference']:+.2f} 元；"
            f"时间相差 {facts['time_difference_minutes']:g} 分钟")


def evidence_label(evidence):
    if evidence.kind == "amount_mismatch" and evidence.decision == "include":
        return "金额不同，用户已确认关联"
    return LABELS.get(evidence.kind, evidence.kind)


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
    from .substitute import rebalance
    rebalance(session, batch)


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
        pay.invoice_amount = min(trip.invoice_amount, pay.amount) if trip.invoice_amount is not None and pay.amount is not None else trip.invoice_amount
        from .batch import _voucher
        pay.voucher_type = _voucher(pay.amount, pay.invoice_amount)
    if pay.evidence is None:
        pay.evidence = M.ItemEvidence(kind="matched", decision="include", facts={})
    pay.evidence.kind, pay.evidence.decision = "matched", "include"
    pay.evidence.itinerary_document_id, pay.evidence.trip_key = ev.itinerary_document_id, ev.trip_key
    pay.evidence.facts = {**ev.facts, "amount_source": "payment", "pair_confirmed": True}
    if pay.amount is not None and pay.occurred_at and trip.amount is not None and trip.occurred_at:
        pay.evidence.facts.update(MT.trip_match_facts(
            {"amt": trip.amount, "time_dt": trip.occurred_at}, pay.occurred_at, pay.amount))
    if trip.invoice_document_id and pay.invoice_document_id == trip.invoice_document_id:
        pay.evidence.facts["invoice_source_trip_key"] = ev.trip_key
    ev.decision, ev.facts = "exclude", {**ev.facts, "linked_to": payment_seq}
    for key in resources(session, pay):
        exclusion = session.get(M.ReviewExclusion, key)
        if exclusion and exclusion.batch_id == batch.id:
            session.delete(exclusion)
    batch.datasheet_path = None
    session.flush()


def match_options(batch):
    """列出符合阈值的备选，歧义关系保留为多个可选组合。"""
    if batch.status not in M.B_EDITABLE:
        return []
    taken = {it.evidence.trip_key for it in selected(batch) if it.evidence and it.evidence.trip_key}
    trips = {it.evidence.trip_key: it for it in pending(batch)
             if not it.document_id and it.evidence.trip_key}
    options = []
    for pay in pending(batch):
        if not pay.document_id:
            continue
        ev = pay.evidence
        choices = []
        if ev.kind == "amount_mismatch" and ev.trip_key:
            facts = ev.facts
            choices.append((None, ev.trip_key, {"amt": facts["trip_amount"],
                "time_dt": datetime.fromisoformat(facts["trip_time"]), "route": facts.get("route", "")}))
        else:
            for key in ev.facts.get("possible_trips", []):
                trip = trips.get(key)
                if trip:
                    choices.append((trip.seq, key, {"amt": trip.amount, "time_dt": trip.occurred_at,
                                                   "route": trip.evidence.facts.get("route", "")}))
        for trip_seq, key, row in choices:
            if key in taken or not MT.different_amount_candidates([row], pay.occurred_at, pay.amount):
                continue
            options.append({"key": f"{pay.seq}:{trip_seq if trip_seq is not None else 'linked'}",
                "payment_seq": pay.seq, "trip_seq": trip_seq, "trip_key": key,
                "route": row["route"], "payment_time": pay.occurred_at, "trip_time": row["time_dt"],
                **MT.trip_match_facts(row, pay.occurred_at, pay.amount)})
    return sorted(options, key=lambda row: (row["payment_seq"], row["time_difference_minutes"],
                                            abs(row["amount_difference"]), row["trip_key"]))


def confirm_matches(session, batch, choices):
    """批量确认必须全部有效且一对一，失败时不保留部分确认。"""
    ensure_editable(batch, session=session)
    session.flush()
    session.expire_all()
    changed = refresh_sources(session, batch)
    available = {(row["payment_seq"], row["trip_seq"]): row for row in match_options(batch)}
    if not choices:
        raise ValueError("请先选择要确认的备选组合")
    wanted = [(row["payment_seq"], row.get("trip_seq")) for row in choices]
    if any(key not in available for key in wanted):
        raise ValueError("备选组合已变化或不符合金额差 ≤60 元、时间差 ≤15 分钟，请重新核对")
    selected_options = [available[key] for key in wanted]
    if changed.intersection(row["payment_seq"] for row in selected_options):
        raise ValueError("支付信息已变化，请先重新核对材料")
    if (len({row["payment_seq"] for row in selected_options}) != len(wanted) or
            len({row["trip_key"] for row in selected_options}) != len(wanted)):
        raise ValueError("组合冲突：每笔支付和每条行程只能选择一次，请调整后再批量确认")
    by_seq = {it.seq: it for it in batch.items}
    if any(by_seq[row["payment_seq"]].evidence.facts.get("source_changed") for row in selected_options):
        raise ValueError("支付信息已变化，请先重新核对材料")
    with session.begin_nested():
        for row in selected_options:
            if row["trip_seq"] is None:
                decide(session, batch, [row["payment_seq"]], "include")
            else:
                pair(session, batch, row["payment_seq"], row["trip_seq"])
        session.flush()
    return len(wanted)


def unpair(session, batch, seq):
    """用户否认关联时拆回两份候选，刷新时不再建议同一关联。"""
    ensure_editable(batch, session=session)
    pay = next((it for it in batch.items if it.seq == seq), None)
    if not pay or not pay.document_id or not pay.evidence or not pay.evidence.trip_key:
        raise ValueError("该候选没有可解除的行程关联")
    ev = pay.evidence
    from .batch import _itineraries, _voucher
    doc = session.get(M.Document, ev.itinerary_document_id)
    rows = _itineraries([doc]) if doc else []
    row = next((r for itinerary in rows for r in itinerary["rows"]
                if r["trip_key"] == ev.trip_key), None)
    if row is None:
        raise ValueError("找不到对应行程原件，请先检查原件")
    for key in resources(session, pay):
        exclusion = session.get(M.ReviewExclusion, key)
        if exclusion and exclusion.batch_id == batch.id:
            session.delete(exclusion)
    trip = next((it for it in batch.items if not it.document_id and it.evidence
                 and it.evidence.trip_key == ev.trip_key), None)
    if trip is None:
        trip = M.ExpenseItem(seq=max(it.seq for it in batch.items) + 1,
            occurred_at=row["time_dt"], amount=row["amt"], voucher_type="替票",
            evidence=M.ItemEvidence(kind="trip_only", decision="pending",
                itinerary_document_id=doc.id, trip_key=ev.trip_key, facts={}))
        batch.items.append(trip)
    trip.evidence.decision = "pending"
    trip.evidence.facts = {**trip.evidence.facts, "amount_source": "itinerary",
        "route": row["route"], "car": row["car"], "trip_n": row["n"], "filename": doc.filename,
        "possible_payments": [it.document_id for it in batch.items
            if it.document_id and it.document_id != pay.document_id and
            (MT.find_trip([row], it.occurred_at, it.amount) or
             MT.different_amount_candidates([row], it.occurred_at, it.amount))]}
    if ev.facts.get("invoice_source_trip_key") == ev.trip_key:
        trip.invoice_document_id, trip.invoice_amount = pay.invoice_document_id, pay.invoice_amount
        trip.invoice = pay.invoice
        pay.invoice_document_id, pay.invoice_amount, pay.invoice = None, None, None
        pay.voucher_type = "替票"
        trip.voucher_type = _voucher(trip.amount, trip.invoice_amount)
    rejected = list(ev.facts.get("rejected_trip_keys", []))
    if ev.trip_key not in rejected:
        rejected.append(ev.trip_key)
    audit = list(ev.facts.get("rejected_matches", [])) + [{"trip_key": ev.trip_key, **{
        key: value for key, value in ev.facts.items() if key not in ("rejected_matches", "rejected_trip_keys")}}]
    ev.facts = {"amount_source": "payment", "filename": pay.document.filename,
                "rejected_trip_keys": rejected, "rejected_matches": audit}
    ev.kind, ev.decision = "payment_only", "pending"
    ev.trip_key, ev.itinerary_document_id = None, None
    batch.datasheet_path = None
    session.flush()
    return trip


def refresh_sources(session, batch):
    """后台订正原件后，草稿使用最新金额与时间，不保留失效的识别快照。"""
    changed = set()
    for it in batch.items:
        if it.document_id:
            doc = session.get(M.Document, it.document_id, populate_existing=True)
            previous = Decimal(str(it.amount)) if it.amount is not None else None
            current = Decimal(str(doc.amount)) if doc.amount is not None else None
            if previous != current or it.occurred_at != doc.occurred_at:
                changed.add(it.seq)
                batch.datasheet_path = None
                if it.evidence and it.evidence.trip_key and not it.evidence.facts.get("pair_confirmed"):
                    it.evidence.facts = {**it.evidence.facts, "source_changed": True}
            it.amount, it.occurred_at = doc.amount, doc.occurred_at
    session.flush()
    return changed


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


def order_conflicts(session, batch):
    """既在出表前也在材料查询中展示；两份原件都给出，复核重复副件。"""
    rows = []
    for item in selected(batch):
        if not item.document_id:
            continue
        root = dedup.canonical_id(session, item.document_id)
        canonical = session.get(M.Document, root)
        for link in dedup.problems(session, root):
            duplicate = session.get(M.Document, link.document_id)
            if not duplicate:
                continue
            reasons = []
            if canonical.amount is None or duplicate.amount is None:
                reasons.append('金额未识别')
            elif canonical.amount != duplicate.amount:
                reasons.append('金额不同')
            if not canonical.occurred_at or not duplicate.occurred_at:
                reasons.append('消费时间未识别')
            elif canonical.occurred_at != duplicate.occurred_at:
                reasons.append('消费时间不同')
            keys = [dedup.order_key(doc) or '' for doc in (canonical, duplicate)]
            if keys[0] != keys[1] or any(not key or any(marker in key for marker in
                    (':unknown:', ':legacy:', ':unlabeled:')) for key in keys):
                reasons.append('支付平台或订单编号类型不明确')
            rows.append({'seq': item.seq, 'canonical_id': root,
                         'duplicate_id': duplicate.id,
                         'canonical_amount': float(canonical.amount) if canonical.amount is not None else None,
                         'duplicate_amount': float(duplicate.amount) if duplicate.amount is not None else None,
                         'canonical_time': canonical.occurred_at, 'duplicate_time': duplicate.occurred_at,
                         'canonical_order_no': (canonical.parsed or {}).get('order_no'),
                         'duplicate_order_no': (duplicate.parsed or {}).get('order_no'),
                         'canonical_platform': (canonical.parsed or {}).get('payment_platform'),
                         'duplicate_platform': (duplicate.parsed or {}).get('payment_platform'),
                         'canonical_order_type': (canonical.parsed or {}).get('order_type'),
                         'duplicate_order_type': (duplicate.parsed or {}).get('order_type'),
                         'canonical_merchant': canonical.merchant, 'duplicate_merchant': duplicate.merchant,
                         'canonical_filename': canonical.filename, 'duplicate_filename': duplicate.filename,
                         'reasons': reasons or ['订单关系需要人工确认'],
                         'review_url': f'/admin/documents/{duplicate.id}'})
    return rows


def order_conflict_signature(row):
    fields = ('seq', 'canonical_id', 'duplicate_id', 'canonical_amount', 'duplicate_amount',
              'canonical_time', 'duplicate_time', 'canonical_order_no', 'duplicate_order_no',
              'canonical_platform', 'duplicate_platform', 'canonical_order_type', 'duplicate_order_type')
    return {key: row[key].isoformat() if isinstance(row[key], datetime) else row[key] for key in fields}


def resolve_order_conflicts(session, batch, action, *, seq=None, duplicate_id=None, all_conflicts=False, expected=None):
    """聊天复核仅作用于本批当前冲突；指定不明确或中途失败时整组不生效。"""
    ensure_editable(batch, session=session)
    if action not in ('same', 'distinct'):
        raise ValueError('请选择同一交易或不同交易')
    session.expire_all()
    dedup.sync(session)
    conflicts = order_conflicts(session, batch)
    if not conflicts:
        raise ValueError('当前已没有待处理的订单冲突，无需重复确认')
    choices = [row for row in conflicts if (seq is None or row['seq'] == seq)
               and (duplicate_id is None or row['duplicate_id'] == duplicate_id)]
    if not choices:
        raise ValueError('指定的候选或副文件不在本批待复核冲突中，请查看当前冲突清单')
    if len(choices) > 1 and not all_conflicts:
        example = choices[0]['duplicate_id']
        raise ValueError(f'当前对应多组冲突，请写明「副文件 {example} 同一交易」或「副文件 {example} 不同交易」；全部处理需明确说「确认全部同一交易」')
    if expected is not None:
        shown = {row['duplicate_id']: row for row in expected}
        if any(shown.get(row['duplicate_id']) != order_conflict_signature(row) for row in choices):
            raise ValueError('复核数据已变化，请按最新对照重新确认')
    # 预检完目标后再修改，刷新不同交易候选也纳入同一事务。
    for row in choices:
        dedup.resolve(session, row['duplicate_id'], action, commit=False)
        item = next(it for it in batch.items if it.seq == row['seq'])
        if item.evidence:
            reviews = list(item.evidence.facts.get('order_reviews') or [])
            reviews.append({'duplicate_id': row['duplicate_id'], 'action': action})
            item.evidence.facts = {**item.evidence.facts, 'order_reviews': reviews}
    batch.datasheet_path = None
    if action == 'distinct':
        from .batch import refresh_review
        refresh_review(session, batch, commit=False)
    session.flush()
    return choices


def validate(session, batch, *, people=False):
    if batch.status == M.B_VOID:
        return ["该草稿已作废，不能出表，请重新整理材料"]
    dedup.sync(session)
    if batch.status != M.B_DONE:
        refresh_sources(session, batch)
        from .substitute import rebalance
        rebalance(session, batch)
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
                errors.append(prefix + "存在相同订单号的冲突原件，请回复「候选 " + str(it.seq) + " 同一交易」或指定副文件确认不同交易")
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
        from .substitute import covered
        if it.amount is not None and Decimal(str(it.invoice_amount or 0)) + covered(it) > it.amount:
            errors.append(prefix + '的原票与替票合计超过费用金额')
    invoice_totals = {}
    for it in items:
        if it.invoice_document_id and it.invoice_amount is not None:
            invoice_totals[it.invoice_document_id] = invoice_totals.get(
                it.invoice_document_id, Decimal(0)) + Decimal(str(it.invoice_amount))
        for share in it.substitutes:
            invoice_totals[share.document_id] = invoice_totals.get(share.document_id, Decimal(0)) + Decimal(str(share.amount))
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
