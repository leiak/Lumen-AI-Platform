"""Regression test: deleting a workflow must not 500.

背景
----
2026-12-27 上线前审查发现 ``DELETE /api/v1/workflows/{id}`` 恒返回 500,
MySQL 报 ``1048 Column 'workflow_id' cannot be null``。

根因:``Workflow.runs`` 挂了 ``cascade="all, delete-orphan"``,但
``Workflow.versions`` / ``Workflow.schedules``(版本快照 / 定时调度)没挂 →
SQLAlchemy 删除 Workflow 时走默认行为,把子行的 ``workflow_id`` 置 NULL,
而这两张表的该列是 ``nullable=False`` → 直接炸。

修法见 ``lumen_models/workflow.py``:三个子 relationship 统一
``cascade="all, delete-orphan"``。
"""
import uuid

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from lumen_main import app

    c = TestClient(app)
    r = c.post(
        "/api/v1/auth/login",
        data={"username": "admin", "password": "admin123"},
    )
    assert r.status_code == 200, r.text
    token = r.json()["data"]["access_token"]
    c.headers.update({"Authorization": f"Bearer {token}"})
    return c


def test_delete_workflow_with_version_snapshot(client):
    """带版本快照的工作流要能删掉 —— 这是前端列表「删除」按钮的真实路径。"""
    name = f"E2E-DEL-{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/v1/workflows/",
        json={"name": name, "definition": {"nodes": [], "edges": []}},
    )
    assert r.status_code == 200, r.text
    wf_id = r.json()["data"]["id"]

    # 「保存即 version +1」→ 建工作流就应该产生版本快照
    versions = client.get(f"/api/v1/workflows/{wf_id}/versions")
    assert versions.status_code == 200, versions.text

    r = client.delete(f"/api/v1/workflows/{wf_id}")
    assert r.status_code == 200, f"删除工作流失败: {r.status_code} {r.text[:400]}"

    # 删干净了
    r = client.get(f"/api/v1/workflows/{wf_id}")
    assert r.status_code == 404


def test_delete_workflow_removes_version_rows(client):
    """版本快照子行也要一起消失(不能留孤儿行)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.workflow import WorkflowVersion

    name = f"E2E-DEL-{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/v1/workflows/",
        json={"name": name, "definition": {"nodes": [], "edges": []}},
    )
    assert r.status_code == 200, r.text
    wf_id = r.json()["data"]["id"]

    db = SessionLocal()
    try:
        before = (
            db.query(WorkflowVersion)
            .filter(WorkflowVersion.workflow_id == wf_id)
            .count()
        )
        assert before >= 1, "预期建工作流时会生成版本快照"
    finally:
        db.close()

    assert client.delete(f"/api/v1/workflows/{wf_id}").status_code == 200

    db = SessionLocal()
    try:
        after = (
            db.query(WorkflowVersion)
            .filter(WorkflowVersion.workflow_id == wf_id)
            .count()
        )
        assert after == 0, f"版本快照没被级联删除,还剩 {after} 行"
    finally:
        db.close()
