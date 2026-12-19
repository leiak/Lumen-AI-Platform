"""Seed demo business data so the dev UI is not empty after a DB reset.

System defaults (tenants / admin / templates / stock assets / eval config)
are covered by ``scripts/init_dev_db.py``. This script fills the gap the
init script explicitly cannot cover — **business rows**: agents, knowledge
bases + documents + chunks, a workflow, conversations, customers.

Contents (tenant 1, owned by the bootstrap admin):

- 1 knowledge base "产品使用手册" with 6 documents, 12 chunks, 6 FAQ entries
- 3 agents: 产品答疑助手 (KB-bound) / 文案生成助手 / 数据分析助手
- 1 workflow "工单自动分派" (input → llm 分类 → condition → output)
- 2 conversations with messages
- 2 customers with follow-up records

Idempotent: every entity is matched by a unique key (KB / agent / workflow
by name, documents by ``(kb, filename)``, conversations by
``(tenant, title)``, customers by ``(tenant, name)``); an existing row is
left untouched, so re-running only fills the gaps.

Chunks are inserted with ``embedding_status='pending'`` — vectors live in
the FAISS/ES sidecar, not in MySQL, so a real embedding pass still needs
the normal ingest pipeline (``POST /documents/{id}/process``).

Run standalone:
    cd backend && python -m scripts.seed_demo_data
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any, Dict, List, Tuple

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from sqlalchemy import select  # noqa: E402

from lumen_core.database import SessionLocal  # noqa: E402
# 注册全部 model —— 单独跑脚本时 SQLAlchemy 需要所有被 relationship
# 引用的类都在 registry 里(否则 mapper 初始化会报 "name 'LLMCallLog'
# is not defined" 之类的错)。app 启动时 lumen_main 已经 import 过一遍,
# 这里显式 import 保证脱离 app 也能跑。
import lumen_main  # noqa: E402,F401
from lumen_models.agent import Agent, AgentKnowledgeBase  # noqa: E402
from lumen_models.chat import Conversation, Message  # noqa: E402
from lumen_models.customer import Customer, CustomerFollowUp  # noqa: E402
from lumen_models.knowledge import (  # noqa: E402
    Document,
    DocumentChunk,
    FAQEntry,
    KnowledgeBase,
)
from lumen_models.user import User  # noqa: E402
from lumen_models.workflow import Workflow  # noqa: E402

logger = logging.getLogger("seed_demo_data")
logging.basicConfig(level=logging.INFO, format="%(message)s")

DEMO_TENANT_ID = 1


# ---------------------------------------------------------------------------
# 知识库:6 篇文档 × 2 chunk + 6 条 FAQ
# ---------------------------------------------------------------------------

# (文件名, 一句话摘要, [(chunk 标题, chunk 正文), ...], FAQ 问答)
KB_DOCUMENTS: List[Tuple[str, str, List[Tuple[str, str]], str, str]] = [
    (
        "快速开始.md",
        "Lumen AI Platform 的 5 分钟上手指南。",
        [
            (
                "安装与启动",
                "后端使用 uv 管理依赖,前端使用 npm。开发环境启动方式:\n"
                "1. 复制 backend/.env.example 为 backend/.env 并填入数据库与模型配置;\n"
                "2. cd backend && uvicorn lumen_main:app --port 11335;\n"
                "3. cd frontend && npm run dev(端口 11334)。\n"
                "生产环境直接用 Docker Compose,一条 docker compose up -d 拉起全部 18 个服务。",
            ),
            (
                "第一个 Agent",
                "在「智能体」页新建 Agent,填名称、提示词模板与模型即可开始对话。\n"
                "提示词模板支持 {{变量}} 占位符,对话时由前端传入。\n"
                "需要知识库时,在 Agent 详情里关联知识库,检索结果会作为上下文注入系统提示词。",
            ),
        ],
        "怎么在本地启动项目?",
        "后端 uvicorn lumen_main:app --port 11335,前端 npm run dev(11334),"
        "或直接 docker compose up -d 拉起全部服务。",
    ),
    (
        "工作流设计器.md",
        "工作流节点的类型与连线规则。",
        [
            (
                "节点类型",
                "常用节点:开始 / 输入 / LLM / 知识库检索 / 条件分支 / HTTP 请求 / "
                "代码 / 工具调用 / 变量聚合 / 输出 / 结束。\n"
                "条件分支节点按分支条件路由,HTTP 与代码节点适合接外部系统。",
            ),
            (
                "运行与调试",
                "设计器右上角「运行」可单次试跑,每个节点的输入输出都会记录在运行详情里。\n"
                "工作流可以配置定时计划(Schedule),按 Cron 表达式自动触发。",
            ),
        ],
        "工作流有哪些节点类型?",
        "开始、输入、LLM、知识库检索、条件分支、HTTP 请求、代码、工具调用、"
        "变量聚合、输出、结束等。",
    ),
    (
        "知识库与检索.md",
        "知识库的创建、切片与混合检索。",
        [
            (
                "切片策略",
                "默认按 500 字切片、50 字重叠。切片结果写入 document_chunks,"
                "向量存放在 FAISS / ES 侧车,MySQL 只存 chunk 正文与状态。",
            ),
            (
                "混合检索权重",
                "检索权重可按 title / important_kw / question_kw / text 四个维度配置,"
                "默认权重分别是 10 / 30 / 20 / 2,支持 rerank。",
            ),
        ],
        "知识库怎么切片?",
        "默认 chunk_size=500、chunk_overlap=50,可在知识库设置里调整。",
    ),
    (
        "公众号发布.md",
        "公众号助手的内容生产与发布流程。",
        [
            (
                "内容流转",
                "内容状态流转:草稿 → 待审核 → 已排期 → 发布中 → 已发布 / 发布失败。\n"
                "排期发布由调度器按 scheduled_at 触发,发布失败会写失败原因并置为 failed。",
            ),
            (
                "模板库",
                "公众号模板库内置 15 套系统模板,分极简 / 科技 / 杂志 / 文艺 / 商务 五类,"
                "每类 3 套,新建内容时可以直接套用。",
            ),
        ],
        "内容的状态有哪些?",
        "draft、review(待审核)、scheduled(已排期)、publishing(发布中)、"
        "published(已发布)、failed(发布失败)。",
    ),
    (
        "客户管理.md",
        "客户档案、跟进记录与字段定义。",
        [
            (
                "客户档案",
                "客户档案包含名称、电话、公司、等级(潜在 / 意向 / 成交 / 流失)与负责人。"
                "同一租户下客户字段定义(field_key)唯一。",
            ),
            (
                "跟进记录",
                "每次联系客户都记一条跟进:跟进类型、内容、下次跟进时间。"
                "客户列表支持按等级、负责人、跟进时间筛选。",
            ),
        ],
        "客户等级有哪几种?",
        "potential(潜在)、intent(意向)、deal(成交)、lost(流失)。",
    ),
    (
        "评测与可观测.md",
        "RAG 评测体系与 Prometheus 指标。",
        [
            (
                "评测数据集",
                "评测数据集由问题 + 期望答案 + 期望文档组成,评测运行会计算"
                "faithfulness(忠实度)与 answer_relevancy(回答相关性)。",
            ),
            (
                "可观测性",
                "Prometheus 抓取 /metrics,Grafana 展示 LLM 延迟、token 消耗、"
                "embedding 调用量;错误预算与 SLO 在同一个看板里跟踪。",
            ),
        ],
        "评测会算哪些指标?",
        "faithfulness(忠实度)和 answer_relevancy(回答相关性),可在评测配置里扩展。",
    ),
]


# ---------------------------------------------------------------------------
# Agent / 工作流 / 会话 / 客户
# ---------------------------------------------------------------------------

DEMO_AGENTS: List[Dict[str, Any]] = [
    {
        "name": "产品答疑助手",
        "description": "基于产品使用手册知识库回答用户问题。",
        "prompt_template": (
            "你是 Lumen AI Platform 的产品答疑助手。\n"
            "请先检索知识库,再基于检索到的文档回答用户问题。\n"
            "如果知识库里没有相关内容,直接说明「文档中未找到」,不要编造。\n"
            "用户问题:{{query}}"
        ),
        "model_name": "qwen2.5:7b",
        "bind_kb": True,
    },
    {
        "name": "文案生成助手",
        "description": "写公众号推文标题与正文。",
        "prompt_template": (
            "你是一名资深新媒体编辑。\n"
            "请围绕用户给出的主题,写一段公众号推文,包含标题和正文。\n"
            "语气专业但口语化,正文控制在 800 字以内。\n"
            "主题:{{topic}}"
        ),
        "model_name": "qwen2.5:7b",
        "bind_kb": False,
    },
    {
        "name": "数据分析助手",
        "description": "把自然语言问题转成 SQL 并查询业务库。",
        "prompt_template": (
            "你是 Text2SQL 助手。请把用户问题转成一条 SQL 并执行。\n"
            "只允许 SELECT,禁止 DDL / DML。\n"
            "结果用中文表格总结,并附上执行的 SQL。\n"
            "问题:{{question}}"
        ),
        "model_name": "qwen2.5:7b",
        "bind_kb": False,
    },
]

DEMO_WORKFLOW: Dict[str, Any] = {
    "name": "工单自动分派",
    "description": "工单进来后先用 LLM 判类型,再按条件分派给不同处理人。",
    "definition": {
        "nodes": [
            {"id": "start", "type": "start", "config": {}, "position": {"x": 0, "y": 0}},
            {
                "id": "input",
                "type": "input",
                "config": {"variables": [{"name": "ticket", "type": "string"}]},
                "position": {"x": 0, "y": 80},
            },
            {
                "id": "llm_classify",
                "type": "llm",
                "config": {
                    "title": "工单分类",
                    "system_prompt": "你是工单分类器,只回答一个词:bug / billing / other。",
                    "prompt_template": "工单内容:{{ ticket }}",
                },
                "position": {"x": 0, "y": 160},
            },
            {
                "id": "branch",
                "type": "condition",
                "config": {
                    "title": "按类型分派",
                    "conditions": [
                        {"variable": "{{ llm_classify.output }}", "operator": "equals", "value": "bug"},
                        {"variable": "{{ llm_classify.output }}", "operator": "equals", "value": "billing"},
                    ],
                },
                "position": {"x": 0, "y": 240},
            },
            {
                "id": "output",
                "type": "output",
                "config": {"variable_name": "dispatch_result"},
                "position": {"x": 0, "y": 320},
            },
            {"id": "end", "type": "end", "config": {}, "position": {"x": 0, "y": 400}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "input"},
            {"id": "e2", "source": "input", "target": "llm_classify"},
            {"id": "e3", "source": "llm_classify", "target": "branch"},
            {
                "id": "e4",
                "source": "branch",
                "target": "output",
                "condition": "bug",
                "label": "bug",
            },
            {
                "id": "e5",
                "source": "branch",
                "target": "output",
                "condition": "billing",
                "label": "billing",
            },
            {"id": "e6", "source": "output", "target": "end"},
        ],
    },
}

DEMO_CONVERSATIONS: List[Dict[str, Any]] = [
    {
        "title": "怎么启动项目?",
        "agent": "产品答疑助手",
        "messages": [
            ("user", "本地起项目需要哪些步骤?"),
            (
                "assistant",
                "后端用 uvicorn 跑 lumen_main:app(端口 11335),前端 npm run dev(11334);"
                "也可以直接 docker compose up -d 一次拉起全部服务。",
            ),
            ("user", "数据库配置在哪里?"),
            ("assistant", "在 backend/.env 的 DATABASE_URL,默认指向本地 Docker MySQL 的 ai_platform 库。"),
        ],
    },
    {
        "title": "写一篇产品更新推文",
        "agent": "文案生成助手",
        "messages": [
            ("user", "主题:新增工作流条件分支节点"),
            (
                "assistant",
                "《工作流也能做 if-else 了:条件分支节点上线》\n\n"
                "以前想在流程里加判断,只能绕道写代码。现在工作流直接提供条件分支节点,"
                "按变量值路由到不同后继节点,拖拽即可配置,试跑时还能看到每个分支的命中情况。",
            ),
        ],
    },
]

DEMO_CUSTOMERS: List[Dict[str, Any]] = [
    {
        "name": "张伟",
        "phone": "13800000001",
        "company_name": "启明科技有限公司",
        "industry": "软件",
        "level": "intent",
        "source": "官网表单",
        "follow_ups": [
            ("note", "电话沟通 20 分钟,对方计划给 200 个坐席接入,关心私有化部署报价。", 3),
            ("call", "已发送部署方案与报价单,约定下周三二次沟通。", 7),
        ],
    },
    {
        "name": "李娜",
        "phone": "13800000002",
        "company_name": "海风数据",
        "industry": "数据服务",
        "level": "potential",
        "source": "展会",
        "follow_ups": [
            ("note", "展会上交换名片,对方在做 Text2SQL 场景的 POC,尚未明确需求边界。", 1),
        ],
    },
]


# ---------------------------------------------------------------------------
# 写入逻辑
# ---------------------------------------------------------------------------


def _admin_user_id(db) -> int:
    """取第一个 superuser 的 id —— demo 数据都挂在它名下。"""
    user = db.execute(
        select(User).where(User.is_superuser.is_(True)).order_by(User.id).limit(1)
    ).scalar_one_or_none()
    if user is None:
        user = db.execute(select(User).order_by(User.id).limit(1)).scalar_one_or_none()
    if user is None:
        raise SystemExit("dev DB 里没有任何用户 —— 先跑 python -m scripts.init_dev_db")
    return user.id


def _demo_source_markdown(filename: str, summary: str, chunks: List[Tuple[str, str]]) -> str:
    """把 seed 的 (summary, chunks) 合成一份 markdown 源文件内容。

    生成的 markdown 结构跟真实上传的 .md 一致(一级标题 + 摘要引用 +
    每个 chunk 一个二级标题),这样重新分块走的是跟真实文档完全一样的
    解析路径(``.md`` 命中 plain-text fastpath,不经过 docling)。
    """
    title = os.path.splitext(filename)[0]
    parts = [f"# {title}", "", f"> {summary}", ""]
    for chunk_title, chunk_content in chunks:
        parts.append(f"## {chunk_title}")
        parts.append("")
        parts.append(chunk_content)
        parts.append("")
    return "\n".join(parts)


def _materialize_demo_source(
    kb_id: int,
    filename: str,
    summary: str,
    chunks: List[Tuple[str, str]],
) -> Tuple[str, int]:
    """把 demo 文档的源文件真正写到磁盘,返回 (相对路径, 字节数)。

    背景(2026-12-19):seed 之前只造 DB 行,``file_path`` 指向
    ``demo/{kb_id}/{filename}`` 却从没写过这个文件 —— 于是
    ``POST /knowledge/documents/{id}/rechunk`` 一律 400
    "原始文件已丢失"(demo 文档 id=206 就是这么撞上的)。

    落盘位置锚在 ``_HERE``(backend 包目录)而不是 cwd:后端容器把
    ``<repo>/backend`` bind mount 到 ``/app`` 且 WORKDIR=/app,所以
    容器里 ``demo/{kb_id}/{filename}`` 就是 ``/app/demo/{kb_id}/...``;
    本机直接跑 uvicorn 时 cwd 可能不是 backend/,锚在包目录才两种
    场景都能解析到。
    """
    rel_path = f"demo/{kb_id}/{filename}"
    abs_path = os.path.join(_HERE, "demo", str(kb_id), filename)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    content = _demo_source_markdown(filename, summary, chunks)
    raw = content.encode("utf-8")
    with open(abs_path, "wb") as fh:
        fh.write(raw)
    logger.info("[doc] source written %s (%d bytes)", rel_path, len(raw))
    return rel_path, len(raw)


def _seed_knowledge_base(db) -> Tuple[KnowledgeBase, int, int, int]:
    """写入知识库 + 文档 + chunk + FAQ。返回 (kb, 文档数, FAQ 数, KB 是否新建)。"""
    kb_created = 0
    kb = db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.tenant_id == DEMO_TENANT_ID,
            KnowledgeBase.name == "产品使用手册",
        )
    ).scalar_one_or_none()
    if kb is None:
        kb = KnowledgeBase(
            name="产品使用手册",
            description="Lumen AI Platform 的使用手册:上手、工作流、知识库、公众号、客户管理、评测。",
            tenant_id=DEMO_TENANT_ID,
            embedding_model="nomic-embed-text",
            status="active",
            default_parser="markdown",
            chunk_size=500,
            chunk_overlap=50,
            search_weights={
                "title": 10.0,
                "important_kw": 30.0,
                "question_kw": 20.0,
                "text": 2.0,
            },
        )
        db.add(kb)
        db.flush()
        kb_created = 1
        logger.info("[kb] 产品使用手册 created id=%s", kb.id)

    doc_count = 0
    faq_count = 0
    for filename, summary, chunks, faq_q, faq_a in KB_DOCUMENTS:
        doc = db.execute(
            select(Document).where(
                Document.knowledge_base_id == kb.id,
                Document.filename == filename,
            )
        ).scalar_one_or_none()
        if doc is None:
            doc = Document(
                filename=filename,
                file_path=f"demo/{kb.id}/{filename}",
                file_type="text/markdown",
                file_size=len(summary),
                doc_type="document",
                status="completed",
                chunk_count=len(chunks),
                knowledge_base_id=kb.id,
            )
            db.add(doc)
            db.flush()
            doc_count += 1
            logger.info("[doc] %s created id=%s", filename, doc.id)

        # 源文件落盘 —— 新建和已存在都做(幂等):老库里 seed 出来的文档
        # 只有 DB 行、没有真实文件,rechunk 会 400。
        source_path, source_size = _materialize_demo_source(kb.id, filename, summary, chunks)
        if doc.file_path != source_path:
            doc.file_path = source_path
        doc.file_size = source_size
        # 跟上传接口一样把 chunking 参数写进 doc_metadata —— 否则
        # retry / rechunk 拿不到历史参数,会退回 KB 默认值。
        # 用 setdefault:用户已经重新分块过(改了 chunk_size / strategy)
        # 的文档,重跑 seed 不该把人家的参数冲掉。
        existing_meta = dict(doc.doc_metadata or {})
        existing_meta.setdefault("doc_type", doc.doc_type or "document")
        existing_meta.setdefault("chunking_strategy", "fixed")
        existing_meta.setdefault(
            "chunking_params",
            {
                "chunk_size": kb.chunk_size or 500,
                "chunk_overlap": kb.chunk_overlap or 50,
            },
        )
        doc.doc_metadata = existing_meta

        first_chunk_id = None
        for idx, (title, content) in enumerate(chunks):
            existing = db.execute(
                select(DocumentChunk).where(
                    DocumentChunk.document_id == doc.id,
                    DocumentChunk.chunk_index == idx,
                )
            ).scalar_one_or_none()
            if existing is not None:
                if first_chunk_id is None:
                    first_chunk_id = existing.id
                continue
            chunk = DocumentChunk(
                content=f"{title}\n\n{content}",
                chunk_index=idx,
                document_id=doc.id,
                modality="text",
                # 向量存在 FAISS / ES 侧车,MySQL 这边只记状态;
                # 真正入库要走正常 ingest 流程补 embedding。
                embedding_status="pending",
                chunk_metadata={"title": title, "source": "seed_demo_data"},
            )
            db.add(chunk)
            db.flush()
            if first_chunk_id is None:
                first_chunk_id = chunk.id

        faq_exists = db.execute(
            select(FAQEntry).where(
                FAQEntry.knowledge_base_id == kb.id,
                FAQEntry.question == faq_q,
            )
        ).scalar_one_or_none()
        if faq_exists is None and first_chunk_id is not None:
            db.add(
                FAQEntry(
                    knowledge_base_id=kb.id,
                    question=faq_q,
                    answer=faq_a,
                    document_id=doc.id,
                    chunk_id=first_chunk_id,
                )
            )
            db.flush()
            faq_count += 1

    return kb, doc_count, faq_count, kb_created


def _seed_agents(db, kb: KnowledgeBase) -> int:
    """写入 demo Agent。返回新增数量。"""
    created = 0
    for spec in DEMO_AGENTS:
        agent = db.execute(
            select(Agent).where(
                Agent.tenant_id == DEMO_TENANT_ID,
                Agent.name == spec["name"],
            )
        ).scalar_one_or_none()
        if agent is not None:
            continue
        agent = Agent(
            name=spec["name"],
            description=spec["description"],
            prompt_template=spec["prompt_template"],
            model_name=spec["model_name"],
            temperature=0,
            tenant_id=DEMO_TENANT_ID,
            is_active=True,
        )
        db.add(agent)
        db.flush()
        if spec["bind_kb"]:
            db.add(AgentKnowledgeBase(agent_id=agent.id, knowledge_base_id=kb.id))
        created += 1
        logger.info("[agent] %s created id=%s", spec["name"], agent.id)
    return created


def _seed_workflow(db) -> int:
    """写入 demo 工作流。返回新增数量。"""
    workflow = db.execute(
        select(Workflow).where(
            Workflow.tenant_id == DEMO_TENANT_ID,
            Workflow.name == DEMO_WORKFLOW["name"],
        )
    ).scalar_one_or_none()
    if workflow is not None:
        return 0
    workflow = Workflow(
        name=DEMO_WORKFLOW["name"],
        description=DEMO_WORKFLOW["description"],
        definition=DEMO_WORKFLOW["definition"],
        tenant_id=DEMO_TENANT_ID,
        is_active=True,
        version=1,
    )
    db.add(workflow)
    db.flush()
    logger.info("[workflow] %s created id=%s", DEMO_WORKFLOW["name"], workflow.id)
    return 1


def _seed_conversations(db, user_id: int) -> int:
    """写入 demo 会话 + 消息。返回新增会话数。"""
    created = 0
    for spec in DEMO_CONVERSATIONS:
        conv = db.execute(
            select(Conversation).where(
                Conversation.tenant_id == DEMO_TENANT_ID,
                Conversation.title == spec["title"],
            )
        ).scalar_one_or_none()
        if conv is not None:
            continue
        agent = db.execute(
            select(Agent).where(
                Agent.tenant_id == DEMO_TENANT_ID,
                Agent.name == spec["agent"],
            )
        ).scalar_one_or_none()
        conv = Conversation(
            title=spec["title"],
            tenant_id=DEMO_TENANT_ID,
            user_id=user_id,
            agent_id=agent.id if agent is not None else None,
        )
        db.add(conv)
        db.flush()
        for role, content in spec["messages"]:
            db.add(
                Message(
                    conversation_id=conv.id,
                    role=role,
                    content=content,
                )
            )
        db.flush()
        created += 1
        logger.info("[conversation] %s created id=%s", spec["title"], conv.id)
    return created


def _seed_customers(db, user_id: int) -> int:
    """写入 demo 客户 + 跟进记录。返回新增客户数。"""
    created = 0
    for spec in DEMO_CUSTOMERS:
        customer = db.execute(
            select(Customer).where(
                Customer.tenant_id == DEMO_TENANT_ID,
                Customer.name == spec["name"],
            )
        ).scalar_one_or_none()
        if customer is not None:
            continue
        customer = Customer(
            name=spec["name"],
            phone=spec["phone"],
            company_name=spec["company_name"],
            industry=spec["industry"],
            level=spec["level"],
            source=spec["source"],
            tenant_id=DEMO_TENANT_ID,
            owner_user_id=user_id,
            created_by=user_id,
            is_active=True,
        )
        db.add(customer)
        db.flush()
        for ftype, content, days in spec["follow_ups"]:
            db.add(
                CustomerFollowUp(
                    customer_id=customer.id,
                    tenant_id=DEMO_TENANT_ID,
                    user_id=user_id,
                    follow_up_type=ftype,
                    content=content,
                    ai_suggested=False,
                )
            )
        db.flush()
        created += 1
        logger.info("[customer] %s created id=%s", spec["name"], customer.id)
    return created


def seed_demo_data() -> Dict[str, int]:
    """灌入 demo 业务数据,返回各类新增数量。"""
    db = SessionLocal()
    try:
        user_id = _admin_user_id(db)
        kb, doc_count, faq_count, kb_created = _seed_knowledge_base(db)
        agent_count = _seed_agents(db, kb)
        workflow_count = _seed_workflow(db)
        conv_count = _seed_conversations(db, user_id)
        customer_count = _seed_customers(db, user_id)
        db.commit()
        return {
            "knowledge_base": kb_created,
            "documents": doc_count,
            "faq_entries": faq_count,
            "agents": agent_count,
            "workflows": workflow_count,
            "conversations": conv_count,
            "customers": customer_count,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> int:
    print("=== seed_demo_data ===")
    stats = seed_demo_data()
    print(
        "Done. "
        + " ".join(f"{k}={v}" for k, v in stats.items())
        + "(0 = 已存在,跳过)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
