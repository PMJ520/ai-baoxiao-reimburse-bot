# -*- coding: utf-8 -*-
"""组批与核对：按消费时间范围取件、配对发票、分摊汇总票、查漏。

这一层只做确定性计算，不碰"这笔钱花在什么事上"的判断——
费用明细与费用类别由对话层补全后写回 ExpenseItem。
"""
from datetime import datetime
import math

from sqlalchemy import select, or_

from .. import storage
from ..db import models as M
from ..pipeline import matcher as MT
from ..pipeline.parsers import parse_itinerary


def _doc_dict(d: M.Document):
    return {"id": d.id, "amount": float(d.amount) if d.amount is not None else None,
            "occurred_at": d.occurred_at, "merchant": d.merchant,
            "filename": d.filename, "status": d.status}


def collect(session, start: datetime, end: datetime, include_used=False):
    """取时间范围内的支付与发票。默认排除已用于其它批次的，防止重复报销。"""
    def q(kind):
        stmt = select(M.Document).where(M.Document.kind == kind)
        if kind == M.KIND_PAYMENT:
            stmt = stmt.where(or_(M.Document.occurred_at.between(start, end),
                                     M.Document.occurred_at.is_(None)))
        if not include_used:
            stmt = stmt.where(M.Document.status != M.ST_EXCLUDED)
            if kind != M.KIND_INVOICE:
                stmt = stmt.where(M.Document.status != M.ST_USED)
        docs = list(session.scalars(stmt.order_by(M.Document.occurred_at)))
        if kind == M.KIND_INVOICE and not include_used:
            from .invoice_usage import available
            docs = [d for d in docs if d.amount is None or available(session, d) > 0]
        return docs

    return q(M.KIND_PAYMENT), q(M.KIND_INVOICE), q(M.KIND_ITINERARY)


def _itineraries(docs):
    out = []
    for d in docs:
        it = d.parsed if (d.parsed or {}).get("rows") else None
        if it is None:                 # 本次改动之前入库的行程单没存解析结果
            try:
                it = parse_itinerary(str(storage.abs_path(d.rel_path)))
            except Exception:
                it = {"rows": [{"time": "", "amt": None,
                                "route": "行程单解析失败，请检查原件"}], "total": None}
        rows = []
        for index, r in enumerate(it.get("rows", [])):
            try:
                when = datetime.strptime(r.get("time") or "", "%Y-%m-%d %H:%M")
            except (ValueError, TypeError):
                when = None
            try:
                amount = float(r["amt"]) if r.get("amt") is not None else None
                if amount is not None and (not math.isfinite(amount) or amount < 0):
                    amount = None
            except (ValueError, TypeError):
                amount = None
            rows.append({"time_dt": when,
                             "amt": amount, "route": r.get("route", ""),
                             "car": r.get("car", ""),
                             # 带上来源：归档时要说清本次用了这份行程单的哪几趟，
                             # 剩下的趟次往往属于别的批次
                             "doc_id": d.id, "n": r.get("n"),
                             "trip_key": f"trip:{d.sha256}:{index}",
                             "filename": d.filename})
        if rows:
            out.append({"doc_id": d.id, "file": d.filename,
                        "total": it.get("total"), "rows": rows})
    return out


def reconcile(session, start: datetime, end: datetime, *, rejected_pairs=(), confirmed_pairs=(), substitute_invoice_ids=()):
    """按消费周期双向核对，保留单边记录供用户决定。"""
    from . import dedup
    if start > end:
        raise ValueError("起始时间不能晚于结束时间")
    dedup.sync(session)
    pay_docs, inv_docs, itin_docs = collect(session, start, end)
    duplicate_ids = set(session.scalars(select(M.PaymentDuplicate.document_id)))
    pays = [_doc_dict(d) for d in pay_docs if d.id not in duplicate_ids]
    invs = [_doc_dict(d) for d in inv_docs]
    from .invoice_usage import available
    for inv, doc in zip(invs, inv_docs):
        inv["available_amount"] = float(available(session, doc))
    itins = _itineraries(itin_docs)
    all_rows = [r for it in itins for r in it["rows"]]
    excluded_keys = set(session.scalars(select(M.ReviewExclusion.key)))
    used_keys = set(session.scalars(select(M.ReimbursementClaim.key))) | excluded_keys
    pays = [p for p in pays if f"payment:{p['id']}" not in used_keys
            and dedup.order_key(session.get(M.Document, p["id"])) not in used_keys]
    # 兼容旧版本已经报销但尚无行程占用记录的数据。
    for doc in session.scalars(select(M.Document).where(
            M.Document.kind == M.KIND_PAYMENT, M.Document.status == M.ST_USED)):
        trip = MT.find_trip(all_rows, doc.occurred_at, doc.amount)
        if trip:
            used_keys.add(trip["trip_key"])
    rows = [r for r in all_rows if (r["time_dt"] is None or start <= r["time_dt"] <= end)
            and r["trip_key"] not in used_keys]
    candidates = []
    rejected_pairs = set(rejected_pairs)
    links = {}
    for p in pays:
        hits = [r for r in rows if (p["id"], r["trip_key"]) not in rejected_pairs
                and MT.find_trip([r], p["occurred_at"], p["amount"])]
        links[p["id"]] = hits
    exact_payments = {pid for pid, hits in links.items() if hits}
    exact_trips = {r["trip_key"] for hits in links.values() for r in hits}
    for p in pays:
        if p["id"] not in exact_payments:
            links[p["id"]] = [r for r in MT.different_amount_candidates(rows, p["occurred_at"], p["amount"])
                               if r["trip_key"] not in exact_trips
                               and (p["id"], r["trip_key"]) not in rejected_pairs]
    # 人工确认过的关联优先于重新生成的备选；原件金额或时间变化则重新核对。
    confirmed = {}
    for choice in confirmed_pairs:
        pay = next((p for p in pays if p["id"] == choice["document_id"]), None)
        trip = next((r for r in rows if r["trip_key"] == choice["trip_key"]), None)
        if not pay or not trip or pay["amount"] is None or not pay["occurred_at"] or trip["amt"] is None or not trip["time_dt"]:
            continue
        facts = MT.trip_match_facts(trip, pay["occurred_at"], pay["amount"])
        if all(choice.get(key, facts[key]) == facts[key] for key in
               ("payment_amount", "payment_time", "trip_amount", "trip_time")):
            confirmed[pay["id"]] = trip
    confirmed = {pid: trip for pid, trip in confirmed.items()
                 if sum(other["trip_key"] == trip["trip_key"] for other in confirmed.values()) == 1}
    taken = {trip["trip_key"] for trip in confirmed.values()}
    for pid, hits in links.items():
        links[pid] = [confirmed[pid]] if pid in confirmed else [r for r in hits if r["trip_key"] not in taken]
    for pid, trip in confirmed.items():
        pay = next(p for p in pays if p["id"] == pid)
        if abs(pay["amount"] - float(trip["amt"])) < 0.005:
            exact_payments.add(pid)
        else:
            exact_payments.discard(pid)
    used_trips = set()
    for p in pays:
        hits = links[p["id"]]
        unique = (len(hits) == 1 and
                  sum(hits[0] in rs for rs in links.values()) == 1)
        kind = ("matched" if unique and p["id"] in exact_payments else
                "amount_mismatch" if unique else "ambiguous" if hits else "payment_only")
        if p["amount"] is None or p["occurred_at"] is None:
            kind = "unparsed"
        trip = hits[0] if unique else None
        facts = {"amount_source": "payment", "filename": p["filename"]}
        blocked = [r["trip_key"] for r in all_rows
                   if r["trip_key"] in used_keys and
                   MT.find_trip([r], p["occurred_at"], p["amount"])]
        if blocked:
            facts["blocked_resources"] = blocked
            kind, unique, trip = "already_used", False, None
        suspects = [other["id"] for other in pays if other["id"] != p["id"]
                    and p["amount"] is not None and p["amount"] == other["amount"]
                    and p["occurred_at"] and other["occurred_at"]
                    and abs((p["occurred_at"] - other["occurred_at"]).total_seconds()) <= 60]
        if suspects:
            facts["possible_duplicates"] = suspects
            if not unique and kind not in ("unparsed", "already_used"):
                kind = "suspected_duplicate" if not hits else "ambiguous"
        if trip:
            used_trips.add(trip["trip_key"])
            facts.update(route=trip["route"], car=trip["car"], trip_n=trip["n"])
            facts.update(MT.trip_match_facts(trip, p["occurred_at"], p["amount"]))
            facts["match_method"] = ("user_confirmed" if p["id"] in confirmed else
                                     "exact_amount" if kind == "matched" else "time_with_amount_difference")
            if p["id"] in confirmed:
                facts["pair_confirmed"] = True
        if hits and not unique:
            facts["possible_trips"] = [r["trip_key"] for r in hits]
        candidates.append({**p, "kind": kind, "decision": "include" if kind == "matched" else "pending",
                           "trip": trip, "facts": facts})
    for trip in rows:
        if trip["trip_key"] in used_trips:
            continue
        possible = [pid for pid, rs in links.items() if trip in rs]
        candidates.append({"id": trip["trip_key"], "amount": trip["amt"],
                           "occurred_at": trip["time_dt"], "merchant": trip["route"],
                           "filename": trip["filename"], "status": M.ST_PARSED,
                           "kind": ("unparsed" if trip["time_dt"] is None or trip["amt"] is None else
                                    "ambiguous" if possible else "trip_only"),
                           "decision": "pending", "trip": trip,
                           "facts": {"amount_source": "itinerary", "route": trip["route"],
                                     "car": trip["car"], "trip_n": trip["n"],
                                     "possible_payments": possible,
                                     "filename": trip["filename"]}})
    ordinary_invoices = [v for v in invs if v['id'] not in substitute_invoice_ids]
    candidates, unmatched = MT.match(candidates, ordinary_invoices)
    # 汇总分摊使用确定的行程关系；不再仅凭相近时间覆盖其他凭证。
    plans, alloc_gaps = MT.plan_allocation(candidates, unmatched, itins)
    checks = []
    for plan in plans:
        candidates, check = MT.allocate_invoice(candidates, plan["invoice"], plan["shares"])
        for c in candidates:
            if c["id"] in plan["shares"] and c.get("trip"):
                c["facts"]["invoice_source_trip_key"] = c["trip"]["trip_key"]
        check.update(source_doc_id=plan["source_doc_id"], matched=plan["matched"], expected=plan["expected"])
        checks.append(check)
    from .review import LABELS
    gaps = [{"type": c["kind"], "candidate_id": c["id"],
             "message": f"{LABELS[c['kind']]}：{c['occurred_at'] or '时间未知'}，"
                        f"{c['amount'] if c['amount'] is not None else '金额未知'} 元，"
                        f"{c['facts'].get('route') or c.get('merchant') or c['filename']}"}
            for c in candidates if c["decision"] == "pending"]
    gaps += alloc_gaps
    payment_rows = [c for c in candidates if isinstance(c["id"], int)]
    from .material_check import summarize as material_summary
    invoice_check = material_summary(invs, [{**c, 'seq': seq, "document_id": c["id"] if isinstance(c["id"], int) else None}
                                            for seq, c in enumerate(candidates, 1)])
    return {"period": [start, end], "payments": payment_rows, "candidates": candidates,
            "invoice_check": invoice_check,
            "invoices": invs, "allocations": checks, "gaps": gaps,
            "unmatched_trips": [c for c in candidates if not isinstance(c["id"], int)],
            "unmatched_payments": [c for c in payment_rows if c["kind"] != "matched"],
            "unmatched_invoices": [v for v in invs if not any(c["invoice_id"] == v["id"] for c in candidates)],
            "summary": MT.summarize(payment_rows, invs)}


def create_batch(session, start, end, owner=None, title=None, platform="feishu"):
    """按核对结果建批次并生成条目。明细与类别留空，等对话补全。

    需求人、经办人沿用该用户上次填的；出账主体取自发票购买方。
    预填不等于确认——对话里仍会让用户过目，只是从"填空"变成"确认或修改"。
    """
    from . import profile as PF

    rec = reconcile(session, start, end)
    _pay, inv_docs, _itin = collect(session, start, end)
    prof = PF.get(session, platform, owner)
    b = M.Batch(owner=owner, title=title, period_start=start, period_end=end,
                status=M.B_DRAFT,
                requester=prof.requester if prof else None,
                handler=prof.handler if prof else None,
                company=(PF.company_from_invoices(inv_docs)
                         or (prof.company if prof else None)))
    session.add(b)
    session.flush()
    for i, p in enumerate(rec["candidates"], 1):
        paid = p.get("amount")
        cov = p.get("invoice_amount")
        b.items.append(M.ExpenseItem(
            seq=i, document_id=p["id"] if isinstance(p["id"], int) else None,
            invoice_document_id=p.get("invoice_id"),
            occurred_at=p.get("occurred_at"), amount=paid, invoice_amount=cov,
            voucher_type=_voucher(paid, cov),
            evidence=M.ItemEvidence(
                kind=p["kind"], decision=p["decision"],
                itinerary_document_id=p["trip"]["doc_id"] if p.get("trip") else None,
                trip_key=p["trip"]["trip_key"] if p.get("trip") else None,
                facts=p["facts"]),
        ))
    session.commit()
    return b, rec


def ensure_review(session, batch):
    """旧草稿首次打开时补建双向核对，保留已填写明细与原候选序号。"""
    if batch.status not in M.B_EDITABLE or not any(it.evidence is None for it in batch.items):
        return
    from .batch_lifecycle import lock_batch
    lock_batch(session, batch)
    if batch.status not in M.B_EDITABLE:
        return
    if batch.period_start is None or batch.period_end is None:
        for it in batch.items:
            if it.evidence is None:
                it.evidence = M.ItemEvidence(kind="unparsed", decision="pending", facts={})
        session.commit()
        return
    from .substitute import invoice_ids
    rec = reconcile(session, batch.period_start, batch.period_end, substitute_invoice_ids=invoice_ids(session, batch))
    by_doc = {c["id"]: c for c in rec["candidates"] if isinstance(c["id"], int)}
    old_docs = {it.document_id for it in batch.items if it.document_id}
    for it in batch.items:
        if it.evidence:
            continue
        c = by_doc.get(it.document_id)
        trip = c.get("trip") if c else None
        it.evidence = M.ItemEvidence(
            kind=c["kind"] if c else "payment_only",
            decision=c["decision"] if c else "pending",
            itinerary_document_id=trip["doc_id"] if trip else None,
            trip_key=trip["trip_key"] if trip else None,
            facts=c["facts"] if c else {"amount_source": "payment"})
    seq = max((it.seq for it in batch.items), default=0)
    for c in rec["candidates"]:
        if isinstance(c["id"], int):
            if c["id"] in old_docs:
                continue
        elif any(it.evidence and it.evidence.trip_key == c["id"] for it in batch.items):
            continue
        seq += 1
        trip = c.get("trip")
        batch.items.append(M.ExpenseItem(seq=seq,
            document_id=c["id"] if isinstance(c["id"], int) else None,
            occurred_at=c["occurred_at"], amount=c["amount"],
            invoice_document_id=c.get("invoice_id"), invoice_amount=c.get("invoice_amount"),
            voucher_type=_voucher(c["amount"], c.get("invoice_amount")),
            evidence=M.ItemEvidence(kind=c["kind"], decision=c["decision"], facts=c["facts"],
                itinerary_document_id=trip["doc_id"] if trip else None,
                trip_key=trip["trip_key"] if trip else None)))
    batch.datasheet_path = None
    session.commit()


def refresh_review(session, batch, *, commit=True):
    """补传材料后刷新未完成批次，保留候选序号、明细及人工决定。"""
    from .review import ensure_editable
    ensure_editable(batch, session=session)
    if batch.period_start is None or batch.period_end is None:
        return
    rejected = [(it.document_id, key) for it in batch.items if it.document_id and it.evidence
                for key in it.evidence.facts.get("rejected_trip_keys", [])]
    confirmed = [{"document_id": it.document_id, "trip_key": it.evidence.trip_key,
                  "payment_amount": it.evidence.facts.get("payment_amount", float(it.amount)),
                  "payment_time": it.evidence.facts.get("payment_time", it.occurred_at.isoformat()),
                  **{key: it.evidence.facts[key] for key in ("trip_amount", "trip_time") if key in it.evidence.facts}}
                 for it in batch.items if it.document_id and it.amount is not None and it.occurred_at
                 and it.evidence and it.evidence.trip_key and it.evidence.decision == "include"
                 and (it.evidence.facts.get("pair_confirmed") or it.evidence.kind == "amount_mismatch")]
    from . import substitute as SUB
    rec = reconcile(session, batch.period_start, batch.period_end, rejected_pairs=rejected, confirmed_pairs=confirmed,
                    substitute_invoice_ids=SUB.invoice_ids(session, batch))
    by_doc = {it.document_id: it for it in batch.items if it.document_id}
    by_trip = {it.evidence.trip_key: it for it in batch.items
               if not it.document_id and it.evidence and it.evidence.trip_key}
    seq = max((it.seq for it in batch.items), default=0)
    matched_trips = {}
    for candidate in rec["candidates"]:
        trip = candidate.get("trip")
        doc_id = candidate["id"] if isinstance(candidate["id"], int) else None
        item = by_doc.get(doc_id) if doc_id else by_trip.get(candidate["id"])
        if item is None and doc_id and trip:
            item = by_trip.get(trip["trip_key"])
        if item is None:
            seq += 1
            item = M.ExpenseItem(seq=seq)
            batch.items.append(item)
        ev = item.evidence
        decision = ev.decision if ev and ev.decision != "pending" else candidate["decision"]
        if not doc_id and ev and ev.decision == "exclude" and ev.facts.get("linked_to"):
            decision = candidate["decision"]
        if ev and ev.trip_key and doc_id and decision == "include" and not trip:
            decision = "pending"
        if candidate["kind"] == "amount_mismatch" and decision == "include":
            same_pair = (ev and trip and ev.trip_key == trip["trip_key"] and (
                (ev.kind == "amount_mismatch" and all(
                    ev.facts.get(key) == candidate["facts"].get(key) for key in
                    ("payment_amount", "trip_amount", "payment_time", "trip_time"))) or
                (ev.facts.get("pair_confirmed") and item.occurred_at == candidate["occurred_at"]
                 and item.amount is not None and round(float(item.amount), 2) == round(candidate["amount"], 2)
                 and ev.facts.get("trip_amount", candidate["facts"]["trip_amount"]) == candidate["facts"]["trip_amount"])))
            if not same_pair:
                decision = "pending"
        corrected = ev and ev.facts.get("corrected_by_user") and not doc_id
        old_facts = {k: v for k, v in ev.facts.items() if k != "source_changed"} if ev else {}
        if ev is None:
            ev = M.ItemEvidence(kind=candidate["kind"], decision=decision, facts={})
            item.evidence = ev
        ev.kind, ev.decision = candidate["kind"], decision
        ev.facts = {**old_facts, **candidate["facts"]}
        ev.itinerary_document_id = trip["doc_id"] if trip else None
        ev.trip_key = trip["trip_key"] if trip else None
        item.document_id = doc_id
        item.document = session.get(M.Document, doc_id) if doc_id else None
        if not corrected:
            item.amount, item.occurred_at = candidate["amount"], candidate["occurred_at"]
        elif item.amount is not None and item.occurred_at:
            ev.kind = "trip_only"
        item.invoice_document_id = candidate.get("invoice_id")
        item.invoice = session.get(M.Document, item.invoice_document_id) if item.invoice_document_id else None
        item.invoice_amount = candidate.get("invoice_amount")
        item.voucher_type = _voucher(item.amount, item.invoice_amount)
        if doc_id and trip:
            matched_trips[trip["trip_key"]] = item.seq
    for item in batch.items:
        if not item.document_id and item.evidence and item.evidence.trip_key in matched_trips:
            item.evidence.decision = "exclude"
            item.evidence.facts = {**item.evidence.facts,
                                   "linked_to": matched_trips[item.evidence.trip_key]}
    batch.datasheet_path = None
    session.flush()
    SUB.rebalance(session, batch)
    if commit:
        session.commit()


def _voucher(paid, covered):
    if covered is None:
        return "替票"
    if paid is not None and round(float(paid) - float(covered), 2) > 0:
        return "发票+替票"
    return "发票"


def mark_used(session, batch: M.Batch, *, commit=True):
    """把批次涉及的文件标记为已使用——防止下次整理重复计入。"""
    from .review import selected
    items = selected(batch)
    ids = {it.document_id for it in items if it.document_id}
    ids |= {it.invoice_document_id for it in items if it.invoice_document_id}
    ids |= {row.document_id for it in items for row in it.substitutes}
    ids |= set(session.scalars(select(M.PaymentDuplicate.document_id).where(
        M.PaymentDuplicate.canonical_id.in_(ids))))
    for d in session.scalars(select(M.Document).where(M.Document.id.in_(ids))):
        if d.kind == M.KIND_INVOICE:
            from .invoice_usage import available
            d.status = M.ST_USED if available(session, d) == 0 else M.ST_PARSED
        else:
            d.status = M.ST_USED
    if commit:
        session.commit()


def trip_info(session, batch):
    """批次内每笔支付对应的行程信息，键为条目 seq。

    优先使用组批与人工核对时保存的关联，避免导出时猜成另一趟。
    只有旧版已完成的批次缺少关联时，才回退到时间金额唯一匹配。
    """
    docs = list(session.scalars(
        select(M.Document).where(M.Document.kind == M.KIND_ITINERARY)))
    rows = [r for it in _itineraries(docs) for r in it["rows"]]
    if not rows:
        return {}
    out = {}
    from .review import selected
    for it in selected(batch):
        if it.evidence:
            ev = it.evidence
            if ev.itinerary_document_id:
                out[it.seq] = {**ev.facts, "itinerary_doc_id": ev.itinerary_document_id}
            continue
        trip = MT.find_trip(rows, it.occurred_at,
                            float(it.amount) if it.amount is not None else None)
        if trip and trip.get("route"):
            out[it.seq] = {"route": trip["route"], "car": trip.get("car", ""),
                           "itinerary_doc_id": trip.get("doc_id"),
                           "trip_n": trip.get("n")}
    return out
