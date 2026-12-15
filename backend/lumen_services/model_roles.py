"""Role→model resolution for platform-side model roles.

Some jobs inside the platform are better done by a *different* model than
the one the agent talks to. 课程里最典型的就是 **critic(裁判)**:agent
负责生成,校验器负责判断"这次工具调用真的落地了吗"。用同一个模型兼任
两个角色容易"自己给自己盖章"(课程 hard reject:橡皮图章)。

目前只有一个角色:

- ``ROLE_VERIFIER`` —— P1-3 的工具接地校验器。校验器不需要 agent 那么
  强的推理能力,但要**稳**(温度 0),所以平台允许给裁判单独配一个更便宜
  / 更冷的模型。

角色怎么配:``model_configs.is_verifier = 1``(管理台「模型配置」页面上的
「用作校验器模型」开关)。

**没配就退回旧行为** —— 校验器用 agent 的模型(温度 0),也就是 P1-3 上线
之前的行为。这个降级是刻意的:升级不该让现有部署的校验突然失效。

解析规则(和 ``model_configs`` 的其他查询口径一致):

1. 只看 ``is_active`` 的行(停用的模型不该被拿去当裁判);
2. 租户自己的行优先于全局内置行(``tenant_id IS NULL``);
3. 同级别里取**最近更新**的那一行(管理员刚改的那行优先);
4. 一行都没有 → 返回 ``None``,调用方走降级路径。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

#: 工具接地校验器(critic)角色。
ROLE_VERIFIER = "verifier"

#: 角色 → ``model_configs`` 上的用途标记列。
ROLE_FLAGS: Dict[str, str] = {
    ROLE_VERIFIER: "is_verifier",
}

#: 兜底时间戳 —— 老行可能 updated_at / created_at 都是 NULL,排序时要有
#: 一个确定的值,不能直接比较 None。
_EPOCH = datetime.min


def role_flag(role: str) -> str:
    """返回角色对应的用途标记列名。

    Args:
        role: 角色名(如 ``ROLE_VERIFIER``)。

    Returns:
        ``model_configs`` 上的列名(如 ``"is_verifier"``)。

    Raises:
        KeyError: 角色不存在。
    """
    try:
        return ROLE_FLAGS[role]
    except KeyError:
        raise KeyError(
            f"未知角色 {role!r};可用角色: {sorted(ROLE_FLAGS)}"
        ) from None


def _sort_key(row: Any) -> tuple:
    """候选行的排序键 —— 最近更新的排前面,同时间按 id 倒序。

    ``updated_at`` / ``created_at`` 都可能为 NULL,统一兜底成 ``_EPOCH``,
    否则 ``sorted()`` 会在比较两个 None 时抛 TypeError。
    """
    stamp = getattr(row, "updated_at", None) or getattr(row, "created_at", None)
    if not isinstance(stamp, datetime):
        stamp = _EPOCH
    return (stamp, int(getattr(row, "id", 0) or 0))


def resolve_role_model(
    db: Any,
    role: str,
    tenant_id: Optional[int] = None,
) -> Optional[Any]:
    """解析某个角色该用哪个 ``model_configs`` 行。

    Args:
        db: SQLAlchemy session。
        role: 角色名(如 ``ROLE_VERIFIER``)。
        tenant_id: 租户 id;``None`` 表示只看全局内置行。

    Returns:
        ``ModelConfig`` 行;没有可用配置时返回 ``None``(调用方应走降级
        路径,而不是抛异常 —— 裁判没配不该让聊天挂掉)。
    """
    from lumen_models.model_config import ModelConfig

    flag = role_flag(role)
    try:
        query = db.query(ModelConfig).filter(
            getattr(ModelConfig, flag) == True,  # noqa: E712 - SQLAlchemy 需要 ==True
            ModelConfig.is_active.is_(True),
        )
        if tenant_id is not None:
            # 租户自己的行 + 全局内置行(NULL)都算候选。
            query = query.filter(
                (ModelConfig.tenant_id == tenant_id)
                | (ModelConfig.tenant_id.is_(None))
            )
        else:
            query = query.filter(ModelConfig.tenant_id.is_(None))
        rows = query.all()
    except Exception:  # noqa: BLE001
        # 列还没建(迁移没跑)或者 DB 抖了 —— 裁判退回 agent 模型就行,
        # 不该因为一个"锦上添花"的角色把聊天搞挂。
        logger.warning("解析角色 %s 的模型失败,退回默认模型", role, exc_info=True)
        return None

    if not rows:
        return None

    if tenant_id is not None:
        tenant_rows = [r for r in rows if getattr(r, "tenant_id", None) == tenant_id]
        if tenant_rows:
            rows = tenant_rows
        # 没有租户自己的行 → 落到全局内置行(上面已过滤掉别的租户的行)。

    rows.sort(key=_sort_key, reverse=True)
    return rows[0]


def role_model_kwargs(config: Any) -> Dict[str, Any]:
    """把 ``ModelConfig`` 行转成 ``create_chat_model`` 认识的参数字典。

    Args:
        config: ``ModelConfig`` 行。

    Returns:
        含 ``model_type`` / ``model_name`` / ``base_url`` / ``api_key`` /
        ``timeout`` 的 dict。
    """
    return {
        "model_type": getattr(config, "model_type", None) or "ollama",
        "model_name": getattr(config, "model_name", None) or "",
        "base_url": getattr(config, "base_url", None),
        "api_key": getattr(config, "api_key", None),
        "timeout": int(getattr(config, "timeout", None) or 120),
    }


def apply_verifier_model(
    service: Any,
    db: Any,
    tenant_id: Optional[int] = None,
) -> Optional[Any]:
    """把"裁判模型"装配到 ``ChatService`` 上(配了就装,没配就不管)。

    这是 ``/chat/stream`` 和 widget 路径共用的那一步 —— 抽出来是为了
    两个入口的解析规则不会走偏,也是为了能单测。

    Args:
        service: ``ChatService`` 实例(要有 ``set_verifier_model`` 方法)。
        db: SQLAlchemy session。
        tenant_id: 租户 id。

    Returns:
        用上的 ``ModelConfig`` 行;没配置时返回 ``None``。
    """
    config = resolve_role_model(db, ROLE_VERIFIER, tenant_id=tenant_id)
    if config is None:
        return None
    setter = getattr(service, "set_verifier_model", None)
    if setter is None:
        return None
    setter(**role_model_kwargs(config))
    return config


__all__ = [
    "ROLE_FLAGS",
    "ROLE_VERIFIER",
    "apply_verifier_model",
    "resolve_role_model",
    "role_flag",
    "role_model_kwargs",
]
