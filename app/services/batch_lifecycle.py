"""草稿作废与出表共用的批次事务边界。"""
import threading

from sqlalchemy import delete, select, update

from ..db import models as M

LOCK = threading.RLock()


def lock_batch(session, batch):
    """锁定并刷新批次，兼容 SQLite，不让旧会话覆盖已终止状态。"""
    session.execute(update(M.Batch).where(M.Batch.id == batch.id).values(
        status=M.Batch.status).execution_options(synchronize_session=False))
    session.refresh(batch, attribute_names=["status"])


def void_batch(session, batch):
    """作废未出表批次，原子解除会话和草稿排除决定，不删除材料。"""
    with LOCK:
        try:
            lock_batch(session, batch)
            if batch.status != M.B_VOID and batch.status not in M.B_EDITABLE:
                raise ValueError("已出表批次不能作废")
            batch.status = M.B_VOID
            # 排除决定归属于这份草稿；保留逐笔历史，但材料回到待整理池。
            session.execute(delete(M.ReviewExclusion).where(
                M.ReviewExclusion.batch_id == batch.id))
            for conv in session.scalars(select(M.Conversation).where(
                    M.Conversation.batch_id == batch.id)):
                conv.state, conv.context, conv.batch_id = "idle", {}, None
            session.commit()
        except Exception:
            session.rollback()
            raise
    return batch
