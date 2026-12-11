"""持久化最近出表结果，避免用户把失败理解成后台仍在运行。"""
from datetime import datetime
from pathlib import Path

from ..db import models as M

LABELS = {"blocked": "生成被阻止，待复核", "failed": "生成失败，待重试",
          "generated": "通用表已生成", "delivered": "通用表已发送",
          "delivery_failed": "通用表已生成，发送失败"}


class ExportBlocked(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__('；'.join(errors))


def record(session, batch_id, status, errors=()):
    state = session.get(M.DatasheetExport, batch_id)
    if state is None:
        state = M.DatasheetExport(batch_id=batch_id)
        session.add(state)
    state.status, state.errors, state.updated_at = status, list(errors), datetime.now()
    session.flush()


def report(session, batch):
    state = session.get(M.DatasheetExport, batch.id)
    available = bool(batch.datasheet_path and Path(batch.datasheet_path).is_file())
    if state:
        available = available and state.status not in ('blocked', 'failed')
        label = LABELS.get(state.status, state.status)
        if not batch.datasheet_path and state.status in ('generated', 'delivered', 'delivery_failed'):
            label = '内容已变更，需重新生成通用表'
        return {'status': state.status, 'label': label, 'errors': state.errors,
                'updated_at': state.updated_at, 'available': available}
    return {'status': 'generated' if available else 'not_generated',
            'label': '通用表已生成' if available else '通用表尚未生成',
            'errors': [], 'updated_at': None, 'available': available}
