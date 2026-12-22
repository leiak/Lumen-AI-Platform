"""限流 identity 解析的单元测试(隔离审查 2026-12-22 P0-5)。

覆盖:

- 令牌**验签**:伪造的 / 过期令牌不能冒充别的用户或租户拿额度;
- identity 优先级:user > tenant > ip;
- 认证请求额外查一次**租户级兜底桶**;
- ``RATE_LIMITS`` 每个已认证端点都有 "tenant" 档。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from jose import jwt
from starlette.testclient import TestClient

from lumen_api.middleware.rate_limit import (
    RATE_LIMITS,
    RateLimitMiddleware,
    _resolve_identity,
)
from lumen_core.config import settings


def _make_token(payload: dict, secret: str | None = None) -> str:
    """签一个 access token(默认用平台自己的 SECRET_KEY)。"""
    data = dict(payload)
    data["exp"] = datetime.utcnow() + timedelta(minutes=10)
    return jwt.encode(
        data, secret or settings.SECRET_KEY, algorithm="HS256"
    )


def _request(token: str | None = None, ip: str = "10.0.0.7"):
    """构造一个带(可选)Authorization 头的假 Request。"""
    req = MagicMock()
    req.headers = {}
    if token is not None:
        req.headers["Authorization"] = f"Bearer {token}"
    req.client = MagicMock(host=ip)
    return req


# --------------------------------------------------------------------------- #
# _resolve_identity                                                            #
# --------------------------------------------------------------------------- #


def test_valid_token_resolves_to_user_identity():
    """验签通过的令牌 → 按用户计数。"""
    token = _make_token({"sub": "alice", "user_id": 42, "tenant_id": 7})
    identity = _resolve_identity(_request(token))
    assert identity.kind == "user"
    assert identity.value == "42"
    assert identity.tenant_id == "7"


def test_token_without_user_falls_back_to_tenant_identity():
    """没有用户身份的服务型令牌 → 按租户计数。"""
    token = _make_token({"tenant_id": 7})
    identity = _resolve_identity(_request(token))
    assert identity.kind == "tenant"
    assert identity.value == "7"


def test_forged_token_falls_back_to_ip():
    """伪造签名(拿错 secret 签的)不能冒充用户 —— 必须落到 IP。

    早先用 ``jwt.get_unverified_claims`` 时这里会返回 ("tenant", "999"),
    攻击者轮换 claim 就能拿到无限额度。
    """
    token = _make_token(
        {"sub": "mallory", "user_id": 999, "tenant_id": 999},
        secret="attacker-secret",
    )
    identity = _resolve_identity(_request(token))
    assert identity.kind == "ip"
    assert identity.value == "10.0.0.7"
    assert identity.tenant_id is None


def test_expired_token_falls_back_to_ip():
    """过期令牌同样落到 IP。"""
    data = {"sub": "alice", "user_id": 42, "tenant_id": 7}
    data["exp"] = datetime.utcnow() - timedelta(minutes=1)
    token = jwt.encode(data, settings.SECRET_KEY, algorithm="HS256")
    identity = _resolve_identity(_request(token))
    assert identity.kind == "ip"


def test_no_token_falls_back_to_ip():
    identity = _resolve_identity(_request(None))
    assert identity.kind == "ip"
    assert identity.value == "10.0.0.7"


def test_xff_header_used_for_ip_identity():
    """X-Forwarded-For 第一项 = 原始客户端。"""
    req = MagicMock()
    req.headers = {"x-forwarded-for": "1.2.3.4, 10.0.0.1"}
    req.client = MagicMock(host="10.0.0.1")
    identity = _resolve_identity(req)
    assert identity.kind == "ip"
    assert identity.value == "1.2.3.4"


# --------------------------------------------------------------------------- #
# policy dict                                                                  #
# --------------------------------------------------------------------------- #


def test_default_policy_has_tenant_tier():
    assert "tenant" in RATE_LIMITS["default"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/chat",
        "/api/v1/knowledge/upload",
        "/api/v1/image-generation",
        "/api/v1/videos/compose",
        "/api/v1/eval/runs",
        "/api/v1/wx-publisher/drafts",
        "/api/v1/wx-publisher/publish",
    ],
)
def test_authenticated_endpoints_have_tenant_tier(path):
    """每个已认证端点都要有租户兜底档。"""
    assert "tenant" in RATE_LIMITS[path]


def test_login_policy_keeps_ip_tier():
    """登录端点仍然按 IP 限流(未认证,没有用户身份)。"""
    assert "ip" in RATE_LIMITS["/api/v1/auth/login"]


# --------------------------------------------------------------------------- #
# middleware 行为:租户兜底桶                                                  #
# --------------------------------------------------------------------------- #


class _FakeResult:
    def __init__(self, allowed: bool, remaining: int = 5,
                 retry_after_seconds: float = 0.0, degraded: bool = False):
        self.allowed = allowed
        self.remaining = remaining
        self.retry_after_seconds = retry_after_seconds
        self.degraded = degraded


def test_authenticated_request_checks_tenant_bucket(monkeypatch):
    """认证请求除了用户桶,还要查一次租户兜底桶。"""
    app = FastAPI()

    @app.get("/api/v1/chat")
    def chat():
        return {"ok": True}

    fake_redis = MagicMock()
    fake_redis.ping.return_value = True

    checked: list[tuple[str, str]] = []

    class _FakeLimiter:
        def __init__(self, *args, **kwargs):
            self.bucket = kwargs.get("bucket", "")

        def check(self, key: str):
            checked.append((self.bucket, key))
            return _FakeResult(allowed=True)

    monkeypatch.setattr(
        "lumen_api.middleware.rate_limit.RedisRateLimiter", _FakeLimiter
    )

    app.add_middleware(
        RateLimitMiddleware,
        rate_limits={"/api/v1/chat": {"user": "60/min", "tenant": "600/min"}},
        redis_client=fake_redis,
        enabled=True,
    )
    client = TestClient(app)
    token = _make_token({"sub": "alice", "user_id": 42, "tenant_id": 7})
    r = client.get("/api/v1/chat", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200
    buckets = dict(checked)
    assert "/api/v1/chat:user" in buckets
    assert buckets["/api/v1/chat:user"] == "42"
    assert "/api/v1/chat:tenant" in buckets
    assert buckets["/api/v1/chat:tenant"] == "7"


def test_tenant_bucket_rejection_returns_429(monkeypatch):
    """租户兜底桶超限 → 429(per-user 额度挡不住"多账号打满租户")。"""
    app = FastAPI()

    @app.get("/api/v1/chat")
    def chat():
        return {"ok": True}

    fake_redis = MagicMock()
    fake_redis.ping.return_value = True

    class _FakeLimiter:
        def __init__(self, *args, **kwargs):
            self.bucket = kwargs.get("bucket", "")

        def check(self, key: str):
            if self.bucket.endswith(":tenant"):
                return _FakeResult(
                    allowed=False, remaining=0, retry_after_seconds=30
                )
            return _FakeResult(allowed=True)

    monkeypatch.setattr(
        "lumen_api.middleware.rate_limit.RedisRateLimiter", _FakeLimiter
    )

    app.add_middleware(
        RateLimitMiddleware,
        rate_limits={"/api/v1/chat": {"user": "60/min", "tenant": "600/min"}},
        redis_client=fake_redis,
        enabled=True,
    )
    client = TestClient(app)
    token = _make_token({"sub": "alice", "user_id": 42, "tenant_id": 7})
    r = client.get("/api/v1/chat", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 429
    # 429 头报的是**租户**档位的额度
    assert r.headers["X-RateLimit-Limit"] == "600"


def test_unauthenticated_request_skips_tenant_bucket(monkeypatch):
    """没有令牌 → 只查 IP 桶,不查租户桶。"""
    app = FastAPI()

    @app.get("/api/v1/chat")
    def chat():
        return {"ok": True}

    fake_redis = MagicMock()
    fake_redis.ping.return_value = True

    checked: list[str] = []

    class _FakeLimiter:
        def __init__(self, *args, **kwargs):
            self.bucket = kwargs.get("bucket", "")

        def check(self, key: str):
            checked.append(self.bucket)
            return _FakeResult(allowed=True)

    monkeypatch.setattr(
        "lumen_api.middleware.rate_limit.RedisRateLimiter", _FakeLimiter
    )

    app.add_middleware(
        RateLimitMiddleware,
        rate_limits={"/api/v1/chat": {"user": "60/min", "tenant": "600/min"}},
        redis_client=fake_redis,
        enabled=True,
    )
    client = TestClient(app)
    r = client.get("/api/v1/chat")

    assert r.status_code == 200
    assert checked == ["/api/v1/chat:ip"]
