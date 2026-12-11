# -*- coding: utf-8 -*-
"""批次接口：核对预览、建批、查看。"""
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, model_validator, Field
from typing import Literal

from ..db import models as M
from ..services import batch as B
from ..services import review as RV
from .deps import Auth, Db

router = APIRouter(prefix="/batches", tags=["batches"])


def _editable(session, batch):
    try:
        RV.ensure_editable(batch, session=session)
    except ValueError as exc:
        raise HTTPException(409, str(exc))


class Period(BaseModel):
    start: datetime
    end: datetime
    owner: str | None = None
    title: str | None = None

    @model_validator(mode="after")
    def valid_period(self):
        from zoneinfo import ZoneInfo
        from ..config import settings
        for name in ("start", "end"):
            value = getattr(self, name)
            if value.tzinfo:
                setattr(self, name, value.astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None))
        if self.start > self.end:
            raise ValueError("起始时间不能晚于结束时间")
        return self


def _view(rec):
    """把核对结果压成便于阅读与在 IM 里转述的结构。"""
    return {
        "period": rec["period"],
        "summary": rec["summary"],
        "invoice_check": rec["invoice_check"],
        "allocations": rec["allocations"],
        "candidates": rec["candidates"],
        "unmatched_trips": rec["unmatched_trips"],
        "unmatched_payments": rec["unmatched_payments"],
        "unmatched_invoices": rec["unmatched_invoices"],
        "gaps": [{"type": g["type"], "message": g["message"]} for g in rec["gaps"]],
        "payments": [{"id": p["id"], "occurred_at": p["occurred_at"],
                      "amount": p["amount"], "merchant": p.get("merchant"),
                      "invoice_id": p.get("invoice_id"),
                      "invoice_amount": p.get("invoice_amount")}
                     for p in rec["payments"]],
    }


@router.post("/preview", dependencies=[Auth])
def preview(body: Period, session=Db):
    """只核对不落库——先让用户看清楚再决定要不要建批。"""
    return _view(B.reconcile(session, body.start, body.end))


@router.post("", dependencies=[Auth])
def create(body: Period, session=Db):
    b, rec = B.create_batch(session, body.start, body.end,
                            owner=body.owner, title=body.title)
    return {"batch_id": b.id, "status": b.status, **_view(rec)}


@router.get("/{batch_id}", dependencies=[Auth])
def get_batch(batch_id: int, session=Db):
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    B.ensure_review(session, b)
    from ..services.material_check import for_batch
    from ..services.export_status import report
    return {
        "id": b.id, "status": b.status, "title": b.title,
        "period": [b.period_start, b.period_end],
        "invoice_check": for_batch(session, b),
        "datasheet_export": report(session, b),
        "order_conflicts": RV.order_conflicts(session, b),
        "requester": b.requester, "handler": b.handler, "company": b.company,
        "match_options": RV.match_options(b),
        "items": [{"seq": i.seq, "occurred_at": i.occurred_at,
                   "amount": float(i.amount) if i.amount is not None else None,
                   "invoice_amount": float(i.invoice_amount)
                   if i.invoice_amount is not None else None,
                   'substitute_amount': float(sum(share.amount for share in i.substitutes)),
                   'substitutes': [{'document_id': share.document_id, 'amount': float(share.amount)} for share in i.substitutes],
                   "detail": i.detail, "category": i.category,
                   "voucher_type": i.voucher_type,
                   "review": {"kind": i.evidence.kind, "decision": i.evidence.decision,
                              "facts": i.evidence.facts} if i.evidence else None} for i in b.items],
    }


class ItemPatch(BaseModel):
    """确认或修改某条目的明细与类别。这两个字段是对话的产物。"""
    seq: int
    detail: str | None = None
    category: str | None = None
    note: str | None = None
    decision: Literal["include", "exclude", "defer"] | None = None
    amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    occurred_at: datetime | None = None


class People(BaseModel):
    requester: str | None = None
    handler: str | None = None
    company: str | None = None


@router.post("/{batch_id}/propose", dependencies=[Auth])
def propose(batch_id: int, hint: str = "", session=Db):
    """让模型为尚未填写的条目提议明细与类别，连同待补信息一并返回。

    只提议不落库——必须经用户确认才写入，避免把没问清的内容发给财务。
    """
    from ..services.enrich import pending_fields, propose as do_propose
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    if b.status not in M.B_EDITABLE:
        raise HTTPException(409, "已完成或已作废批次不能提议明细")
    if RV.pending(b):
        raise HTTPException(409, "请先完成材料核对，再提议费用明细")
    todo = [it for it in RV.selected(b) if not (it.detail and it.category)]
    payload = [{"id": it.seq,
                "occurred_at": it.occurred_at,
                "amount": float(it.amount) if it.amount is not None else None,
                "merchant": it.document.merchant if it.document else None}
               for it in todo]
    props = do_propose(payload, hint=hint)
    if not props:
        return {"available": False,
                "reason": "模型不可用或未返回有效结果，请直接人工填写",
                "items": []}
    return {
        "available": True,
        "items": [{"seq": k, **v} for k, v in sorted(props.items())],
        "pending_fields": pending_fields(props),
    }


@router.patch("/{batch_id}/items", dependencies=[Auth])
def patch_items(batch_id: int, body: list[ItemPatch], session=Db):
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    _editable(session, b)
    by_seq = {it.seq: it for it in b.items}
    changed = 0
    for row in body:
        it = by_seq.get(row.seq)
        if not it:
            continue
        try:
            if {"amount", "occurred_at"} & row.model_fields_set:
                RV.correct_trip(session, b, row.seq,
                    row.amount if "amount" in row.model_fields_set else it.amount,
                    row.occurred_at if "occurred_at" in row.model_fields_set else it.occurred_at)
            if row.decision:
                RV.decide(session, b, [row.seq], row.decision)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        for k, v in row.model_dump(exclude_unset=True, exclude={"seq", "decision", "amount", "occurred_at"}).items():
            setattr(it, k, v)
        changed += 1
    items = RV.selected(b)
    filled = sum(1 for it in items if it.detail and it.category)
    b.status = M.B_READY if items and filled == len(items) and not RV.pending(b) else M.B_CONFIRMING
    b.datasheet_path = None
    session.commit()
    return {"updated": changed, "filled": filled, "total": len(items),
            "status": b.status}


@router.patch("/{batch_id}/people", dependencies=[Auth])
def patch_people(batch_id: int, body: People, session=Db):
    """需求人、经办人、出账主体。两人可能不同，不做默认相等的推断。"""
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    _editable(session, b)
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(b, k, v)
    session.commit()
    return {"requester": b.requester, "handler": b.handler, "company": b.company}


class PairBody(BaseModel):
    payment_seq: int
    trip_seq: int


class MatchChoice(BaseModel):
    payment_seq: int
    trip_seq: int | None = None


class ConfirmMatchesBody(BaseModel):
    pairs: list[MatchChoice] = Field(min_length=1)


@router.post("/{batch_id}/matches/confirm", dependencies=[Auth])
def confirm_match_choices(batch_id: int, body: ConfirmMatchesBody, session=Db):
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    try:
        count = RV.confirm_matches(session, b, [row.model_dump() for row in body.pairs])
        session.commit()
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"confirmed": count, "pending": len(RV.pending(b))}


@router.post("/{batch_id}/pair", dependencies=[Auth])
def pair_items(batch_id: int, body: PairBody, session=Db):
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    try:
        RV.pair(session, b, body.payment_seq, body.trip_seq)
        session.commit()
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True}


@router.post("/{batch_id}/refresh", dependencies=[Auth])
def refresh_materials(batch_id: int, session=Db):
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    try:
        B.refresh_review(session, b)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "pending": len(RV.pending(b))}


@router.post("/{batch_id}/void", dependencies=[Auth])
def void_batch(batch_id: int, session=Db):
    from ..services.batch_lifecycle import void_batch as do_void
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    try:
        do_void(session, b)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"id": b.id, "status": b.status}


@router.post("/{batch_id}/items/{seq}/unpair", dependencies=[Auth])
def unpair_item(batch_id: int, seq: int, session=Db):
    b = session.get(M.Batch, batch_id)
    if not b:
        raise HTTPException(404, "批次不存在")
    try:
        trip = RV.unpair(session, b, seq)
        session.commit()
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "payment_seq": seq, "trip_seq": trip.seq}
