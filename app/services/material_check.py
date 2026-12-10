"""展示当前发票池与费用的不同金额口径，不将发票余额直接计为费用。"""
from decimal import Decimal

from sqlalchemy import select

from .invoice_usage import available


def summarize(invoices, rows):
    def amount(value):
        return Decimal(str(value or 0))

    checks = []
    for invoice in invoices:
        linked = [r for r in rows if r.get("invoice_id") == invoice["id"]]
        included = sum((amount(r.get("invoice_amount")) for r in linked
                        if r["decision"] == "include"), Decimal(0))
        pending = sum((amount(r.get("invoice_amount")) for r in linked
                       if r["decision"] == "pending"), Decimal(0))
        balance = amount(invoice.get("available_amount"))
        checks.append({**invoice, "included": float(included), "pending": float(pending),
                       "not_included": float(max(Decimal(0), balance - included)),
                       "unassigned": float(max(Decimal(0), balance - included - pending)),
                       "overallocated": float(max(Decimal(0), included + pending - balance))})
    return {
        "invoices": checks,
        "invoice_pool_total": float(sum((amount(v["amount"]) for v in invoices), Decimal(0))),
        "invoice_available_total": float(sum((amount(v.get("available_amount")) for v in invoices), Decimal(0))),
        "invoice_included": float(sum((amount(v["included"]) for v in checks), Decimal(0))),
        "invoice_not_included": float(sum((amount(v["not_included"]) for v in checks), Decimal(0))),
        "unknown_invoice_count": sum(v["amount"] is None for v in invoices),
        "pending_payment_total": float(sum((amount(r["amount"]) for r in rows
            if r["decision"] == "pending" and r["document_id"]), Decimal(0))),
        "pending_trip_total": float(sum((amount(r["amount"]) for r in rows
            if r["decision"] == "pending" and not r["document_id"] and r["kind"] != "ambiguous"), Decimal(0))),
        "scope_note": "当前可用发票池可能含其他消费周期的发票；开票日期不等于消费日期，未纳入金额不会自动作为报销费用。",
    }


def for_batch(session, batch):
    """草稿的实时材料概览；完成或作废后不把当前资料库冒充历史快照。"""
    from .batch import _doc_dict
    from ..db import models as M
    if batch.status not in M.B_EDITABLE:
        return None
    docs = session.scalars(select(M.Document).where(M.Document.kind == M.KIND_INVOICE,
                          M.Document.status != M.ST_EXCLUDED).order_by(M.Document.id))
    by_id = {d.id: d for d in docs if d.amount is None or available(session, d) > 0}
    for item in batch.items:
        if item.invoice_document_id and item.invoice_document_id not in by_id:
            doc = session.get(M.Document, item.invoice_document_id)
            if doc:
                by_id[doc.id] = doc
    invoices = [{**_doc_dict(doc), "available_amount": float(available(session, doc))
                 if doc.status != M.ST_EXCLUDED else 0} for doc in by_id.values()]
    rows = [{"amount": it.amount, "document_id": it.document_id,
             "invoice_id": it.invoice_document_id, "invoice_amount": it.invoice_amount,
             "decision": it.evidence.decision if it.evidence else "include",
             "kind": it.evidence.kind if it.evidence else "payment_only"} for it in batch.items]
    return summarize(invoices, rows)


def lines(check):
    result = [f"当前发票池票面合计 {check['invoice_pool_total']:.2f} 元，剩余可用 {check['invoice_available_total']:.2f} 元；"
              f"本批已纳入的发票覆盖 {check['invoice_included']:.2f} 元，尚未纳入 {check['invoice_not_included']:.2f} 元",
              f"另有待确认费用：支付记录 {check['pending_payment_total']:.2f} 元，仅行程记录 {check['pending_trip_total']:.2f} 元（歧义行程不重复累加）"]
    if check["unknown_invoice_count"]:
        result.append(f"另有 {check['unknown_invoice_count']} 张发票金额未识别，请订正后重新核对")
    result.append(check["scope_note"])
    return result
