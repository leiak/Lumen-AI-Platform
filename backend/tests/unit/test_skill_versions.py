"""Tests for skill versioning (P2-4).

覆盖课程(phase 14 lesson 10 —— Voyager / 技能库)对版本化的硬要求:

- **版本号语义** —— 解析 / 比较 / 推进(patch / minor / major);
- **历史快照 append-only** —— 每次内容变更留一行,历史只增不删;
- **回滚不删历史** —— 回滚写成**新版本**,正文取自旧版本;
- **幂等补基线** —— 老技能第一次被改时补一张基线快照,补两次也只一张。

版本号是**纯函数**,不碰 DB —— 这部分跑得快,是最该守住的地基。
"""

from __future__ import annotations

import uuid

import pytest

from lumen_services.skill_versions import (
    DEFAULT_VERSION,
    SkillVersionNotFound,
    advance_skill_version,
    bump_version,
    compare_versions,
    format_version,
    get_version_row,
    is_version_compatible,
    list_versions,
    normalize_version,
    parse_version,
    rollback_skill,
    snapshot_skill_version,
)


# ---------------------------------------------------------------------------
# 纯函数:版本号
# ---------------------------------------------------------------------------


class TestVersionParsing:
    def test_三段版本(self):
        assert parse_version("1.2.3") == (1, 2, 3)

    def test_两段版本补零(self):
        assert parse_version("1.2") == (1, 2, 0)

    def test_单段版本补零(self):
        assert parse_version("2") == (2, 0, 0)

    def test_带v前缀(self):
        assert parse_version("v1.2.3") == (1, 2, 3)

    def test_空值当零(self):
        assert parse_version(None) == (0, 0, 0)
        assert parse_version("") == (0, 0, 0)

    def test_非法格式不炸(self):
        # 历史数据里可能躺着奇形怪状的版本号,读路径不该被它炸掉
        assert parse_version("not-a-version") == (0, 0, 0)

    def test_前后空白容忍(self):
        assert parse_version("  1.2.3  ") == (1, 2, 3)

    def test_格式化回环(self):
        assert format_version((1, 2, 3)) == "1.2.3"

    def test_规整(self):
        assert normalize_version("v1.2") == "1.2.0"
        assert normalize_version(None) == "0.0.0"


class TestVersionCompare:
    def test_小于(self):
        assert compare_versions("1.0.0", "1.0.1") == -1

    def test_大于(self):
        assert compare_versions("1.1.0", "1.0.9") == 1

    def test_相等(self):
        assert compare_versions("1.0.0", "1.0.0") == 0

    def test_跨段比较(self):
        assert compare_versions("1.9.0", "2.0.0") == -1
        assert compare_versions("2.0.0", "1.9.9") == 1


class TestVersionBump:
    def test_patch(self):
        assert bump_version("1.2.3") == "1.2.4"

    def test_minor_清零_patch(self):
        assert bump_version("1.2.3", "minor") == "1.3.0"

    def test_major_清零后两段(self):
        assert bump_version("1.2.3", "major") == "2.0.0"

    def test_空版本从零起(self):
        assert bump_version(None) == "0.0.1"


class TestVersionCompatibility:
    def test_空规格任意兼容(self):
        assert is_version_compatible(None, "1.2.3") is True
        assert is_version_compatible("*", "1.2.3") is True

    def test_精确匹配(self):
        assert is_version_compatible("1.2.3", "1.2.3") is True
        assert is_version_compatible("1.2.3", "1.2.4") is False

    def test_caret_同主版本(self):
        assert is_version_compatible("^1.2.0", "1.5.0") is True
        assert is_version_compatible("^1.2.0", "2.0.0") is False
        assert is_version_compatible("^1.2.0", "1.1.0") is False

    def test_tilde_同次版本(self):
        assert is_version_compatible("~1.2.0", "1.2.9") is True
        assert is_version_compatible("~1.2.0", "1.3.0") is False

    def test_gte(self):
        assert is_version_compatible(">=1.0.0", "1.0.0") is True
        assert is_version_compatible(">=1.0.0", "0.9.9") is False

    def test_x_wildcard(self):
        assert is_version_compatible("1.x", "1.9.9") is True
        assert is_version_compatible("1.x", "2.0.0") is False


# ---------------------------------------------------------------------------
# 数据库:快照 / 推进 / 回滚
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _ensure_tables():
    """建表 —— 幂等。"""
    from lumen_core.database import ensure_skill_versions_table

    ensure_skill_versions_table()


@pytest.fixture
def db():
    """数据库会话(dev DB)。"""
    from lumen_core.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def skill(db):
    """建一个测试技能,结束清掉。"""
    from lumen_models.skill import Skill
    from lumen_models.skill_dependency import SkillDependency
    from lumen_models.skill_version import SkillVersion

    suffix = uuid.uuid4().hex[:8]
    row = Skill(
        name=f"ver-test-{suffix}",
        description="v1 正文",
        category="test",
        content="第一版内容",
        type="prompt",
        is_builtin=False,
        is_active=True,
        version=DEFAULT_VERSION,
    )
    db.add(row)
    db.flush()
    skill_id = row.id
    yield row
    db.query(SkillVersion).filter(SkillVersion.skill_id == skill_id).delete(
        synchronize_session=False
    )
    db.query(SkillDependency).filter(SkillDependency.skill_id == skill_id).delete(
        synchronize_session=False
    )
    db.query(SkillDependency).filter(
        SkillDependency.depends_on_skill_id == skill_id
    ).delete(synchronize_session=False)
    db.query(Skill).filter(Skill.id == skill_id).delete(synchronize_session=False)
    db.commit()


class TestSnapshot:
    def test_快照写入历史表(self, db, skill):
        version = snapshot_skill_version(db, skill, change_note="首次快照")
        assert version == DEFAULT_VERSION
        row = get_version_row(db, skill.id, DEFAULT_VERSION)
        assert row is not None
        assert row.content == "第一版内容"
        assert row.change_note == "首次快照"

    def test_同版本重复快照幂等(self, db, skill):
        first = snapshot_skill_version(db, skill, change_note="a")
        second = snapshot_skill_version(db, skill, change_note="b")
        assert first == DEFAULT_VERSION
        # 第二次是 no-op —— 返回 None,不写第二行
        assert second is None
        rows = list_versions(db, skill.id)
        assert len(rows) == 1

    def test_推进版本号并记新内容(self, db, skill):
        snapshot_skill_version(db, skill, change_note="旧版")
        skill.content = "第二版内容"
        new_version = advance_skill_version(db, skill, change_note="改内容")
        assert new_version == "1.0.1"
        assert skill.version == "1.0.1"
        row = get_version_row(db, skill.id, "1.0.1")
        assert row is not None
        assert row.content == "第二版内容"

    def test_历史表只增不删(self, db, skill):
        snapshot_skill_version(db, skill, change_note="v1")
        skill.content = "第二版内容"
        advance_skill_version(db, skill, change_note="v2")
        skill.content = "第三版内容"
        advance_skill_version(db, skill, change_note="v3")
        versions = [row.version for row in list_versions(db, skill.id)]
        assert set(versions) == {"1.0.0", "1.0.1", "1.0.2"}
        # 旧版正文还在
        old = get_version_row(db, skill.id, "1.0.0")
        assert old is not None and old.content == "第一版内容"


class TestRollback:
    def test_回滚写成新版本(self, db, skill):
        snapshot_skill_version(db, skill, change_note="v1")
        skill.content = "第二版内容"
        advance_skill_version(db, skill, change_note="v2")

        new_version = rollback_skill(db, skill, "1.0.0", note="退回第一版")

        assert new_version == "1.0.2"
        assert skill.content == "第一版内容"
        assert skill.version == "1.0.2"

    def test_回滚不删历史(self, db, skill):
        snapshot_skill_version(db, skill, change_note="v1")
        skill.content = "第二版内容"
        advance_skill_version(db, skill, change_note="v2")
        rollback_skill(db, skill, "1.0.0")

        versions = {row.version for row in list_versions(db, skill.id)}
        assert {"1.0.0", "1.0.1", "1.0.2"} <= versions
        # 第二版正文仍然查得到
        second = get_version_row(db, skill.id, "1.0.1")
        assert second is not None and second.content == "第二版内容"

    def test_回滚不存在的版本报错(self, db, skill):
        with pytest.raises(SkillVersionNotFound):
            rollback_skill(db, skill, "9.9.9")
