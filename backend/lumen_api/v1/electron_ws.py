import asyncio
import logging

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from typing import List, Optional
from lumen_services.electron_service import electron_service, ElectronConnection
from lumen_core.config import settings
from lumen_api.v1.auth import get_current_user, require_admin
from lumen_models.user import User

router = APIRouter(tags=["electron"])

logger = logging.getLogger(__name__)

# 4401 = not authenticated. Authorization failures for a specific
# action are returned as ``{"code": "forbidden"}`` instead of killing
# the session (callers may still legitimately use other actions).
WS_CLOSE_UNAUTHORIZED = 4401
ELECTRON_WS_AUTH_TIMEOUT_SECONDS = 5.0


def _extract_bearer_token(header_value: Optional[str]) -> Optional[str]:
    """Parse ``Authorization: Bearer <jwt>`` without raising."""
    if not header_value:
        return None
    parts = header_value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = parts[1].strip()
        return token or None
    return None


def _query_token(token: Optional[str]) -> str:
    return (token or "").strip()


@router.websocket("/ws/electron")
async def electron_websocket(
    websocket: WebSocket,
    connection_id: Optional[str] = Query(None),
    token: Optional[str] = Query(None),
):
    """
    Electron WebSocket 端点（需要 JWT 鉴权）

    Auth scheme (documented in the M40.2 hardening note):

    1. Preferred: ``Authorization: Bearer <jwt>`` header — used by the
       Electron client because Node's ``ws`` can set handshake headers.
       Keeps the token out of URLs / access logs.
    2. Fallback: ``?token=<jwt>`` query parameter — for clients that
       cannot set headers; mirrors ``/ws/web``'s existing convention.
    3. Compatibility: if neither is present, accept and require
       ``{"action":"authenticate","params":{"token":"<jwt>"}}`` as the
       first frame within 5 seconds, then close 4401.

    No action is processed until the JWT signature/expiry has been
    verified and an active user has been resolved. Failures close with
    a generic 4401 and never echo the token or user details.
    """
    handshake_token = _query_token(token)
    if not handshake_token:
        handshake_token = _extract_bearer_token(
            websocket.headers.get("authorization")
        ) or ""

    identity = (
        electron_service.resolve_token_user(handshake_token)
        if handshake_token
        else None
    )
    if handshake_token and identity is None:
        await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
        return

    # Accept only after an invalid token has been rejected, so a bad
    # token never even gets a socket.
    await websocket.accept()

    conn: Optional[ElectronConnection] = None
    try:
        if identity:
            conn = electron_service.register_connection(
                websocket,
                connection_id,
                user_id=identity.get("user_id"),
                tenant_id=identity.get("tenant_id"),
                username=identity.get("username"),
                is_superuser=bool(identity.get("is_superuser")),
            )
        else:
            # First-frame auth fallback. The connection stays CONNECTED
            # (unauthenticated); handle_message refuses every action
            # except "authenticate" in this state.
            conn = electron_service.register_connection(websocket, connection_id)
            await websocket.send_json({
                "type": "auth_required",
                "timeout_seconds": ELECTRON_WS_AUTH_TIMEOUT_SECONDS,
            })
            try:
                first = await asyncio.wait_for(
                    websocket.receive_json(),
                    timeout=ELECTRON_WS_AUTH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
                return
            except WebSocketDisconnect:
                return

            first_action = (
                first.get("action") if isinstance(first, dict) else None
            ) or (first.get("type") if isinstance(first, dict) else None)
            if first_action != "authenticate":
                await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
                return

            auth_result = await electron_service.handle_message(
                first, conn.connection_id
            )
            if not auth_result.get("success"):
                await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
                return

        await websocket.send_json({
            "type": "connection_established",
            "connection_id": conn.connection_id,
            "message": "Connected to AI Platform Electron Service"
        })

        # Main message loop
        while True:
            data = await websocket.receive_json()
            conn.update_activity()

            # Handle batch messages
            if isinstance(data, dict) and data.get("type") == "batch":
                results = []
                for msg in data.get("messages", []):
                    result = await electron_service.handle_message(
                        msg, conn.connection_id
                    )
                    results.append(result)
                await websocket.send_json({
                    "type": "batch_response",
                    "results": results
                })
            else:
                result = await electron_service.handle_message(
                    data, conn.connection_id
                )
                await websocket.send_json(result)
                if result.get("code") == "unauthenticated":
                    # Should be unreachable after a successful handshake;
                    # fail closed if a connection state is lost.
                    await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
                    return

    except WebSocketDisconnect:
        pass
    except Exception:
        # Never echo internal exception text over the socket.
        logger.exception("Electron WebSocket failure")
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        if conn is not None:
            electron_service.unregister_connection(conn.connection_id)


@router.get("/electron/status")
async def get_electron_status(
    admin: User = Depends(require_admin),
):
    """
    获取 Electron 服务状态(admin only)

    Returns information about the service and active connections.
    admin-only because the response can leak the count and rough
    shape of internal Electron clients — useful recon for an attacker
    who has reached this endpoint on the internal network.
    ``nitpick 2026-10-04 C3``.
    """
    status = await electron_service.handle_message({
        "action": "status"
    })
    return status.get("data", status)


@router.get("/electron/connections")
async def list_connections(
    admin: User = Depends(require_admin),
):
    """列出所有活动的 Electron 连接(admin only)。

    Each connection entry exposes the owning ``user_id`` /
    ``tenant_id``, so this endpoint MUST be admin-only. The previous
    version was completely unauthenticated (nitpick 2026-10-04 C3) —
    any user on the internal network could enumerate all live
    Electron clients and their tenant ids.
    """
    connections = electron_service.get_active_connections()
    return {
        "connections": [conn.to_dict() for conn in connections],
        "count": len(connections)
    }


@router.post("/electron/broadcast")
async def broadcast_message(
    request: Request,
    x_internal_broadcast: str = Header(default=""),
    admin: User = Depends(require_admin),
):
    """向所有活跃 WebSocket 客户端广播消息 (admin-only,可选 secret)。

    Accepts the canonical envelope:
        {"type": "broadcast", "event": <event>, "payload": <payload>,
         "target_user_id": <int|None>}

    Authentication:

    - ``require_admin`` — admin-only (nitpick 2026-10-04 C3 / C6).
      Anonymous or regular users get 401 / 403.

    The optional ``target_user_id`` scopes the broadcast to one user
    (across all their browser tabs). It is ONLY honored when the
    caller presents a matching ``X-Internal-Broadcast:
    <BROADCAST_INTERNAL_SECRET>`` header. Without the secret (or with
    the wrong value), ``target_user_id`` is dropped and the broadcast
    fans out to every connected client — the existing Electron-
    compatible behavior. This prevents admin users from being tricked
    by an upstream caller into scoping to a user they did not intend.

    For backward compatibility, if the caller posts a flat dict (no
    "payload" key), all non-`type` keys are promoted into the payload
    slot so legacy callers keep working.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="invalid json body")

    target_user_id = body.get("target_user_id")
    if target_user_id is not None and not isinstance(target_user_id, int):
        # Reject anything that isn't a JSON int (string "42", list, dict, bool, etc.)
        # silently — callers with the secret are internal but may mis-serialize.
        target_user_id = None
    if target_user_id is not None:
        secret = settings.BROADCAST_INTERNAL_SECRET
        if not secret or x_internal_broadcast != secret:
            # Admin caller did not present the secret; drop the scope
            # and fan out to all (legacy Electron-compatible behavior).
            # The admin guard is what actually kept this endpoint from
            # being wide-open in the first place.
            target_user_id = None

    event = body.get("event")
    if "payload" in body:
        payload = body.get("payload") or {}
    else:
        payload = {k: v for k, v in body.items() if k != "type"}

    sent = await electron_service.broadcast_event_async(
        event_type=event or "",  # M30: param is `event_type`, not `event`
        payload=payload,
        target_user_id=target_user_id,
    )
    return {"sent": sent, "total": len(electron_service.connections)}


@router.get("/electron/health")
async def electron_health(
    current_user: User = Depends(get_current_user),
):
    """Electron 服务健康检查(认证用户可访问)。

    Kept open to authenticated (non-admin) users because the
    frontend dashboard polls this to render the Electron panel
    status indicator. If you want to lock it down further, change
    to ``require_admin`` — but K8s readiness probes should hit a
    separate public endpoint (``/live`` / ``/ready``) instead.
    """
    try:
        health = await electron_service.handle_message({"action": "health"})
        return {
            "healthy": health.get("success", False),
            **health.get("data", {})
        }
    except Exception as e:
        return {
            "healthy": False,
            "error": str(e)
        }


@router.websocket("/ws/web")
async def web_websocket(
    websocket: WebSocket,
    token: str = Query(""),
):
    """Authenticated WebSocket for the web frontend.

    Auth: JWT in ``?token=...`` query string. Bad/expired token → 4401.
    On accept, registers the connection in ``ElectronService`` with the
    user's id and tenant. Heartbeat: client should send
    ``{"type":"ping"}`` every 25s; server replies with ``{"type":"pong"}``
    and closes on 120s of silence.
    """
    import asyncio
    from lumen_core.security import decode_access_token
    from lumen_core.database import SessionLocal
    from lumen_models.user import User

    if not token:
        await websocket.close(code=4401)
        return

    payload = decode_access_token(token)
    if not payload:
        await websocket.close(code=4401)
        return

    username = payload.get("sub")
    if not username:
        await websocket.close(code=4401)
        return

    db = SessionLocal()
    conn = None
    try:
        user = db.query(User).filter(User.username == username).first()
        if not user or not user.is_active:
            await websocket.close(code=4401)
            return

        await websocket.accept()
        conn = electron_service.register_connection(
            websocket,
            user_id=user.id,
            tenant_id=user.tenant_id,
            username=user.username,
            is_superuser=bool(getattr(user, "is_superuser", False)),
        )
        await websocket.send_json({
            "type": "connection_acknowledged",
            "connection_id": conn.connection_id,
            "user_id": user.id,
            "tenant_id": user.tenant_id,
        })

        # Heartbeat loop: client sends {"type":"ping"}; we reply pong.
        # If no frame (ping or otherwise) for 120s, close with 4408.
        while True:
            try:
                msg = await asyncio.wait_for(
                    websocket.receive_json(), timeout=120.0
                )
            except asyncio.TimeoutError:
                await websocket.close(code=4408)
                break
            except WebSocketDisconnect:
                break
            conn.update_activity()
            if isinstance(msg, dict) and msg.get("type") == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except Exception:
        # Best-effort error surface; on failure we just close.
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        if conn is not None:
            try:
                electron_service.unregister_connection(conn.connection_id)
            except Exception:
                pass
        db.close()
