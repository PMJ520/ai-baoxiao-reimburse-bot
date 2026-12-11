"""按实际分摊金额占用发票，允许汇总票跨批次但不允许超额。"""
from decimal import Decimal

from sqlalchemy import select, update, func, or_
from sqlalchemy.exc import IntegrityError

from ..db import models as M


def spent(session, doc):
    balance = session.get(M.InvoiceBalance, doc.id, populate_existing=True)
    if balance:
        return Decimal(str(balance.used))
    total = session.scalar(select(func.sum(M.ExpenseItem.invoice_amount)).join(M.Batch).outerjoin(
        M.ItemEvidence, M.ItemEvidence.item_id == M.ExpenseItem.id).where(
        M.Batch.status == M.B_DONE, M.ExpenseItem.invoice_document_id == doc.id,
        or_(M.ItemEvidence.item_id.is_(None), M.ItemEvidence.decision == "include")))
    # 旧版本标记为已用却查不到完成条目时，不能擅自恢复整张票的额度。
    return Decimal(str(total or (doc.amount if doc.status == M.ST_USED else 0) or 0))


def available(session, doc):
    return max(Decimal(0), Decimal(str(doc.amount or 0)) - spent(session, doc))


def reserve(session, batch, items):
    totals = {}
    for item in items:
        if item.invoice_document_id:
            totals[item.invoice_document_id] = totals.get(item.invoice_document_id, Decimal(0)) + Decimal(str(item.invoice_amount))
        for share in item.substitutes:
            totals[share.document_id] = totals.get(share.document_id, Decimal(0)) + Decimal(str(share.amount))
    for doc_id, amount in sorted(totals.items()):
        existing = session.get(M.BatchInvoiceUse, (batch.id, doc_id))
        if existing:
            if Decimal(str(existing.amount)) != amount:
                raise ValueError("已占用发票的分摊金额不能改动")
            continue
        doc = session.get(M.Document, doc_id)
        balance = session.get(M.InvoiceBalance, doc_id)
        if balance is None:
            initial = spent(session, doc)
            try:
                with session.begin_nested():
                    session.add(M.InvoiceBalance(document_id=doc_id, used=initial))
                    session.flush()
            except IntegrityError:
                pass  # 另一事务先建好了余额行，下面用条件更新争用额度。
        result = session.execute(update(M.InvoiceBalance).where(
            M.InvoiceBalance.document_id == doc_id,
            M.InvoiceBalance.used + amount <= doc.amount).values(
                used=M.InvoiceBalance.used + amount).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise ValueError(f"发票 #{doc_id} 剩余额度不足，可能已被另一批次占用")
        session.add(M.BatchInvoiceUse(batch_id=batch.id, document_id=doc_id, amount=amount))
        session.flush()
