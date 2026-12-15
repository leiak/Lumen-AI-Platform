from typing import Dict, Any, List, Optional
from fastapi import WebSocket
import asyncio
import os
import shlex
import shutil
from pathlib import Path
import logging
import uuid
from datetime import datetime
from enum import Enum

logger = logging.getLogger(__name__)

# M40.2 hardening: only these executables may be launched through the
# Electron remote-tool socket. Keep the list intentionally small; operators
# can widen it via ``ELECTRON_EXEC_ALLOWLIST`` (comma separated). Previously
# ``execute`` accepted an arbitrary shell string via
# ``create_subprocess_shell`` — equivalent to remote code execution for
# anyone who could reach ``/ws/electron``.
DEFAULT_EXEC_ALLOWLIST = (
    "git,node,npm,npx,python,python3,py,pytest,uv,uvx"
)
_SHELL_METACHARACTERS = set(";&|<>`$(){}[]*?~\n\r")


class ConnectionState(Enum):
    CONNECTED = "connected"
    AUTHENTICATED = "authenticated"
    DISCONNECTED = "disconnected"


class ElectronConnection:
    """Represents a single Electron client connection"""

    def __init__(self, websocket: WebSocket, connection_id: Optional[str] = None):
        self.websocket = websocket
        self.connection_id = connection_id or str(uuid.uuid4())
        self.state = ConnectionState.CONNECTED
        self.tenant_id: Optional[int] = None
        self.user_id: Optional[int] = None
        self.username: Optional[str] = None
        self.is_superuser: bool = False
        self.metadata: Dict[str, Any] = {}
        self.created_at = datetime.utcnow()
        self.last_activity = datetime.utcnow()

    def bind_identity(self, identity: Dict[str, Any]) -> None:
        """Attach a verified JWT identity to this connection."""
        self.user_id = identity.get("user_id")
        self.tenant_id = identity.get("tenant_id")
        self.username = identity.get("username")
        self.is_superuser = bool(identity.get("is_superuser"))
        self.state = ConnectionState.AUTHENTICATED

    def update_activity(self):
        """Update last activity timestamp"""
        self.last_activity = datetime.utcnow()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "state": self.state.value,
            "tenant_id": self.tenant_id,
            "metadata": self.metadata,
            "created_at": self.created_at.isoformat(),
            "last_activity": self.last_activity.isoformat()
        }


class ElectronService:
    """
    Electron Desktop 远程工具服务

    Provides secure file system operations, command execution,
    and tool integration for Electron desktop clients.
    """

    def __init__(self):
        self.connections: Dict[str, ElectronConnection] = {}
        # Path jail configuration - restrict operations to allowed directories
        self.allowed_dirs: List[Path] = []
        self._initialized = False

    def initialize(self, allowed_dirs: Optional[List[str]] = None):
        """Initialize service with allowed directories for path jail"""
        if allowed_dirs:
            self.allowed_dirs = [Path(d).expanduser().resolve() for d in allowed_dirs]
        else:
            # Default to user home directory
            self.allowed_dirs = [Path.home().resolve()]
        self._initialized = True
        logger.info(f"ElectronService initialized with allowed dirs: {self.allowed_dirs}")

    def register_connection(
        self,
        websocket: WebSocket,
        connection_id: Optional[str] = None,
        user_id: Optional[int] = None,
        tenant_id: Optional[int] = None,
        username: Optional[str] = None,
        is_superuser: bool = False,
    ) -> ElectronConnection:
        """Register a new connection.

        A caller-supplied ``connection_id`` is ignored when it already
        exists, so an authenticated client cannot hijack another live
        connection by replaying its id. When ``user_id`` is given the
        connection is marked AUTHENTICATED (used by ``/ws/web``).
        """
        if connection_id and connection_id in self.connections:
            logger.warning(
                "Duplicate connection_id %s rejected; assigning a new id",
                connection_id,
            )
            connection_id = None

        conn = ElectronConnection(websocket, connection_id)
        if user_id is not None:
            conn.bind_identity({
                "user_id": user_id,
                "tenant_id": tenant_id,
                "username": username,
                "is_superuser": is_superuser,
            })
        self.connections[conn.connection_id] = conn
        logger.info(f"New Electron connection: {conn.connection_id}")
        return conn

    def resolve_token_user(self, token: str) -> Optional[Dict[str, Any]]:
        """Validate a JWT and return the attached identity, or None.

        Reuses the project's canonical HS256 JWT implementation in
        ``lumen_core.security`` (signature + expiry are checked by
        ``decode_access_token``). Kept here so both the handshake and the
        ``authenticate`` action share exactly one code path.
        """
        if not token:
            return None

        from lumen_core.security import decode_access_token
        from lumen_core.database import SessionLocal
        from lumen_models.user import User

        payload = decode_access_token(token)
        if not payload:
            return None
        username = payload.get("sub")
        if not username:
            return None

        db = SessionLocal()
        try:
            user = db.query(User).filter(User.username == username).first()
            if not user or not getattr(user, "is_active", False):
                return None
            return {
                "user_id": user.id,
                "username": user.username,
                "tenant_id": user.tenant_id,
                "is_superuser": bool(getattr(user, "is_superuser", False)),
            }
        except Exception as e:
            # Do not leak details to the caller; log locally for ops.
            logger.warning("JWT identity lookup failed: %s", e)
            return None
        finally:
            db.close()

    def unregister_connection(self, connection_id: str):
        """Unregister an Electron connection"""
        if connection_id in self.connections:
            del self.connections[connection_id]
            logger.info(f"Electron connection closed: {connection_id}")

    def get_connection(self, connection_id: str) -> Optional[ElectronConnection]:
        """Get connection by ID"""
        return self.connections.get(connection_id)

    def get_active_connections(self) -> List[ElectronConnection]:
        """Get all active connections"""
        return list(self.connections.values())

    async def broadcast_event_async(
        self,
        event_type: str,
        payload: dict,
        target_user_id: Optional[int] = None,
    ) -> int:
        """向所有活跃 Electron 连接广播事件。

        若 ``target_user_id`` 不为 None,只投递给该 user_id 的连接
        (Electron 客户端 user_id=None,不会收到;浏览器多 tab 同
        user_id 都收)。``target_user_id=None`` 保持现状全员广播。

        Returns:
            成功发送的连接数。
        """
        sent = 0
        for conn_id, conn in list(self.connections.items()):
            if target_user_id is not None and conn.user_id != target_user_id:
                continue
            try:
                await conn.websocket.send_json({
                    "type": "broadcast",
                    "event": event_type,
                    "payload": payload,
                })
                sent += 1
            except Exception as e:
                logger.warning(f"Failed to broadcast to {conn_id}: {e}")
                self.connections.pop(conn_id, None)
        return sent

    async def handle_message(self, data: dict, connection_id: Optional[str] = None) -> dict:
        """
        处理来自 Electron 的消息

        Expected message format:
        {
            "id": "uuid",  // Message correlation ID
            "action": "execute|read_file|write_file|list_dir|tool_call|health",
            "params": {...}
        }

        Response format:
        {
            "id": "uuid",  // Correlates with request
            "success": true|false,
            "data": {...} or "error": "..."
        }
        """
        if not self._initialized:
            self.initialize()

        if not isinstance(data, dict):
            return {
                "id": str(uuid.uuid4()),
                "success": False,
                "error": "Invalid message",
                "code": "invalid_request",
            }

        message_id = data.get("id", str(uuid.uuid4()))
        # ``action`` 必须是 str —— 缺失 / None 时退化成空串,后面
        # ``_dispatch_action`` 会按"未知 action"报 400。
        action = str(data.get("action") or "")
        params = data.get("params") or {}
        if not isinstance(params, dict):
            return {
                "id": message_id,
                "success": False,
                "error": "Invalid params",
                "code": "invalid_request",
            }

        conn = self.get_connection(connection_id) if connection_id else None
        if connection_id:
            if conn is None:
                return {
                    "id": message_id,
                    "success": False,
                    "error": "Connection not found",
                    "code": "unauthenticated",
                }
            conn.update_activity()
            # Defense in depth: the WS route rejects anonymous frames
            # before dispatch, but never let an unauthenticated
            # connection run an action if one slips through.
            if conn.state != ConnectionState.AUTHENTICATED and action != "authenticate":
                return {
                    "id": message_id,
                    "success": False,
                    "error": "Authentication required",
                    "code": "unauthenticated",
                }

        try:
            result = await self._dispatch_action(action, params, conn)
            return {
                "id": message_id,
                "success": True,
                "data": result
            }
        except PermissionError as e:
            logger.warning("Forbidden action %s on %s: %s", action, connection_id, e)
            return {
                "id": message_id,
                "success": False,
                "error": str(e),
                "code": "forbidden",
            }
        except ValueError as e:
            return {
                "id": message_id,
                "success": False,
                "error": str(e),
                "code": "invalid_request",
            }
        except Exception as e:
            logger.error(f"Error handling message {message_id}: {e}")
            return {
                "id": message_id,
                "success": False,
                "error": str(e),
                "code": "internal_error",
            }

    async def _dispatch_action(
        self,
        action: str,
        params: dict,
        conn: Optional[ElectronConnection] = None,
    ) -> dict:
        """Dispatch action to appropriate handler.

        ``execute`` is admin-only: even with an allowlist it can still
        run arbitrary code via interpreters (e.g. ``python -c``), so it
        must not be reachable by a regular authenticated user.
        """
        if action == "authenticate":
            return await self.authenticate(params, conn)

        if action == "execute" and (conn is None or not conn.is_superuser):
            raise PermissionError("execute requires administrator privileges")

        handlers = {
            "execute": self.execute_command,
            "read_file": self.read_file,
            "write_file": self.write_file,
            "list_dir": self.list_dir,
            "tool_call": self.tool_call,
            "health": self.health_check,
            "status": self.get_status,
        }

        handler = handlers.get(action)
        if not handler:
            raise ValueError(f"Unknown action: {action}")

        return await handler(params)

    def _validate_path(self, file_path: str, require_in_allowed: bool = True) -> Path:
        """Validate and sanitize file path with path jail"""
        p = Path(file_path).expanduser().resolve()

        if require_in_allowed:
            # Check if path is within allowed directories
            is_allowed = any(
                p.is_relative_to(allowed_dir) or p == allowed_dir
                for allowed_dir in self.allowed_dirs
            )
            if not is_allowed:
                raise PermissionError(f"Path '{file_path}' is outside allowed directories")

        return p

    def _exec_allowlist(self) -> set:
        raw = os.environ.get("ELECTRON_EXEC_ALLOWLIST", DEFAULT_EXEC_ALLOWLIST)
        return {part.strip().lower() for part in raw.split(",") if part.strip()}

    @staticmethod
    def _split_command(command: str) -> List[str]:
        """Split a command string without invoking a shell.

        On Windows ``shlex`` in POSIX mode would eat backslashes in paths,
        so keep non-POSIX tokens and strip the surrounding quotes.
        """
        if os.name == "nt":
            parts = shlex.split(command, posix=False)
            return [
                p[1:-1]
                if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'")
                else p
                for p in parts
            ]
        return shlex.split(command, posix=True)

    async def authenticate(
        self,
        params: dict,
        conn: Optional[ElectronConnection] = None,
    ) -> dict:
        """Validate a JWT and bind the identity to this connection.

        The old implementation trusted ``tenant_id`` from the client and
        accepted anything. Now the token must pass the same signature/expiry
        checks as the HTTP API, and the resolved user must still exist and
        be active.
        """
        if conn is None:
            raise PermissionError("Authentication requires an active connection")

        token = params.get("token") or params.get("access_token")
        if not token or not isinstance(token, str):
            raise PermissionError("Invalid or expired token")

        identity = self.resolve_token_user(token)
        if not identity:
            # Same message for missing/expired/bad-signature/unknown-user
            # so callers cannot probe token or account state.
            raise PermissionError("Invalid or expired token")

        conn.bind_identity(identity)
        logger.info(
            "Electron connection %s authenticated (user_id=%s)",
            conn.connection_id,
            identity.get("user_id"),
        )
        return {
            "authenticated": True,
            "user_id": identity.get("user_id"),
            "tenant_id": identity.get("tenant_id"),
        }

    async def execute_command(self, params: dict) -> dict:
        """执行受信命令（不使用 shell）。

        ``create_subprocess_shell`` was replaced with
        ``create_subprocess_exec``. Callers either pass ``argv`` (a list)
        or a plain ``command`` string that is parsed locally. Shell
        metacharacters are rejected, the executable must be in the
        allowlist, and ``cwd`` stays inside the path jail.
        """
        command = params.get("command")
        argv = params.get("argv")
        cwd = params.get("cwd")
        timeout = params.get("timeout", 30)

        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be an integer")
        if timeout < 1 or timeout > 300:
            raise ValueError("timeout must be between 1 and 300 seconds")

        if argv is not None:
            if (
                not isinstance(argv, list)
                or not argv
                or not all(isinstance(a, str) and a for a in argv)
            ):
                raise ValueError("argv must be a non-empty list of strings")
            exec_argv = list(argv)
        else:
            if not isinstance(command, str) or not command.strip():
                raise ValueError("command is required")
            if any(ch in _SHELL_METACHARACTERS for ch in command):
                raise ValueError(
                    "Shell metacharacters are not allowed; pass argv instead"
                )
            exec_argv = self._split_command(command)
            if not exec_argv:
                raise ValueError("command is empty")

        program = exec_argv[0]
        program_name = Path(program).name.lower()
        if program_name.endswith(".exe"):
            program_name = program_name[:-4]
        if program_name not in self._exec_allowlist():
            raise PermissionError(
                f"Executable '{program_name}' is not allowed; "
                "configure ELECTRON_EXEC_ALLOWLIST explicitly"
            )

        resolved_program = shutil.which(program)
        if not resolved_program:
            raise FileNotFoundError(f"Executable not found: {program}")

        if cwd:
            cwd = str(self._validate_path(cwd))

        try:
            proc = await asyncio.create_subprocess_exec(
                resolved_program,
                *exec_argv[1:],
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=timeout
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise TimeoutError(f"Command timed out after {timeout} seconds")

            return {
                "success": proc.returncode == 0,
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"),
                "returncode": proc.returncode
            }

        except FileNotFoundError as e:
            raise FileNotFoundError(f"Command not found: {str(e)}")
        except PermissionError as e:
            raise PermissionError(f"Permission denied: {str(e)}")
        except TimeoutError as e:
            raise TimeoutError(str(e))
        except Exception as e:
            raise RuntimeError(f"Command execution failed: {str(e)}")

    async def read_file(self, params: dict) -> dict:
        """读取文件"""
        file_path = params.get("path", "")
        encoding = params.get("encoding", "utf-8")
        max_size = params.get("max_size", 1024 * 1024)  # Default 1MB max

        if not file_path:
            raise ValueError("Path is required")

        p = self._validate_path(file_path)

        if not p.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        if not p.is_file():
            raise IsADirectoryError(f"Path is a directory, not a file: {file_path}")

        # Check file size
        file_size = p.stat().st_size
        if file_size > max_size:
            raise ValueError(f"File too large: {file_size} bytes (max: {max_size})")

        try:
            content = p.read_text(encoding, errors="replace")
            return {
                "success": True,
                "content": content,
                "size": file_size,
                "path": str(p)
            }
        except (PermissionError, OSError) as e:
            raise PermissionError(f"Cannot read file: {str(e)}")

    async def write_file(self, params: dict) -> dict:
        """写入文件"""
        file_path = params.get("path", "")
        content = params.get("content", "")
        encoding = params.get("encoding", "utf-8")
        create_parents = params.get("create_parents", True)

        if not file_path:
            raise ValueError("Path is required")

        p = self._validate_path(file_path)

        try:
            if create_parents:
                p.parent.mkdir(parents=True, exist_ok=True)

            p.write_text(content, encoding)
            return {
                "success": True,
                "path": str(p),
                "size": len(content)
            }
        except (PermissionError, OSError) as e:
            raise PermissionError(f"Cannot write file: {str(e)}")

    async def list_dir(self, params: dict) -> dict:
        """列出目录"""
        dir_path = params.get("path", ".")
        max_items = params.get("max_items", 1000)

        p = self._validate_path(dir_path)

        if not p.exists():
            raise FileNotFoundError(f"Directory not found: {dir_path}")

        if not p.is_dir():
            raise NotADirectoryError(f"Path is not a directory: {dir_path}")

        try:
            items: List[Dict[str, Any]] = []
            for item in p.iterdir():
                if len(items) >= max_items:
                    break
                try:
                    stat = item.stat()
                    items.append({
                        "name": item.name,
                        "is_dir": item.is_dir(),
                        "is_file": item.is_file(),
                        "size": stat.st_size if item.is_file() else 0,
                        "modified": stat.st_mtime
                    })
                except (PermissionError, OSError):
                    # Skip items we can't access
                    continue

            return {
                "success": True,
                "path": str(p),
                "items": items,
                "count": len(items)
            }
        except (PermissionError, OSError) as e:
            raise PermissionError(f"Cannot list directory: {str(e)}")

    async def tool_call(self, params: dict) -> dict:
        """Execute a tool via MCP integration"""
        tool_name = params.get("tool_name")
        connection_id = params.get("connection_id")

        if not tool_name:
            raise ValueError("Tool name is required")

        # In production, this would call the MCP service
        # For now, return a placeholder response
        return {
            "success": True,
            "tool": tool_name,
            "result": {"message": "Tool execution via MCP"},
            "connection_id": connection_id
        }

    async def health_check(self, params: dict) -> dict:
        """Health check endpoint"""
        return {
            "status": "ok",
            "service": "electron",
            "timestamp": datetime.utcnow().isoformat(),
            "active_connections": len(self.connections)
        }

    async def get_status(self, params: dict) -> dict:
        """Get service status and connection info"""
        connections = [
            {
                "id": conn.connection_id,
                "state": conn.state.value,
                "last_activity": conn.last_activity.isoformat()
            }
            for conn in self.connections.values()
        ]

        return {
            "service": "electron",
            "status": "running",
            "initialized": self._initialized,
            "allowed_directories": [str(d) for d in self.allowed_dirs],
            "active_connections": len(connections),
            "connections": connections
        }


# Singleton instance
electron_service = ElectronService()


def broadcast_event_sync(
    event: str,
    payload: dict,
    target_user_id: Optional[int] = None,
    timeout: float = 5.0,
) -> int:
    """Best-effort fire-and-forget broadcast for callers in another process (e.g. Celery worker).

    Posts a wrapped envelope to the existing FastAPI HTTP endpoint
    ``POST /api/v1/electron/broadcast`` so the in-process
    ``ElectronService`` instance can fan the message out to active
    WebSocket connections. The endpoint is expected to broadcast the
    SAME ``{"type": "broadcast", "event": event, "payload": payload}``
    envelope that ``broadcast_event_async`` produces — see
    ``backend/app/api/v1/electron_ws.py``.

    If ``target_user_id`` is given, also forwards it in the body and
    sets the ``X-Internal-Broadcast`` header from the
    ``BROADCAST_INTERNAL_SECRET`` env var. The receiving ``/broadcast``
    route uses this to decide whether to apply the user_id filter —
    without the matching secret the field is dropped, so Electron
    clients (which don't set target_user_id) are unaffected. See
    ``backend/app/api/v1/electron_ws.py`` for the auth model.

    Returns:
        成功送达的客户端数(0 表示失败/无客户端)。

    Note:
        Sync-only. If the calling context becomes async, use
        ``broadcast_event_async`` instead.
    """
    import os
    try:
        import httpx
    except ImportError:
        logger.warning("httpx not installed; skipping electron broadcast")
        return 0
    try:
        backend_base = os.environ.get("BACKEND_PUBLIC_URL", "http://localhost:11335")
        body = {
            "type": "broadcast",
            "event": event,
            "payload": payload,
            "target_user_id": target_user_id,
        }
        headers = {"Content-Type": "application/json"}
        secret = os.environ.get("BROADCAST_INTERNAL_SECRET", "")
        if secret and target_user_id is not None:
            headers["X-Internal-Broadcast"] = secret
        resp = httpx.post(
            f"{backend_base}/api/v1/electron/broadcast",
            json=body,
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            logger.warning(f"electron broadcast HTTP {resp.status_code}: {resp.text[:200]}")
            return 0
        try:
            return int(resp.json().get("sent", 0))
        except Exception:
            return 0
    except Exception as e:
        logger.warning(f"Failed to broadcast {event}: {e}")
        return 0
