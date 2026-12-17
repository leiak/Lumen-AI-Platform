"""Unit tests for ``lumen_services.memory_health`` — S3 记忆健康指标。

覆盖三块:

1. 快照计算(纯函数):冲突判定 / 陈旧判定 / 三个比率;
2. Prometheus 上报;
3. OTel span 属性。

不碰 DB —— 快照是从已经读出来的常驻块 / 召回结果算的,不需要再查库。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


class _FakeBlock:
    """够用的假记忆块(只带健康判定要用的字段)。"""

    def __init__(self, *, version=1, created_at=None, block_type="recall"):
        self.version = version
        self.created_at = created_at
        self.block_type = block_type


class _FakeHit:
    """够用的假召回结果。"""

    def __init__(self, block, *, score=1.0):
        self.block = block
        self.score = score
        self.block_id = 1


class _FakeSpan:
    """记录 attribute 的假 span。"""

    def __init__(self):
        self.attributes = {}

    def set_attribute(self, key, value):
        self.attributes[key] = value


@pytest.fixture
def now():
    """固定的参照时间(避免测试随真实时间漂移)。"""
    return datetime(2026, 12, 17, 12, 0, 0)


class TestSummarizeMemoryHealth:
    """快照计算 —— 纯函数。"""

    def test_empty_snapshot_has_zero_ratios(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(core_blocks=[], hits=[])
        assert snap.core_slots == 0
        assert snap.conflict_slots == 0
        assert snap.recall_attempts == 0
        assert snap.recall_hits == 0
        assert snap.stale_hits == 0
        assert snap.hit_rate == 0.0
        assert snap.rot_ratio == 0.0
        assert snap.conflict_ratio == 0.0

    def test_counts_core_slots(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[_FakeBlock(), _FakeBlock(), _FakeBlock()], hits=[]
        )
        assert snap.core_slots == 3
        assert snap.conflict_slots == 0

    def test_counts_conflict_slots_by_version(self):
        """version >= 2 = 这个槽位被改写过。"""
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[
                _FakeBlock(version=1),
                _FakeBlock(version=2),
                _FakeBlock(version=5),
            ],
            hits=[],
        )
        assert snap.core_slots == 3
        assert snap.conflict_slots == 2

    def test_malformed_version_does_not_crash(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[_FakeBlock(version="oops")], hits=[]
        )
        assert snap.core_slots == 1
        assert snap.conflict_slots == 0

    def test_recall_attempted_controls_denominator(self):
        """没发起召回的轮次不能进分母 —— 否则拉低命中率。"""
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[], hits=[], recall_attempted=False
        )
        assert snap.recall_attempts == 0
        assert snap.hit_rate == 0.0

    def test_hit_rate_is_hits_per_request(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[],
            hits=[_FakeHit(_FakeBlock()) for _ in range(4)],
            recall_attempted=True,
        )
        assert snap.recall_attempts == 1
        assert snap.recall_hits == 4
        assert snap.hit_rate == 4.0

    def test_stale_block_is_detected(self):
        """创建时间超过阈值 = 陈旧。"""
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[],
            hits=[
                _FakeHit(
                    _FakeBlock(
                        created_at=datetime(2026, 1, 1, 0, 0, 0),
                        block_type="recall",
                    )
                )
            ],
            recall_attempted=True,
            stale_days=90,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        assert snap.stale_hits == 1
        assert snap.stale_by_type == (("recall", 1),)
        assert snap.rot_ratio == 1.0

    def test_fresh_block_is_not_stale(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[],
            hits=[
                _FakeHit(
                    _FakeBlock(created_at=datetime(2026, 12, 1, 0, 0, 0))
                )
            ],
            recall_attempted=True,
            stale_days=90,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        assert snap.stale_hits == 0
        assert snap.rot_ratio == 0.0

    def test_missing_created_at_is_not_stale(self):
        """不知道年龄就不下结论。"""
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[],
            hits=[_FakeHit(_FakeBlock(created_at=None))],
            recall_attempted=True,
            stale_days=90,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        assert snap.stale_hits == 0

    def test_stale_days_zero_disables_staleness(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[],
            hits=[
                _FakeHit(_FakeBlock(created_at=datetime(2020, 1, 1, 0, 0, 0)))
            ],
            recall_attempted=True,
            stale_days=0,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        assert snap.stale_hits == 0

    def test_stale_days_defaults_to_config(self):
        from lumen_core.config import settings
        from lumen_services.memory_health import summarize_memory_health

        old = datetime(2026, 1, 1, 0, 0, 0)
        snap = summarize_memory_health(
            core_blocks=[],
            hits=[_FakeHit(_FakeBlock(created_at=old))],
            recall_attempted=True,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        # 默认阈值 90 天 → 2026-01-01 距 2026-12-17 远超 90 天。
        assert settings.AGENT_MEMORY_STALENESS_DAYS == 90
        assert snap.stale_hits == 1

    def test_stale_by_type_groups_by_block_type(self):
        from lumen_services.memory_health import summarize_memory_health

        old = datetime(2026, 1, 1, 0, 0, 0)
        snap = summarize_memory_health(
            core_blocks=[],
            hits=[
                _FakeHit(_FakeBlock(created_at=old, block_type="recall")),
                _FakeHit(_FakeBlock(created_at=old, block_type="archival")),
                _FakeHit(_FakeBlock(created_at=old, block_type="recall")),
            ],
            recall_attempted=True,
            stale_days=90,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        assert snap.stale_hits == 3
        assert dict(snap.stale_by_type) == {"recall": 2, "archival": 1}

    def test_timezone_aware_created_at_is_normalized(self):
        """带时区的时间戳也按 UTC 算 —— 不能因此算成"未来"或"陈旧"。"""
        from lumen_services.memory_health import summarize_memory_health

        aware = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        snap = summarize_memory_health(
            core_blocks=[],
            hits=[_FakeHit(_FakeBlock(created_at=aware))],
            recall_attempted=True,
            stale_days=90,
            now=datetime(2026, 12, 17, 0, 0, 0),
        )
        assert snap.stale_hits == 1

    def test_conflict_ratio_math(self):
        from lumen_services.memory_health import summarize_memory_health

        snap = summarize_memory_health(
            core_blocks=[
                _FakeBlock(version=1),
                _FakeBlock(version=2),
                _FakeBlock(version=1),
                _FakeBlock(version=3),
            ],
            hits=[],
        )
        assert snap.conflict_ratio == 0.5


class TestObserveMemoryHealth:
    """Prometheus 上报。"""

    def test_observe_increments_recall_counters(self):
        from lumen_core.metrics import get_metric_value
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            observe_memory_health,
        )

        before_requests = get_metric_value("lumen_memory_recall_requests_total") or 0
        before_hits = get_metric_value("lumen_memory_recall_hits_total") or 0

        observe_memory_health(
            MemoryHealthSnapshot(recall_attempts=1, recall_hits=3)
        )

        after_requests = get_metric_value("lumen_memory_recall_requests_total")
        after_hits = get_metric_value("lumen_memory_recall_hits_total")
        assert after_requests == before_requests + 1
        assert after_hits == before_hits + 3

    def test_observe_increments_core_and_conflict_counters(self):
        from lumen_core.metrics import get_metric_value
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            observe_memory_health,
        )

        before_core = get_metric_value("lumen_memory_core_slots_total") or 0
        before_conflict = get_metric_value("lumen_memory_conflict_slots_total") or 0

        observe_memory_health(
            MemoryHealthSnapshot(core_slots=4, conflict_slots=2)
        )

        assert get_metric_value("lumen_memory_core_slots_total") == before_core + 4
        assert (
            get_metric_value("lumen_memory_conflict_slots_total")
            == before_conflict + 2
        )

    def test_observe_increments_stale_hits_by_type(self):
        from lumen_core.metrics import get_metric_value
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            observe_memory_health,
        )

        before = (
            get_metric_value(
                "lumen_memory_stale_hits_total", {"block_type": "recall"}
            )
            or 0
        )
        observe_memory_health(
            MemoryHealthSnapshot(
                recall_hits=2, stale_hits=2, stale_by_type=(("recall", 2),)
            )
        )
        after = get_metric_value(
            "lumen_memory_stale_hits_total", {"block_type": "recall"}
        )
        assert after == before + 2

    def test_observe_records_hit_count_histogram(self):
        from lumen_core.metrics import get_metric_value
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            observe_memory_health,
        )

        before = (
            get_metric_value("lumen_memory_recall_hit_count_count") or 0
        )
        observe_memory_health(
            MemoryHealthSnapshot(recall_attempts=1, recall_hits=2)
        )
        after = get_metric_value("lumen_memory_recall_hit_count_count")
        assert after == before + 1

    def test_observe_skips_zero_counters(self):
        """全是 0 的快照不该把计数器推上去。"""
        from lumen_core.metrics import get_metric_value
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            observe_memory_health,
        )

        before_requests = get_metric_value("lumen_memory_recall_requests_total") or 0
        before_hits = get_metric_value("lumen_memory_recall_hits_total") or 0
        before_core = get_metric_value("lumen_memory_core_slots_total") or 0

        observe_memory_health(MemoryHealthSnapshot())

        assert get_metric_value("lumen_memory_recall_requests_total") == before_requests
        assert get_metric_value("lumen_memory_recall_hits_total") == before_hits
        assert get_metric_value("lumen_memory_core_slots_total") == before_core

    def test_observe_failure_degrades(self, monkeypatch):
        """H5 fail-to-degrade:上报自己崩了不能把调用方带崩。"""
        from lumen_core import metrics as metrics_mod
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            observe_memory_health,
        )

        class _Boom:
            def inc(self, *args, **kwargs):
                raise RuntimeError("metrics exploded")

        monkeypatch.setattr(
            metrics_mod, "lumen_memory_recall_requests_total", _Boom()
        )
        observe_memory_health(
            MemoryHealthSnapshot(recall_attempts=1, recall_hits=2)
        )


class TestApplyMemoryHealthToSpan:
    """OTel span 属性。"""

    def test_span_attributes_are_set(self):
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            apply_memory_health_to_span,
        )

        span = _FakeSpan()
        apply_memory_health_to_span(
            MemoryHealthSnapshot(
                core_slots=3,
                conflict_slots=1,
                recall_attempts=1,
                recall_hits=5,
                stale_hits=2,
            ).span_attributes(),
            span,
        )
        assert span.attributes["memory.core_slots"] == 3
        assert span.attributes["memory.conflict_slots"] == 1
        assert span.attributes["memory.recall_attempts"] == 1
        assert span.attributes["memory.recall_hits"] == 5
        assert span.attributes["memory.stale_hits"] == 2
        assert span.attributes["memory.hit_rate"] == 5.0

    def test_none_span_is_noop(self):
        from lumen_services.memory_health import (
            MemoryHealthSnapshot,
            apply_memory_health_to_span,
        )

        apply_memory_health_to_span(
            MemoryHealthSnapshot(core_slots=1).span_attributes(), None
        )

    def test_empty_attributes_are_noop(self):
        from lumen_services.memory_health import apply_memory_health_to_span

        span = _FakeSpan()
        apply_memory_health_to_span({}, span)
        assert span.attributes == {}

    def test_failing_span_does_not_raise(self):
        from lumen_services.memory_health import apply_memory_health_to_span

        class _BoomSpan:
            def set_attribute(self, key, value):
                raise RuntimeError("span exploded")

        apply_memory_health_to_span({"memory.core_slots": 1}, _BoomSpan())


class TestSnapshotSerialization:
    """快照的两种序列化形态。"""

    def test_to_dict_is_json_safe(self):
        from lumen_services.memory_health import MemoryHealthSnapshot

        payload = MemoryHealthSnapshot(
            core_slots=2, conflict_slots=1, recall_attempts=1, recall_hits=3
        ).to_dict()
        assert payload["core_slots"] == 2
        assert payload["conflict_slots"] == 1
        assert payload["hit_rate"] == 3.0
        assert payload["conflict_ratio"] == 0.5
        assert isinstance(payload["stale_by_type"], dict)

    def test_span_attributes_are_flat(self):
        from lumen_services.memory_health import MemoryHealthSnapshot

        attrs = MemoryHealthSnapshot().span_attributes()
        assert all(isinstance(k, str) for k in attrs)
        assert all(isinstance(v, (int, float)) for v in attrs.values())
