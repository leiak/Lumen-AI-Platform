from datetime import timedelta
import re

import pytest
from sqlalchemy import select


def test_range_to_window_1h():
    from lumen_services.aggregate_service import AggregateService
    assert AggregateService.range_to_window("1h") == timedelta(hours=1)


def test_range_to_window_24h():
    from lumen_services.aggregate_service import AggregateService
    assert AggregateService.range_to_window("24h") == timedelta(hours=24)


def test_range_to_window_7d():
    from lumen_services.aggregate_service import AggregateService
    assert AggregateService.range_to_window("7d") == timedelta(days=7)


def test_range_to_window_30d():
    from lumen_services.aggregate_service import AggregateService
    assert AggregateService.range_to_window("30d") == timedelta(days=30)


def test_range_to_window_invalid_raises():
    from lumen_services.aggregate_service import AggregateService
    with pytest.raises(ValueError):
        AggregateService.range_to_window("99h")


def test_aggregate_service_can_be_constructed():
    from lumen_services.aggregate_service import AggregateService
    svc = AggregateService(db=None)
    assert svc is not None


def test_overview_empty_db_returns_zeros(monkeypatch):
    from lumen_services.aggregate_service import AggregateService
    from datetime import datetime, timedelta
    fake_db = _FakeDB(counts={}, rows=[])
    svc = AggregateService(db=fake_db)
    out = svc.overview(timedelta(hours=24))
    assert out["total_tenants"] == 0
    assert out["active_tenants"] == 0
    assert out["total_agents"] == 0
    assert out["ai_calls"] == 0
    assert out["ai_errors"] == 0
    assert out["ai_error_rate"] == 0.0
    assert out["top_tenants"] == []
    # 数据源必须是 llm_call_logs —— 之前错写成 audit_logs,大屏 AI 调用恒 0
    assert "llm_call_logs" in out["data_source_note"]


def test_knowledge_summary_empty_db(monkeypatch):
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta
    fake_db = _FakeDB(counts={}, rows=[])
    svc = AggregateService(db=fake_db)
    out = svc.knowledge_summary(timedelta(hours=24))
    assert out["total_kbs"] == 0
    assert out["total_documents"] == 0
    assert out["total_chunks"] == 0
    assert out["parse_failed"] == 0
    assert out["by_status"] == []


def test_ai_calls_series_empty_db():
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta
    fake_db = _FakeDB(counts={}, rows=[])
    svc = AggregateService(db=fake_db)
    out = svc.ai_calls_series(timedelta(hours=24), "hour")
    assert out["series"] == []
    assert out["by_model"] == []


def test_workflow_summary_empty_db():
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta
    fake_db = _FakeDB(counts={}, rows=[])
    svc = AggregateService(db=fake_db)
    out = svc.workflow_summary(timedelta(hours=24))
    assert out["total_workflows"] == 0
    assert out["total_runs"] == 0
    assert out["success"] == 0
    assert out["failed"] == 0
    assert out["cancelled"] == 0
    assert out["by_node_type"] == []


def test_tenant_user_growth_empty_db():
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta
    fake_db = _FakeDB(counts={}, rows=[])
    svc = AggregateService(db=fake_db)
    out = svc.tenant_user_growth(timedelta(hours=24))
    assert out["tenant_growth"] == []
    assert out["user_growth"] == []
    assert out["top_active_tenants"] == []


def test_tenant_user_growth_top_tenants_messages_count():
    """2.1 C.9: top_active_tenants 的 messages 应该真算,不是 None。

    场景:3 个租户,t1 audit 调用 5 次 + messages 12 条,t2 audit 3 次 +
    messages 0 条,t3 audit 1 次 + messages 4 条。验证每个 tenant 的 messages
    字段跟 messages 表聚合结果对齐;audit 调用为 0 / messages 为 0 都不
    该是 None。
    """
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta

    # tenant_user_growth 内部按顺序调 4 个 query:
    #   1. Tenant.count() — 触发 tenant_growth 时间序列
    #   2. User.count()   — 触发 user_growth 时间序列
    #   3. AuditLog group_by tenant_id top 5 — top_active_tenants 的 calls
    #   4. Conversation JOIN Message group_by tenant_id — 真算 messages
    fake_db = _DispatchFakeDB([
        _FakeQuery(rows=[], count=1),                       # Tenant.count() = 1
        _FakeQuery(rows=[], count=1),                       # User.count() = 1
        _FakeQuery(rows=[(1, 5), (2, 3), (3, 1)]),          # audit top rows
        _FakeQuery(rows=[(1, 12), (3, 4)]),                 # msg_rows per tenant
    ])
    svc = AggregateService(db=fake_db)
    out = svc.tenant_user_growth(timedelta(hours=24))

    assert out["top_active_tenants"] == [
        {"tenant_id": 1, "calls": 5, "messages": 12},
        {"tenant_id": 2, "calls": 3, "messages": 0},  # t2 没 messages,但仍是 0 不是 None
        {"tenant_id": 3, "calls": 1, "messages": 4},
    ]


def test_tenant_user_growth_messages_zero_is_zero_not_none():
    """2.1 C.9 关键 regression:即使 messages 数为 0,也该返 int 0 而不是 None。
    前端 dashboard 之前一直显示 null,这个 case 锁死修复语义。
    """
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta

    fake_db = _DispatchFakeDB([
        _FakeQuery(rows=[], count=1),     # Tenant.count() = 1
        _FakeQuery(rows=[], count=1),     # User.count() = 1
        _FakeQuery(rows=[(1, 1)]),        # audit: 1 个 tenant, 1 次调用
        _FakeQuery(rows=[]),              # messages: 没有任何 tenant 有消息
    ])
    svc = AggregateService(db=fake_db)
    out = svc.tenant_user_growth(timedelta(hours=24))

    assert len(out["top_active_tenants"]) == 1
    assert out["top_active_tenants"][0] == {"tenant_id": 1, "calls": 1, "messages": 0}


# ---- 2026-12-28:AI 调用统计口径回归锁(大屏验收时发现的真缺陷) ----
def test_overview_ai_calls_are_counted_from_llm_call_logs():
    """AI 调用数必须来自 llm_call_logs,不能查 audit_logs。

    背景:``AggregateService.overview`` 之前查 ``audit_logs`` 的
    ``resource_type IN ('llm_call','chat')`` —— 但项目从来不往 audit_logs
    写这两种 resource_type(实测只有 'external_app'),LLM 调用流水全在
    ``llm_call_logs``。结果大屏「AI 调用 (24h)」恒为 0、趋势图恒空,
    用户会误判成平台从没调过模型。

    断言用**行为**而不是实现细节:fake 给 audit_logs 配了一个更大的数
    (999),一旦实现回退到 audit_logs,ai_calls 就不会是 7。
    """
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta

    fake_db = _SqlAwareFakeDB(
        counts={"audit_logs": 999},
        count_queues={"llm_call_logs": [7, 2]},   # ai_calls / ai_errors
        by_table_rows={
            "llm_call_logs": [[(1, 5), (2, 2)]],   # top_tenants
            "audit_logs": [[(99, 999)]],
        },
    )
    svc = AggregateService(db=fake_db)
    out = svc.overview(timedelta(hours=24))

    assert out["ai_calls"] == 7
    assert out["ai_errors"] == 2
    assert out["ai_error_rate"] == round(2 / 7, 4)
    assert out["top_tenants"] == [
        {"tenant_id": 1, "ai_calls": 5},
        {"tenant_id": 2, "ai_calls": 2},
    ]


def test_ai_calls_series_groups_by_llm_call_log_model_name():
    """趋势与「按模型拆分」也必须来自 llm_call_logs。

    之前 by_model 是从 ``audit_logs.details`` JSON 里抽 ``$.model`` ——
    那张表里压根没有 LLM 记录,这个拆分恒为空。
    """
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta

    fake_db = _SqlAwareFakeDB(
        by_table_rows={
            "llm_call_logs": [
                [("2026-12-27 10:00:00", 5, 1, 120)],   # series
                [("qwen2.5:0.5b", 5, 1, 120)],           # by_model
            ],
            "audit_logs": [
                [("2026-12-27 09:00:00", 999, 0, 0)],    # 错误实现会拿这组
                [("wrong-model", 999, 0, 0)],
            ],
        },
    )
    svc = AggregateService(db=fake_db)
    out = svc.ai_calls_series(timedelta(hours=24), "hour")

    assert out["series"] == [
        {
            "ts": "2026-12-27 10:00:00",
            "calls": 5,
            "errors": 1,
            "avg_latency_ms": 120,
            "p95_latency_ms": None,
        }
    ]
    assert out["by_model"] == [
        {"model": "qwen2.5:0.5b", "calls": 5, "errors": 1, "avg_latency_ms": 120}
    ]


def test_tenant_user_growth_top_tenants_uses_llm_call_logs():
    """「Top 活跃租户」的 calls 口径 = AI 调用,必须跟 overview 一致。"""
    from lumen_services.aggregate_service import AggregateService
    from datetime import timedelta

    fake_db = _SqlAwareFakeDB(
        by_table_rows={
            "llm_call_logs": [[(1, 5), (2, 3)]],   # top_tenants
            "audit_logs": [[(99, 999)]],
            "messages": [[(1, 12)]],               # messages per tenant
        },
    )
    svc = AggregateService(db=fake_db)
    out = svc.tenant_user_growth(timedelta(hours=24))

    assert out["top_active_tenants"] == [
        {"tenant_id": 1, "calls": 5, "messages": 12},
        {"tenant_id": 2, "calls": 3, "messages": 0},
    ]


# ---- helpers ----
class _FakeQuery:
    def __init__(self, rows=None, count=0, rows_resolver=None, count_resolver=None, join_hook=None):
        self._rows = rows or []
        self._count = count
        self._rows_resolver = rows_resolver
        self._count_resolver = count_resolver
        self._join_hook = join_hook

    def filter(self, *a, **k): return self
    def join(self, *a, **k):
        if self._join_hook is not None:
            self._join_hook(*a)
        return self
    def group_by(self, *a): return self
    def order_by(self, *a): return self
    def limit(self, *a): return self
    def all(self):
        if self._rows_resolver is not None:
            return self._rows_resolver()
        return self._rows
    def count(self):
        if self._count_resolver is not None:
            return self._count_resolver()
        return self._count
    def scalar(self): return None


class _FakeDB:
    def __init__(self, counts=None, rows=None):
        self._counts = counts or {}
        self._rows = rows or []

    def query(self, *args):
        key = getattr(args[0], "__name__", str(args[0])) if args else "Unknown"
        return _FakeQuery(rows=self._rows, count=self._counts.get(key, 0))


class _DispatchFakeDB(_FakeDB):
    """按调用顺序返回不同 row set 的 fake,支持多 query 串行的测试场景。

    比如 ``tenant_user_growth`` 会发两个 query:
      1. audit_logs top
      2. Conversation JOIN Message messages per tenant

    普通的 _FakeDB 不区分 query,会返相同的 rows,只能验 happy path 不能验
    两条 query 各自的语义。本 fake 维护一个 pop 队列,每次 ``query()`` 消耗
    一个 row set;队列空时返空(跟没数据时一样)。
    """

    def __init__(self, queue):
        super().__init__(counts={}, rows=[])
        self._queue = list(queue)

    def query(self, *args):
        if not self._queue:
            return _FakeQuery(rows=[])
        item = self._queue.pop(0)
        if isinstance(item, _FakeQuery):
            return item
        # 兼容纯 row 列表的旧用法
        return _FakeQuery(rows=item)


def _tables_for(args) -> list[str]:
    """从 query() 的参数里抠出涉及的 ORM 表名。

    为什么不能用字符串匹配:``str(LLMCallLog)`` 渲染成
    ``<class 'lumen_models.llm_call_log.LLMCallLog'>`` —— **不含表名**;
    只有部分表达式(如 ``func.date_format(LLMCallLog.created_at, ...)``)
    才会渲染出 ``llm_call_logs``。所以只能把表达式编译成 SQL 再看 FROM /
    列限定符。

    支持三种传参形态:
      - ``query(Model)``            → Model.__table__.name
      - ``query(Model.col)``        → 编译出的 SQL 里的 ``表名.列名``
      - ``query(func(Model.col))``  → 同上
    """
    names: list[str] = []
    for arg in args:
        if isinstance(arg, type):
            table = getattr(arg, "__table__", None)
            if table is not None:
                names.append(table.name)
            continue
        try:
            stmt = select(arg)
            sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        except Exception:  # noqa: BLE001 —— 合成表达式编不出来就跳过
            continue
        names.extend(re.findall(r"\b(\w+)\s*\.\s*\w+", sql))
    # 去重保序
    seen: set[str] = set()
    return [n for n in names if not (n in seen or seen.add(n))]


class _SqlAwareFakeDB:
    """按「查询打到哪张表」分发 rows / count 的 fake。

    用途:验证聚合查询**查的是哪张表**。两张表的返回值分开配,实现一旦
    查错表,断言立刻炸。

    - ``by_table_rows``: ``{表名: [rowset, ...]}`` —— 同一张表被多次
      查询时,按出现顺序消费(每次 ``.all()`` 才消费一个);
    - ``fallback_rows``: 未命中表名时按调用顺序消费的 rowset;
    - ``counts`` / ``count_queues``: 同上,按表名分发 count 值;
      ``count_queues`` 用于「同一张表连续多次 count,每次值不同」。
    """

    def __init__(self, by_table_rows=None, fallback_rows=None, counts=None, count_queues=None):
        self._by_table_rows = {k: list(v) for k, v in (by_table_rows or {}).items()}
        self._fallback_rows = list(fallback_rows or [])
        self._counts = dict(counts or {})
        self._count_queues = {k: list(v) for k, v in (count_queues or {}).items()}
        self.queried_sql: list[str] = []
        self.queried_tables: list[str] = []
        # 当前这条 query 的上下文(join 目标表要在 .all() 时才算进去)
        self._pending_args: tuple = ()
        self._pending_join_tables: list[str] = []

    def query(self, *args):
        self._pending_args = args
        self._pending_join_tables = []
        self.queried_sql.append(" ".join(str(a) for a in args))

        def _join_hook(*join_args):
            # join(Model, ...) —— 把被 join 的表也计入本条 query 的表集合
            for arg in join_args:
                if isinstance(arg, type):
                    table = getattr(arg, "__table__", None)
                    if table is not None:
                        self._pending_join_tables.append(table.name)

        def _tables_now() -> list[str]:
            tables = _tables_for(self._pending_args) + self._pending_join_tables
            self.queried_tables.extend(tables)
            return tables

        # rows 在 .all() 时才消费 —— 同一个 query 可能只调 count() 不调 .all()
        def _rows_resolver():
            tables = _tables_now()
            table = next((t for t in self._by_table_rows if t in tables), None)
            row_sets = self._by_table_rows.get(table, []) if table else self._fallback_rows
            if not row_sets:
                return []
            return row_sets.pop(0)

        def _count_resolver():
            tables = _tables_now()
            for t, queue in self._count_queues.items():
                if t in tables:
                    return queue.pop(0) if queue else 0
            for t, value in self._counts.items():
                if t in tables:
                    return value
            return 0

        return _FakeQuery(
            rows_resolver=_rows_resolver,
            count_resolver=_count_resolver,
            join_hook=_join_hook,
        )
