"""应用启动前必须等数据库就绪 —— 不能再"连不上就直接崩"。

背景(2026-12-28 上线前冷启动实测):compose 的
``depends_on: condition: service_healthy`` 只在**容器首次创建**时生效。
Docker Desktop / 宿主重启后所有容器一起被拉起来,**不重新遵守依赖顺序、
也不等健康** —— 此时 MySQL 还在跑 XA crash recovery(实测 ~100 秒),
后端的 lifespan 已经开跑 ``ensure_*`` 迁移,直接抛:

    OperationalError: (pymysql.err.OperationalError) (2003,
    "Can't connect to MySQL server on 'mysql' ([Errno 111] Connection refused)")

后果不是"后端起不来"这么简单:容器里跑的是 ``uvicorn --reload``,
reloader 父进程在 worker 崩掉后**仍然活着** → 容器状态一直显示 "Up",
但 11335 端口不监听。Docker 的 ``restart: unless-stopped`` 只在**进程退出**
时触发,这里进程没退出 → 整个后端静默死掉,只能人工
``docker compose restart backend``。

修法:启动前用 ``wait_for_database()`` 等 + 退避重试,超时才放弃。
本文件锁住这个行为。
"""
import time

import pytest

from lumen_core.database import wait_for_database


class _FakeConn:
    """假的 DBAPI connection —— execute 成功。"""

    def __init__(self, fail_times: int) -> None:
        self._fail_times = fail_times
        self.calls = 0

    def execute(self, *_args, **_kwargs):  # noqa: ANN002, ANN003
        self.calls += 1

    def __enter__(self) -> "_FakeConn":
        return self

    def __exit__(self, *_exc) -> bool:  # noqa: ANN002
        return False


class _FakeEngine:
    """假的 engine —— 前 N 次 connect 抛连接错误,之后成功。"""

    def __init__(self, fail_times: int) -> None:
        self._fail_times = fail_times
        self.attempts = 0

    def connect(self) -> _FakeConn:
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise ConnectionRefusedError("Can't connect to MySQL server")
        return _FakeConn(0)


@pytest.fixture()
def fake_engine(monkeypatch: pytest.MonkeyPatch) -> _FakeEngine:
    """把 ``lumen_core.database.engine`` 换成假的。"""
    import lumen_core.database as db_mod

    fake = _FakeEngine(fail_times=0)
    monkeypatch.setattr(db_mod, "engine", fake)
    return fake


def test_returns_true_when_db_ready(fake_engine: _FakeEngine) -> None:
    """数据库本来就通 → 立刻返回 True,只试一次。"""
    assert wait_for_database(timeout_seconds=5, initial_delay_seconds=0.01) is True
    assert fake_engine.attempts == 1


def test_retries_until_db_becomes_ready(
    fake_engine: _FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前几次连不上 → 退避重试,直到通了才返回 True(而不是放弃)。"""
    fake_engine._fail_times = 3
    # 把 sleep 换掉,免得测试真的等
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    assert wait_for_database(
        timeout_seconds=30, initial_delay_seconds=1.0, max_delay_seconds=8.0
    ) is True
    assert fake_engine.attempts == 4  # 失败 3 次 + 成功 1 次
    # 退避是递增的且不超过 max_delay_seconds
    assert slept == [1.0, 2.0, 4.0]
    assert max(slept) <= 8.0


def test_returns_false_on_timeout(
    fake_engine: _FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一直连不上 → 超时后返回 False,让调用方决定是否放弃启动。"""
    fake_engine._fail_times = 10**6
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    assert wait_for_database(timeout_seconds=0.05, initial_delay_seconds=0.01) is False
    assert fake_engine.attempts >= 1


def test_backoff_is_capped(
    fake_engine: _FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退避不能无限增长 —— 上限由 max_delay_seconds 兜住。"""
    fake_engine._fail_times = 10**6
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    wait_for_database(
        timeout_seconds=30, initial_delay_seconds=1.0, max_delay_seconds=5.0
    )
    assert slept, "至少该睡过一次"
    assert max(slept) <= 5.0
