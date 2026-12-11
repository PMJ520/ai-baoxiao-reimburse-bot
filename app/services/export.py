# -*- coding: utf-8 -*-
"""出表：把批次条目转成台账 xlsx 与交付清单。

沿用既有管线的纯函数（build_ledger / settle / build_text），
这里只负责把数据库里的条目喂给它们，并落到输出目录。
"""
import logging
import os
import shutil
import tempfile

from sqlalchemy.exc import IntegrityError
from datetime import date, datetime
from pathlib import Path

from .. import storage
from ..config import settings
from ..db import models as M
from ..pipeline import datasheet as DS
from ..pipeline import ledger as L
from ..pipeline import renderer as RD
from ..pipeline import manifest as MF
from ..pipeline import pdf_objects as PDF

log = logging.getLogger(__name__)

PH_NAME = L.PH_NAME
PH_COMPANY = L.PH_COMPANY
from . import review as RV

from .batch_lifecycle import LOCK as _EXPORT_LOCK, lock_batch


def _rows(batch: M.Batch):
    """把条目转成管线要的结构。金额一律转 float，避免 Decimal 混入格式化。"""
    out = []
    for it in RV.selected(batch):
        if it.amount is None or it.occurred_at is None:
            raise ValueError(f"第 {it.seq} 笔缺少金额或消费时间，请补齐或暂缓")
        from .substitute import covered
        substitute_amount = float(covered(it))
        names = ([it.invoice.filename] if it.invoice else []) + [f'替票：{share.invoice.filename}' for share in it.substitutes]
        effective = float(it.invoice_amount or 0) + substitute_amount
        note = _evidence_note(it)
        if substitute_amount:
            note = (note + '；' if note else '') + f'用户指定替票覆盖 {substitute_amount:.2f} 元'
        out.append({
            "seq": it.seq,
            "candidate_seq": it.seq,
            "_when": it.occurred_at,
            "date": it.occurred_at.date(),
            "amount": float(it.amount),
            "detail": it.detail or "",
            "category": it.category or "其他",
            "invoice": '；'.join(names) or None,
            "invoice_amount": effective if names else None,
            'original_invoice_amount': float(it.invoice_amount or 0),
            'substitute_amount': substitute_amount,
            'voucher': ('发票+替票' if it.invoice else '替票（已补）' if effective >= float(it.amount)
                        else '替票（部分已补）') if substitute_amount else None,
            "note": note,
            "shot": f"{it.document.id}_{Path(it.document.filename).name}" if it.document else None,
            "_doc": it.document,
        })
    out.sort(key=lambda r: (r["_when"], r["seq"]))
    for i, r in enumerate(out, 1):
        r["seq"] = i
    return out


def _images(rows, cache_dir):
    """为每行准备嵌入图。截图完整不裁剪，凭证不宜改动外观。"""
    imgs = {}
    for r in rows:
        doc = r.get("_doc")
        if not doc or not r.get("shot"):
            continue
        src = storage.abs_path(doc.rel_path)
        if src.suffix.lower() == '.pdf':
            continue  # 支付 PDF 同样保留原件对象，不经过图片缩略流程。
        if not src.exists():
            continue
        try:
            dst, _w, _h = L.make_thumb(str(src), cache_dir)
            imgs[r["shot"]] = Path(dst).read_bytes()
        except Exception:
            log.warning("生成缩略图失败 %s", doc.filename, exc_info=True)
    return imgs


def missing_fields(batch: M.Batch):
    """出表前的必填检查。缺什么如实报出，不放行也不猜。"""
    miss = []
    items = RV.selected(batch)
    if RV.pending(batch):
        miss.append("待核对条目（请决定纳入、排除或暂缓）")
    if any(it.amount is None or it.occurred_at is None for it in items):
        miss.append("金额或消费时间")
    n = sum(1 for it in items if not (it.detail and it.category))
    if n:
        miss.append(f"{n} 笔还没填费用明细或类别")
    if not batch.requester or batch.requester == PH_NAME:
        miss.append("需求人")
    if not batch.handler or batch.handler == PH_NAME:
        miss.append("经办人")
    return miss


# 文件名里不能出现的字符（跨平台取并集，Windows 最严）
_BAD_CHARS = str.maketrans({c: "_" for c in '\\/:*?"<>|'})


def _safe(name, limit=60):
    return (name or "").translate(_BAD_CHARS).strip()[:limit]


def _archive(session, batch, out_dir):
    """把这一批用到的原始材料复制到交付目录，文件名带台账序号。

    **复制而不是移动**：原件按内容寻址存放且天然去重，同一份文件可能被多个
    批次引用（一张汇总发票覆盖两批支付、一份行程单跨越两个月都很常见），
    移走就会断掉别处的引用。多占一份磁盘换取交付目录自洽，值得。

    返回材料条目列表，供交付清单说明每个文件对应台账哪一行。
    """
    from ..services.batch import trip_info

    mat = out_dir / "材料"
    if mat.exists():
        shutil.rmtree(mat)
    mat.mkdir(parents=True, exist_ok=True)

    entries = []
    inv_seqs = {}          # 发票可能覆盖多笔，先归拢再命名
    items = sorted(RV.selected(batch), key=lambda it: (it.occurred_at, it.seq))
    seq_map = {it.seq: seq for seq, it in enumerate(items, 1)}
    for it in items:
        seq = seq_map[it.seq]
        d = it.document
        if d:
            when = it.occurred_at.strftime("%Y-%m-%d") if it.occurred_at else "无日期"
            amt = f"{float(it.amount):.2f}" if it.amount is not None else "无金额"
            ext = Path(d.rel_path).suffix or ".bin"
            name = f"{seq:02d}_支付_{when}_{amt}{ext}"
            if _copy(d, mat / name):
                entries.append((name, f"第 {seq} 行的支付凭证"))
        if d:
            from sqlalchemy import select
            for duplicate_id in session.scalars(select(M.PaymentDuplicate.document_id).where(
                    M.PaymentDuplicate.canonical_id == d.id)):
                duplicate = session.get(M.Document, duplicate_id)
                name = f"{seq:02d}_同一交易原件_{duplicate.id}{Path(duplicate.rel_path).suffix}"
                if _copy(duplicate, mat / name):
                    entries.append((name, f"第 {seq} 行的其他支付截图，未重复计费"))
        if it.invoice:
            inv_seqs.setdefault(it.invoice.id, []).append(seq)
        for share in it.substitutes:
            inv_seqs.setdefault(share.document_id, []).append(seq)

    seen_inv = {}
    for it in RV.selected(batch):
        d = it.invoice
        if not d or d.id in seen_inv:
            continue
        seen_inv[d.id] = True
        seqs = sorted(inv_seqs.get(d.id, []))
        tag = f"{seqs[0]:02d}" if len(seqs) == 1 else f"{seqs[0]:02d}-{seqs[-1]:02d}"
        name = f"{tag}_发票_{_safe(Path(d.filename).stem)}{Path(d.rel_path).suffix}"
        if _copy(d, mat / name):
            which = "、".join(str(x) for x in seqs)
            entries.append((name, f"第 {which} 行的发票"))

    for it in items:
        for share in it.substitutes:
            doc = share.invoice
            if doc.id in seen_inv:
                continue
            seen_inv[doc.id] = True
            seqs = sorted(set(inv_seqs[doc.id]))
            name = f"替票_{doc.id}_{_safe(Path(doc.filename).stem)}{Path(doc.rel_path).suffix}"
            used = sum(float(s.amount) for row in items for s in row.substitutes if s.document_id == doc.id)
            if _copy(doc, mat / name):
                entries.append((name, f"用户指定替票，覆盖第 {'、'.join(map(str,seqs))} 行，本批使用 {used:.2f} 元，原件保留"))

    # 行程单：整份复制，但要讲清本次只用到其中哪几趟——剩下的趟次
    # 往往归属别的批次，那边也会各自留一份副本
    trips = trip_info(session, batch)
    used = {}
    for seq, t in trips.items():
        if t.get("itinerary_doc_id"):
            used.setdefault(t["itinerary_doc_id"], []).append((seq_map[seq], t.get("trip_n")))
    for doc_id, pairs in used.items():
        d = session.get(M.Document, doc_id)
        if not d:
            continue
        name = f"行程单_{_safe(Path(d.filename).stem)}{Path(d.rel_path).suffix}"
        if not _copy(d, mat / name):
            continue
        total = len((d.parsed or {}).get("rows") or [])
        ns = sorted(n for _s, n in pairs if n is not None)
        part = f"第 {'、'.join(str(n) for n in ns)} 趟" if ns else f"{len(pairs)} 趟"
        tail = f"，共 {total} 趟" if total else ""
        entries.append((name, f"本次用到其中{part}{tail}；其余趟次可能属于其它批次"))

    return entries


def _copy(doc, dest: Path):
    src = storage.abs_path(doc.rel_path)
    if not src.exists():
        log.warning("原件缺失，跳过归档：%s", doc.filename)
        return False
    shutil.copy2(src, dest)
    return True


def _prepare(batch):
    """两段出表共用的准备工作：行、抬头、输出目录、缩略图。"""
    rows = _rows(batch)
    if not rows:
        raise ValueError("批次里没有可出表的条目")
    cfg = dict(L.DEFAULTS)
    cfg["需求人"] = batch.requester or PH_NAME
    cfg["经办人"] = batch.handler or PH_NAME
    cfg["报销出账主体"] = batch.company or PH_COMPANY
    out_dir = settings.out_dir / f"batch-{batch.id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = out_dir / ".thumbs"
    return rows, cfg, out_dir, cache


def _invoice_list(batch):
    out, seen = [], set()
    for it in RV.selected(batch):
        for d in ([it.invoice] if it.invoice else []) + [share.invoice for share in it.substitutes]:
            if d.id not in seen:
                seen.add(d.id)
                out.append((d.filename, float(d.amount) if d.amount is not None else 0.0))
    return out


def _pdf_documents(session, batch):
    """仅收集已纳入费用实际使用的 PDF；整份原件只嵌入一次，汇总连续导出行号。"""
    from .batch import trip_info

    documents = {}

    def add(doc, role, group, row):
        if doc is None or Path(doc.rel_path).suffix.lower() != '.pdf':
            return
        record = documents.setdefault(doc.id, {'doc': doc, 'roles': [], 'group': group, 'rows': set()})
        if role not in record['roles']:
            record['roles'].append(role)
        record['rows'].add(row)

    items = sorted(RV.selected(batch), key=lambda it: (it.occurred_at, it.seq))
    trips = trip_info(session, batch) if any(not item.evidence for item in items) else {}
    for row, item in enumerate(items, 1):
        add(item.document, '支付凭证', '支付凭证', row)
        add(item.invoice, '发票', '发票', row)
        for share in item.substitutes:
            add(share.invoice, '替票', '发票', row)
        trip_id = (item.evidence.itinerary_document_id if item.evidence
                   else trips.get(item.seq, {}).get('itinerary_doc_id'))
        if trip_id:
            add(session.get(M.Document, trip_id), '行程单', '行程单', row)
    return [PDF.PdfObject(doc_id, r['doc'].filename, storage.abs_path(r['doc'].rel_path),
                          '、'.join(r['roles']), tuple(sorted(r['rows'])), r['group'])
            for doc_id, r in documents.items()]


def category_summary(batch):
    """按类别的笔数与金额，外加凭证口径的合计。

    确认环节只需要这些：逐笔明细在表里，对话里刷几十行反而看不清总数
    对不对得上。分类合计与总计能对上，才是核对的重点。
    """
    rows = _rows(batch)
    cats = {}
    for r in rows:
        c = r.get("category") or "未分类"
        n, amt = cats.get(c, (0, 0.0))
        cats[c] = (n + 1, round(amt + (r.get("amount") or 0), 2))
    st = MF.settle(rows, _invoice_list(batch))
    return {"categories": sorted(cats.items(), key=lambda x: -x[1][1]),
            "total": st["total"], "n_total": st["n_total"],
            "inv_ledger": st["inv_ledger"], "sub_total": st["sub_total"],
            "n_sub": st["n_sub"],
            'substitute_covered': round(sum(r['substitute_amount'] for r in rows),2),
            'original_invoice_covered': round(sum(r['original_invoice_amount'] for r in rows),2)}


def _build_datasheet(session, batch: M.Batch):
    """第一段：只出通用数据表。

    它是两层之间的契约，也是给人复核的底稿。台账要等这份核对无误之后
    才做——先前是一步到底，用户看到明细表时台账早已生成，发现错了只能
    整批重来。
    """
    errors = RV.validate(session, batch)
    if errors:
        from .export_status import ExportBlocked
        raise ExportBlocked(errors)
    rows, _cfg, out_dir, cache = _prepare(batch)
    images = _images(rows, str(cache))
    sheet = out_dir / "报销明细表.xlsx"
    st = MF.settle(rows, _invoice_list(batch))
    with tempfile.TemporaryDirectory(prefix='.datasheet-', dir=out_dir) as stage:
        temporary = Path(stage) / sheet.name
        DS.build(_datasheet_rows(rows), images, st, str(temporary), cache_dir=str(cache))
        _review_sheet(batch, temporary)
        _substitute_sheet(batch, temporary)
        # 必须在所有 openpyxl 保存之后执行，避免其丢弃 OLE/VML 等未建模部件。
        PDF.embed_pdfs(temporary, _pdf_documents(session, batch))
        os.replace(temporary, sheet)
    batch.datasheet_path = str(sheet)
    batch.status = M.B_READY
    from .export_status import record
    record(session, batch.id, 'generated')
    session.commit()
    return str(sheet)


def build_datasheet(session, batch: M.Batch):
    with _EXPORT_LOCK:
        batch_id = batch.id
        try:
            lock_batch(session, batch)
            RV.ensure_editable(batch)
            return _build_datasheet(session, batch)
        except Exception as exc:
            session.rollback()
            from .export_status import ExportBlocked, record
            try:
                current = session.get(M.Batch, batch_id, populate_existing=True)
                if current and current.status in M.B_EDITABLE:
                    record(session, batch_id, 'blocked' if isinstance(exc, ExportBlocked) else 'failed',
                           exc.errors if isinstance(exc, ExportBlocked) else [str(exc)])
                    session.commit()
            except Exception:
                session.rollback()
                log.exception('保存通用表生成失败记录时出错')
            raise


def _build_ledger(session, batch: M.Batch, out_name="费用报销台账.xlsx"):
    """第二段：出专用台账、归集材料、写交付清单。

    返回 (台账路径, 清单路径, 清单文本)。
    """
    rows, cfg, out_dir, cache = _prepare(batch)
    images = _images(rows, str(cache))
    xlsx = out_dir / out_name
    with tempfile.TemporaryDirectory(prefix='.ledger-', dir=out_dir) as stage:
        temporary = Path(stage) / xlsx.name
        _render_ledger(session, batch, rows, images, cfg, str(temporary), str(cache))
        embedded = PDF.embed_pdfs(temporary, _pdf_documents(session, batch))
        os.replace(temporary, xlsx)

    invoices = _invoice_list(batch)
    st = MF.settle(rows, invoices)
    todo = [f for f in ("需求人", "经办人", "报销出账主体")
            if cfg[f] in (PH_NAME, PH_COMPANY)]
    text = MF.build_text(rows, st, cfg, out_name, todo_fields=todo,
                         n_docs=len(invoices), n_shots=sum(bool(r.get("shot")) for r in rows),
                         materials_dir="材料", embedded_pdfs=embedded)

    entries = _archive(session, batch, out_dir)
    if entries:
        text += "\n\n" + MF.materials_text(entries)
    text += "\n\n" + review_text(batch)
    shares = {}
    for item in RV.selected(batch):
        for share in item.substitutes:
            shares[share.document_id] = shares.get(share.document_id, 0) + float(share.amount)
    if shares:
        from .invoice_usage import available
        text += '\n\n用户指定替票（不新增费用）\n'
        for doc_id, used in shares.items():
            doc = session.get(M.Document, doc_id)
            text += f'替票 #{doc_id} {doc.filename}：本批使用 {used:.2f} 元，当前剩余 {available(session,doc):.2f} 元。\n'
    manifest = out_dir / "交付清单.txt"
    manifest.write_text(text, encoding="utf-8")

    batch.ledger_path = str(xlsx)
    batch.manifest_path = str(manifest)
    from .batch import mark_used
    mark_used(session, batch, commit=False)
    batch.status = M.B_DONE
    batch.finalized_at = datetime.now()
    session.commit()
    return str(xlsx), str(manifest), text


def build_ledger(session, batch: M.Batch, out_name="费用报销台账.xlsx"):
    """校验、占用和完成状态在同一事务中，失败时撤销占用。"""
    with _EXPORT_LOCK:
        try:
            session.flush()
            session.expire_all()
            lock_batch(session, batch)
            if batch.status == M.B_DONE and batch.ledger_path and batch.manifest_path:
                if Path(batch.ledger_path).is_file() and Path(batch.manifest_path).is_file():
                    result = (batch.ledger_path, batch.manifest_path,
                              Path(batch.manifest_path).read_text(encoding="utf-8"))
                    session.commit()
                    return result
            errors = RV.validate(session, batch, people=True)
            if errors:
                raise ValueError("；".join(errors))
            keys = {key for it in RV.selected(batch) for key in RV.resources(session, it)}
            for key in sorted(keys):
                claim = session.get(M.ReimbursementClaim, key)
                if claim and claim.batch_id != batch.id:
                    raise ValueError(f"凭证已被批次 #{claim.batch_id} 使用")
                if not claim:
                    session.add(M.ReimbursementClaim(key=key, batch_id=batch.id))
            session.flush()  # 数据库唯一约束阻止其他进程同时占用同一凭证。
            from .invoice_usage import reserve
            reserve(session, batch, RV.selected(batch))
            return _build_ledger(session, batch, out_name)
        except IntegrityError as exc:
            session.rollback()
            raise ValueError("凭证已被其他批次占用，请重新核对") from exc
        except Exception:
            session.rollback()
            raise


def _evidence_note(item):
    notes = [item.note] if item.note else []
    ev = item.evidence
    if ev and ev.facts.get("amount_source") == "itinerary":
        notes.append("仅有行程单，金额经用户确认；缺支付截图")
    elif ev and ev.kind in ("payment_only", "ambiguous", "suspected_duplicate"):
        notes.append("仅有支付截图，用户已确认纳入；无确定匹配的行程")
    if ev and ev.facts.get("possible_duplicates"):
        notes.append("疑似重复支付，经用户核对后分别纳入")
    if RV.match_note(ev):
        notes.append("金额不同的关联经用户确认；" + RV.match_note(ev))
    return "；".join(notes) or None


def review_text(batch):
    decisions = {"include": "纳入", "exclude": "排除", "defer": "暂缓", "pending": "待决定"}
    lines = ["材料核对与决定"]
    exported = {row["candidate_seq"]: row["seq"] for row in _rows(batch)}
    for it in batch.items:
        ev = it.evidence
        if ev:
            row = f"，导出第 {exported[it.seq]} 行" if it.seq in exported else ""
            decision = (f"已关联候选 {ev.facts['linked_to']}，不重复计费"
                        if ev.decision == "exclude" and ev.facts.get("linked_to") else decisions[ev.decision])
            lines.append(f"候选 {it.seq}：{decision}{row}，{RV.evidence_label(ev)}，"
                         f"{it.occurred_at or '时间未知'}，{it.amount if it.amount is not None else '金额未知'} 元，"
                         f"{ev.facts.get('route') or ev.facts.get('filename') or ''}"
                         + ("；" + RV.match_note(ev) if RV.match_note(ev) else ""))
    return "\n".join(lines)


def _review_sheet(batch, path):
    from openpyxl import load_workbook
    wb = load_workbook(path)
    ws = wb.create_sheet("材料核对")
    ws.append(["候选序号", "导出行号", "决定", "材料情况", "时间", "金额", "来源或行程", "匹配核对说明"])
    exported = {row["candidate_seq"]: row["seq"] for row in _rows(batch)}
    names = {"include": "纳入", "exclude": "排除", "defer": "暂缓", "pending": "待决定"}
    for it in batch.items:
        ev = it.evidence
        if ev:
            decision = (f"已关联候选 {ev.facts['linked_to']}，不重复计费"
                        if ev.decision == "exclude" and ev.facts.get("linked_to") else names[ev.decision])
            ws.append([it.seq, exported.get(it.seq), decision, RV.evidence_label(ev), it.occurred_at,
                       it.amount, ev.facts.get("route") or ev.facts.get("filename"), RV.match_note(ev)])
    for col in "ABCDEFGH":
        ws.column_dimensions[col].width = 50 if col in ("G", "H") else 24
    wb.save(path)


def build(session, batch: M.Batch, out_name="费用报销台账.xlsx"):
    """两段一起做。后台里手工触发出表用，对话流程走分开的两段。"""
    sheet = build_datasheet(session, batch)
    xlsx, manifest, text = build_ledger(session, batch, out_name)
    return xlsx, manifest, sheet, text


def _substitute_sheet(batch, path):
    from openpyxl import load_workbook
    rows = [(it, share) for it in RV.selected(batch) for share in it.substitutes]
    if not rows:
        return
    book = load_workbook(path)
    sheet = book.create_sheet('替票分摊')
    sheet.append(['费用候选', '替票文件ID', '替票原件', '本笔替票金额', '本笔原票金额', '费用金额'])
    for item, share in rows:
        sheet.append([item.seq, share.document_id, share.invoice.filename, float(share.amount),
                      float(item.invoice_amount or 0), float(item.amount)])
    for column in ('D','E','F'):
        for cell in sheet[column][1:]:cell.number_format = '#,##0.00'
    sheet.column_dimensions['C'].width = 48
    sheet.freeze_panes = 'A2'
    book.save(path)


def _datasheet_rows(rows):
    """把管线行转成通用数据表的行。

    键名必须与 template_spec.SOURCE_FIELDS 一致——那是两层之间的字段契约，
    专用模版的映射全靠它。对不上就会渲染出空表。
    """
    from ..pipeline.template_spec import SOURCE_FIELDS

    out = []
    for i, r in enumerate(rows, 1):
        inv = r.get("invoice_amount")
        diff = round(r["amount"] - inv, 2) if inv is not None else round(r["amount"], 2)
        out.append({
            "seq": r.get("seq", i),
            "date": r["date"],                       # 保留 date 对象，供日期格式化
            "amount": r["amount"],
            "detail": r.get("detail"),
            "category": r.get("category"),
            "invoice": r.get("invoice"),
            "invoice_amount": inv,
            "diff": diff or None,
            "voucher": r.get('voucher') or ("替票" if inv is None
                        else ("发票+替票" if diff > 0 else "发票")),
            "shot": r.get("shot"),
            # 备注与内置台账同一套算法：有发票但不足额时自动写明差额需替票。
            # 两层必须算出同样的文字，否则换个模版备注就变了
            "note": (r.get("note")
                     or (L.DEFAULTS["替票备注模板"].format(diff=diff)
                         if inv is not None and diff > 0 else None)),
        })
    # 契约自检：漏字段会导致专用模版渲染出空列，早发现早排查
    missing = set(SOURCE_FIELDS) - set(out[0]) - {"requester", "handler",
                                                  "company", "apply_date"} if out else set()
    if missing:
        log.warning("通用数据表缺少契约字段：%s", "、".join(sorted(missing)))
    return out


def _render_ledger(session, batch, rows, images, cfg, out_path, cache_dir):
    """生成专用台账。

    有已启用的自定义模版就按 spec 渲染；没有则回退到内置的备用金台账实现，
    保证没配模版的用户照样能出表。
    """
    from . import templates as TPL

    spec, tpl = TPL.get_spec(session, batch.template_id)
    if not spec:
        L.build_ledger(rows, images, cfg, out_path)
        return "builtin"

    ctx = {"requester": cfg["需求人"], "handler": cfg["经办人"],
           "company": cfg["报销出账主体"],
           "apply_date": cfg.get("发起报销日期") or date.today().strftime("%Y.%m.%d")}
    RD.render(spec, _datasheet_rows(rows), ctx, out_path,
              images=images, cache_dir=cache_dir)
    if tpl and not batch.template_id:
        batch.template_id = tpl.id
    return tpl.name if tpl else "custom"
