"""执行意图白名单；保留业务校验，回执仅使用已提交的实际结果。"""
from datetime import datetime, timedelta

from ..db import models as M
from ..services import review as RV
from ..services.batch_lifecycle import LOCK
from . import intent as I, state as S


def _batch(session, conv):
    batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not batch:
        raise ValueError('当前没有进行中的批次，请先说明需要整理的消费周期。')
    RV.ensure_editable(batch, session=session)
    return batch


def _targets(batch, seqs):
    by_seq = {item.seq: item for item in batch.items}
    if not seqs or any(seq not in by_seq for seq in seqs):
        raise ValueError('无法确定需要处理的候选，请说明具体候选序号。')
    return [by_seq[seq] for seq in sorted(set(seqs))]


def _update(session, conv, action):
    from ..services.enrich import source_items, factual_detail
    batch = _batch(session, conv)
    bulk = RV.selected(batch) if action.all_items else (_targets(batch, action.seqs) if action.seqs else [])
    explicit = _targets(batch, [row.seq for row in action.updates]) if action.updates else []
    if not bulk and not explicit:
        raise ValueError('请说明要修改哪些费用。')
    if any(not RV.included(item) for item in bulk + explicit):
        raise ValueError('只能修改已纳入费用的说明和类别，请先核对纳入决定。')
    if not action.updates and action.category is None and action.detail is None and not action.from_sources:
        raise ValueError('请说明要修改费用说明还是类别。')
    if action.all_items and action.seqs:
        raise ValueError('修改范围同时指定了全部和部分候选，请明确范围。')
    if len({row.seq for row in action.updates}) != len(action.updates) or any(
            row.detail is None and row.category is None for row in action.updates):
        raise ValueError('逐笔修改存在重复或没有修改内容，请明确每笔修改。')
    sources = {row['id']: row for row in source_items(session, batch, bulk)}
    before = {item.seq: (item.detail, item.category) for item in bulk + explicit}
    for item in bulk:
        if action.category is not None:item.category = action.category
        if action.detail is not None:item.detail = action.detail
        elif action.from_sources or not item.detail:
            item.detail = factual_detail(sources[item.seq]) or item.detail
    by_seq = {item.seq: item for item in explicit}
    for row in action.updates:
        item = by_seq[row.seq]
        if row.detail is not None:item.detail = row.detail
        if row.category is not None:item.category = row.category
    by_seq = {item.seq:item for item in batch.items}
    changed = [seq for seq, values in before.items() if (by_seq[seq].detail,by_seq[seq].category) != values]
    if changed:batch.datasheet_path = None
    session.commit()
    return bool(changed), (f'已更新 {len(changed)} 笔费用的说明或类别。' if changed else '这些费用已是指定内容，无需重复修改。')


def _substitute(session, conv, action, facts):
    from ..services import substitute as SUB
    batch = _batch(session, conv)
    if action.reference == 'explicit':
        ids = action.document_ids
    else:
        source = facts['attached_ids'] if action.reference == 'attached' else facts['recent_ids']
        invoices = [row['id'] for row in facts['documents'] if row['id'] in source and row['kind'] == M.KIND_INVOICE]
        ids = action.document_ids or invoices
        if any(key not in invoices for key in ids):
            raise ValueError('所指文件不在本次附件或最近上传的发票中，请说明文件编号。')
        if len(ids) > 1 and not action.plural:
            raise ValueError('这里有多张发票，请说明哪张作为替票，或明确这些全部作为替票。')
    if not ids or any(key not in set(facts['invoice_ids']) for key in ids):
        raise ValueError('无法确定作为替票的发票，请说明文件编号。')
    summaries = SUB.designate(session, batch, ids)
    session.commit()
    return ['替票已加入本批，费用总额和原票关联保留。',
            *[f"发票 #{row['id']}：本批使用 {row['used']:.2f} 元，剩余 {row['remaining']:.2f} 元。"
              for row in summaries if row['id'] in ids],
            '旧明细表已失效，重新生成后请核对。']


def _mutate(channel, session, conv, msg, action, facts):
    from . import handlers as H
    previous_state = conv.state
    previous_batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    previous_sheet = previous_batch.datasheet_path if previous_batch else None
    if isinstance(action, I.Update):
        changed, receipt = _update(session, conv, action)
        channel.send_text(msg.chat_id, receipt)
        batch = session.get(M.Batch, conv.batch_id)
        gaps = H._field_gaps(batch)
        channel.send_text(msg.chat_id, '\n'.join(gaps) if gaps else '已纳入费用的说明和类别均已填写；回复「确认」继续。')
        if not changed:return
    elif isinstance(action, I.Substitute):
        channel.send_post(msg.chat_id, '替票已加入本批', _substitute(session, conv, action, facts))
    elif isinstance(action, I.People):
        batch = _batch(session, conv)
        fields = {key: value for key, value in action.model_dump().items() if key != 'action' and value is not None}
        if not fields:raise ValueError('请说明要修改哪项抬头信息。')
        for key, value in fields.items():setattr(batch, key, value)
        session.commit()
        channel.send_text(msg.chat_id, '已保存抬头：' + '；'.join(
            f'{name} {getattr(batch, key)}' for key, name in [('requester','需求人'),('handler','经办人'),('company','出账主体')]
            if key in fields))
    elif isinstance(action, I.Review):
        batch = _batch(session, conv)
        seqs = action.seqs if action.scope == 'explicit' else [item.seq for item in
            (RV.pending(batch) if action.scope == 'pending' else RV.selected(batch) if action.scope == 'included' else batch.items)]
        _targets(batch, seqs)
        RV.decide(session, batch, seqs, action.decision)
        session.commit()
        channel.send_text(msg.chat_id, f'已将 {len(set(seqs))} 笔设为' + {'include':'纳入','exclude':'排除','defer':'暂缓'}[action.decision] + '。')
    elif isinstance(action, I.Keep):
        batch = _batch(session, conv)
        kept = _targets(batch, action.seqs)
        removed = [item.seq for item in batch.items if item.seq not in action.seqs and
                   (RV.included(item) or (item.evidence and item.evidence.decision == 'pending'))]
        if removed:RV.decide(session, batch, removed, 'defer')
        RV.decide(session, batch, [item.seq for item in kept], 'include')
        session.commit()
        channel.send_text(msg.chat_id, f"已保留候选 {'、'.join(map(str,action.seqs))}；其他 {len(removed)} 笔已暂缓，原件保留。")
    elif isinstance(action, I.Pair):
        batch = _batch(session, conv)
        if action.all_options and (action.pairs or action.payment_seqs):
            raise ValueError('请明确是确认全部备选还是指定的部分组合。')
        options = RV.match_options(batch)
        choices = [row.model_dump() for row in action.pairs]
        if action.all_options:choices = [{'payment_seq':row['payment_seq'],'trip_seq':row['trip_seq']} for row in options]
        for seq in action.payment_seqs:
            candidates = [row for row in options if row['payment_seq'] == seq]
            if len(candidates) != 1:raise ValueError(f'候选 {seq} 有多个或没有备选，请说明具体组合。')
            choices.append({'payment_seq':seq,'trip_seq':candidates[0]['trip_seq']})
        if not choices:raise ValueError('请说明要配对的支付候选和行程候选。')
        # confirm_matches 本身整批校验，并保留金额不同的人工确认依据。
        RV.confirm_matches(session, batch, choices)
        session.commit()
        channel.send_text(msg.chat_id, f'已确认 {len(choices)} 组支付与行程关联。')
    elif isinstance(action, I.Unpair):
        batch = _batch(session, conv)
        RV.unpair(session, batch, action.seq)
        session.commit()
        channel.send_text(msg.chat_id, f'候选 {action.seq} 已解除关联，拆开的候选请重新核对。')
    elif isinstance(action, I.Identity):
        batch = _batch(session, conv)
        if (conv.context or {}).get('order_review_prompt') is None:
            raise ValueError('请先核对订单冲突的文字对照，再确认是否同一交易。')
        choices = RV.resolve_order_conflicts(session, batch, action.decision, seq=action.seq,
            duplicate_id=action.document_id, all_conflicts=action.all_conflicts,
            expected=(conv.context or {}).get('order_review_prompt'))
        context = dict(conv.context or {});context.pop('order_review_prompt', None);conv.context = context
        session.commit()
        channel.send_text(msg.chat_id, f'已将 {len(choices)} 组确认为' + ('同一交易，只计一次费用，原件保留。' if action.decision == 'same' else '不同交易，已刷新独立候选，请核对是否纳入。'))
    else:
        raise ValueError('不支持的修改操作')
    if not isinstance(action, I.People):
        batch = session.get(M.Batch, conv.batch_id)
        if not (previous_state == S.SHEET_REVIEW and previous_sheet and previous_sheet == batch.datasheet_path):
            S.transition(session, conv, S.CONFIRMING, awaiting='review' if RV.pending(batch) else 'confirm')
        if previous_sheet and not batch.datasheet_path and not isinstance(action,I.Substitute):
            channel.send_text(msg.chat_id,'材料或内容已变化，旧明细表已失效；回复「确认」重新生成后核对。')


def _inspect(channel, session, conv, msg, action):
    from . import handlers as H
    if action.topic == 'help':return channel.send_post(msg.chat_id, '费用报销助手', H.HELP)
    if action.topic == 'status':return H._status(channel, session, conv, msg)
    if action.topic in ('materials', 'detail_help'):
        return H._answer_batch_question(channel, session, conv, H._message(msg,
            '材料齐全了吗？' if action.topic == 'materials' else '什么明细？'))
    if action.topic == 'substitutes':
        return H._substitute_command(channel, session, conv, H._message(msg, '替票使用情况？'))
    batch = session.get(M.Batch, conv.batch_id) if conv.batch_id else None
    if not batch:raise ValueError('当前没有进行中的批次，请先说明消费周期。')
    if action.topic == 'conflict_files':
        H._send_order_cards(channel, session, conv, msg, batch)
        return H._send_conflict_files(channel, session, conv, msg, batch, force=True)
    if RV.pending(batch):return H._review_notice(channel, session, conv, msg, batch)
    channel.send_text(msg.chat_id, '当前没有待决定候选。' + '\n'.join(H._field_gaps(batch)))
    H._send_order_cards(channel, session, conv, msg, batch)


def execute(channel, session, conv, msg, plan, facts, expected):
    from . import handlers as H
    terminal = None
    with LOCK:
        session.expire_all()
        current = I.snapshot(session, conv, facts['attached_ids'], facts['attachment_failed'])
        if I.fingerprint(current) != expected:
            session.commit()
            raise ValueError('材料或批次在理解期间发生变化，本次操作未执行，请核对最新状态后重试。')
        if facts['attachment_failed'] and any(not isinstance(action, (I.Inspect,I.Clarify)) for action in plan.actions):
            raise ValueError('附件未全部收到，附言操作未执行。已收到文件保留，请补传失败文件。')
        for index, action in enumerate(plan.actions):
            if isinstance(action, (I.Control,I.Generate,I.Clarify,I.Organize)):
                if index != len(plan.actions)-1:
                    raise ValueError('请先整理明确的消费周期，再继续指定用途或生成表格。')
                terminal = action
                break
            if isinstance(action,I.Inspect):_inspect(channel,session,conv,msg,action)
            else:_mutate(channel,session,conv,msg,action,facts)
        session.commit()
    if terminal:
        if isinstance(terminal,I.Clarify):
            if not msg.is_p2p:return H.IGNORED
            return channel.send_text(msg.chat_id, '需要明确：' + terminal.question)
        if isinstance(terminal,I.Organize):
            if bool(terminal.start) != bool(terminal.end):raise ValueError('请提供完整起止日期。')
            period = None
            if terminal.start:
                try:
                    start,end = datetime.strptime(terminal.start,'%Y-%m-%d'),datetime.strptime(terminal.end,'%Y-%m-%d')
                except ValueError as exc:raise ValueError('日期无效，请提供正确起止日期。') from exc
                if end < start:raise ValueError('结束日期不能早于开始日期。')
                period = [start,end+timedelta(days=1)-timedelta(microseconds=1)]
            # 使用现有切换批次保护，不能静默作废旧草稿。
            if conv.batch_id and conv.state != S.IDLE:
                S.transition(session,conv,conv.state,pending_period=[d.isoformat() for d in period] if period else None,
                             switch_awaiting=(conv.context or {}).get('awaiting'),awaiting='switch_batch')
                return channel.send_text(msg.chat_id,'当前还有未完成批次。是否放弃旧草稿并整理新的周期？也可以说「继续当前批次」。')
            return H._organize(channel,session,conv,msg,period)
        if isinstance(terminal,I.Generate):
            result = (H._make_ledger if terminal.target=='ledger' else H._export)(channel,session,conv,msg)
            if terminal.target == 'datasheet' and conv.batch_id:
                from ..services.export_status import report
                if report(session,session.get(M.Batch,conv.batch_id))['status'] in ('blocked','failed','delivery_failed'):
                    return H.UNHANDLED
            return result
        if terminal.action == 'cancel':return H._legacy_text(channel,session,conv,H._message(msg,'取消'))
        if terminal.action in ('replace_current','continue_current'):
            if (conv.context or {}).get('awaiting') != 'switch_batch':
                raise ValueError('当前没有待切换的批次，请先说明要整理的消费周期。')
            return H._continue_flow(channel,session,conv,H._message(msg,'放弃' if terminal.action=='replace_current' else '继续当前批次'))
        return (H._make_ledger if conv.state in (S.SHEET_REVIEW,S.ASK_PEOPLE) else H._confirm)(channel,session,conv,msg)
