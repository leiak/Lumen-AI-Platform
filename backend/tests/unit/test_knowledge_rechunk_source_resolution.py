"""rechunk 的"源文件可解析"判定 —— 回归测试。

背景(2026-12-19):前端点「重新分块」报
``POST /api/v1/knowledge/documents/206/rechunk → 400
{"detail":"原始文件已丢失，无法重新分块。"}``。

根因有两层:

1. ``seed_demo_data.py`` 只造 DB 行,``file_path`` 指向
   ``demo/<kb_id>/<filename>`` 却从没写过这个文件 —— demo 文档天生
   "源文件丢失"。修法见 ``scripts/seed_demo_data.py`` 的
   ``_materialize_demo_source``。
2. ``_document_source_available`` 用 ``os.path.exists(doc.file_path)``
   判存在,而 ``file_path`` 是**相对路径** —— 相对进程 cwd 解析。
   后端容器 WORKDIR=/app 恰好能命中,但本机直接跑 uvicorn 时 cwd
   不是 backend/ 就解析不到。修法:多试一个"backend 包目录"锚。

本文件锁住第 2 层(判定逻辑)+ 第 1 层(seed 会真的落盘)。
"""
from types import SimpleNamespace


import pytest


@pytest.fixture
def client():
    from lumen_main import app
    from fastapi.testclient import TestClient
    return TestClient(app)


@pytest.fixture
def knowledge_module():
    from lumen_api.v1 import knowledge
    return knowledge


@pytest.fixture
def document_task_module():
    """Lazily load document_tasks so the test can patch
    ``lumen_tasks.document_tasks.process_document_task``(模块在
    endpoint 内部 import,包 __init__ 是空文件)。"""
    import lumen_tasks.celery_app  # noqa: F401
    import lumen_tasks.document_tasks  # noqa: F401
    return lumen_tasks.document_tasks


# ──────────────────────────── _resolve_source_path ────────────────────────────


def test_resolve_finds_cwd_relative_path(knowledge_module, tmp_path, monkeypatch):
    """``data/uploads/...`` 这类相对路径按进程 cwd 解析。"""
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "data" / "uploads" / "1" / "505" / "a.md"
    target.parent.mkdir(parents=True)
    target.write_text("hello", encoding="utf-8")

    resolved = knowledge_module._resolve_source_path("data/uploads/1/505/a.md")
    assert resolved is not None
    assert resolved == target


def test_resolve_finds_backend_root_relative_path(knowledge_module, tmp_path, monkeypatch):
    """``demo/<kb_id>/<file>`` 这类相对路径按 backend 包目录解析。

    与进程 cwd 无关 —— 这正是 seed 落盘位置的选择依据。
    """
    fake_root = tmp_path / "backend"
    (fake_root / "demo" / "505").mkdir(parents=True)
    (fake_root / "demo" / "505" / "a.md").write_text("hello", encoding="utf-8")
    monkeypatch.setattr(knowledge_module, "_BACKEND_ROOT", fake_root)
    monkeypatch.chdir(tmp_path)  # cwd 里没有这个文件

    resolved = knowledge_module._resolve_source_path("demo/505/a.md")
    assert resolved is not None
    assert resolved == fake_root / "demo" / "505" / "a.md"


def test_resolve_finds_absolute_path(knowledge_module, tmp_path):
    """绝对路径原样检查。"""
    target = tmp_path / "abs.md"
    target.write_text("hello", encoding="utf-8")
    resolved = knowledge_module._resolve_source_path(str(target))
    assert resolved == target


def test_resolve_returns_none_when_missing(knowledge_module, tmp_path, monkeypatch):
    """找不到就返回 None(而不是抛异常)。"""
    monkeypatch.setattr(knowledge_module, "_BACKEND_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    assert knowledge_module._resolve_source_path("demo/999/nope.md") is None


def test_resolve_empty_path_returns_none(knowledge_module):
    assert knowledge_module._resolve_source_path("") is None


# ──────────────────────── _document_source_available ────────────────────────


def test_source_available_for_backend_root_relative_doc(knowledge_module, tmp_path, monkeypatch):
    """doc.file_path 相对 backend 包目录时,源文件算"可用"。"""
    fake_root = tmp_path / "backend"
    (fake_root / "demo" / "505").mkdir(parents=True)
    (fake_root / "demo" / "505" / "a.md").write_text("hello", encoding="utf-8")
    monkeypatch.setattr(knowledge_module, "_BACKEND_ROOT", fake_root)
    monkeypatch.chdir(tmp_path)

    doc = SimpleNamespace(id=1, file_path="demo/505/a.md", asset_storage_key=None)
    assert knowledge_module._document_source_available(doc) is True


def test_source_unavailable_when_file_and_key_missing(knowledge_module, tmp_path, monkeypatch):
    """文件不存在且没有 storage key → 不可用(API 应 400)。"""
    monkeypatch.setattr(knowledge_module, "_BACKEND_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    doc = SimpleNamespace(id=1, file_path="demo/999/nope.md", asset_storage_key=None)
    assert knowledge_module._document_source_available(doc) is False


# ────────────────────────── seed 真的会落盘源文件 ──────────────────────────


def test_seed_materializes_source_file(tmp_path, monkeypatch):
    """seed_demo_data._materialize_demo_source 真的把文件写到磁盘。

    回归:2026-12-19 之前 seed 只造 DB 行,文件从没写过 → 重新分块
    一律 400 "原始文件已丢失"。
    """
    from scripts import seed_demo_data

    fake_root = tmp_path / "backend"
    fake_root.mkdir()
    monkeypatch.setattr(seed_demo_data, "_HERE", str(fake_root))

    rel, size = seed_demo_data._materialize_demo_source(
        505,
        "快速开始.md",
        "一句话摘要。",
        [("安装与启动", "第一步内容。"), ("第一个 Agent", "第二步内容。")],
    )
    assert rel == "demo/505/快速开始.md"
    written = fake_root / "demo" / "505" / "快速开始.md"
    assert written.is_file()
    assert size == written.stat().st_size

    text = written.read_text(encoding="utf-8")
    assert "# 快速开始" in text
    assert "## 安装与启动" in text
    assert "## 第一个 Agent" in text
    assert "一句话摘要。" in text


def test_seed_demo_markdown_is_plain_text_parseable(tmp_path):
    """生成的 markdown 是 .md —— parser 会走 plain-text fastpath。"""
    from scripts.seed_demo_data import _demo_source_markdown

    content = _demo_source_markdown("快速开始.md", "摘要。", [("A", "内容A。")])
    assert content.startswith("# 快速开始")
    assert "\n" in content
    # 不能出现 Windows 换行,否则 parser 读出来的正文里会带 \r
    assert "\r" not in content


# ────────────────────── API 层:源文件在就不该再 400 ──────────────────────


def test_rechunk_succeeds_when_source_file_exists(
    client, tmp_user, tmp_kb, tmp_path, document_task_module
):
    """源文件存在时,rechunk 不再 400,而是入队处理任务。

    回归:2026-12-19 demo 文档 206 点「重新分块」直接 400。
    """
    from unittest.mock import patch

    from lumen_core.database import SessionLocal
    from lumen_models.knowledge import Document
    from lumen_services.auth_service import create_access_token

    source = tmp_path / "src.md"
    source.write_text("# 标题\n\n正文内容。\n", encoding="utf-8")

    db = SessionLocal()
    try:
        doc = Document(
            filename="src.md",
            file_path=str(source),  # 绝对路径 —— 一定解析得到
            file_type="text/markdown",
            file_size=source.stat().st_size,
            status="completed",
            chunk_count=1,
            knowledge_base_id=tmp_kb.id,
            created_by=tmp_user.id,
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        doc_id = doc.id
    finally:
        db.close()

    token = create_access_token(data={"sub": tmp_user.username, "user_id": tmp_user.id})
    headers = {"Authorization": f"Bearer {token}"}

    with patch("lumen_tasks.document_tasks.process_document_task") as mock_task:
        r = client.post(
            f"/api/v1/knowledge/documents/{doc_id}/rechunk",
            headers=headers,
            json={"chunking_strategy": "fixed", "chunk_size": 500, "chunk_overlap": 50},
        )
    assert r.status_code == 200, r.text
    mock_task.delay.assert_called_once()

    db = SessionLocal()
    try:
        db.query(Document).filter(Document.id == doc_id).delete()
        db.commit()
    finally:
        db.close()


def test_rechunk_still_400_when_source_missing(
    client, tmp_user, tmp_kb, tmp_path, document_task_module
):
    """源文件真的没了 → 仍然 400,并给出双语提示。"""
    from unittest.mock import patch

    from lumen_core.database import SessionLocal
    from lumen_models.knowledge import Document
    from lumen_services.auth_service import create_access_token

    db = SessionLocal()
    try:
        doc = Document(
            filename="gone.md",
            file_path=str(tmp_path / "definitely-missing.md"),
            file_type="text/markdown",
            file_size=10,
            status="completed",
            chunk_count=1,
            knowledge_base_id=tmp_kb.id,
            created_by=tmp_user.id,
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        doc_id = doc.id
    finally:
        db.close()

    token = create_access_token(data={"sub": tmp_user.username, "user_id": tmp_user.id})
    headers = {"Authorization": f"Bearer {token}"}

    with patch("lumen_tasks.document_tasks.process_document_task") as mock_task:
        r = client.post(
            f"/api/v1/knowledge/documents/{doc_id}/rechunk",
            headers=headers,
            json={"chunking_strategy": "fixed"},
        )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "原始文件已丢失" in detail
    assert "Source file is missing" in detail  # 双语
    mock_task.delay.assert_not_called()

    db = SessionLocal()
    try:
        db.query(Document).filter(Document.id == doc_id).delete()
        db.commit()
    finally:
        db.close()
