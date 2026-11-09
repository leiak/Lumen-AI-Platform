"""Auth guards on /electron/* HTTP routes (nitpick 2026-10-04 C3).

Until M39 these 4 routes were open to anyone on the internal network
(no ``Depends(get_current_user)``). ``/connections`` exposed owning
user_id / tenant_id for every live Electron client; ``/broadcast``
fell through to fan-out-to-all without any caller authentication.

This test locks the new auth model:

  - ``/electron/status``     — admin-only (count of active conns is recon)
  - ``/electron/connections``— admin-only (user/tenant enumeration)
  - ``/electron/broadcast``  — admin-only (legacy secret fallback kept)
  - ``/electron/health``     — any authenticated user (dashboard polls)

Each test covers the negative path (anonymous / non-admin) AND the
positive path (admin passes). For ``/broadcast`` we also lock the
legacy "wrong secret drops target_user_id" semantics so future
hardening doesn't accidentally re-widen the route.
"""
import pytest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch, AsyncMock
from fastapi.testclient import TestClient
from jose import jwt
from starlette.websockets import WebSocketDisconnect


# ---------- fixtures ---------- #


@pytest.fixture
def admin_user():
    u = MagicMock()
    u.id = 1
    u.username = "test_admin"
    u.is_superuser = True
    u.is_active = True
    u.tenant_id = 1
    return u


@pytest.fixture
def regular_user():
    u = MagicMock()
    u.id = 2
    u.username = "test_user"
    u.is_superuser = False
    u.is_active = True
    u.tenant_id = 1
    return u


@pytest.fixture
def app_with_admin(admin_user):
    """App with ``require_admin`` / ``get_current_user`` overridden.

    Per-test the caller chooses which synthetic user is wired up via
    ``wire_*`` fixtures below.
    """
    from lumen_main import app
    from lumen_api.v1.auth import require_admin, get_current_user

    app.dependency_overrides[require_admin] = lambda: admin_user
    app.dependency_overrides[get_current_user] = lambda: admin_user
    try:
        yield app
    finally:
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def app_with_regular(regular_user):
    from lumen_main import app
    from lumen_api.v1.auth import require_admin, get_current_user

    # Regular user authenticates as ``get_current_user`` but FAILS
    # ``require_admin``. This is the realistic "logged-in but not
    # superuser" scenario the guards must distinguish.
    app.dependency_overrides[require_admin] = lambda: (_ for _ in ()).throw(
        __import__("fastapi").HTTPException(
            status_code=403, detail="仅管理员可访问"
        )
    )
    app.dependency_overrides[get_current_user] = lambda: regular_user
    try:
        yield app
    finally:
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def client(app_with_admin):
    return TestClient(app_with_admin)


@pytest.fixture
def regular_client(app_with_regular):
    return TestClient(app_with_regular)


# ---------- /electron/status ---------- #


class TestStatusEndpoint:
    def test_anonymous_caller_rejected(self):
        """Without an auth override, ``Depends(require_admin)`` raises 401/403."""
        from lumen_main import app
        from lumen_api.v1.auth import require_admin

        # Pull the existing override (if any) to ensure a clean slate.
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides.pop(__import__("lumen_api.v1.auth", fromlist=["get_current_user"]).get_current_user, None)

        r = TestClient(app).get("/api/v1/electron/status")
        # FastAPI security scheme returns 401 for missing token,
        # 403 for insufficient privileges. Either is acceptable
        # for the anonymous / status path.
        assert r.status_code in (401, 403), (
            f"anonymous must NOT reach /electron/status; got {r.status_code} {r.text}"
        )

    def test_regular_user_rejected_with_403(self, regular_client):
        r = regular_client.get("/api/v1/electron/status")
        assert r.status_code == 403
        assert "仅管理员可访问" in r.text

    def test_admin_passes(self, client):
        with patch(
            "lumen_services.electron_service.electron_service.handle_message",
            new=AsyncMock(return_value={"success": True, "data": {"connections": 0}}),
        ):
            r = client.get("/api/v1/electron/status")
        assert r.status_code == 200


# ---------- /electron/connections ---------- #


class TestConnectionsEndpoint:
    def test_anonymous_caller_rejected(self):
        from lumen_main import app
        from lumen_api.v1.auth import require_admin

        app.dependency_overrides.pop(require_admin, None)
        r = TestClient(app).get("/api/v1/electron/connections")
        assert r.status_code in (401, 403)

    def test_regular_user_rejected_with_403(self, regular_client):
        r = regular_client.get("/api/v1/electron/connections")
        assert r.status_code == 403

    def test_admin_passes(self, client):
        r = client.get("/api/v1/electron/connections")
        assert r.status_code == 200
        body = r.json()
        assert "connections" in body
        assert "count" in body


# ---------- /electron/broadcast ---------- #


class TestBroadcastEndpoint:
    def test_anonymous_caller_rejected(self):
        from lumen_main import app
        from lumen_api.v1.auth import require_admin

        app.dependency_overrides.pop(require_admin, None)
        r = TestClient(app).post(
            "/api/v1/electron/broadcast",
            json={"type": "broadcast", "event": "x", "payload": {}},
        )
        assert r.status_code in (401, 403)

    def test_regular_user_rejected_with_403(self, regular_client):
        r = regular_client.post(
            "/api/v1/electron/broadcast",
            json={"type": "broadcast", "event": "x", "payload": {}},
        )
        assert r.status_code == 403

    def test_admin_no_target_no_secret_fans_out(self, client):
        """Legacy compat: admin + no target_user_id + no secret → 200."""
        with patch(
            "lumen_services.electron_service.electron_service.broadcast_event_async",
            new=AsyncMock(return_value=1),
        ) as m:
            r = client.post(
                "/api/v1/electron/broadcast",
                json={
                    "type": "broadcast",
                    "event": "chat_message_received",
                    "payload": {"x": 1},
                },
            )
        assert r.status_code == 200
        assert m.await_args.kwargs.get("target_user_id") is None

    def test_admin_with_target_no_secret_drops_to_fanout(self, monkeypatch, client):
        """Admin + target_user_id + missing secret → silently fan-out (legacy compat)."""
        from lumen_core import config

        monkeypatch.setattr(config.settings, "BROADCAST_INTERNAL_SECRET", "real-secret")
        with patch(
            "lumen_services.electron_service.electron_service.broadcast_event_async",
            new=AsyncMock(return_value=1),
        ) as m:
            r = client.post(
                "/api/v1/electron/broadcast",
                json={
                    "type": "broadcast",
                    "event": "x",
                    "payload": {},
                    "target_user_id": 42,
                },
            )
        assert r.status_code == 200
        assert m.await_args.kwargs.get("target_user_id") is None

    def test_admin_with_target_and_wrong_secret_drops_to_fanout(self, monkeypatch, client):
        from lumen_core import config

        monkeypatch.setattr(config.settings, "BROADCAST_INTERNAL_SECRET", "real-secret")
        with patch(
            "lumen_services.electron_service.electron_service.broadcast_event_async",
            new=AsyncMock(return_value=1),
        ) as m:
            r = client.post(
                "/api/v1/electron/broadcast",
                headers={"X-Internal-Broadcast": "wrong"},
                json={
                    "type": "broadcast",
                    "event": "x",
                    "payload": {},
                    "target_user_id": 42,
                },
            )
        assert r.status_code == 200
        assert m.await_args.kwargs.get("target_user_id") is None

    def test_admin_with_correct_secret_passes_target_user(self, monkeypatch, client):
        from lumen_core import config

        monkeypatch.setattr(config.settings, "BROADCAST_INTERNAL_SECRET", "real-secret")
        with patch(
            "lumen_services.electron_service.electron_service.broadcast_event_async",
            new=AsyncMock(return_value=1),
        ) as m:
            r = client.post(
                "/api/v1/electron/broadcast",
                headers={"X-Internal-Broadcast": "real-secret"},
                json={
                    "type": "broadcast",
                    "event": "x",
                    "payload": {},
                    "target_user_id": 42,
                },
            )
        assert r.status_code == 200
        assert m.await_args.kwargs.get("target_user_id") == 42


# ---------- /electron/health ---------- #


class TestHealthEndpoint:
    def test_anonymous_caller_rejected(self):
        """``/electron/health`` requires at least a valid user token (any role)."""
        from lumen_main import app
        from lumen_api.v1.auth import get_current_user

        app.dependency_overrides.pop(get_current_user, None)
        r = TestClient(app).get("/api/v1/electron/health")
        # No token → 401 (FastAPI security scheme rejects)
        assert r.status_code == 401

    def test_regular_user_passes(self, regular_client):
        with patch(
            "lumen_services.electron_service.electron_service.handle_message",
            new=AsyncMock(return_value={"success": True, "data": {"healthy": True}}),
        ):
            r = regular_client.get("/api/v1/electron/health")
        assert r.status_code == 200
        body = r.json()
        assert body.get("healthy") is True

    def test_admin_passes(self, client):
        with patch(
            "lumen_services.electron_service.electron_service.handle_message",
            new=AsyncMock(return_value={"success": True, "data": {"healthy": True}}),
        ):
            r = client.get("/api/v1/electron/health")
        assert r.status_code == 200


# ---------- /ws/electron handshake & action authorization ---------- #

WS_URL = "/api/v1/ws/electron"


def _make_user(username, is_superuser=False, is_active=True):
    user = MagicMock()
    user.id = 7 if is_superuser else 8
    user.username = username
    user.is_superuser = is_superuser
    user.is_active = is_active
    user.tenant_id = 1
    return user


@pytest.fixture
def install_user_db(monkeypatch):
    """Patch the SessionLocal used by ElectronService.resolve_token_user."""

    def _install(user):
        class FakeQuery:
            def filter(self, *args, **kwargs):
                return self

            def first(self):
                return user

        class FakeSession:
            def query(self, *args, **kwargs):
                return FakeQuery()

            def close(self):
                pass

        import lumen_core.database as database

        monkeypatch.setattr(database, "SessionLocal", lambda: FakeSession())

    return _install


@pytest.fixture
def token_for():
    def _token(username, expired=False, secret=None):
        from lumen_core.config import settings

        expire = datetime.utcnow() + (
            timedelta(minutes=-10) if expired else timedelta(minutes=10)
        )
        return jwt.encode(
            {"sub": username, "exp": expire},
            secret or settings.SECRET_KEY,
            algorithm="HS256",
        )

    return _token


def _client():
    from lumen_main import app

    return TestClient(app)


def _expect_socket_close(url, code, auth_required_first=False):
    try:
        with _client().websocket_connect(url) as ws:
            if auth_required_first:
                assert ws.receive_json()["type"] == "auth_required"
            ws.receive_json()
    except WebSocketDisconnect as exc:
        assert exc.code == code
        return
    pytest.fail(f"Expected WebSocket close {code}, but the connection stayed open")


class TestElectronSocketAuth:
    def test_missing_token_is_rejected(self, monkeypatch):
        """No query/header token: first-frame auth times out → 4401."""
        from lumen_api.v1 import electron_ws

        monkeypatch.setattr(
            electron_ws, "ELECTRON_WS_AUTH_TIMEOUT_SECONDS", 0.2
        )
        _expect_socket_close(WS_URL, 4401, auth_required_first=True)

    def test_invalid_token_is_rejected_before_accept(self, token_for):
        _expect_socket_close(f"{WS_URL}?token=not-a-jwt", 4401)

    def test_expired_token_is_rejected(self, token_for):
        token = token_for("alice", expired=True)
        _expect_socket_close(f"{WS_URL}?token={token}", 4401)

    def test_unknown_or_inactive_user_is_rejected(
        self, token_for, install_user_db
    ):
        install_user_db(None)
        token = token_for("ghost")
        _expect_socket_close(f"{WS_URL}?token={token}", 4401)

    def test_valid_token_connects_and_handles_authenticated_action(
        self, token_for, install_user_db
    ):
        install_user_db(_make_user("alice"))
        token = token_for("alice")

        with _client().websocket_connect(f"{WS_URL}?token={token}") as ws:
            ack = ws.receive_json()
            assert ack["type"] == "connection_established"
            assert ack["connection_id"]

            ws.send_json({"action": "health", "params": {}})
            result = ws.receive_json()
            assert result["success"] is True

    def test_first_frame_authenticate_success(
        self, monkeypatch, token_for, install_user_db
    ):
        from lumen_api.v1 import electron_ws

        monkeypatch.setattr(electron_ws, "ELECTRON_WS_AUTH_TIMEOUT_SECONDS", 2.0)
        install_user_db(_make_user("alice"))
        token = token_for("alice")

        with _client().websocket_connect(WS_URL) as ws:
            assert ws.receive_json()["type"] == "auth_required"
            ws.send_json({"action": "authenticate", "params": {"token": token}})
            ack = ws.receive_json()
            assert ack["type"] == "connection_established"

    def test_first_frame_invalid_token_closes(self, monkeypatch, token_for):
        from lumen_api.v1 import electron_ws

        monkeypatch.setattr(electron_ws, "ELECTRON_WS_AUTH_TIMEOUT_SECONDS", 2.0)
        with _client().websocket_connect(WS_URL) as ws:
            assert ws.receive_json()["type"] == "auth_required"
            ws.send_json({
                "action": "authenticate",
                "params": {"token": "broken-token"},
            })
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4401

    def test_action_before_authentication_closes(self, monkeypatch):
        from lumen_api.v1 import electron_ws

        monkeypatch.setattr(electron_ws, "ELECTRON_WS_AUTH_TIMEOUT_SECONDS", 2.0)
        with _client().websocket_connect(WS_URL) as ws:
            assert ws.receive_json()["type"] == "auth_required"
            ws.send_json({
                "action": "execute",
                "params": {"command": "whoami"},
            })
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4401

    def test_non_admin_execute_is_forbidden(
        self, token_for, install_user_db
    ):
        install_user_db(_make_user("bob", is_superuser=False))
        token = token_for("bob")

        with patch(
            "asyncio.create_subprocess_exec", new=AsyncMock()
        ) as exec_mock, _client().websocket_connect(
            f"{WS_URL}?token={token}"
        ) as ws:
            assert ws.receive_json()["type"] == "connection_established"
            ws.send_json({
                "action": "execute",
                "params": {"command": "git status"},
            })
            result = ws.receive_json()
            assert result["success"] is False
            assert result["code"] == "forbidden"
            exec_mock.assert_not_awaited()


class TestElectronExecuteHardening:
    def _connect_admin(self, token_for, install_user_db):
        install_user_db(_make_user("root", is_superuser=True))
        token = token_for("root")
        return _client().websocket_connect(f"{WS_URL}?token={token}")

    def test_shell_metacharacters_are_rejected(
        self, token_for, install_user_db
    ):
        with self._connect_admin(token_for, install_user_db) as ws:
            assert ws.receive_json()["type"] == "connection_established"
            ws.send_json({
                "action": "execute",
                "params": {"command": "python --version; whoami"},
            })
            result = ws.receive_json()
            assert result["success"] is False
            assert result["code"] == "invalid_request"
            assert "metacharacter" in result["error"].lower()

    def test_non_allowlisted_executable_is_rejected(
        self, token_for, install_user_db
    ):
        with self._connect_admin(token_for, install_user_db) as ws:
            assert ws.receive_json()["type"] == "connection_established"
            ws.send_json({
                "action": "execute",
                "params": {"command": "powershell -c whoami"},
            })
            result = ws.receive_json()
            assert result["success"] is False
            assert result["code"] == "forbidden"
            assert "not allowed" in result["error"].lower()

    def test_allowlisted_command_uses_exec_not_shell(
        self, token_for, install_user_db
    ):
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"ok", b""))

        with patch(
            "lumen_services.electron_service.shutil.which",
            return_value="python",
        ), patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=proc),
        ) as exec_mock, self._connect_admin(
            token_for, install_user_db
        ) as ws:
            assert ws.receive_json()["type"] == "connection_established"
            ws.send_json({
                "action": "execute",
                "params": {"command": "python --version"},
            })
            result = ws.receive_json()
            assert result["success"] is True
            exec_mock.assert_awaited_once()
            assert exec_mock.await_args.args == ("python", "--version")