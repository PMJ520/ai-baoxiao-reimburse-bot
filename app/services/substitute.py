"""用户指定替票后，按已纳入费用缺口分摊；不新增消费，不覆盖原票关联。"""
from decimal import Decimal

from sqlalchemy import select

from ..db import models as M
from .invoice_usage import available

ZERO = Decimal(0)


def amount(value):
    value = Decimal(str(value or 0))
    if not value.is_finite():
        raise ValueError('金额必须是有效数值')
    return value.quantize(Decimal('.01'))


def invoice_ids(session, batch):
    return list(session.scalars(select(M.BatchSubstituteInvoice.document_id).where(
        M.BatchSubstituteInvoice.batch_id == batch.id).order_by(M.BatchSubstituteInvoice.document_id)))


def plan(session, batch):
    from .review import selected
    docs = [session.get(M.Document, key) for key in invoice_ids(session, batch)]
    balances = {d.id: available(session, d) if d and d.kind == M.KIND_INVOICE and d.amount is not None and
                d.status != M.ST_EXCLUDED else ZERO for d in docs if d}
    assignments = {it.id: [] for it in batch.items}
    for it in sorted(selected(batch), key=lambda row: (row.occurred_at is None, row.occurred_at, row.seq)):
        if it.amount is None or it.occurred_at is None or amount(it.amount) < 0:
            continue
        gap = max(ZERO, amount(it.amount) - (amount(it.invoice_amount) if it.invoice_document_id else ZERO))
        for doc in docs:
            if not doc or gap <= 0:
                continue
            used = min(gap, balances[doc.id])
            if used > 0:
                assignments[it.id].append((doc, used))
                balances[doc.id] -= used
                gap -= used
    summaries = []
    for doc in docs:
        if doc:
            used = sum((share for pairs in assignments.values() for d, share in pairs if d.id == doc.id), ZERO)
            summaries.append({'id': doc.id, 'filename': doc.filename,
                              'amount': float(doc.amount) if doc.amount is not None else None,
                              'used': float(used), 'remaining': float(balances[doc.id])})
    return assignments, summaries


def rebalance(session, batch):
    if batch.status not in M.B_EDITABLE or not invoice_ids(session, batch):
        return
    assignments, _ = plan(session, batch)
    from .batch import _voucher
    for item in batch.items:
        used = sum((share for _, share in assignments[item.id]), ZERO)
        item.voucher_type = (_voucher(item.amount, item.invoice_amount) if not used else
                             '发票+替票' if item.invoice_document_id else '替票（已补）'
                             if amount(item.invoice_amount) + used >= amount(item.amount) else '替票（部分已补）')
    previous = sorted((it.id, row.document_id, amount(row.amount)) for it in batch.items for row in it.substitutes)
    current = sorted((it.id, doc.id, share) for it in batch.items for doc, share in assignments[it.id])
    if previous == current:
        session.flush()
        return
    batch.datasheet_path = None
    for item in batch.items:
        item.substitutes.clear()
    session.flush()
    for item in batch.items:
        for doc, share in assignments[item.id]:
            item.substitutes.append(M.SubstituteAllocation(invoice=doc, amount=share))
    session.flush()


def designate(session, batch, doc_ids):
    from .review import ensure_editable
    from .batch import refresh_review
    ensure_editable(batch, session=session)
    if not batch.period_start or not batch.period_end:
        raise ValueError('请先指定本批消费时间范围，再指定替票')
    docs = [session.get(M.Document, key) for key in sorted(set(doc_ids))]
    if not docs:
        raise ValueError('请指定作为替票的发票文件')
    for doc in docs:
        if not doc or doc.kind != M.KIND_INVOICE or doc.status == M.ST_EXCLUDED:
            raise ValueError('替票必须是未排除的发票文件')
        if doc.amount is None or amount(doc.amount) <= 0:
            raise ValueError(f'发票 #{doc.id} 金额未识别或无效，请先订正')
        if available(session, doc) <= 0:
            raise ValueError(f'发票 #{doc.id} 已没有可用余额')
    for doc in docs:
        if not session.get(M.BatchSubstituteInvoice, (batch.id, doc.id)):
            session.add(M.BatchSubstituteInvoice(batch_id=batch.id, document_id=doc.id))
    session.flush()
    refresh_review(session, batch, commit=False)
    return plan(session, batch)[1]


def covered(item):
    return sum((amount(row.amount) for row in item.substitutes), ZERO)
