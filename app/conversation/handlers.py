# -*- coding: utf-8 -*-
"""消息处理：把 IM 消息路由到入库或指令处理。

设计原则与命令行版一致——**报不报销、花在什么事上，都由用户拍板**。
系统负责识别、匹配、算账和追问，不替用户做判断。
"""
import logging
import os
import re
from types import SimpleNamespace
from datetime import datetime

from ..db.base import SessionLocal
from ..db import models as M
from ..services import batch as B
from ..services import ingest
from ..services import review as RV
from . import state as S

log = logging.getLogger(__name__)

# 飞书表情代号（须用官方代号，写错会静默失败——EyesLook 就是无效的）
EMOJI_WORKING = "OnIt"        # 处理中
EMOJI_OK = "DONE"             # 已完成
EMOJI_FAIL = "CrossMark"      # 失败

HELP = [
    "我可以帮你整理费用报销。",
    "",
    "· 随时把发票、支付截图发给我，我会当场识别并记下来",
    "· 需要出表时说一句「整理 7-8 月报销」",
    "· 想看进度说「到哪了」，想重来说「取消」",
    "· 订单冲突会先文字对照；需要原件可说「查看复核原件」或「重发复核文件」",
    "· 手机复核可说「确认同一交易」「候选 7 同一交易」或「副文件 34 不同交易」",
    "",
    "发单据的方式：",
    "· 图片和 PDF 都行，一次选中多个一起发也可以",
    "· 合并转发不行——打包后我取不到里面的原件，请直接发原图或原文件",
    "· 视频、语音、名片、位置里取不出单据",
    "· 钉钉群里发不了文件（群机器人只能收到 @ 它的消息，而发文件时无法 @），",
    "  发票和行程单请在单聊里发；群里可以下指令",
]


# 取不出单据的消息类型。留空建议表示"不必回应"（如表情包），
# 其余都要明确说清：是什么、为什么不行、改怎么做——只报类型名等于没说。
UNSUPPORTED = {
    "merge_forward": ("合并转发",
                      "合并转发是把多条消息打包成一条，我取不到里面的原件。"
                      "请把图片或 PDF 直接发给我——一次选中多个一起发是可以的。"),
    "forward": ("转发的消息",
                "这条转发我取不到原件。请把图片或 PDF 直接发给我。"),
    "media": ("视频", "我只认发票 PDF 和支付截图，视频里的内容取不出来。"),
    "audio": ("语音", "我还不能听语音。要下指令请发文字，例如「整理 7-8 月报销」。"),
    "sticker": ("表情", ""),
    "location": ("位置", "位置信息用不上。需要报销的话请发单据。"),
    "share_chat": ("群名片", "群名片用不上。需要报销的话请发单据。"),
    "share_user": ("个人名片", "名片用不上。需要报销的话请发单据。"),
    "todo": ("待办", "待办卡片里取不到单据，请直接发图片或 PDF。"),
    "vote": ("投票", "投票卡片里取不到单据，请直接发图片或 PDF。"),
    "calendar": ("日程", "日程卡片里取不到单据，请直接发图片或 PDF。"),
    "system": ("系统消息", ""),
}

# _on_text 的返回标记
UNHANDLED = object()   # 没能处理：表情打叉，不是打勾
IGNORED = object()     # 与我无关（表情包、系统消息）：不做任何表情回应


class _FileResult(int):
    def __new__(cls, count, complete=True):
        value = super().__new__(cls, count)
        value.complete = complete
        return value


def handle(channel, msg):
    """处理一条消息。文件走入库，文本走指令。

    入口先做幂等：IM 平台会重投未及时确认的消息，重复处理会让用户收到
    重复回复。靠数据库唯一约束判重，并发下也安全。
    """
    with SessionLocal() as session:
        if _seen(session, channel.name, msg.message_id):
            log.info("消息 %s 已处理过，跳过", msg.message_id)
            return
        conv = S.get_or_create(session, channel.name, msg.chat_id, msg.user_id)
        if conv.batch_id:
            existing_batch = session.get(M.Batch, conv.batch_id)
            if existing_batch:
                if existing_batch.status == M.B_VOID:
                    S.reset(session, conv)
                else:
                    B.ensure_review(session, existing_batch)

        # 飞书没有让机器人标记已读的接口，用表情回应代替回执。
        # 文件要下载加识别、耗时数秒，先打"处理中"再换结果；
        # 文字需调用意图模型，也先反馈处理中，避免用户以为没有响应。
        if not msg.has_files:
            working = (_react(channel, msg.message_id, EMOJI_WORKING)
                       if (msg.text or '').strip() and (msg.raw or {}).get('message_type') not in UNSUPPORTED else None)
            try:
                r = _on_text(channel, session, conv, msg)
            except Exception:
                _swap(channel, msg.message_id, working, EMOJI_FAIL)
                raise
            # 明确回绝过的消息不该打勾，否则看起来像已经办好了；
            # 与我无关的消息则连表情都不该有，免得像在抢话
            if r is not IGNORED:
                _swap(channel, msg.message_id, working,
                      EMOJI_FAIL if r is UNHANDLED else EMOJI_OK)
            elif working:
                fn = getattr(channel,'unreact',None)
                if callable(fn):fn(msg.message_id,working)
            return

        working = _react(channel, msg.message_id, EMOJI_WORKING)
        try:
            n = _on_files(channel, session, conv, msg)
        except Exception:
            _swap(channel, msg.message_id, working, EMOJI_FAIL)
            raise
        _swap(channel, msg.message_id, working, EMOJI_OK if n and getattr(n, 'complete', True) else EMOJI_FAIL)
        return n


def _react(channel, message_id, emoji):
    """加表情。通道未实现（如未来接入的其它平台）时静默跳过。"""
    fn = getattr(channel, "react", None)
    return fn(message_id, emoji) if callable(fn) else None


def _swap(channel, message_id, old_id, emoji):
    """把处理中的表情换成结果表情。"""
    fn = getattr(channel, "unreact", None)
    if callable(fn):
        fn(message_id, old_id)
    _react(channel, message_id, emoji)


def _seen(session, platform, message_id):
    """记录并判断消息是否已处理过。返回 True 表示是重复投递。"""
    if not message_id:
        return False
    from sqlalchemy.exc import IntegrityError
    ev = M.ProcessedEvent(platform=platform, message_id=message_id)
    session.add(ev)
    try:
        session.commit()          # 唯一约束冲突即说明重复
        return False
    except IntegrityError:
        session.rollback()
        return True


# ---------- 文件 ----------
def _on_files(channel, session, conv, msg):
    lines, added, invoice_ids, attached_ids = [], 0, [], []
    failed = False
    for att in msg.attachments:
        try:
            data = att.fetch() if att.fetch else None
            if not data:
                lines.append(f"· {att.filename} 下载失败")
                failed = True
                continue
            doc, created = ingest.ingest_bytes(
                session, data, att.filename, source=f"im_{channel.name}",
                external_id=msg.message_id, uploader=msg.user_id)
        except Exception as e:
            log.exception("入库失败 %s", att.filename)
            lines.append(f"· {att.filename} 处理失败：{e}")
            failed = True
            continue
        added += 1
        attached_ids.append(doc.id)
        if doc.kind == M.KIND_INVOICE:invoice_ids.append(doc.id)
        lines.append(_describe(doc, created))
    if lines:
        head = f"收到 {added} 个文件：" if added else "收到，但没能处理："
        channel.send_text(msg.chat_id, head + "\n" + "\n".join(lines))
    if added:
        conv.context = {**(conv.context or {}), 'last_attachment_ids': sorted(set(attached_ids)),
                        'last_invoice_ids': sorted(set(invoice_ids))}
        session.commit()
    if added and conv.batch_id:
        batch = session.get(M.Batch, conv.batch_id)
        if batch and batch.status in M.B_EDITABLE:
            B.refresh_review(session, batch)
            S.transition(session, conv, S.CONFIRMING, awaiting="review")
            if not (msg.text or '').strip():
                channel.send_text(msg.chat_id, "当前批次已按新材料更新，之前的明细与决定已保留。回复「核对」查看候选，或回「确认」继续。")
    intent_ok = True
    if (msg.text or '').strip():
        intent_ok = _on_text(channel, session, conv, msg, attached_ids=attached_ids,
                             attachment_failed=failed) is not UNHANDLED
    else:
        _remember_dialogue(session, conv, '上传附件', attached_ids, lines)
    return _FileResult(added, complete=not failed and intent_ok)


def _describe(doc, created):
    """回执写清识别结果，让用户当场就能发现认错了——而不是月底才发现。"""
    if not created:
        # 用户主动重发时，说清它对应哪一笔，比只说"发过了"有用
        when = doc.occurred_at.strftime("%m-%d %H:%M") if doc.occurred_at else "时间未知"
        amt = f"{float(doc.amount):.2f} 元" if doc.amount is not None else ""
        return f"· 这笔交易之前收过了（{when} {amt}），不会重复计入"
    kind = {"payment": "支付截图", "invoice": "发票",
            "itinerary": "行程单"}.get(doc.kind, "文件")
    if doc.kind == M.KIND_INVOICE:kind += f' #{doc.id}'
    if doc.status == M.ST_NEEDS_REVIEW:
        return f"· {doc.filename}（{kind}）没认全：{doc.parse_error}，稍后我会问你"
    if doc.kind == M.KIND_ITINERARY:
        # 行程单本就没有单一金额，回执要说清它的用途，别让人以为识别失败
        return f"· {kind} {doc.filename}，将用于把汇总发票分摊到每一笔"
    when = doc.occurred_at.strftime("%m-%d %H:%M") if doc.occurred_at else "时间未知"
    amt = f"{float(doc.amount):.2f} 元" if doc.amount is not None else "金额未知"
    who = f" {doc.merchant}" if doc.merchant else ""
    return f"· {kind} {when} {amt}{who}"


# ---------- 文本 ----------
# 只认跟"要发文件"有关的词。「整理」「台账」这类是指令，群里本就该能用，
# 拿它们当触发词会把指令一起截胡
_WANTS_FILES = re.compile(r"(发票|截图|行程单|材料|单据)")

DIRECT_INTRO = (
    "这里是单聊入口，发票、支付截图、行程单都发这里。\n"
    "攒够材料后说一句「整理 4-6 月报销」，我来核对出表。"
)


def _nudge_to_p2p(channel, session, conv, msg):
    """群里发不了文件的平台（钉钉），把用户引到单聊。

    主动给他发一条单聊消息——会话会出现在他消息列表顶部，省去"搜机器人"
    这一步，那是整个流程最容易卡住的地方。

    **只补一句提示，不拦截消息**：群里本来就该能下指令，把「整理 X 月报销」
    截胡掉反而更糟。

    只在第一次、或他明显在说文件的事时推。否则群里聊几句就收一堆私聊，
    引导就成了骚扰。
    """
    if msg.is_p2p or not getattr(channel, "group_file_limited", False):
        return False
    ctx = dict(conv.context or {})
    done = list(ctx.get("nudged") or [])
    first = msg.user_id and msg.user_id not in done
    if not first and not _WANTS_FILES.search(msg.text or ""):
        return False

    sent = False
    fn = getattr(channel, "send_direct", None)
    if callable(fn) and msg.user_id:
        sent = fn(msg.user_id, DIRECT_INTRO)
    if msg.user_id and first:
        done.append(msg.user_id)
        ctx["nudged"] = done[-200:]          # 群人数再多也不至于无限长
        conv.context = ctx
        session.commit()

    tip = ("群里收不到文件——钉钉的群机器人只能收到 @ 它的消息，"
           "而发文件时没法同时 @。发票、截图、行程单请在单聊里发；"
           "群里可以下指令，比如「整理 4-6 月报销」。")
    tip += ("\n我已经给你发了条单聊消息，点开就能用。"
            if sent else "\n点我的头像 → 发消息，就能打开单聊。")
    channel.send_text(msg.chat_id, tip)
    return True


class _DialogueChannel:
    """记录实际成功发送的回执，不让模型自称已完成的文字充当执行证据。"""
    def __init__(self, channel):
        self.channel, self.sent = channel, []

    def __getattr__(self, key):
        return getattr(self.channel, key)

    def send_text(self, chat_id, text):
        result = self.channel.send_text(chat_id, text)
        if result is not False:self.sent.append(str(text))
        return result

    def send_post(self, chat_id, title, lines):
        lines = list(lines)
        result = self.channel.send_post(chat_id, title, lines)
        if result is not False:self.sent.append(str(title) + '\n' + '\n'.join(map(str, lines)))
        return result

    def send_file(self, chat_id, path, filename=None):
        result = self.channel.send_file(chat_id, path, filename)
        if result is not False:self.sent.append('已发送文件：' + str(filename or os.path.basename(path)))
        return result


def _remember_dialogue(session, conv, text, attached_ids, outputs):
    context = dict(conv.context or {})
    history = list(context.get('dialogue') or [])
    history.append({'role': 'user', 'text': text, 'attachment_ids': list(attached_ids)})
    if outputs:
        history.append({'role': 'assistant', 'text': '\n'.join(outputs)[:8000]})
    while len(history) > 40 or (len(history) > 2 and sum(len(row['text']) for row in history) > 24000):
        history.pop(0)
    context['dialogue'] = history
    conv.context = context
    session.commit()


def _message(msg, text=None):
    values = dict(vars(msg))
    values.update(text=msg.text if text is None else text, is_p2p=getattr(msg, 'is_p2p', True),
                  has_files=getattr(msg, 'has_files', bool(getattr(msg, 'attachments', []))),
                  raw=getattr(msg, 'raw', None) or {})
    return SimpleNamespace(**values)


def _on_text(channel, session, conv, msg, *, attached_ids=(), attachment_failed=False):
    """纯文字与附件附言共用入口；只有无有效文字的附件消息跳过此入口。"""
    from . import intent as I
    msg = _message(msg)
    if (msg.raw.get('message_type') in UNSUPPORTED or
            (not (msg.text or '').strip() and msg.raw.get('message_type') not in (None,'text','post'))):
        return _legacy_text(channel, session, conv, msg)
    if not (msg.text or '').strip():
        return IGNORED
    recorded = _DialogueChannel(channel)
    _nudge_to_p2p(recorded, session, conv, msg)
    msg._intent_nudged = True
    plan = None
    route = 'model'
    try:
        facts = I.snapshot(session, conv, attached_ids, attachment_failed)
        expected = I.fingerprint(facts)
        dialogue = list((conv.context or {}).get('dialogue') or [])
        session.commit()  # 网络请求期间不占用数据库核对事务。
        try:
            plan = I.understand(msg.text, facts, dialogue)
        except Exception:
            route = 'fallback'
            log.warning('统一文字意图理解失败，尝试明确指令降级', exc_info=True)
            # 降级只接受原有明确指令，普通自然语言不会再次调用模型或猜测执行。
            from ..services.batch_lifecycle import LOCK
            with LOCK:
                session.expire_all()
                current = I.snapshot(session, conv, attached_ids, attachment_failed)
                if I.fingerprint(current) != expected:
                    raise ValueError('材料或批次在理解期间发生变化，本次操作未执行，请核对最新状态后重试。')
                return _intent_fallback(recorded, session, conv, msg, attachment_failed)
        return _execute_intents(recorded, session, conv, msg, plan, facts, expected)
    except ValueError as exc:
        session.rollback()
        recorded.send_text(msg.chat_id, f'本步未完成，后续操作未执行。{exc}')
        if plan and any(isinstance(action, I.Identity) for action in plan.actions) and conv.batch_id:
            batch = session.get(M.Batch, conv.batch_id)
            if batch and batch.status in M.B_EDITABLE:_send_order_cards(recorded, session, conv, msg, batch)
        return UNHANDLED
    except Exception:
        session.rollback()
        log.exception('执行文字意图失败')
        recorded.send_text(msg.chat_id, '本步执行失败，修改未保存，后续操作未执行；此前已完成步骤和收到的文件保留。请重试未完成操作。')
        return UNHANDLED
    finally:
        context = dict(conv.context or {})
        context['last_intent'] = {'message_id': msg.message_id, 'route': route,
                                  'actions': [action.action for action in plan.actions] if plan else []}
        conv.context = context
        _remember_dialogue(session, conv, msg.text, attached_ids, recorded.sent)


def _intent_fallback(channel, session, conv, msg, attachment_failed=False):
    if attachment_failed:
        channel.send_text(msg.chat_id, '附件未全部收到，附言操作未执行。已收到文件保留，请补传失败文件。')
        return UNHANDLED
    # 保留明确命令的离线可用性，但仍然先尝试统一意图理解。
    if _substitute_command(channel, session, conv, msg, strict=True):return
    if _order_review_command(channel, session, conv, msg, strict=True):return
    if _review_command(channel, session, conv, msg, strict=True):return
    if _answer_batch_question(channel, session, conv, msg):return
    text = (msg.text or '').strip()
    known = S.command_for(text, conv.state)
    if known:
        simple = {
            S.CMD_CONFIRM: r'(确认|对的?|没问题|可以|好的?|ok)',
            S.CMD_CANCEL: r'(?:(?:取消|作废)(?:当前|这次|本次)?的?(?:草稿|批次|整理|报销)?|算了|重来)[。！!]?',
            S.CMD_STATUS: r'(?:当前|现在)?(?:进度|状态|到哪了)[？?。！!]?',
            S.CMD_HELP: r'(帮助|怎么用|help)[？?。！!]?',
            S.CMD_EXPORT: r'(?:请)?(?:出台账|出台帐|出账|出表|生成台账|导出|给我表)[。！!]?',
            S.CMD_ORGANIZE: r'(?:请)?(?:整理|报销|做台账)[\d年月日号\s\-/.至到~～—–]*(?:的)?(?:报销|费用|材料|台账)?[。！!]?',
        }
        if not re.fullmatch(simple[known['cmd']], text, re.I):known = None
    awaiting = (conv.context or {}).get('awaiting')
    special = (re.fullmatch(r'(?:请)?(?:重发|发送|发一下|查看)(?:订单)?(?:冲突|复核)(?:原件|文件)[。！!]?'
                           r'|(?:请)?把(?:订单)?(?:冲突|复核)(?:原件|文件)(?:发给我|发我|发一下)[。！!]?', text)
               or (awaiting in ('period', 'switch_batch', 'people')))
    from ..services.enrich import CATEGORIES
    category = re.fullmatch(r'(?:全部|所有|这些|当前|全)?(?:费用|条目)?(?:全都|都)?(?:是|算|归为|改为|改成|标为)\s*('
                            + '|'.join(map(re.escape, CATEGORIES)) + r')[。！!]*', text)
    if category and conv.batch_id:
        return _amend(channel, session, conv, msg)
    if known or special:
        return _legacy_text(channel, session, conv, msg)
    channel.send_text(msg.chat_id, '意图理解暂时不可用，本句操作未执行。文件和当前进度已保留，请稍后重试；也可使用「核对」「确认」「取消」等明确指令。')
    return UNHANDLED


def _execute_intents(channel, session, conv, msg, plan, facts, expected):
    from .intent_execution import execute
    return execute(channel, session, conv, msg, plan, facts, expected)


def _legacy_text(channel, session, conv, msg):
    # 状态优先于关键词：流程中只有少数指令能打断，否则用户一句
    # "只整理3、6两笔"里的"整理"二字就会把当前批次冲掉
    # 群里发不了文件的平台，顺带把人引到单聊。只补提示、不拦截——
    # 群里该能用的指令仍旧照常执行
    if not getattr(msg, '_intent_nudged', False):
        _nudge_to_p2p(channel, session, conv, msg)
    if _substitute_command(channel, session, conv, msg):
        return
    if _order_review_command(channel, session, conv, msg):
        return
    if re.fullmatch(r"(?:请)?(?:重发|发送|发一下|查看)(?:订单)?(?:冲突|复核)(?:原件|文件)[。！!]?"
                    r"|(?:请)?把(?:订单)?(?:冲突|复核)(?:原件|文件)(?:发给我|发我|发一下)[。！!]?", (msg.text or '').strip()):
        batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
        if not batch:
            return channel.send_text(msg.chat_id, '当前没有进行中的批次，无法确定需要复核的原件。')
        _send_order_cards(channel, session, conv, msg, batch)
        return _send_conflict_files(channel, session, conv, msg, batch, force=True)
    if _review_command(channel, session, conv, msg):
        return
    cmd = S.command_for(msg.text, conv.state)
    if conv.state in S.ORGANIZING:
        S.push_history(session, conv, "user", msg.text)
    if _answer_batch_question(channel, session, conv, msg):
        return
    awaiting = (conv.context or {}).get("awaiting")
    if not cmd:
        # 正在等用户回答时，任何文本都要接住
        if conv.state != S.IDLE or awaiting:
            return _continue_flow(channel, session, conv, msg)
        mtype = (msg.raw or {}).get("message_type")
        if mtype in UNSUPPORTED:
            name, advice = UNSUPPORTED[mtype]
            if not advice:              # 表情、系统消息之类，不值得回一句
                return IGNORED
            # 这类消息在群里同样要回绝：单据本来就允许在群里发，
            # 沉默会让人以为收到了、正在处理
            log.warning("收到不支持的消息类型 %s", mtype)
            channel.send_text(msg.chat_id, f"这条是{name}，我处理不了。\n{advice}")
            return UNHANDLED
        # 群聊里不接话，免得抢群成员的话题；私聊里必须回，
        # 否则用户发什么都没反应，会以为服务挂了。
        if not msg.is_p2p:
            return
        if mtype not in ("text", "post", None):
            # 没进上表的新类型：说清收到了但取不出单据，并留日志备查
            log.warning("未知消息类型 %s，未解出附件", mtype)
            channel.send_text(
                msg.chat_id,
                f"这条消息（类型 {mtype}）我收到了，但取不出可用的单据。\n"
                "请把图片或 PDF 直接发给我，一次发多个也可以。")
            return UNHANDLED
        return channel.send_text(
            msg.chat_id,
            "我没听懂这句。你可以：\n"
            "· 直接把发票或支付截图发给我（一次发多个也行）\n"
            "· 说「整理 7-8 月报销」出台账\n"
            "· 说「帮助」看完整用法")

    c = cmd["cmd"]
    if c == S.CMD_HELP:
        return channel.send_post(msg.chat_id, "费用报销助手", HELP)
    if c == S.CMD_CANCEL:
        try:
            batch = S.cancel(session, conv)
        except ValueError as exc:
            return channel.send_text(msg.chat_id, str(exc))
        return channel.send_text(msg.chat_id,
            f"草稿 #{batch.id} 已作废，记录和原件保留，材料可以重新整理。" if batch else
            "已结束当前整理会话，没有待作废草稿。原件和已完成台账均保留。")
    if c == S.CMD_STATUS:
        return _status(channel, session, conv, msg)
    if c == S.CMD_ORGANIZE:
        # 手上还有没出完的批次时不静默重置——那会让之前的确认全部作废
        if conv.state != S.IDLE and conv.batch_id:
            S.transition(session, conv, conv.state, pending_period=[
                d.isoformat() for d in (cmd.get("period") or [])] or None,
                switch_awaiting=(conv.context or {}).get("awaiting"),
                awaiting="switch_batch")
            return channel.send_text(
                msg.chat_id,
                (f"当前还有一批没走完。新的消费时间：{cmd['period'][0]:%Y-%m-%d} 至 {cmd['period'][1]:%Y-%m-%d}。"
                 if cmd.get("period") else "当前还有一批没走完。") +
                "要放弃当前批次、改整理新的时间范围吗？"
                "回「放弃」作废旧草稿并整理新的，回「继续当前批次」保留旧草稿。")
        return _organize(channel, session, conv, msg, cmd.get("period"))
    if c == S.CMD_CONFIRM:
        # 数据表已核对、或正在确认抬头，这时的"确认"都是指继续出台账
        if conv.state in (S.SHEET_REVIEW, S.ASK_PEOPLE):
            return _make_ledger(channel, session, conv, msg)
        return _confirm(channel, session, conv, msg)
    if c == S.CMD_EXPORT:
        # 数据表已出且核对通过，这时的"出表"指的是专用台账
        if conv.state in (S.SHEET_REVIEW, S.ASK_PEOPLE):
            return _make_ledger(channel, session, conv, msg)
        return _export(channel, session, conv, msg)


def _review_notice(channel, session, conv, msg, batch):
    S.transition(session, conv, S.CONFIRMING, awaiting="review")
    lines = []
    for it in RV.pending(batch):
        ev = it.evidence
        extra = f"，疑似重复原件 {ev.facts['possible_duplicates']}" if ev.facts.get("possible_duplicates") else ""
        if RV.match_note(ev):
            extra += " | " + RV.match_note(ev)
        lines.append(f"{it.seq}. {RV.LABELS[ev.kind]} | {it.occurred_at or '时间未知'} | "
                     f"{it.amount if it.amount is not None else '金额未知'} 元 | "
                     f"{ev.facts.get('route') or ev.facts.get('filename') or ''}{extra}")
    for i in range(0, len(lines), 20):
        channel.send_post(msg.chat_id, "材料待核对", lines[i:i+20])
    options = RV.match_options(batch)
    option_lines = []
    for row in options:
        target = f"行程候选 {row['trip_seq']}" if row["trip_seq"] is not None else "已关联行程"
        option_lines.append(f"支付候选 {row['payment_seq']} ↔ {target} | "
            f"支付 {row['payment_amount']:.2f} 元 / 行程 {row['trip_amount']:.2f} 元 | "
            f"差额 {row['amount_difference']:+.2f} 元，时间相差 {row['time_difference_minutes']:g} 分钟 | {row['route']}")
    for i in range(0, len(option_lines), 20):
        channel.send_post(msg.chat_id, "备选组合可批量确认", option_lines[i:i+20])
    channel.send_text(msg.chat_id,
        "请选择纳入、排除或暂缓，例如「核对 1,2 纳入」「核对 3 暂缓」或「核对 全部 纳入」。"
        "只有行程的金额来自行程单，纳入即表示你确认以该金额报销，支付截图仍记为缺失。"
        "金额不同的关联仅为建议，纳入表示确认双方为同一笔；若不是，说「解除配对 序号」。"
        "备选按金额绝对差 ≤60 元、时间差 ≤15 分钟筛选，不要求支付金额较高。"
        "可用「确认配对 1,4,5」批量确认唯一备选，或「批量配对 1-9,4-10」明确选择组合；"
        "「确认配对 全部」遇到一对多或多对一会要求先选择，不会自动猜。"
        "有歧义时可用「配对 支付序号 行程序号」关联双方；后台批次详情也可操作。")


def _review_command(channel, session, conv, msg, *, strict=False):
    text = (msg.text or "").strip()
    decision = re.fullmatch(r"核对\s*(全部|[\d,，、\s]+)\s*(纳入|排除|暂缓)", text)
    pairing = re.fullmatch(r"配对\s+(\d+)\s*[,，、 ]\s*(\d+)", text)
    unpairing = re.fullmatch(r"解除配对\s+(\d+)", text)
    bulk_pairing = re.fullmatch(r"(?:确认配对|批量配对)\s*(全部|[\d,，、\s:：-]+)", text)
    if not decision and not pairing and not unpairing and not bulk_pairing and text != "核对":
        return False
    batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not batch:
        if strict:raise ValueError('当前没有待核对批次，请先整理指定周期。')
        channel.send_text(msg.chat_id, "当前没有待核对批次，请先整理指定周期。")
        return True
    if text == "核对":
        if RV.pending(batch):
            _review_notice(channel, session, conv, msg, batch)
        else:
            _propose(channel, session, conv, msg, batch)
        return True
    try:
        if bulk_pairing:
            options = RV.match_options(batch)
            if bulk_pairing[1] == "全部":
                choices = [{"payment_seq": row["payment_seq"], "trip_seq": row["trip_seq"]} for row in options]
            else:
                choices = []
                for token in re.split(r"[,，、]", bulk_pairing[1]):
                    explicit = re.fullmatch(r"\s*(\d+)\s*[-:：]\s*(\d+)\s*", token)
                    if explicit:
                        choices.append({"payment_seq": int(explicit[1]), "trip_seq": int(explicit[2])})
                    elif token.strip().isdigit():
                        candidates = [row for row in options if row["payment_seq"] == int(token)]
                        if len(candidates) != 1:
                            raise ValueError(f"支付候选 {token.strip()} 有多个或没有备选，请用「批量配对 1-9」写明组合")
                        choices.append({"payment_seq": candidates[0]["payment_seq"], "trip_seq": candidates[0]["trip_seq"]})
                    else:
                        raise ValueError("请用「确认配对 1,4,5」或「批量配对 1-9,4-10」")
            RV.confirm_matches(session, batch, choices)
        elif unpairing:
            RV.unpair(session, batch, int(unpairing[1]))
        elif pairing:
            RV.pair(session, batch, int(pairing[1]), int(pairing[2]))
        else:
            seqs = ([it.seq for it in RV.pending(batch)] if decision[1] == "全部" else
                    [int(x) for x in re.findall(r"\d+", decision[1])])
            RV.decide(session, batch, seqs,
                      {"纳入": "include", "排除": "exclude", "暂缓": "defer"}[decision[2]])
        session.commit()
    except ValueError as exc:
        if strict:raise
        channel.send_text(msg.chat_id, str(exc))
        return True
    channel.send_text(msg.chat_id, "核对决定已保存。")
    if RV.pending(batch):
        _review_notice(channel, session, conv, msg, batch)
    else:
        _propose(channel, session, conv, msg, batch)
    return True


def _organize(channel, session, conv, msg, period):
    # 新的一段任务，上一段的对话作废
    S.clear_history(session, conv)
    if not period:
        S.transition(session, conv, S.IDLE, awaiting="period")
        return channel.send_text(
            msg.chat_id, "要整理哪段时间的？比如「整理 7-8 月报销」，"
                         "或者直接给起止日期。")

    start, end = period
    b, rec = B.create_batch(session, start, end, owner=msg.user_id,
                            title=f"{start:%Y-%m-%d} ~ {end:%Y-%m-%d}", platform=channel.name)
    conv.batch_id = b.id
    su = rec["summary"]
    from ..services.material_check import lines as check_lines
    if not rec["candidates"]:
        S.reset(session, conv)
        if rec["invoices"]:
            return channel.send_post(msg.chat_id, "未找到消费记录", [
                f"本批消费时间：{start:%Y-%m-%d} 至 {end:%Y-%m-%d}",
                *check_lines(rec["invoice_check"]),
                "这段时间没有可整理的支付或行程记录；请核实范围、补传材料后重新整理。"])
        return channel.send_text(
            msg.chat_id, f"{start:%m月%d日} 到 {end:%m月%d日} 这段时间我这儿没有支付记录，"
                         f"确认一下时间范围？")

    lines = [f"本批消费时间：{start:%Y-%m-%d} 至 {end:%Y-%m-%d}（含首尾当天）",
             f"已收到 {su['n_total']} 笔支付记录，实付合计 {su['total']:.2f} 元",
             f"其中有发票 {su['invoice_covered']:.2f} 元，"
             f"需替票 {su['substitute']:.2f} 元（{su['n_substitute']} 笔）"]
    lines.extend(check_lines(rec["invoice_check"]))
    for a in rec["allocations"]:
        ok = "已分摊" if a["ok"] else f"分摊差 {a['diff']:+.2f}"
        lines.append(f"· 汇总发票 {a['invoice_total']:.2f} → "
                     f"{a['matched']}/{a['expected']} 笔，{ok}")
    if rec["gaps"]:
        lines.append("")
        lines.append(f"有 {len(rec['gaps'])} 处需要你确认：")
        lines.extend("· " + g["message"] for g in rec["gaps"][:8])
        if len(rec["gaps"]) > 8:
            lines.append(f"…… 还有 {len(rec['gaps']) - 8} 处")

    lines.append("")
    lines.append("接下来我会逐项提议费用明细和类别，你确认后就能出表。")
    S.transition(session, conv, S.CONFIRMING, batch_id=b.id,
                 period=[str(start), str(end)])
    channel.send_post(msg.chat_id, f"核对结果 · {b.title}", lines)
    if RV.pending(b):
        _review_notice(channel, session, conv, msg, b)
    else:
        _propose(channel, session, conv, msg, b)
    return b.id


def _status(channel, session, conv, msg):
    if conv.state == S.IDLE or not conv.batch_id:
        return channel.send_text(msg.chat_id, "当前没有进行中的整理。")
    b = session.get(M.Batch, conv.batch_id)
    channel.send_post(msg.chat_id, '当前进度',
        [f"候选 {len(b.items)} 笔 · 纳入 {len(RV.selected(b))} 笔 · 待决定 {len(RV.pending(b))} 笔",
         '', *_output_status_lines(session, b, include_conflicts=False)])
    _send_order_cards(channel, session, conv, msg, b)


def _output_status_lines(session, batch, *, include_conflicts=True):
    from ..services.export_status import report
    state = report(session, batch)
    conflicts = RV.order_conflicts(session, batch)
    lines = ['【通用表状态】', state['label']]
    if state['status'] in ('blocked', 'failed'):
        lines.append('上次生成请求已停止，不会后台自动继续。')
        errors = [error for error in state['errors'] if '相同订单号的冲突原件' not in error]
        lines.extend('原因：' + error for error in errors[:3])
        if len(errors) > 3:
            lines.append(f"另有 {len(errors) - 3} 处需要处理。")
        if not conflicts:
            lines.append('处理后回复「确认」重试。')
    if conflicts and include_conflicts:
        for conflict in conflicts:
            lines.extend(_conflict_text(conflict))
        lines.extend(_order_review_instructions(conflicts))
    return lines


def _conflict_text(conflict):
    """手机端先看差异，一致字段只显示一次，未知字段与不一致分开。"""
    from decimal import Decimal
    same, different, unknown = [], [], []
    for key, label in [('amount', '金额'), ('time', '消费时间'), ('order_no', '订单号'),
                       ('platform', '支付平台'), ('order_type', '编号类型'), ('merchant', '商户')]:
        a, b = conflict.get('canonical_' + key), conflict.get('duplicate_' + key)
        def display(value):
            if value is None or value in ('', 'unknown', 'legacy', 'unlabeled'):
                return '未识别'
            if key == 'amount':
                return f'{value:.2f} 元'
            if key == 'time':
                return value.isoformat(sep=' ')
            return str(value)
        left, right = display(a), display(b)
        if left == '未识别' or right == '未识别':
            unknown.append(f'{label}：两份均未识别' if left == right else
                           f'{label}\n  主件：{left}\n  副件：{right}')
            if key == 'amount':unknown.append('差额未知')
            if key == 'time':unknown.append('时间差未知')
        elif a == b:
            same.append(f'{label}：{left}')
        else:
            different.append(f'{label}\n  主件：{left}\n  副件：{right}')
            if key == 'amount':
                different.append(f"差额（副件－主件）{Decimal(str(b)) - Decimal(str(a)):+.2f} 元")
            if key == 'time':
                different.append(f'相差 {abs((b - a).total_seconds()):g} 秒')
    lines = [f"【候选 {conflict['seq']}｜同订单原件待复核】",
             f"主文件 #{conflict['canonical_id']} · 副文件 #{conflict['duplicate_id']}"]
    for title, values in [('存在差异', different), ('两份一致', same), ('信息待补', unknown)]:
        if values:lines.extend(['', f'【{title}】', *values])
    lines.extend(['', '需复核原因：' + '、'.join(conflict['reasons'])])
    return lines


def _order_review_instructions(conflicts, row=None):
    row = row or conflicts[0]
    lines = ['', '【手机处理】', f"同一笔：副文件 {row['duplicate_id']} 同一交易",
             f"不同笔：副文件 {row['duplicate_id']} 不同交易"]
    if len(conflicts) == 1:
        lines.append('本次只有一组，也可直接回复「确认同一交易」。')
    else:
        lines.append('多组请指定候选或副文件；全部确认可回复「确认全部同一交易」。')
    lines.append('查看图片：查看复核原件')
    return lines


def _send_order_cards(channel, session, conv, msg, batch):
    conflicts = RV.order_conflicts(session, batch)
    shown = []
    for row in conflicts:
        result = channel.send_post(msg.chat_id, f"订单复核 · 候选 {row['seq']}",
                                   _conflict_text(row) + _order_review_instructions(conflicts, row))
        if result is not False:shown.append(RV.order_conflict_signature(row))
    if conflicts:
        session.refresh(conv, ['batch_id', 'context'])
        if conv.batch_id == batch.id:
            conv.context = {**(conv.context or {}), 'order_review_prompt': shown}
            session.commit()
        if len(shown) < len(conflicts):
            channel.send_text(msg.chat_id, '部分复核消息发送失败，请回复「进度」重试查看。')


def _order_review_command(channel, session, conv, msg, *, strict=False):
    text = (msg.text or '').translate(str.maketrans('', '', '「」『』“”‘’"')).strip()
    match = re.fullmatch(r'(?:(?:确认|复核)\s*)?(?:(?:候选|第)\s*(?P<seq>\d+)\s*笔?'
                         r'|(?:副文件|副件|文件)\s*#?\s*(?P<doc>\d+)|(?P<all>全部|所有))?\s*'
                         r'(?:确认)?\s*(?:是|为)?(?P<action>同一交易|同一笔(?:交易)?|不同交易|不是同一交易)[。！!]*', text)
    if not match:
        return False
    batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not batch:
        if strict:raise ValueError('当前没有进行中的批次，请先整理指定周期。')
        channel.send_text(msg.chat_id, '当前没有进行中的批次，请先整理指定周期。')
        return True
    action = 'same' if match['action'].startswith('同一') else 'distinct'
    from ..services.export_status import report
    resume = report(session, batch)['status'] == 'blocked'
    try:
        choices = RV.resolve_order_conflicts(session, batch, action,
            seq=int(match['seq']) if match['seq'] else None,
            duplicate_id=int(match['doc']) if match['doc'] else None,
            all_conflicts=bool(match['all']), expected=(conv.context or {}).get('order_review_prompt'))
        ctx = dict(conv.context or {});ctx.pop('order_review_prompt', None)
        conv.context = ctx
        session.commit()
    except ValueError as exc:
        session.rollback()
        if strict:
            if batch.status in M.B_EDITABLE:_send_order_cards(channel, session, conv, msg, batch)
            raise
        channel.send_text(msg.chat_id, str(exc))
        if batch.status in M.B_EDITABLE:_send_order_cards(channel, session, conv, msg, batch)
        return True
    except Exception:
        session.rollback()
        if strict:raise
        log.exception('聊天订单复核失败')
        channel.send_text(msg.chat_id, '本次订单复核未保存，请重试。')
        return True
    lines = ['【处理结果】']
    if action == 'same':
        lines.append(f'已确认 {len(choices)} 组为同一交易，每组只计一次费用。')
        for row in choices:
            lines.append(f"候选 {row['seq']}：保留主文件 #{row['canonical_id']} 的金额 {row['canonical_amount']} 元；副文件 #{row['duplicate_id']} 原件保留。")
    else:
        lines.append(f'已确认 {len(choices)} 组为不同交易，不再合并去重；已按消费周期刷新候选，请核对是否纳入。')
    channel.send_post(msg.chat_id, '订单复核已保存', lines)
    if RV.order_conflicts(session, batch):
        _send_order_cards(channel, session, conv, msg, batch)
    elif RV.pending(batch):
        _review_notice(channel, session, conv, msg, batch)
    elif _field_gaps(batch):
        _propose(channel, session, conv, msg, batch)
    elif resume and action == 'same':
        _export(channel, session, conv, msg)
    else:
        channel.send_text(msg.chat_id, '订单冲突已解除。回复「确认」生成通用表。')
    return True


def _substitute_command(channel, session, conv, msg, *, strict=False):
    text = (msg.text or '').strip()
    explicit = re.fullmatch(r'(?:将|把)?(?:发票|文件)\s*#?\s*(\d+)\s*(?:作为|作|用作|设为|当作)(?:本批)?替票[。！!]*', text)
    recent = re.fullmatch(r'(?:这(?:一)?(?:份|张)|这(?:些|几张)|刚(?:才)?(?:发|上传)的|上一(?:份|张))(?:发票|文件)?\s*(?:作为|作|用作|设为|当作)\s*替票[。！!]*', text)
    question = '替票' in text and bool(re.search(r'吗|么|没|是否|[？?]|多少|哪些|情况', text))
    if not explicit and not recent and not question:
        return False
    batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not batch:
        if strict:raise ValueError('请先指定消费周期整理，再指定作为替票的发票；已收到的文件保留。')
        channel.send_text(msg.chat_id, '已收到材料。请先指定消费周期整理，再回复「发票 文件ID 作为替票」，以免用到错误批次。')
        return True
    from ..services import substitute as SUB, material_check as MC
    if question:
        check = MC.for_batch(session, batch)
        if check:
            lines = MC.lines(check)
            if not check['substitute_invoices']:
                lines.append('当前尚未指定替票。已收到文件不等于已经用于补缺口，可用下列文件编号指定：')
                ids = (conv.context or {}).get('last_invoice_ids') or []
                # 兼容升级前已上传、但没有保留附件说明的发票。
                if not ids:
                    ids = [row['id'] for row in check['invoices'] if row['unassigned'] > 0]
                for key in ids:
                    doc = session.get(M.Document, key)
                    if doc:lines.append(f'发票 #{key}：{doc.filename}，{doc.amount} 元；回复「发票 {key} 作为替票」。')
            channel.send_post(msg.chat_id, '替票使用情况', lines)
        else:
            channel.send_text(msg.chat_id, '该批次已完成或已作废，请在历史批次查看记录，不能再添加替票。')
        return True
    ids = [int(explicit[1])] if explicit else (conv.context or {}).get('last_invoice_ids') or []
    if not ids or (not explicit and len(ids) > 1 and text.startswith(('这一', '这份', '这张', '上一'))):
        if strict:raise ValueError('无法确定作为替票的发票，请说明文件编号；已收到的文件保留。')
        channel.send_text(msg.chat_id, '无法确定你指的是哪张发票，请回复「发票 文件ID 作为替票」，或重新附上该发票并说明「这一份作为替票」。')
        return True
    try:
        SUB.designate(session, batch, ids)
        session.commit()
    except ValueError as exc:
        session.rollback()
        if strict:raise
        channel.send_text(msg.chat_id, str(exc))
        return True
    except Exception:
        session.rollback()
        if strict:raise
        log.exception('指定替票失败')
        channel.send_text(msg.chat_id, '本次替票指定未保存，请重试。文件仍保留。')
        return True
    S.transition(session, conv, S.CONFIRMING, awaiting='review' if RV.pending(batch) else 'confirm')
    channel.send_post(msg.chat_id, '替票已加入本批',
                      ['按已纳入费用的缺口分摊，费用总额和原票关联保留。', *MC.lines(MC.for_batch(session,batch)),
                       '旧明细表已失效；回复「确认」重新生成通用表，再核对出台账。'])
    return True


def _send_conflict_files(channel, session, conv, msg, batch, *, force=False):
    """发送服务器保存的原件，成功后按会话记忆；失败的文件允许下次重试。"""
    from pathlib import Path
    from .. import storage

    conflicts = RV.order_conflicts(session, batch)
    if not conflicts:
        if force:
            channel.send_text(msg.chat_id, '当前批次没有待复核的订单冲突原件。')
        return
    sent_ids = set((conv.context or {}).get('conflict_files_sent') or [])
    seen, delivered, failures = set(), set(), []
    for conflict in conflicts:
        for role, key in (('主文件', 'canonical_id'), ('冲突副件', 'duplicate_id')):
            doc_id = conflict[key]
            if doc_id in seen or (not force and doc_id in sent_ids):
                continue
            seen.add(doc_id)
            doc = session.get(M.Document, doc_id)
            if not doc or not storage.abs_path(doc.rel_path).is_file():
                failures.append(f'文件 #{doc_id} 的服务器原件缺失，无法发送，请从原上传记录补传')
                continue
            # 只修改发送时的显示名称；读取和发送的始终是未改动的原件。
            filename = f"候选{conflict['seq']}_{role}_文件{doc_id}{Path(doc.filename).suffix}"
            try:
                if channel.send_file(msg.chat_id, str(storage.abs_path(doc.rel_path)), filename) is False:
                    raise RuntimeError('平台未确认发送成功')
                delivered.add(doc_id)
            except Exception:
                log.exception('复核原件发送失败，文件 #%s', doc_id)
                failures.append(f'文件 #{doc_id} {doc.filename} 发送失败，可在后台「文件」按此 ID 查看或下载')
    if delivered:
        # 发送期间用户可能取消批次；不把旧会话上下文写回已结束的会话。
        session.refresh(conv, ['batch_id', 'context'])
        if conv.batch_id == batch.id:
            conv.context = {**(conv.context or {}),
                            'conflict_files_sent': sorted(sent_ids | delivered)}
            session.commit()
        channel.send_text(msg.chat_id, f'已发送 {len(delivered)} 份复核原件，文件名标有候选序号、主文件或冲突副件。'
                          '请对照后回复「候选 序号 同一交易」或「副文件 编号 不同交易」完成复核，原件保留。')
    elif not seen and not failures:
        channel.send_text(msg.chat_id, '复核原件已在本对话发送过，需要再次获取请回复「重发复核文件」。')
    if failures:
        channel.send_text(msg.chat_id, '部分复核原件未能发送：\n' + '\n'.join(failures) +
                          '\n处理后回复「重发复核文件」重试；不会自动解除订单冲突。')


def _seqs(seqs):
    shown = '、'.join(map(str, seqs[:8]))
    return f"第 {shown} 笔" if len(seqs) <= 8 else f"第 {shown} 等 {len(seqs)} 笔"


def _field_gaps(batch):
    items = RV.selected(batch)
    descriptions = [it.seq for it in items if not (it.detail or '').strip()]
    categories = [it.seq for it in items if not (it.category or '').strip()]
    lines = []
    if descriptions:
        lines.append(f"{len(descriptions)} 笔缺费用说明（{_seqs(descriptions)}）。")
    if categories:
        lines.append(f"{len(categories)} 笔缺费用类别（{_seqs(categories)}）。")
    return lines


def _answer_batch_question(channel, session, conv, msg):
    """材料状态和字段解释由真实批次回答，不能交给模型猜或当成修改。"""
    text = (msg.text or '').strip()
    material = re.search(
        r"(?:材料|单据|凭证).*(?:齐(?:全)?(?:了)?(?:吗|么|没|没有)|缺什么|缺哪些|是否齐全|[?？])"
        r"|(?:缺什么|缺哪些).*(?:材料|单据|凭证)"
        r"|(?:有没有|没有|缺不缺).*(?:发票|截图|行程单).*(?:吗|么|[?？])", text)
    detail = re.fullmatch(r"(?:什么明细|什么费用说明|明细(?:是|指)什么|要填什么明细|怎么填明细)[?？。]*", text)
    if not material and not detail:
        return False
    batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not batch:
        channel.send_text(msg.chat_id, "当前没有进行中的批次，请先指定消费时间范围整理。")
        return True
    from ..services.enrich import source_items, factual_detail
    if detail:
        lines = ["明细是报销表里的费用说明，与费用类别分开。商户、发票项目和起止地点已有的可以直接使用，无需重新逐笔录入。"]
        examples = [f"候选 {row['id']}：{factual_detail(row)}"
                    for row in source_items(session, batch, RV.selected(batch)) if factual_detail(row)]
        lines.extend(examples[:3])
        lines.append("额外的出差或业务事由可统一补充；不会替你猜成通勤或客户拜访。")
    else:
        current = [it for it in batch.items if RV.included(it) or
                   (it.evidence and it.evidence.decision == 'pending')]
        missing_pay = [it.seq for it in current if not it.document_id]
        from ..services import substitute as SUB
        assignments, _ = SUB.plan(session, batch)
        missing_invoice = []
        for it in current:
            extra = sum((share for _, share in assignments[it.id]), SUB.ZERO)
            covered = SUB.amount(it.invoice_amount) + extra if it.invoice_document_id else extra
            if (not it.invoice_document_id and not extra) or (it.amount is not None and covered < SUB.amount(it.amount)):
                missing_invoice.append(it.seq)
        unlinked_trip = [it.seq for it in current if not it.evidence or not it.evidence.itinerary_document_id]
        invalid = [it.seq for it in current if it.amount is None or it.occurred_at is None]
        lines = [f"本批候选 {len(batch.items)} 笔，已纳入 {len(RV.selected(batch))} 笔，待核对决定 {len(RV.pending(batch))} 笔。",
                 "材料关联情况（不包含已排除或暂缓的候选）："]
        lines.append(f"缺支付截图 {len(missing_pay)} 笔" + (f"（{_seqs(missing_pay)}）" if missing_pay else ""))
        lines.append(f"未关联发票或发票覆盖不足 {len(missing_invoice)} 笔" + (f"（{_seqs(missing_invoice)}）" if missing_invoice else ""))
        lines.append(f"未关联行程单 {len(unlinked_trip)} 笔（是否需要行程单取决于费用类型）")
        if invalid:
            lines.append(f"另有 {len(invalid)} 笔金额或时间未识别（{_seqs(invalid)}）。")
        if RV.pending(batch):
            lines.append("有材料关联待确认，请回复「核对」查看候选；费用类别的修改不会代替核对决定。")
        from ..services.material_check import for_batch, lines as check_lines
        check = for_batch(session, batch)
        if check:
            lines = check_lines(check) + _output_status_lines(session, batch, include_conflicts=False) + lines
        lines.append("报销表填写情况（与材料缺失分开）：")
    gaps = _field_gaps(batch)
    if not RV.selected(batch):
        lines.append("当前尚未纳入费用，请先完成材料核对，再确认费用说明和类别。")
    else:
        lines.extend(gaps or ["已纳入费用的说明和类别均已填写；这不代表所有材料均已齐全。"])
    channel.send_post(msg.chat_id, "材料状态" if material else "费用说明怎么填", lines)
    if material:_send_order_cards(channel, session, conv, msg, batch)
    return True


def _continue_flow(channel, session, conv, msg):
    """流程中的非指令文本：按当前在等什么来解释。"""
    awaiting = (conv.context or {}).get("awaiting")

    if awaiting == "review":
        return channel.send_text(msg.chat_id, "请用「核对 1,2 纳入」「核对 3 排除」「核对 4 暂缓」，或「核对 全部 纳入」。有歧义时可用「配对 支付序号 行程序号」。也可在后台批次详情逐笔选择。")

    if awaiting == "period":
        p = S.parse_period(msg.text)
        if p:
            S.transition(session, conv, conv.state, awaiting=None)
            return _organize(channel, session, conv, msg, p)
        return channel.send_text(msg.chat_id, "没看懂时间范围，给个起止日期？")

    if awaiting == "switch_batch":
        if re.fullmatch(r"放弃(?:当前(?:草稿|批次))?", (msg.text or "").strip()):
            per = (conv.context or {}).get("pending_period")
            period = [datetime.fromisoformat(x) for x in per] if per else None
            try:
                S.cancel(session, conv)
            except ValueError as exc:
                return channel.send_text(msg.chat_id, str(exc))
            return _organize(channel, session, conv, msg, period)
        S.transition(session, conv, conv.state,
                     awaiting=(conv.context or {}).get("switch_awaiting"),
                     pending_period=None, switch_awaiting=None)
        return channel.send_text(msg.chat_id, "那就继续当前这批。")

    if awaiting == "people":
        req, hnd, com = _parse_people(msg.text)
        if not any((req, hnd, com)):
            return channel.send_text(
                msg.chat_id,
                "没看懂。可以说「需求人 张三，经办人 李四」、「都是张三」，"
                "或只改其中一项，如「需求人改成王五」。")
        b = session.get(M.Batch, conv.batch_id)
        if req:
            b.requester = req
        if hnd:
            b.handler = hnd
        if com:
            b.company = com
        session.commit()
        changed = "、".join(f"{k} {v}" for k, v in
                           (("需求人", req), ("经办人", hnd), ("出账主体", com)) if v)
        channel.send_text(msg.chat_id, f"已更新：{changed}")
        return _make_ledger(channel, session, conv, msg)

    if awaiting in ("confirm", "manual_detail"):
        # 用户在补充明细或纠正某笔。交给模型理解后回填，而不是让用户
        # 按固定格式填表——这正是用对话而非表单的意义。
        return _amend(channel, session, conv, msg)

    if conv.state == S.SHEET_REVIEW:
        # 数据表已出，这时说的话无非两种：让它继续出台账，或者要改。
        # 关键词只能认死词，打错一个字就卡住——交给模型判断意图
        return _amend(channel, session, conv, msg)

    return channel.send_text(
        msg.chat_id,
        "收到。要开始整理就说「整理 4-6 月报销」，说「帮助」看完整用法。")


_AMEND_SYS = """用户在核对一批费用报销条目，现在提出修改或补充。
请把用户的话转成对具体条目的修改。

规则：
1. 只输出 JSON，不要解释。
2. 用户可能指某一笔（"第2笔"）、某一类（"打车的都算交通费"）或全部。
3. 不要编造用户没说的信息。
4. category 只能从这些里选：{categories}

5. 用户可能要求只保留某几笔、或把某几笔挪出本批次（"其他待定"）。
   移出的条目不会丢失，原件仍在待整理池里，下次还能整理。
6. 用户只是提问（"这几笔没有行程单吗"）时，不要改动任何条目，
   把 updates/keep_only/defer 都留空，只在 reply 里回答。

7. 用户表示认可、要继续往下走（"可以""没问题""出台账"，也可能有错别字
   如"出台张"）时，把 proceed 设为 true，其余字段留空。
8. 材料是否齐全要根据给出的凭证关联回答，不得因为费用说明为空就声称缺材料。
   起止地点和发票项目已提供时直接使用，不能要求用户逐笔重新输入。
   用户只说类别时不要推断通勤、出差或客户拜访等业务事由。

输出格式（各字段都可省略）：
{{"updates": [{{"seq": 2, "detail": "...", "category": "招待费"}}],
  "keep_only": [3, 6],
  "defer": [5],
  "proceed": false,
  "reply": "一句话告诉用户你做了什么"}}
"""


def _amend(channel, session, conv, msg):
    from ..services.enrich import CATEGORIES, source_items, _brief, factual_detail
    from ..services.llm import get_client, parse_json
    import json as _json

    b = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not b:
        return channel.send_text(msg.chat_id, "当前没有进行中的批次。")

    sources = source_items(session, b, RV.selected(b))
    items = [{**_brief(row), "seq": row['id'],
              "当前明细": row['detail'], "当前类别": row['category'],
              "支付截图": bool(it.document_id), "发票": bool(it.invoice_document_id),
              "行程单": bool(it.evidence and it.evidence.itinerary_document_id)}
             for row, it in zip(sources, RV.selected(b))]
    # 整理期内上下文不设限：这一段从"开始整理"到"确认数据表"是一个完整的
    # 语义单元，前面任何一句都可能是后文的前提（"那就只要3、6两笔"里的"那"
    # 指向哪一轮，只有看过全程才知道）
    hist, folded = S.history_for_prompt(conv)
    payload = {"条目": items, "用户说": msg.text}
    if hist:
        payload["之前的对话"] = [f"{h['role']}: {h['text']}" for h in hist]
    if folded:
        payload["提示"] = "对话过长，前面若干轮已折叠，如需精确请让用户重述"
    category_all = re.fullmatch(
        r"(?:全部|所有|这些|当前|全)?(?:费用|条目)?(?:全都|都)?(?:是|算|归为|改为|改成|标为)\s*("
        + '|'.join(map(re.escape, CATEGORIES)) + r")[。！!]*", (msg.text or '').strip())
    if category_all:
        category = category_all[1]
        updates = [{"seq": row['id'], "category": category,
                    "detail": row['detail'] or factual_detail(row)} for row in sources]
        changed = sum(row['category'] != category for row in sources)
        filled = sum(not row['detail'] and bool(factual_detail(row)) for row in sources)
        reply = (f"已将 {changed} 笔类别设置为{category}。" if changed else
                 f"当前 {len(sources)} 笔类别已经是{category}。")
        if filled:
            reply += f"已按现有商户、发票项目或行程补全 {filled} 笔费用说明，请核对。"
            reply += '\n' + '\n'.join(f"候选 {u['seq']}：{u['detail']}" for u in updates[:3])
        data = {"updates": updates, "reply": reply}
    else:
        try:
            cli = get_client()
            raw = cli.complete(_AMEND_SYS.format(categories="、".join(CATEGORIES)),
                               _json.dumps(payload, ensure_ascii=False))
            data = parse_json(raw)
        except Exception:
            log.warning("理解修改意图失败", exc_info=True)
            return channel.send_text(
                msg.chat_id,
                "我没能理解这句话。可以说得具体些，例如"
                "「第2笔改成招待费」或「都是出差打车」。")

    # 用户只是表示"可以了、继续"：在数据表阶段就直接出台账。
    # 关键词认不出错别字，这一层由模型兜住
    try:
        RV.ensure_editable(b, session=session)
    except ValueError as exc:
        return channel.send_text(msg.chat_id, str(exc))
    if data.get("proceed") and not any(
            data.get(k) for k in ("updates", "keep_only", "defer")):
        # 出表服务会重新锁定批次并验证状态，先释放当前核对事务。
        session.commit()
        if conv.state == S.SHEET_REVIEW:
            return _make_ledger(channel, session, conv, msg)
        return _confirm(channel, session, conv, msg)

    by_seq = {it.seq: it for it in b.items}
    n = 0
    for u in (data.get("updates") or []):
        it = by_seq.get(u.get("seq"))
        if not it or not RV.included(it):
            continue
        changed = False
        if u.get("detail"):
            changed |= it.detail != u["detail"]
            it.detail = u["detail"]
        if u.get("category") in CATEGORIES:
            changed |= it.category != u["category"]
            it.category = u["category"]
        n += int(changed)
    if n:
        b.datasheet_path = None

    # 移出条目是有副作用的动作，执行后必须回显清楚，不能默默改完
    keep = {int(x) for x in (data.get("keep_only") or []) if str(x).isdigit()}
    drop = {int(x) for x in (data.get("defer") or []) if str(x).isdigit()}
    if keep:
        drop |= {it.seq for it in b.items if it.seq not in keep}
    moved = []
    for seq in sorted(drop):
        it = by_seq.get(seq)
        if it:
            moved.append(seq)
            RV.decide(session, b, [seq], "defer")
    session.commit()

    # 核对候选序号保持稳定；导出行号独立连续编号，避免后续回复指错条目。

    reply = data.get("reply") or (f"已更新 {n} 笔。" if n else "好的。")
    if moved:
        reply += (f"\n已移出第 {'、'.join(map(str, moved))} 笔，共 {len(moved)} 笔；"
                  f"它们的原件仍在待整理池里，下次整理还会出现。"
                  f"本批现有 {len(RV.selected(b))} 笔纳入报销；候选序号保持不变。")
    gaps = _field_gaps(b)
    if not RV.selected(b):
        reply += "\n本批已经没有条目了，说「取消」可以重来。"
    elif gaps:
        reply += '\n' + '\n'.join(gaps)
        reply += '\n费用说明可按现有商户或路线填写，也可统一补充用途。'
        if all(it.category for it in RV.selected(b)):
            reply += '费用类别已填写，无需重复设置。'
    else:
        reply += "\n全部填好了，回「确认」即可出表。"
    channel.send_text(msg.chat_id, reply)
    S.push_history(session, conv, "bot", reply)
    # 数据表已经发出去了又改了内容，必须重出——否则用户手上那份和
    # 系统里的对不上，而这种不一致在台账里看不出来
    if conv.state == S.SHEET_REVIEW and (n or moved) and RV.selected(b):
        channel.send_text(msg.chat_id, "内容有变，重新生成数据表…")
        return _export(channel, session, conv, msg)
    return reply


# ---------- 逐项确认 → 出表 ----------
def _propose(channel, session, conv, msg, batch):
    """让模型提议费用明细与类别，按类别归组呈现。

    归组是为了让用户一次看清、一次确认——二十笔一笔一问会耗尽耐心。
    模型不可用时先复用单据事实，只追问真正缺少的字段。
    """
    from ..services.enrich import pending_fields, propose, source_items, factual_detail

    try:
        RV.ensure_editable(batch)
    except ValueError as exc:
        return channel.send_text(msg.chat_id, str(exc))

    if RV.pending(batch):
        return _review_notice(channel, session, conv, msg, batch)

    todo = [it for it in RV.selected(batch) if not (it.detail and it.category)]
    if not RV.selected(batch):
        return channel.send_text(msg.chat_id, "当前没有纳入报销的条目，可重新核对或取消本批。")
    if not todo:
        return _ask_people(channel, session, conv, msg, batch)

    # 单据上已经写明的信息要一并交给模型，否则它只能把这些也列成"请你补充"，
    # 等于让用户重新提供自己刚上传过的东西
    payload = source_items(session, batch, todo)
    props = propose(payload)
    try:
        RV.ensure_editable(batch, session=session)
    except ValueError as exc:
        return channel.send_text(msg.chat_id, str(exc))
    # 模型不可用或漏回记录时仍可复述单据事实；类别只沿用用户已填或明确的行程。
    applied = {}
    for it, row in zip(todo, payload):
        pr = props.get(it.seq) or {}
        detail = pr.get('detail') or factual_detail(row)
        category = pr.get('category') or ('交通费' if row.get('route') else None)
        it.detail = it.detail or detail or None
        it.category = it.category or category
        if it.detail or it.category:
            applied[it.seq] = {**pr, 'detail': it.detail or '费用说明待补',
                               'category': it.category or '类别待补'}
    session.commit()

    groups = {}
    for seq, pr in applied.items():
        groups.setdefault(pr["category"], []).append((seq, pr["detail"]))

    lines = ["以下费用说明依据已有商户、发票项目和行程整理，请你过目："]
    for cat, items in sorted(groups.items(), key=lambda x: -len(x[1])):
        lines.append("")
        lines.append(f"【{cat}】{len(items)} 笔")
        for seq, detail in items[:6]:
            lines.append(f"  {seq}. {detail}")
        if len(items) > 6:
            lines.append(f"  …… 另有 {len(items) - 6} 笔同类")

    need = pending_fields(applied)
    if need:
        lines.append("")
        lines.append("以下信息只有你知道，需要补充：")
        for field, seqs in need.items():
            lines.append(f"· {field}（第 {'、'.join(map(str, seqs))} 笔）")
        lines.append("")
        lines.append("直接告诉我即可，例如「第2笔是招待张总，3人」。")
    lines.append("")
    gaps = _field_gaps(batch)
    lines.extend(gaps)
    if gaps:
        lines.append("仅需补充上述缺项；类别相同可说「都是交通费」，已有商户和路线无需重新逐笔录入。")
    else:
        lines.append("没问题就回「确认」，要改就直接说；额外业务事由可以统一补充。")

    S.transition(session, conv, S.CONFIRMING, batch_id=batch.id, awaiting="confirm")
    channel.send_post(msg.chat_id, "费用明细待确认", lines)


def _confirm(channel, session, conv, msg):
    b = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not b:
        return channel.send_text(msg.chat_id, "当前没有待确认的批次。")
    if RV.pending(b):
        return _review_notice(channel, session, conv, msg, b)
    miss = [it.seq for it in RV.selected(b) if not (it.detail and it.category)]
    if miss:
        return _propose(channel, session, conv, msg, b)
    # 直接出通用数据表。需求人/经办人是台账的列，数据表里没有这些字段，
    # 这时候问等于提前打断核对节奏
    return _export(channel, session, conv, msg)


def _ask_people(channel, session, conv, msg, batch):
    """确认台账抬头信息。

    已知的直接列出来让用户过目——从"填空"变成"确认或修改"，
    多数情况一句「确认」就过了。两者可能不是同一人，不做默认相等的推断。
    """
    from ..services.export import PH_COMPANY, PH_NAME

    def val(v, ph):
        return v if v and v != ph else None

    req = val(batch.requester, PH_NAME)
    hnd = val(batch.handler, PH_NAME)
    com = val(batch.company, PH_COMPANY)

    S.transition(session, conv, S.ASK_PEOPLE, batch_id=batch.id, awaiting="people")
    lines = ["数据表核对通过。台账抬头信息如下：", ""]
    lines.append(f"· 需求人    {req or '（待填）'}")
    lines.append(f"· 经办人    {hnd or '（待填）'}")
    if com:
        lines.append(f"· 出账主体  {com}（取自发票购买方）")
    else:
        lines.append("· 出账主体  （待填）")
    lines.append("")
    if req and hnd:
        lines.append("没问题回「确认」即出台账；要改就说，")
        lines.append("例如「需求人改成张三」或「都是李四」。")
    else:
        lines.append("请补齐，例如「需求人 张三，经办人 李四」，")
        lines.append("同一人可直接说「都是张三」。")
    return channel.send_post(msg.chat_id, "确认台账抬头", lines)


_PEOPLE_BOTH = re.compile(r"需求人\s*(?:改成?|为|是)?\s*[:：]?\s*([^\s，,；;]+)"
                          r".*?经办人\s*(?:改成?|为|是)?\s*[:：]?\s*([^\s，,；;]+)")
_PEOPLE_SAME = re.compile(r"(?:都是|都改成|均为|同一人?[:：]?)\s*([^\s，,；;]+)")
_ONE_REQ = re.compile(r"需求人\s*(?:改成?|为|是)?\s*[:：]?\s*([^\s，,；;]+)")
_ONE_HND = re.compile(r"经办人\s*(?:改成?|为|是)?\s*[:：]?\s*([^\s，,；;]+)")
_ONE_COM = re.compile(r"(?:出账主体|公司|主体)\s*(?:改成?|为|是)?\s*[:：]?\s*([^\s，,；;]+)")


def _parse_people(text):
    """解析抬头信息。支持一次给两项、都相同、或只改其中一项。

    返回 (需求人, 经办人, 出账主体)，未提及的为 None——调用方据此只覆盖提到的项。
    """
    t = text or ""
    com = _ONE_COM.search(t)
    com = com.group(1) if com else None
    m = _PEOPLE_BOTH.search(t)
    if m:
        return m.group(1), m.group(2), com
    m = _PEOPLE_SAME.search(t)
    if m:
        return m.group(1), m.group(1), com
    r = _ONE_REQ.search(t)
    h = _ONE_HND.search(t)
    return (r.group(1) if r else None), (h.group(1) if h else None), com


def _export(channel, session, conv, msg):
    """第一段收尾：出通用数据表，交给用户核对。

    台账不在这里做——先前是一步到底，用户看到明细表时台账早已生成、
    材料也已归集，发现明细错了只能整批重来。
    """
    from ..services import export as EX
    b = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not b:
        return channel.send_text(msg.chat_id, "当前没有可出表的批次。")
    channel.send_text(msg.chat_id, "正在检查出表条件并生成通用数据表…")
    try:
        sheet = EX.build_datasheet(session, b)
        summary = EX.category_summary(b)
    except Exception as e:
        log.exception("出数据表失败")
        from ..services.export_status import report
        state = report(session, b)
        lines = _output_status_lines(session, b, include_conflicts=False)
        if not state['errors']:lines.insert(0, f'原因：{e}')
        channel.send_post(msg.chat_id, '通用数据表未生成，本次请求已停止', lines)
        _send_order_cards(channel, session, conv, msg, b)
        return

    from ..services.export_status import record
    try:
        if channel.send_file(msg.chat_id, sheet, "报销明细表.xlsx") is False:
            raise RuntimeError('平台未确认文件发送成功，请检查机器人权限或平台日志')
        if channel.send_post(msg.chat_id, "通用数据表已生成，请核对",
                             _summary_lines(summary)) is False:
            raise RuntimeError('文件已发送，但平台未确认核对消息发送成功')
    except Exception as exc:
        log.exception('通用表已生成，但发送失败')
        record(session, b.id, 'delivery_failed', [str(exc)])
        session.commit()
        return channel.send_text(msg.chat_id, '通用数据表已生成，但发送失败。可到后台批次详情下载；回复「确认」可重试发送。')
    record(session, b.id, 'delivered')
    session.commit()
    # 整理这段任务到此为止，历史作废；出台账是另一件事，上下文重新开始
    S.clear_history(session, conv)
    S.transition(session, conv, S.SHEET_REVIEW, awaiting=None)
    return sheet


def _summary_lines(s):
    """确认用的汇总。只给分类合计与总计——逐笔明细在表里。"""
    out = []
    for cat, (n, amt) in s["categories"]:
        out.append(f"【{cat}】{n} 笔　{amt:,.2f} 元")
    out.append("─" * 18)
    out.append(f"合计 {s['n_total']} 笔　{s['total']:,.2f} 元")
    if s["inv_ledger"]:
        out.append(f"其中有发票 {s['inv_ledger']:,.2f} 元")
    if s.get('substitute_covered'):
        out.append(f"原票覆盖 {s['original_invoice_covered']:,.2f} 元 · 已补替票 {s['substitute_covered']:,.2f} 元")
    if s["sub_total"]:
        out.append(f"需替票 {s['sub_total']:,.2f} 元（{s['n_sub']} 笔）")
    out.append("")
    out.append("核对无误回「出台账」，要改就直接说。")
    return out


def _make_ledger(channel, session, conv, msg):
    """第二段：出专用台账、归集材料。确认数据表之后才走到这里。"""
    from ..services import export as EX
    from ..services import export as EX2
    b = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not b:
        return channel.send_text(msg.chat_id, "当前没有待出台账的批次。")

    # 抬头是台账的列，到这一步才需要
    try:
        RV.ensure_editable(b, session=session)
    except ValueError as exc:
        return channel.send_text(msg.chat_id, str(exc))
    RV.refresh_sources(session, b)
    from ..services.substitute import rebalance
    rebalance(session, b)
    miss = EX2.missing_fields(b)
    if miss:
        if "需求人" in miss or "经办人" in miss:
            return _ask_people(channel, session, conv, msg, b)
        return channel.send_text(msg.chat_id, "还差：" + "；".join(miss))

    session.commit()
    if not b.datasheet_path:
        channel.send_text(msg.chat_id, "材料或内容已有变化，请先核对最新明细表。")
        return _export(channel, session, conv, msg)

    channel.send_text(msg.chat_id, "正在生成台账…")
    try:
        xlsx, manifest, text = EX.build_ledger(session, b)
    except Exception as e:
        log.exception("出台账失败")
        return channel.send_text(msg.chat_id, f"生成台账时出错：{e}")

    from ..services import profile as PF
    # 出表服务已在同一事务中完成凭证占用和使用标记。
    PF.save(session, channel.name, b.owner or msg.user_id,
            requester=b.requester, handler=b.handler, company=b.company)

    channel.send_file(msg.chat_id, xlsx, os.path.basename(xlsx))
    channel.send_file(msg.chat_id, manifest, "交付清单.txt")
    channel.send_post(msg.chat_id, "台账已生成", text.splitlines()[:40])
    S.reset(session, conv)
    return xlsx
