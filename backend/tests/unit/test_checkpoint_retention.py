"""P2-6 checkpoint retention tests — PG 里无主 LangGraph checkpoint 的回收。

判据是**白名单取补集**:MySQL 里还活着的 ``agent_team_runs.thread_id``
是白名单,PG 里其余 thread 就是无主数据(对应的 run 行已经没了)。

覆盖:

- 纯逻辑:``find_orphan_threads`` 的补集口径;
- ``sweep_orphan_checkpoints``:只删孤儿,活着的 thread 不动;
- **Fail closed**:白名单算不出来(MySQL 挂了)时一律不删 —— 白名单
  误判成空集的话,一次清扫能把整个 PG 的 checkpoint 抹掉;
- dry-run 不删。

这些测试不打真 PG(单元测试不该依赖外部服务),PG 侧的读写用 mock 替换;
真 PG 的端到端验证在 ``tests/integration/test_agent_team_runs.py``。
"""
import os
import sys


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from lumen_services import checkpoint_retention as cr


# ---------------------------------------------------------------------------
# 纯逻辑
# ---------------------------------------------------------------------------

def test_find_orphan_threads_is_whitelist_complement():
    """孤儿 = PG 里有、MySQL 白名单里没有的 thread。"""
    orphans = cr.find_orphan_threads(
        ["live-1", "orphan-a", "live-2", "orphan-b"],
        {"live-1", "live-2"},
    )
    assert orphans == ["orphan-a", "orphan-b"]


def test_find_orphan_threads_empty_when_all_live():
    assert cr.find_orphan_threads(["a", "b"], {"a", "b"}) == []


def test_find_orphan_threads_all_orphan_when_whitelist_empty():
    """白名单为空 —— 全部都是孤儿(这正是 fail closed 要防的场景,
    所以真跑的时候白名单算不出来必须直接跳过,不能拿空集往下走)。"""
    assert cr.find_orphan_threads(["a", "b"], set()) == ["a", "b"]


# ---------------------------------------------------------------------------
# sweep
# ---------------------------------------------------------------------------

def _patch(monkeypatch, *, live=None, pg=None, live_exc=None, pg_exc=None):
    """把三个外部依赖换掉,记录被删的 thread。"""
    deleted = {}

    def _live():
        if live_exc is not None:
            raise live_exc
        return set(live or [])

    def _pg():
        if pg_exc is not None:
            raise pg_exc
        return list(pg or [])

    def _delete(thread_ids):
        deleted["threads"] = list(thread_ids)
        return len(thread_ids)

    monkeypatch.setattr(cr, "live_thread_ids", _live)
    monkeypatch.setattr(cr, "pg_thread_ids", _pg)
    monkeypatch.setattr(cr, "_delete_threads", _delete)
    return deleted


def test_sweep_deletes_only_orphan_threads(monkeypatch):
    deleted = _patch(
        monkeypatch,
        live=["live-1"],
        pg=["live-1", "orphan-a", "orphan-b"],
    )
    result = cr.sweep_orphan_checkpoints()

    assert result["pg_threads"] == 3
    assert result["live_threads"] == 1
    assert result["orphan_threads"] == 2
    assert result["deleted_threads"] == 2
    assert deleted["threads"] == ["orphan-a", "orphan-b"]
    assert "live-1" not in deleted["threads"], "活着的 thread 不该被删"


def test_sweep_dry_run_deletes_nothing(monkeypatch):
    deleted = _patch(
        monkeypatch, live=["live-1"], pg=["live-1", "orphan-a"],
    )
    result = cr.sweep_orphan_checkpoints(dry_run=True)

    assert result["orphan_threads"] == 1
    assert result["deleted_threads"] == 0
    assert "threads" not in deleted, "dry-run 不该调用删除"


def test_sweep_fail_closed_when_whitelist_query_fails(monkeypatch):
    """白名单算不出来 → 一律不删。

    MySQL 挂了的时候 ``live_thread_ids`` 会抛异常。要是那时还往下走
    (比如把异常当成空白名单),PG 里所有 checkpoint 都会被当成孤儿删掉
    —— 一次 DB 抖动毁掉全部历史状态。宁可漏扫。
    """
    deleted = _patch(
        monkeypatch,
        live_exc=RuntimeError("MySQL down"),
        pg=["orphan-a", "orphan-b"],
    )
    result = cr.sweep_orphan_checkpoints()

    assert result["deleted_threads"] == 0
    assert result["orphan_threads"] == 0
    assert "threads" not in deleted, "白名单算不出来时不该删任何东西"


def test_sweep_fail_closed_when_pg_query_fails(monkeypatch):
    deleted = _patch(
        monkeypatch,
        live=["live-1"],
        pg_exc=RuntimeError("PG down"),
    )
    result = cr.sweep_orphan_checkpoints()

    assert result["deleted_threads"] == 0
    assert "threads" not in deleted


def test_sweep_no_orphans_is_a_noop(monkeypatch):
    deleted = _patch(monkeypatch, live=["a", "b"], pg=["a", "b"])
    result = cr.sweep_orphan_checkpoints()

    assert result["orphan_threads"] == 0
    assert result["deleted_threads"] == 0
    assert "threads" not in deleted


# ---------------------------------------------------------------------------
# 依赖契约
# ---------------------------------------------------------------------------

def test_checkpoint_tables_cover_all_three_langgraph_tables():
    """三张表必须一起删 —— 只删 checkpoints 会留下 blob / write 孤儿。"""
    assert set(cr.CHECKPOINT_TABLES) == {
        "checkpoints", "checkpoint_blobs", "checkpoint_writes",
    }


def test_delete_threads_targets_every_table(monkeypatch):
    """三张表都要删到 —— 只删 checkpoints 会留下 blob / write 孤儿。"""
    seen = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            seen.append((sql, params))

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self):
            return _FakeCursor()

    import psycopg

    monkeypatch.setattr(
        psycopg, "connect", lambda *a, **k: _FakeConn(),
    )
    monkeypatch.setattr(
        "lumen_core.config.settings", type("S", (), {"POSTGRES_URL": "x"}),
    )

    cr._delete_threads(["t1"])

    # 三条 DELETE,每张表一条,参数都是同一批 thread。
    assert len(seen) == 3
    for sql, params in seen:
        assert sql.startswith("DELETE FROM ")
        assert params == (["t1"],)
    hit_tables = {sql.split("DELETE FROM ")[1].split(" ")[0] for sql, _ in seen}
    assert hit_tables == set(cr.CHECKPOINT_TABLES)
