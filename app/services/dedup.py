"""文件原件始终保留，订单身份只决定一笔交易是否重复计入。"""
import re
import unicodedata
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db import models as M


def normalize_order(value):
    value = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))
    return value if re.fullmatch(r"[A-Za-z0-9_-]{6,128}", value) else ""


def order_key(doc):
    p = doc.parsed or {}
    order = normalize_order(p.get("order_no"))
    if doc.kind != M.KIND_PAYMENT or not order or p.get("_distinct_order"):
        return None
    # 未知平台及旧编号仅作为疑似重复，必须人工确认。
    platform = str(p.get("payment_platform") or "unknown").strip().lower()
    platform = {"支付宝": "alipay", "微信": "wechat", "微信支付": "wechat"}.get(platform, platform)
    kind = str(p.get("order_type") or "legacy").strip()
    platform, kind = platform.replace(":", "_")[:40], kind.replace(":", "_")[:40]
    return f"order:{platform}:{kind}:{order}"


def conflicting(a, b):
    if a.amount is None or b.amount is None or not a.occurred_at or not b.occurred_at:
        return True
    return (Decimal(str(a.amount)).quantize(Decimal('.01')) !=
            Decimal(str(b.amount)).quantize(Decimal('.01')) or
            a.occurred_at != b.occurred_at)


def index_document(session, doc):
    """返回主凭证。唯一订单主键让并发上传也收敛到同一笔交易。"""
    key = order_key(doc)
    link = session.get(M.PaymentDuplicate, doc.id)
    if not key:
        if link:
            session.delete(link)
            session.flush()
        return doc
    group = session.get(M.PaymentOrder, key)
    if group is None:
        # 旧识别结果只保存 order_no；与新结果相遇时按疑似重复处理，
        # 经用户核对后再沿用主凭证，不能因新增编号类型而重复计费。
        platform, kind, number = key[len("order:"):].split(":", 2)
        possible = []
        for other in session.scalars(select(M.PaymentOrder)):
            op, ot, on = other.key[len("order:"):].split(":", 2)
            if on == number and (op == platform or "unknown" in (op, platform)):
                if ot == kind or "legacy" in (ot, kind) or "unlabeled" in (ot, kind):
                    possible.append(other)
        try:
            with session.begin_nested():
                group = M.PaymentOrder(key=key, document_id=possible[0].document_id
                                       if len(possible) == 1 else doc.id)
                session.add(group)
                session.flush()
        except IntegrityError:
            group = session.get(M.PaymentOrder, key, populate_existing=True)
    canonical = session.get(M.Document, group.document_id)
    if (not order_key(canonical) or
            normalize_order((canonical.parsed or {}).get("order_no")) !=
            normalize_order((doc.parsed or {}).get("order_no"))):
        group.document_id = doc.id
        canonical = doc
    if canonical.id == doc.id:
        if link:
            session.delete(link)
        return canonical
    if link is None:
        link = M.PaymentDuplicate(document_id=doc.id, canonical_id=canonical.id,
                                  confirmed=False)
        session.add(link)
    elif link.canonical_id != canonical.id:
        link.canonical_id, link.confirmed = canonical.id, False
    if doc.status == M.ST_USED:
        canonical.status = M.ST_USED
    uncertain = (":unknown:" in key or ":legacy:" in key or ":unlabeled:" in key
                 or order_key(canonical) != key)
    link.conflict = (conflicting(canonical, doc) or uncertain) and not link.confirmed
    session.flush()
    return canonical


def sync(session):
    """为历史解析结果补建身份；已报销的原件优先成为主凭证。"""
    docs = list(session.scalars(select(M.Document).where(
        M.Document.kind == M.KIND_PAYMENT).order_by(
        (M.Document.status == M.ST_USED).desc(), M.Document.id)))
    for doc in docs:
        index_document(session, doc)
    session.flush()


def canonical_id(session, doc_id):
    link = session.get(M.PaymentDuplicate, doc_id)
    return link.canonical_id if link else doc_id


def problems(session, doc_id):
    root = canonical_id(session, doc_id)
    return list(session.scalars(select(M.PaymentDuplicate).where(
        M.PaymentDuplicate.canonical_id == root, M.PaymentDuplicate.conflict.is_(True))))


def resolve(session, doc_id, action, *, commit=True):
    link = session.get(M.PaymentDuplicate, doc_id)
    doc = session.get(M.Document, doc_id)
    if not link or not doc:
        raise ValueError("该原件没有待处理的订单重复关系")
    if action == "same":
        link.confirmed, link.conflict = True, False
    elif action == "distinct":
        doc.parsed = {**(doc.parsed or {}), "_distinct_order": True}
        session.delete(link)
    else:
        raise ValueError("请选择 same（同一交易）或 distinct（不同交易）")
    if (doc.parse_error or "").startswith("订单号与文件 #"):
        doc.parse_error = None
        doc.status = (M.ST_PARSED if doc.amount is not None and doc.occurred_at else M.ST_NEEDS_REVIEW)
    session.flush()
    if commit:
        session.commit()
