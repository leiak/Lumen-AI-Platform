"""P2-4: 技能依赖边 API + 依赖先行的注入顺序。

覆盖两条链路:

1. **依赖边 API** —— 声明依赖 / 删依赖 / 查陈旧钉子 / 显式重钉;
   声明必须**钉住**前置技能当时的版本(课程 lesson 10:父技能钉在 v1
   不会神奇地升到 v3),成环必须**拒绝**(409)。

2. **注入顺序** —— ``SkillRunner.get_active_skills`` 注入的技能必须
   **依赖先行**(课程 lesson 10 Voyager 的 ``Skill.topo_order()``):
   被依赖的技能排在依赖它的技能**前面**。

API 层走 dev DB + TestClient(bearer auth 用 ``dependency_overrides``),
注入层直接调 service。

注意读法:请求是在**另一个 session** 里写的,MySQL 是 REPEATABLE READ,
所以读请求写的行要用**新 session**(老快照看不到别的 session 提交的行)。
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
    from lumen_core.database import (
        ensure_skill_dependencies_table,
        ensure_skill_versions_table,
    )

    ensure_skill_versions_table()
    ensure_skill_dependencies_table()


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
                name=f"api-dep-{suffix}-{i}",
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
# API:依赖边
# ---------------------------------------------------------------------------


def test_声明依赖钉住版本(client, auth, tenant_skills):
    app, user = auth
    parent, child = tenant_skills

    resp = client.post(
        f"/api/v1/skills/{parent}/dependencies",
        json={"depends_on_skill_id": child},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["data"]["depends_on_skill_id"] == child
    assert body["data"]["pinned_version"] == "1.0.0"
    assert body["data"]["stale"] is False

    listing = client.get(f"/api/v1/skills/{parent}/dependencies")
    assert listing.status_code == 200
    assert len(listing.json()["data"]) == 1


def test_声明成环依赖返回409(client, auth, tenant_skills):
    app, user = auth
    a, b = tenant_skills
    assert client.post(
        f"/api/v1/skills/{a}/dependencies", json={"depends_on_skill_id": b}
    ).status_code == 200
    # b 依赖 a 会成环
    resp = client.post(
        f"/api/v1/skills/{b}/dependencies", json={"depends_on_skill_id": a}
    )
    assert resp.status_code == 409


def test_删除依赖(client, auth, tenant_skills):
    app, user = auth
    parent, child = tenant_skills
    client.post(
        f"/api/v1/skills/{parent}/dependencies",
        json={"depends_on_skill_id": child},
    )
    resp = client.delete(
        f"/api/v1/skills/{parent}/dependencies/{child}"
    )
    assert resp.status_code == 200, resp.text
    listing = client.get(f"/api/v1/skills/{parent}/dependencies")
    assert listing.json()["data"] == []


def test_改依赖边后钉子变陈旧(client, auth, tenant_skills):
    """子技能升版 → 父技能的钉子陈旧(但不自动重钉)。"""
    app, user = auth
    parent, child = tenant_skills
    client.post(
        f"/api/v1/skills/{parent}/dependencies",
        json={"depends_on_skill_id": child},
    )

    db = SessionLocal()
    try:
        row = db.query(Skill).filter(Skill.id == child).first()
        row.version = "2.0.0"
        db.commit()
    finally:
        db.close()

    listing = client.get(f"/api/v1/skills/{parent}/dependencies").json()["data"]
    assert listing[0]["stale"] is True
    assert listing[0]["current_version"] == "2.0.0"
    assert listing[0]["pinned_version"] == "1.0.0"

    # 显式重钉
    resp = client.post(f"/api/v1/skills/{parent}/dependencies/{child}/repin")
    assert resp.status_code == 200, resp.text
    listing = client.get(f"/api/v1/skills/{parent}/dependencies").json()["data"]
    assert listing[0]["stale"] is False
    assert listing[0]["pinned_version"] == "2.0.0"



# ---------------------------------------------------------------------------
# 注入顺序:依赖先行
# ---------------------------------------------------------------------------


def test_注入顺序依赖先行(tmp_user):
    """``get_active_skills`` 把被依赖的技能排在前面。"""
    from lumen_models.skill_marketplace import InstalledSkill, SkillMarketplace
    from lumen_services.skill_dependencies import declare_dependency
    from lumen_services.skill_runner import SkillRunner

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    market_ids = []
    skill_ids = []
    try:
        # 先建"被依赖的"(id 小),后建"依赖它的"(id 大)——
        # 主键序跟依赖序**相反**,才能验证排序真的生效了。
        for i in range(2):
            mp = SkillMarketplace(
                name=f"ord-mp-{suffix}-{i}",
                category="test",
                description=f"ord {i}",
                content=f"ord content {i}",
                type="prompt",
            )
            db.add(mp)
            db.commit()
            db.refresh(mp)
            market_ids.append(mp.id)

            sk = Skill(
                tenant_id=tmp_user.tenant_id,
                name=f"ord-sk-{suffix}-{i}",
                description=f"ord skill {i}",
                category="test",
                content=f"ord skill content {i}",
                type="prompt",
                is_builtin=False,
                is_active=True,
                version="1.0.0",
            )
            db.add(sk)
            db.commit()
            db.refresh(sk)
            skill_ids.append(sk.id)

            db.add(
                InstalledSkill(
                    tenant_id=tmp_user.tenant_id,
                    marketplace_skill_id=mp.id,
                    skill_id=sk.id,
                    status="active",
                )
            )
            db.commit()

        # 第 2 个技能依赖第 1 个 → 第 1 个必须排前面
        declare_dependency(db, skill_ids[1], skill_ids[0])
        db.commit()

        prompts, _tools = SkillRunner.get_active_skills(
            db, tmp_user.tenant_id, list(reversed(skill_ids))
        )
        names = [p.name for p in prompts]
        assert names.index(f"ord-mp-{suffix}-0") < names.index(
            f"ord-mp-{suffix}-1"
        )
    finally:
        db.query(InstalledSkill).filter(
            InstalledSkill.marketplace_skill_id.in_(market_ids)
        ).delete(synchronize_session=False)
        db.query(SkillVersion).filter(
            SkillVersion.skill_id.in_(skill_ids)
        ).delete(synchronize_session=False)
        db.query(SkillDependency).filter(
            SkillDependency.skill_id.in_(skill_ids)
        ).delete(synchronize_session=False)
        db.query(SkillDependency).filter(
            SkillDependency.depends_on_skill_id.in_(skill_ids)
        ).delete(synchronize_session=False)
        db.query(Skill).filter(Skill.id.in_(skill_ids)).delete(
            synchronize_session=False
        )
        db.query(SkillMarketplace).filter(
            SkillMarketplace.id.in_(market_ids)
        ).delete(synchronize_session=False)
        db.commit()
        db.close()
