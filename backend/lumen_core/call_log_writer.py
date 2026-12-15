"""Write observability rows whose ``call_id`` column carries a UNIQUE index.

``llm_call_logs.call_id`` and ``embedding_call_logs.call_id`` both have a
UNIQUE index (``ix_llm_call_logs_call_id`` / ``ix_embedding_call_logs_call_id``),
but the **request-level** context is reused across every LLM / embedding
invocation inside one request:

- dashboard chat with tools —— tool loop 每轮都调一次模型;
- workflow LLM 节点 —— generate + 可能的多轮工具调用;
- agent team —— manager 决策 + N 个 worker + aggregator;
- KB 检索 —— 一个知识库一次 embedding 调用,多库就是多次。

把 ``ctx.call_id`` 原样写进去,第 2 次调用就会撞 MySQL 1062
(``Duplicate entry``);而写入方把异常吞掉("observability row skipped"),
于是那一行**静默丢失** —— 一次请求里只有第一次 LLM 调用留痕。

本模块保住的不变量:

- 同一 context 的**第一次**写入仍然用 ``ctx.call_id`` —— 代码库里所有
  ``parent_call_id=ctx.call_id`` 的引用(verifier / reflector / eval judge /
  wx-publisher 跳转链接)依然指向一条真实存在的行;
- 同一 context 的**后续**写入换一个全新的 uuid4,并挂在第一次调用下面
  (``parent_call_id = ctx.call_id``),整次请求仍然是一条 trace。
"""
from __future__ import annotations

import logging
import uuid
from typing import Callable, Optional, TypeVar

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

T = TypeVar("T")

# MySQL "重复键" 错误码:
#   1062 = ER_DUP_ENTRY
#   1586 = ER_DUP_ENTRY_WITH_KEY_NAME(MySQL 8.0.21+,消息里带索引名)
_DUPLICATE_ENTRY_CODES = frozenset({1062, 1586})


def _is_duplicate_call_id(exc: IntegrityError) -> bool:
    """Whether ``exc`` is a duplicate-``call_id`` IntegrityError.

    MySQL 1062 的消息形如
    ``Duplicate entry 'a15f...' for key 'llm_call_logs.ix_llm_call_logs_call_id'``
    —— 报的是**索引名**,两张表的 call_id 唯一索引名里都带 ``call_id`` 字样,
    所以拿消息里有没有 ``call_id`` 来区分是安全的(这两张表上没有第二个
    唯一索引)。
    """
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ()) or ()
    if not args:
        return False
    try:
        code = int(args[0])
    except (TypeError, ValueError):
        return False
    if code not in _DUPLICATE_ENTRY_CODES:
        return False
    message = " ".join(str(a) for a in args[1:]).lower()
    return "call_id" in message


def insert_call_log_row(
    db: Session,
    make_row: Callable[[str, Optional[str]], T],
    *,
    call_id: str,
    parent_call_id: Optional[str],
) -> T:
    """Insert an observability row while keeping ``call_id`` unique.

    ``make_row(call_id, parent_call_id)`` builds the ORM row。只有第一次
    插入撞上 ``call_id`` 唯一索引时才会被调用第二次(换个新 uuid4 重写)。

    异常照常往上抛 —— 由调用方(``log_call``)决定怎么降级:可观测性写失败
    绝不能影响 LLM 本身的响应。
    """
    try:
        row = make_row(call_id, parent_call_id)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError as exc:
        if not _is_duplicate_call_id(exc):
            raise
        # 同一个 context 下的第 2+ 次调用 —— 换一个 call_id 重写一次,
        # 并把 parent 指回第一次调用,保持 trace 树形结构。
        db.rollback()
        logger.info(
            "call_id 已存在(同一 context 的第 2+ 次调用) call_id=%s —— 换新 uuid4 重写",
            call_id,
        )
        row = make_row(str(uuid.uuid4()), parent_call_id or call_id)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
