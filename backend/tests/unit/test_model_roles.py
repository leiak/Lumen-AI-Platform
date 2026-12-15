"""Unit tests for ``lumen_services.model_roles`` — 角色→模型的解析。

P1-3(2026-12-15):裁判(critic)可以配一个独立的、更便宜 / 更冷的模型。
这里锁的是**解析规则**:

1. 只看 ``is_active`` 的行;
2. 租户自己的行优先于全局内置行(``tenant_id IS NULL``);
3. 同级别取最近更新的那行;
4. 一行都没有 → 返回 ``None``,调用方降级到 agent 的模型。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from lumen_services.model_roles import (
    ROLE_VERIFIER,
    apply_verifier_model,
    resolve_role_model,
    role_flag,
    role_model_kwargs,
)


def _make_config(
    *,
    name: str,
    model_name: str,
    tenant_id=None,
    is_verifier: bool = True,
    is_active: bool = True,
    updated_at: datetime | None = None,
):
    """建一行 ModelConfig(全局行 tenant_id=None)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.model_config import ModelConfig

    db = SessionLocal()
    try:
        cfg = ModelConfig(
            name=name,
            model_type="ollama",
            model_name=model_name,
            tenant_id=tenant_id,
            is_verifier=is_verifier,
            is_active=is_active,
            is_chat=True,
        )
        if updated_at is not None:
            cfg.updated_at = updated_at
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
        return cfg.id
    finally:
        db.close()


def _cleanup(config_ids) -> None:
    from lumen_core.database import SessionLocal
    from lumen_models.model_config import ModelConfig

    if not config_ids:
        return
    db = SessionLocal()
    try:
        db.query(ModelConfig).filter(ModelConfig.id.in_(list(config_ids))).delete(
            synchronize_session=False,
        )
        db.commit()
    finally:
        db.close()


def _resolve(role=ROLE_VERIFIER, tenant_id=1):
    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
        return resolve_role_model(db, role, tenant_id=tenant_id)
    finally:
        db.close()


@pytest.fixture
def verifier_rows():
    """建几行测试用的 model_configs,测完删掉。"""
    created = []

    def _factory(**kwargs):
        cid = _make_config(**kwargs)
        created.append(cid)
        return cid

    yield _factory
    _cleanup(created)


class TestResolveRoleModel:
    def test_returns_none_when_no_row_is_flagged(self, verifier_rows):
        """没有勾「用作校验器模型」的行 → None(调用方退回 agent 模型)。"""
        verifier_rows(
            name="普通 chat 模型", model_name="role-none-plain",
            is_verifier=False,
        )
        assert _resolve() is None

    def test_tenant_row_wins_over_global_row(self, verifier_rows):
        """租户自己的行优先于全局内置行。"""
        verifier_rows(
            name="全局裁判", model_name="role-tenant-global",
            tenant_id=None,
        )
        verifier_rows(
            name="租户裁判", model_name="role-tenant-own",
            tenant_id=1,
        )
        picked = _resolve(tenant_id=1)
        assert picked is not None
        assert picked.model_name == "role-tenant-own"

    def test_falls_back_to_global_row(self, verifier_rows):
        """租户没配 → 用全局内置行。"""
        verifier_rows(
            name="全局裁判", model_name="role-fallback-global",
            tenant_id=None,
        )
        picked = _resolve(tenant_id=1)
        assert picked is not None
        assert picked.model_name == "role-fallback-global"

    def test_other_tenant_rows_are_ignored(self, verifier_rows):
        """别的租户的行不该被借用。"""
        verifier_rows(
            name="别人的裁判", model_name="role-other-tenant",
            tenant_id=2,
        )
        assert _resolve(tenant_id=1) is None

    def test_inactive_rows_are_ignored(self, verifier_rows):
        """停用的模型不该被拿去当裁判。"""
        verifier_rows(
            name="停用的裁判", model_name="role-inactive",
            is_active=False,
        )
        assert _resolve() is None

    def test_picks_most_recently_updated_row(self, verifier_rows):
        """同一租户有多行 → 取最近更新的那行。"""
        now = datetime(2026, 12, 15, 12, 0, 0)
        verifier_rows(
            name="旧裁判", model_name="role-recency-old",
            tenant_id=1, updated_at=now - timedelta(days=3),
        )
        verifier_rows(
            name="新裁判", model_name="role-recency-new",
            tenant_id=1, updated_at=now,
        )
        picked = _resolve(tenant_id=1)
        assert picked is not None
        assert picked.model_name == "role-recency-new"

    def test_tenant_id_none_only_sees_global_rows(self, verifier_rows):
        """tenant_id=None → 只看全局内置行。"""
        verifier_rows(
            name="租户裁判", model_name="role-none-scope-tenant",
            tenant_id=1,
        )
        assert _resolve(tenant_id=None) is None


class TestRoleHelpers:
    def test_role_flag_maps_role_to_column(self):
        assert role_flag(ROLE_VERIFIER) == "is_verifier"

    def test_unknown_role_raises(self):
        with pytest.raises(KeyError):
            role_flag("不存在的角色")

    def test_role_model_kwargs_reads_config_fields(self):
        class _Fake:
            model_type = "openai"
            model_name = "gpt-4o-mini"
            base_url = "https://example.invalid/v1"
            api_key = "sk-test"
            timeout = 30

        kwargs = role_model_kwargs(_Fake())
        assert kwargs["model_type"] == "openai"
        assert kwargs["model_name"] == "gpt-4o-mini"
        assert kwargs["base_url"] == "https://example.invalid/v1"
        assert kwargs["api_key"] == "sk-test"
        assert kwargs["timeout"] == 30

    def test_role_model_kwargs_defaults(self):
        class _Fake:
            model_type = None
            model_name = None
            base_url = None
            api_key = None
            timeout = None

        kwargs = role_model_kwargs(_Fake())
        assert kwargs["model_type"] == "ollama"
        assert kwargs["timeout"] == 120


class TestApplyVerifierModel:
    """``apply_verifier_model`` 是 /chat/stream 和 widget 共用的那一步。"""

    class _FakeService:
        def __init__(self):
            self.kwargs = None

        def set_verifier_model(self, **kwargs):
            self.kwargs = kwargs

    def test_installs_the_verifier_model(self, verifier_rows):
        from lumen_core.database import SessionLocal

        verifier_rows(
            name="裁判模型", model_name="role-apply-model", tenant_id=1,
        )
        service = self._FakeService()
        db = SessionLocal()
        try:
            picked = apply_verifier_model(service, db, tenant_id=1)
        finally:
            db.close()

        assert picked is not None
        assert service.kwargs is not None
        assert service.kwargs["model_name"] == "role-apply-model"

    def test_no_model_configured_leaves_service_untouched(self, verifier_rows):
        from lumen_core.database import SessionLocal

        service = self._FakeService()
        db = SessionLocal()
        try:
            picked = apply_verifier_model(service, db, tenant_id=1)
        finally:
            db.close()

        assert picked is None
        assert service.kwargs is None
