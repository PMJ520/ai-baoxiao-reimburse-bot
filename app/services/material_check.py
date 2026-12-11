"""展示当前发票池与费用的不同金额口径，不将发票余额直接计为费用。"""
from decimal import Decimal

from sqlalchemy import select

from .invoice_usage import available


def summarize(invoices, rows):
    def amount(value):
        number = Decimal(str(value or 0))
        return number if number.is_finite() and number >= 0 else Decimal(0)

    selected = [r for r in rows if r['decision'] == 'include']
    known = [r for r in selected if r['amount'] is not None and
             Decimal(str(r['amount'])).is_finite() and Decimal(str(r['amount'])) >= 0]
    total = sum((amount(r['amount']) for r in known), Decimal(0))
    gaps = []
    coverage = Decimal(0)
    for row in known:
        paid = amount(row['amount'])
        original = amount(row.get('invoice_amount')) if row.get('invoice_id') else Decimal(0)
        substitutes = sum((amount(share['amount']) for share in row.get('substitutes', [])), Decimal(0))
        covered = min(paid, max(Decimal(0), original + substitutes))
        coverage += covered
        if paid > covered:
            gaps.append({'seq': row.get('seq', row.get('id')), 'amount': float(paid),
                         'covered': float(covered), 'gap': float(paid - covered),
                         'document_id': row['document_id'], 'filename': row.get('filename', '')})
    checks = []
    for invoice in invoices:
        linked = [r for r in rows if r.get("invoice_id") == invoice["id"]]
        included = sum((amount(r.get("invoice_amount")) for r in linked
                        if r["decision"] == "include"), Decimal(0))
        pending = sum((amount(r.get("invoice_amount")) for r in linked
                       if r["decision"] == "pending"), Decimal(0))
        included += sum((amount(share['amount']) for row in selected for share in row.get('substitutes', [])
                         if share['id'] == invoice['id']), Decimal(0))
        balance = amount(invoice.get("available_amount"))
        checks.append({**invoice, "included": float(included), "pending": float(pending),
                       "not_included": float(max(Decimal(0), balance - included)),
                       "unassigned": float(max(Decimal(0), balance - included - pending)),
                       "overallocated": float(max(Decimal(0), included + pending - balance))})
    invoice_available = sum((amount(v.get('available_amount')) for v in invoices), Decimal(0))
    return {
        'substitute_invoices': [],
        'included_total': float(total), 'included_count': len(selected),
        'included_payment_total': float(sum((amount(r['amount']) for r in known if r['document_id']), Decimal(0))),
        'included_trip_total': float(sum((amount(r['amount']) for r in known if not r['document_id']), Decimal(0))),
        'payment_candidate_total': float(sum((amount(r['amount']) for r in rows if r['document_id']), Decimal(0))),
        'deferred_payment_total': float(sum((amount(r['amount']) for r in rows if r['document_id'] and r['decision'] == 'defer'), Decimal(0))),
        'excluded_payment_total': float(sum((amount(r['amount']) for r in rows if r['document_id'] and r['decision'] == 'exclude'), Decimal(0))),
        'expense_invoice_covered': float(coverage), 'invoice_gap_total': float(total - coverage),
        'substitute_covered_total': float(sum((amount(share['amount']) for row in selected for share in row.get('substitutes', [])), Decimal(0))),
        'invoice_gap_rows': gaps, 'invoice_shortage_lower_bound': float(max(Decimal(0), total - invoice_available)),
        'unknown_expense_count': len(selected) - len(known),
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
    from . import substitute as SUB
    assignments, substitutes = SUB.plan(session, batch)
    rows = [{"seq": it.seq, "amount": it.amount, "document_id": it.document_id,
             'substitutes': [{'id': doc.id, 'amount': float(share)} for doc, share in assignments[it.id]],
             "filename": it.document.filename if it.document else (it.evidence.facts.get('filename', '') if it.evidence else ''),
             "invoice_id": it.invoice_document_id, "invoice_amount": it.invoice_amount,
             "decision": it.evidence.decision if it.evidence else "include",
             "kind": it.evidence.kind if it.evidence else "payment_only"} for it in batch.items]
    check = summarize(invoices, rows)
    check['substitute_invoices'] = substitutes
    return check


def lines(check):
    result = [f"本批已纳入费用 {check['included_total']:.2f} 元（支付截图 {check['included_payment_total']:.2f} 元，"
              f"仅行程 {check['included_trip_total']:.2f} 元）；已关联发票覆盖 {check['expense_invoice_covered']:.2f} 元。"]
    if check['substitute_covered_total']:
        result.append(f"其中用户指定替票已覆盖 {check['substitute_covered_total']:.2f} 元。")
    for invoice in check.get('substitute_invoices', []):
        result.append(f"替票 #{invoice['id']} {invoice['filename']}：本批使用 {invoice['used']:.2f} 元，剩余 {invoice['remaining']:.2f} 元。")
    if check['invoice_gap_total']:
        result.append(f"结论：仍有 {check['invoice_gap_total']:.2f} 元费用未获发票覆盖，共 {len(check['invoice_gap_rows'])} 笔，需要补票、关联已有发票或决定暂缓。")
        for row in check['invoice_gap_rows'][:8]:
            result.append(f"· 候选 {row['seq']}：费用 {row['amount']:.2f} 元，发票覆盖 {row['covered']:.2f} 元，缺口 {row['gap']:.2f} 元")
        if len(check['invoice_gap_rows']) > 8:
            result.append(f"另有 {len(check['invoice_gap_rows']) - 8} 笔，完整缺口清单见后台批次详情。")
    elif check['included_count']:
        result.append('已知金额的已纳入费用目前均有发票覆盖；订单冲突及其他材料仍需核对。')
    else:
        result.append('当前没有已纳入费用，请先完成候选核对；不能据此认定材料齐全。')
    if check['invoice_shortage_lower_bound']:
        result.append(f"即使当前可用发票均适用于本批，票面总额仍至少不足 {check['invoice_shortage_lower_bound']:.2f} 元。")
    result.extend([f"本批支付截图候选共 {check['payment_candidate_total']:.2f} 元，其中暂缓 {check['deferred_payment_total']:.2f} 元、排除 {check['excluded_payment_total']:.2f} 元（不计入本批费用缺口）。",
              f"当前发票池票面合计 {check['invoice_pool_total']:.2f} 元，剩余可用 {check['invoice_available_total']:.2f} 元；"
              f"尚未分配给本批的发票余额 {check['invoice_not_included']:.2f} 元。此余额不是费用缺票金额。",
              f"另有待确认费用：支付记录 {check['pending_payment_total']:.2f} 元，仅行程记录 {check['pending_trip_total']:.2f} 元（歧义行程不重复累加）"]
    )
    if check["unknown_invoice_count"]:
        result.append(f"另有 {check['unknown_invoice_count']} 张发票金额未识别，请订正后重新核对")
    if check['unknown_expense_count']:
        result.append(f"另有 {check['unknown_expense_count']} 笔纳入费用金额未识别，上述合计和缺口仅含已知金额，不能核账通过。")
    result.append(check["scope_note"])
    return result
