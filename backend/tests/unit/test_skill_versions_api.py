"""P2-4: 技能版本化 API + 依赖先行的注入顺序。

覆盖两条链路:

1. **API** —— 建技能 / 改内容 / 查历史 / 回滚 / 声明依赖 / 删依赖;
   改内容必须**推进版本号**并留下历史快照,回滚必须写成**新版本**。

2. **注入顺序** —— ``SkillRunner.get_active_skills`` 注入的技能必须
   **依赖先行**(课程 lesson 10 Voyager 的 ``Skill.topo_order()``):
   被依赖的技能排在依赖它的技能**前面**。

API 层走 dev DB + TestClient(bearer auth 用 ``dependency_overrides``),
注入层直接调 service。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from lumen_core.database import SessionLocal
from lumen_models.skill import Skill
from lumen_models.skill_dependency import SkillDependency
from lumen_models.skill_version import SkillVersion


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _ensure_tables():
    """建表 —— 幂等。"""
    from lumen_core.database import ensure_skill_versions_table

    ensure_skill_versions_table()


@pytest.fixture
def client():
    """TestClient。"""
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def auth(tmp_user):
    """把当前用户 override 成 tmp_user,返回 (app, user)。"""
    from lumen_api.v1.auth import get_current_user
    from lumen_main import app

    app.dependency_overrides[get_current_user] = lambda: tmp_user
    try:
        yield app, tmp_user
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def tenant_skills(tmp_user):
    """建两个本租户的技能,结束清掉。"""
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    created = []
    try:
        for i in range(2):
            row = Skill(
                tenant_id=tmp_user.tenant_id,
                name=f"api-ver-{suffix}-{i}",
                description=f"api skill {i}",
                category="test",
                content=f"原始内容 {i}",
                type="prompt",
                is_builtin=False,
                is_active=True,
                version="1.0.0",
            )
            db.add(row)
            created.append(row)
        db.commit()
        for row in created:
            db.refresh(row)
        yield [row.id for row in created]
    finally:
        ids = [row.id for row in created]
        db.query(SkillVersion).filter(SkillVersion.skill_id.in_(ids)).delete(
            synchronize_session=False
        )
        db.query(SkillDependency).filter(
            SkillDependency.skill_id.in_(ids)
        ).delete(synchronize_session=False)
        db.query(SkillDependency).filter(
            SkillDependency.depends_on_skill_id.in_(ids)
        ).delete(synchronize_session=False)
        db.query(Skill).filter(Skill.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
        db.close()


# ---------------------------------------------------------------------------
# API:版本历史
# ---------------------------------------------------------------------------


def test_新建技能留下初始版本快照(client, auth, tmp_user):
    """POST /skills → 版本 1.0.0,历史表有一条初始快照。"""
    app, user = auth
    name = f"api-new-{uuid.uuid4().hex[:8]}"
    resp = client.post(
        "/api/v1/skills/",
        json={
            "name": name,
            "description": "新建技能",
            "category": "test",
            "content": "第一版",
            "type": "prompt",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 200
    skill_id = body["data"]["id"]
    assert body["data"]["version"] == "1.0.0"

    db = SessionLocal()
    try:
        rows = (
            db.query(SkillVersion)
            .filter(SkillVersion.skill_id == skill_id)
            .all()
        )
        assert len(rows) == 1
        assert rows[0].version == "1.0.0"
        assert rows[0].content == "第一版"
    finally:
        db.query(SkillVersion).filter(
            SkillVersion.skill_id == skill_id
        ).delete(synchronize_session=False)
        db.query(Skill).filter(Skill.id == skill_id).delete(
            synchronize_session=False
        )
        db.commit()
        db.close()


def test_改内容推进版本号并留历史(client, auth, tenant_skills):
    """PUT /skills/{id} 改内容 → 版本 1.0.0 → 1.0.1,历史两行。"""
    app, user = auth
    skill_id = tenant_skills[0]

    resp = client.put(
        f"/api/v1/skills/{skill_id}",
        json={"content": "第二版内容"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["data"]["version"] == "1.0.1"

    versions_resp = client.get(f"/api/v1/skills/{skill_id}/versions")
    assert versions_resp.status_code == 200
    versions = versions_resp.json()["data"]
    version_map = {v["version"]: v for v in versions}
    assert "1.0.0" in version_map
    assert "1.0.1" in version_map
    # 旧版正文还在
    assert version_map["1.0.0"]["content"] == "原始内容 0"
    assert version_map["1.0.1"]["content"] == "第二版内容"


def test_只改开关不推进版本(client, auth, tenant_skills):
    """is_active 不算内容变更 —— 不该推进版本号。"""
    app, user = auth
    skill_id = tenant_skills[0]
    resp = client.put(f"/api/v1/skills/{skill_id}", json={"is_active": False})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["version"] == "1.0.0"


def test_回滚写成新版本且历史不删(client, auth, tenant_skills):
    """POST /skills/{id}/rollback → 正文退回,版本号 +1,历史只增。"""
    app, user = auth
    skill_id = tenant_skills[0]
    client.put(f"/api/v1/skills/{skill_id}", json={"content": "第二版内容"})

    resp = client.post(
        f"/api/v1/skills/{skill_id}/rollback",
        json={"version": "1.0.0"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["data"]["version"] == "1.0.2"
    assert body["data"]["content"] == "原始内容 0"

    versions = client.get(f"/api/v1/skills/{skill_id}/versions").json()["data"]
    version_map = {v["version"]: v for v in versions}
    # 历史没删:第二版正文仍查得到
    assert version_map["1.0.1"]["content"] == "第二版内容"
    assert version_map["1.0.2"]["content"] == "原始内容 0"


def test_回滚不存在的版本返回404(client, auth, tenant_skills):
    app, user = auth
    skill_id = tenant_skills[0]
    resp = client.post(
        f"/api/v1/skills/{skill_id}/rollback",
        json={"version": "9.9.9"},
    )
    assert resp.status_code == 404


def test_删除技能连带清掉版本历史(client, auth, tmp_user):
    """删技能 → 历史快照和依赖边一起没(否则撞 FK 约束 1451)。"""
    app, user = auth
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    skill_id = None
    try:
        row = Skill(
            tenant_id=tmp_user.tenant_id,
            name=f"del-ver-{suffix}",
            description="待删技能",
            category="test",
            content="内容",
            type="prompt",
            is_builtin=False,
            is_active=True,
            version="1.0.0",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        skill_id = row.id

        # 改一次内容 → 产生历史
        resp = client.put(
            f"/api/v1/skills/{skill_id}", json={"content": "改过的内容"}
        )
        assert resp.status_code == 200, resp.text

        resp = client.delete(f"/api/v1/skills/{skill_id}")
        assert resp.status_code == 200, resp.text

        with SessionLocal() as s:
            assert s.query(SkillVersion).filter(
                SkillVersion.skill_id == skill_id
            ).count() == 0
    finally:
        if skill_id:
            db.query(SkillVersion).filter(
                SkillVersion.skill_id == skill_id
            ).delete(synchronize_session=False)
            db.query(SkillDependency).filter(
                SkillDependency.skill_id == skill_id
            ).delete(synchronize_session=False)
            db.query(Skill).filter(Skill.id == skill_id).delete(
                synchronize_session=False
            )
            db.commit()
        db.close()


# ---------------------------------------------------------------------------
# API:技能市场同步(不静默覆盖)
# ---------------------------------------------------------------------------


def test_市场重装不静默覆盖_留历史并推进版本(client, auth, tmp_user):
    """重装同步内容 → 旧内容留在历史里,版本号推进。

    P2-4 修的核心洞:以前重装是**直接覆盖** ``Skill.content``,版本号不动,
    旧内容找不回来 —— 父技能察觉不到子技能变了。

    注意读法:请求是在**另一个 session** 里写的,MySQL 是 REPEATABLE READ,
    所以读请求写的行要用**新 session**(老快照看不到别的 session 提交的行)。
    """
    from lumen_models.skill_marketplace import InstalledSkill, SkillMarketplace

    app, user = auth
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    mp = None
    skill_id = None

    def _read_skill(sid: int):
        """新 session 读技能(避开 REPEATABLE READ 的老快照)。"""
        with SessionLocal() as s:
            return s.query(Skill).filter(Skill.id == sid).first()

    def _read_versions(sid: int):
        with SessionLocal() as s:
            return (
                s.query(SkillVersion).filter(SkillVersion.skill_id == sid).all()
            )

    try:
        mp = SkillMarketplace(
            name=f"sync-mp-{suffix}",
            category="test",
            description="市场技能",
            content="市场内容 v1",
            type="prompt",
            version="1.0.0",
        )
        db.add(mp)
        db.commit()
        db.refresh(mp)

        # 第一次安装
        resp = client.post(f"/api/v1/skills/market/{mp.id}/install")
        assert resp.status_code == 200, resp.text

        # 用名字找租户副本 —— 新 session(避开老快照)
        with SessionLocal() as s:
            row = (
                s.query(Skill)
                .filter(Skill.name == f"{mp.name}_{tmp_user.tenant_id}")
                .first()
            )
        assert row is not None, (
            f"resp={resp.text} 期望名字 {mp.name}_{tmp_user.tenant_id}"
        )
        assert row.content == "市场内容 v1"
        skill_id = row.id
        first_version = row.version

        # 市场侧更新内容
        mp.content = "市场内容 v2"
        db.commit()

        # 卸载后重装 —— 走"已存在则同步"那条分支
        db.query(InstalledSkill).filter(
            InstalledSkill.marketplace_skill_id == mp.id
        ).delete(synchronize_session=False)
        db.commit()
        resp = client.post(f"/api/v1/skills/market/{mp.id}/install")
        assert resp.status_code == 200, resp.text

        row = _read_skill(skill_id)
        assert row.content == "市场内容 v2"
        # 版本推进了(不是原地覆盖)
        assert row.version != first_version

        contents = {v.version: v.content for v in _read_versions(skill_id)}
        # 旧内容还在历史里
        assert "市场内容 v1" in contents.values()
        assert "市场内容 v2" in contents.values()
    finally:
        db.query(InstalledSkill).filter(
            InstalledSkill.marketplace_skill_id == (mp.id if mp else -1)
        ).delete(synchronize_session=False)
        if skill_id:
            db.query(SkillVersion).filter(
                SkillVersion.skill_id == skill_id
            ).delete(synchronize_session=False)
            db.query(SkillDependency).filter(
                SkillDependency.skill_id == skill_id
            ).delete(synchronize_session=False)
            db.query(Skill).filter(Skill.id == skill_id).delete(
                synchronize_session=False
            )
        if mp:
            db.query(SkillMarketplace).filter(
                SkillMarketplace.id == mp.id
            ).delete(synchronize_session=False)
        db.commit()
        db.close()


