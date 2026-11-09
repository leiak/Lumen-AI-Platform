#!/usr/bin/env python3
"""统一复查入口: 校验 docs 与 ai_platform 真实库 / 代码的一致性(只读)。

用法(在仓库根目录执行, 宿主机需能连到 MySQL):
    python backend/scripts/gen_schema_doc.py                 # 默认 = --check
    python backend/scripts/gen_schema_doc.py --check
    python backend/scripts/gen_schema_doc.py --check --verbose
    python backend/scripts/gen_schema_doc.py --check --doc docs/reference/database-schema.md
    python backend/scripts/gen_schema_doc.py --write         # 仅重写第 1/2 章, 必须显式传入

检查项:
    1. 表结构(第1/2章)        模块目录无重复/无遗漏/总数一致 + 逐表列名与顺序
    2. 第3章索引声明           文档索引 (列/唯一性) 是否在库中存在
    3. 第6章 tenant_id 覆盖    “无 tenant_id 的表”清单与库逐表核对
    4. 第7章 JSON 字段         文档 JSON 列与库中 json 列比对
    5. 文档代码路径引用        md 中 backend/...py、lumen_...py 等路径是否存在
    6. 登录示例格式            旧默认账号/密码、application/json + email 调 /auth/login
    7. 符号存在性              文档 “`文件.py` (`符号`)”“`文件.py::符号`” 的符号是否真在该文件
    8. 调用签名一致性          ```python 代码块中的调用与真实函数参数是否匹配

退出码: 0=无偏差, 1=有偏差(逐条列出), 2=数据库连接/读取失败。
默认连接参数可用环境变量覆盖:
    MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD / MYSQL_DATABASE
密码只用于连接, 任何输出都不打印明文连接串。
"""

from __future__ import annotations

import argparse
import ast
import builtins
import difflib
import os
import re
import sys
import textwrap
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DOC = ROOT / "docs" / "reference" / "database-schema.md"
BUILTIN_NAMES = frozenset(dir(builtins))

# 模块 -> 表(与真实库 78 张基表一一对应, 无重复、无遗漏)
MODULES = [
    ("鉴权 / RBAC", ["users", "tenants", "roles", "permissions", "role_permissions",
                    "audit_logs", "operation_logs"]),
    ("Chat / Agent", ["agents", "agent_knowledge_bases", "agent_tools",
                      "conversations", "messages"]),
    ("Agent Team", ["agent_teams", "agent_team_members", "agent_team_routes",
                    "agent_team_runs"]),
    ("Memory", ["conversation_memories", "global_memories"]),
    ("Knowledge Base", ["knowledge_bases", "documents", "document_chunks", "document_folders"]),
    ("FAQ", ["faq_entries"]),
    ("Model Config", ["model_configs", "multimodal_embedding_configs"]),
    ("Image Generation", ["generated_images", "image_assets"]),
    ("TTS", ["generated_audios"]),
    ("Subtitle", ["subtitles"]),
    ("Video", ["generated_videos"]),
    ("Stock Assets", ["stock_assets", "stock_musics"]),
    ("PPT", ["ppt_tasks"]),
    ("Workflow", ["workflows", "workflow_runs", "workflow_node_runs",
                  "workflow_schedules", "workflow_templates", "workflow_versions"]),
    ("Failed Tasks", ["failed_tasks"]),
    ("NLP Training", ["nlp_classification", "nlp_annotation", "nlp_qa"]),
    ("Vision Training", ["vision_classification", "vision_image"]),
    ("Skill / Marketplace", ["skills", "installed_skills", "skill_marketplace"]),
    ("Playbook", ["playbooks"]),
    ("MCP", ["mcp_servers", "mcp_tools", "mcp_tool_executions"]),
    ("Notification", ["notifications"]),
    ("External App (Widget)", ["external_apps", "external_visitors"]),
    ("Customer CRM", ["customers", "customer_field_definitions", "customer_follow_ups"]),
    ("Wx Publisher", ["wx_accounts", "wx_templates", "wx_drafts", "wx_draft_sections",
                      "wx_materials", "wx_publish_records"]),
    ("Text2SQL", ["text2sql_data_sources", "text2sql_queries"]),
    ("Eval (M37)", ["eval_datasets", "eval_dataset_items", "eval_runs", "eval_run_results"]),
    ("LLM / Embedding 日志", ["llm_call_logs", "embedding_call_logs"]),
    ("Settings", ["system_settings", "security_settings", "system_configs", "query_logs"]),
    ("Workspace", ["workspaces", "workspace_member_permissions"]),
]

# 第 2 章的章节结构: 章节标题、表顺序、表后说明。原有说明性文字原样保留。
SECTIONS = [
    {
        "title": "### 2.1 鉴权 / RBAC",
        "tables": ["users", "tenants", "roles", "permissions", "role_permissions",
                   "audit_logs", "operation_logs"],
        "after": {
            "role_permissions": "RBAC 三件套。MVP 阶段 `roles` 表暂空(用 `is_superuser` 简化为二档)。详见 [RBAC 文档](../architecture/05-auth-rbac.md)。",
            "operation_logs": "审计日志(管理员操作)。**当前为空表**,schema 已就位,集成待补。",
        },
    },
    {
        "title": "### 2.2 Chat / Agent",
        "tables": ["agents", "agent_knowledge_bases", "agent_tools", "conversations", "messages"],
    },
    {
        "title": "### 2.3 Knowledge Base",
        "tables": ["knowledge_bases", "documents", "document_chunks", "document_folders"],
        "after": {
            "document_chunks": "**`document_chunks` 没有向量列**:向量在 FAISS index 里持久化,`document_chunks` 只存文本 + 元数据。",
        },
    },
    {
        "title": "### 2.4 Workflow",
        "tables": ["workflows", "workflow_runs", "workflow_node_runs",
                   "workflow_schedules", "workflow_templates", "workflow_versions"],
        "after": {"workflows": "**注意**:`definition` 是 JSON(整张画布的快照)。"},
    },
    {
        "title": "### 2.5 Eval (M37)",
        "tables": ["eval_datasets", "eval_dataset_items", "eval_runs", "eval_run_results"],
    },
    {
        "title": "### 2.6 External App",
        "tables": ["external_apps", "external_visitors"],
    },
    {
        "title": "### 2.7 LLM / Embedding 日志",
        "tables": ["llm_call_logs", "embedding_call_logs"],
        "heading": {"llm_call_logs": "#### `llm_call_logs`(M26)",
                    "embedding_call_logs": "#### `embedding_call_logs`(M27)"},
        "before": {
            "llm_call_logs": "详见 [llm-call-logs.md](../modules/llm-call-logs.md) § 3.1。\n\n**51 列**,完整字段见下方清单。",
            "embedding_call_logs": "详见 [llm-call-logs.md](../modules/llm-call-logs.md) § 3.2。\n\n不存向量、不存完整文本。",
        },
        "after": {"llm_call_logs": "**保留**:90 天软删 + 180 天硬删(retention scheduler)。"},
    },
    {
        "title": "### 2.8 Notification",
        "tables": ["notifications"],
        "after": {"notifications": "`(user_id, read_at, created_at)` — 一个索引顶三个查询"},
    },
    {
        "title": "### 2.9 其他重要表",
        "tables": [
            "model_configs", "multimodal_embedding_configs",
            "skill_marketplace", "skills", "installed_skills", "playbooks",
            "stock_assets", "stock_musics", "image_assets", "generated_images",
            "generated_audios", "subtitles", "generated_videos", "ppt_tasks",
            "text2sql_data_sources", "text2sql_queries",
            "wx_accounts", "wx_templates", "wx_drafts", "wx_draft_sections",
            "wx_materials", "wx_publish_records",
            "customers", "customer_field_definitions", "customer_follow_ups",
            "faq_entries", "nlp_qa", "nlp_classification", "nlp_annotation",
            "vision_classification", "vision_image",
            "mcp_servers", "mcp_tools", "mcp_tool_executions",
            "agent_teams", "agent_team_members", "agent_team_routes", "agent_team_runs",
            "conversation_memories", "global_memories",
            "workspaces", "workspace_member_permissions",
            "failed_tasks",
            "system_settings", "security_settings", "system_configs", "query_logs",
        ],
        "after": {
            "model_configs": "系统模型池",
            "skill_marketplace": "15 个 seed + 用户贡献",
            "installed_skills": "跨租户复用",
            "stock_assets": "30 张预置 + 用户上传",
            "text2sql_data_sources": "加密存 connection_uri",
            "text2sql_queries": "树形追问",
            "wx_accounts": "公众号账号",
            "customers": "客户档案",
            "customer_field_definitions": "6 种字段类型",
            "customer_follow_ups": "跟进记录",
            "nlp_qa": "FAQ 风格问答对",
            "system_settings": "per-tenant",
            "security_settings": "per-tenant",
            "system_configs": "platform-wide KV(M34)",
        },
    },
]


def connect():
    host = os.getenv("MYSQL_HOST", "127.0.0.1")
    port = int(os.getenv("MYSQL_PORT", "3307"))
    user = os.getenv("MYSQL_USER", "root")
    password = os.getenv("MYSQL_PASSWORD", "rootpassword")
    database = os.getenv("MYSQL_DATABASE", "ai_platform")
    print(f"connect {database}@{host}:{port} user={user} password=***")
    return pymysql.connect(host=host, port=port, user=user, password=password,
                           database=database, charset="utf8mb4")


def load_snapshot(conn):
    tables = {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME",
            (conn.db.decode() if isinstance(conn.db, bytes) else conn.db,),
        )
        for (name,) in cur.fetchall():
            tables[name] = {"columns": [], "indexes": {}, "fks": []}

        cur.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, "
            "EXTRA, COLUMN_KEY FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION",
            (conn.db.decode() if isinstance(conn.db, bytes) else conn.db,),
        )
        for table, col, ctype, nullable, default, extra, ckey in cur.fetchall():
            tables[table]["columns"].append({
                "name": col, "type": ctype, "nullable": nullable == "YES",
                "default": default, "extra": extra or "", "key": ckey or "",
            })

        cur.execute(
            "SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME "
            "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=%s "
            "ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX",
            (conn.db.decode() if isinstance(conn.db, bytes) else conn.db,),
        )
        for table, idx, non_unique, seq, col in cur.fetchall():
            idxs = tables[table]["indexes"].setdefault(
                idx, {"unique": non_unique == 0, "columns": []})
            idxs["columns"].append(col)

        cur.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME, "
            "REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA=%s AND REFERENCED_TABLE_NAME IS NOT NULL "
            "ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION",
            (conn.db.decode() if isinstance(conn.db, bytes) else conn.db,),
        )
        for table, col, cname, ref_table, ref_col in cur.fetchall():
            tables[table]["fks"].append((cname, col, ref_table, ref_col))
    return tables


def render_table(name, info):
    cols = info["columns"]
    width = max(len(c["name"]) for c in cols)
    type_width = max(len(c["type"]) for c in cols)
    lines = []
    for c in cols:
        parts = [c["name"].ljust(width), c["type"].ljust(type_width),
                 "NULL" if c["nullable"] else "NOT NULL"]
        if c["default"] is not None:
            val = c["default"]
            if val in ("CURRENT_TIMESTAMP", "NULL") or re.fullmatch(r"-?\d+(\.\d+)?", val):
                parts.append(f"DEFAULT {val}")
            else:
                parts.append(f"DEFAULT '{val}'")
        if c["key"] == "PRI":
            parts.append("PK")
        for _, col, ref_table, ref_col in info["fks"]:
            if col == c["name"]:
                parts.append(f"FK -> {ref_table}.{ref_col}")
        if "auto_increment" in c["extra"]:
            parts.append("AUTO_INCREMENT")
        if "VIRTUAL GENERATED" in c["extra"]:
            parts.append("VIRTUAL GENERATED")
        elif "STORED GENERATED" in c["extra"]:
            parts.append("STORED GENERATED")
        lines.append("  ".join(parts).rstrip())

    idx_parts = []
    for idx, meta in info["indexes"].items():
        suffix = " UNIQUE" if meta["unique"] else ""
        idx_parts.append(f"`{idx}`({', '.join(meta['columns'])}){suffix}")
    out = [f"#### `{name}`", "```sql", *lines, "```",
           f"**索引**: {', '.join(idx_parts) if idx_parts else '无'}"]
    if info["fks"]:
        fk_parts = [f"`{n}`({c} -> {rt}.{rc})" for n, c, rt, rc in info["fks"]]
        out.append(f"**外键**: {', '.join(fk_parts)}")
    return "\n".join(out)


def render_module_table(tables):
    lines = ["| 模块 | 表数 | 表 |", "|------|------|-----|"]
    for label, names in MODULES:
        links = ", ".join(f"`{n}`" for n in names)
        lines.append(f"| **{label}** | {len(names)} | {links} |")
    total = sum(len(names) for _, names in MODULES)
    return "\n".join(lines), total


def render_sections(tables):
    blocks = []
    for section in SECTIONS:
        parts = [section["title"], ""]
        for name in section["tables"]:
            if name not in tables:
                parts += [f"#### `{name}`", "", "> 库中不存在该表,待确认。", ""]
                continue
            heading = section.get("heading", {}).get(name, f"#### `{name}`")
            parts.append(heading)
            if name in section.get("before", {}):
                parts += ["", section["before"][name]]
            parts += ["```sql", render_table(name, tables[name]).split("\n", 2)[2]]
            if name in section.get("after", {}):
                note = section["after"][name]
                if section["title"].startswith("### 2.9"):
                    note = f"**备注**: {note}"
                parts += ["", note]
            parts.append("")
        blocks.append("\n".join(parts).rstrip())
    return "\n\n---\n\n".join(blocks)


def parse_doc_columns(text):
    pattern = re.compile(r"^#### `([A-Za-z0-9_]+)`.*?\n```sql\n(.*?)```", re.M | re.S)
    doc = {}
    for m in pattern.finditer(text):
        table = m.group(1)
        cols = []
        for raw in m.group(2).splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("--"):
                continue
            token = line.split()[0]
            if token.endswith(","):
                token = token[:-1]
            if token and token not in cols:
                cols.append(token)
        doc[table] = cols
    return doc


class Report:
    def __init__(self):
        self.groups = {}

    def group(self, name):
        self.groups.setdefault(name, {"checks": 0, "issues": [], "notes": []})

    def check(self, group):
        self.group(group)
        self.groups[group]["checks"] += 1

    def add(self, group, message):
        self.group(group)
        self.groups[group]["issues"].append(message)

    def note(self, group, message, verbose_only=False):
        self.group(group)
        self.groups[group]["notes"].append((message, verbose_only))

    @property
    def total(self):
        return sum(len(g["issues"]) for g in self.groups.values())

    def print(self, verbose=False):
        for name, meta in self.groups.items():
            print(f"[{name}] 检查 {meta['checks']} 项 / 命中 {len(meta['issues'])}")
            for issue in meta["issues"]:
                print(f"  - {issue}")
            for message, verbose_only in meta["notes"]:
                if verbose_only and not verbose:
                    continue
                print(f"  [NOTE] {message}")
            if verbose and not meta["issues"]:
                print(f"  [PASS] {meta['checks']} 项全部通过")
        print(f"total_issues={self.total}")


def _section(text, prefix):
    start = text.index(prefix)
    nxt = text.find("\n## ", start)
    return text[start:] if nxt == -1 else text[start:nxt]


def _rows(block):
    for line in block.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        if all(re.fullmatch(r":?-+:?", c.replace(" ", "")) for c in cells if c):
            continue
        if cells[0] in ("模块", "查询模式", "表", "方法", "操作"):
            continue
        yield cells


def _backticked(value):
    return re.findall(r"`([A-Za-z0-9_]+)`", value)


def _parse_index_specs(cell):
    specs = []
    for inner in re.findall(r"UNIQUE\s*\(([^)]*)\)", cell, re.I):
        cols = [c.strip() for c in inner.split(",") if c.strip()]
        if cols:
            specs.append((tuple(cols), True))
    rest = re.sub(r"UNIQUE\s*\([^)]*\)", "", cell, flags=re.I)
    for inner in re.findall(r"\(([^)]*)\)", rest):
        cols = [c.strip() for c in inner.split(",") if c.strip()]
        if cols and all(re.fullmatch(r"[A-Za-z0-9_]+", c) for c in cols):
            specs.append((tuple(cols), False))
    if not specs:
        cols = _backticked(rest)
        if len(cols) == 1:
            specs.append((tuple(cols), False))
        elif cols and ("普通索引" in cell or "单列索引" in cell):
            for col in cols:
                specs.append(((col,), False))
    return specs


PRUNE_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist",
              "build", "storage", "site-packages", ".next", ".turbo", "coverage",
              ".pytest_cache", ".mypy_cache"}


_REPO_SCAN = {}


def _scan_repo():
    """只遍历仓库一次, 缓存 md / backend py 文件清单(该机器目录遍历很慢)。"""
    if "md" in _REPO_SCAN:
        return _REPO_SCAN["md"], _REPO_SCAN["py"]
    markdown, python = [], []
    backend_root = ROOT / "backend"
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and d not in PRUNE_DIRS
                       and not (Path(dirpath) == ROOT and d == "docs-internal")]
        base = Path(dirpath)
        for name in filenames:
            if name.endswith(".md"):
                markdown.append(base / name)
            elif (name.endswith(".py")
                  and (base == backend_root or backend_root in base.parents)):
                python.append(base / name)
    _REPO_SCAN["md"] = sorted(markdown)
    _REPO_SCAN["py"] = sorted(python)
    return _REPO_SCAN["md"], _REPO_SCAN["py"]


def _markdown_files():
    """对外文档 md 清单(已按目录规则剪枝, 见 _scan_repo)。"""
    return _scan_repo()[0]


def _python_files():
    """backend 下的 .py 源码清单(跳过缓存/虚拟环境/构建产物)。"""
    return _scan_repo()[1]


def _all_indexes(tables):
    out = []
    for table, info in tables.items():
        for idx, meta in info["indexes"].items():
            out.append((table, idx, tuple(meta["columns"]), meta["unique"]))
    return out


def check_structure(text, tables, report):
    group = "1. 表结构(第1/2章)"
    doc = parse_doc_columns(text)
    mod_tables = [n for _, names in MODULES for n in names]
    report.check(group)
    duplicated = sorted({n for n in mod_tables if mod_tables.count(n) > 1})
    missing_mod = sorted(set(tables) - set(mod_tables))
    extra_mod = sorted(set(mod_tables) - set(tables))
    if len(mod_tables) != len(tables):
        report.add(group, f"第1章模块目录总数 {len(mod_tables)} != 库 {len(tables)}")
    if duplicated or missing_mod or extra_mod:
        report.add(group, f"第1章模块目录 duplicated={duplicated} missing={missing_mod} extra={extra_mod}")

    for name in sorted(tables):
        report.check(group)
        if name not in doc:
            report.add(group, f"文档缺少表小节: {name}")
            continue
        actual = [c["name"] for c in tables[name]["columns"]]
        if doc[name] != actual:
            extra = [c for c in doc[name] if c not in actual]
            missing = [c for c in actual if c not in doc[name]]
            detail = "列顺序不一致" if not extra and not missing else f"doc_only={extra} db_only={missing}"
            report.add(group, f"{name}: {detail}")
    for name in sorted(set(doc) - set(tables)):
        report.check(group)
        report.add(group, f"文档有、库中无的表小节: {name}")


def check_indexes(text, tables, report):
    group = "2. 第3章索引声明"
    block = _section(text, "## 3.")
    indexes = _all_indexes(tables)
    for cells in _rows(block):
        cell = " | ".join(cells[1:])
        specs = _parse_index_specs(cell)
        if not specs:
            report.check(group)
            report.add(group, f"{cells[0]}: 无法解析索引声明 `{cell}`")
            continue
        for cols, unique in specs:
            report.check(group)
            found = any(cols == ic and unique == iu for _, _, ic, iu in indexes)
            if not found:
                report.add(group, f"{cells[0]}: {list(cols)} unique={unique} 在库中不存在")


def check_tenant(text, tables, report):
    group = "3. 第6章 tenant_id 覆盖"
    block = _section(text, "## 6.")
    marker = "**无 `tenant_id` 的表**"
    if marker not in block:
        report.check(group)
        report.add(group, "第6章未找到“无 tenant_id 的表”清单")
        return
    tail = block.split(marker, 1)[1]
    claimed = set(_backticked(tail))
    actual = {t for t, info in tables.items()
              if not any(c["name"] == "tenant_id" for c in info["columns"])}
    report.check(group)
    missing = sorted(actual - claimed)
    extra = sorted(claimed - actual)
    if missing:
        report.add(group, f"库中无 tenant_id 但文档未列: {missing}")
    if extra:
        report.add(group, f"文档列为无 tenant_id 但库中有: {extra}")


def check_json(text, tables, report):
    group = "4. 第7章 JSON 字段"
    block = _section(text, "## 7.")
    seen = set()
    for cells in _rows(block):
        names = _backticked(cells[0])
        if not names:
            continue
        table = names[0]
        seen.add(table)
        report.check(group)
        if table not in tables:
            report.add(group, f"{table}: 库中不存在该表")
            continue
        actual = {c["name"] for c in tables[table]["columns"] if c["type"] == "json"}
        listed = set(_backticked(cells[1])) if cells[1].strip() != "—" else set()
        if listed - actual:
            report.add(group, f"{table}: 文档多出 JSON 列 {sorted(listed - actual)}")
        if actual - listed:
            report.add(group, f"{table}: 文档缺少 JSON 列 {sorted(actual - listed)}")
    for table, info in tables.items():
        if any(c["type"] == "json" for c in info["columns"]) and table not in seen:
            report.check(group)
            report.add(group, f"{table}: 有 JSON 列但第7章未列出")


def check_code_paths(report):
    group = "5. 文档代码路径引用"
    report.group(group)  # 即使 0 命中也要出现在报告里
    path_re = re.compile(
        r"(?<![\w/])((?:backend|lumen_[a-z_]+|electron-desktop|frontend|scripts|docs)/"
        r"[A-Za-z0-9_./-]+\.py)")
    for md in sorted(_markdown_files()):
        text = md.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for raw in path_re.findall(line):
                # 教程里的示例占位文件名(让你自己新建的那种), 不是对现状的引用。
                # 例: test_workflow_my_node.py / test_skill_my_stock.py / screenshot_my_page.py
                basename = raw.rsplit("/", 1)[-1]
                if (re.search(r"(?:^|_)my_", basename)
                        or any(x in raw for x in ("xxx", "your", "...", "<", "XXXX"))):
                    continue
                candidates = [ROOT / raw]
                if raw.startswith(("lumen_", "scripts/")):
                    candidates.append(ROOT / "backend" / raw)
                report.check(group)
                if not any(p.exists() for p in candidates):
                    rel = md.relative_to(ROOT).as_posix()
                    report.add(group, f"{rel}:{lineno}: 失效引用 {raw}")


def check_login_examples(report):
    group = "6. 登录示例格式"
    bad_password = re.compile(r"""password['"]?\s*[:=]\s*['"]?admin['"]?(?![0-9A-Za-z_])""")
    for md in sorted(_markdown_files()):
        lines = md.read_text(encoding="utf-8", errors="replace").splitlines()
        rel = md.relative_to(ROOT).as_posix()
        for i, line in enumerate(lines):
            report.check(group)
            if "admin@example.com" in line:
                report.add(group, f"{rel}:{i + 1}: 旧默认账号 admin@example.com")
            if bad_password.search(line):
                report.add(group, f"{rel}:{i + 1}: 旧默认密码 admin")
            if "/auth/login" not in line:
                continue
            window = "\n".join(lines[max(0, i - 5):i + 6])
            if "application/json" in window:
                report.add(group, f"{rel}:{i + 1}: 登录示例使用 application/json")
            if re.search(r"['\"]email['\"]\s*:", window):
                report.add(group, f"{rel}:{i + 1}: 登录示例使用 email 字段")
            if re.search(r"\bjson\s*=", window):
                report.add(group, f"{rel}:{i + 1}: 登录示例使用 json= 请求体")


# ──────────────────────────────────────────────────────────────────────
# 第 7/8 组: 符号存在性 / 调用签名
# ──────────────────────────────────────────────────────────────────────

# 显式豁免表: (python 相对路径, 符号名) -> 豁免理由。
# 只登记“无法用静态索引判断、但人工确认可接受”的引用; 每条都必须写明理由。
# 命中豁免时会以 [NOTE] 打印, 不会静默跳过。
SYMBOL_ALLOWLIST = {
    ("backend/lumen_tasks/eval_tasks.py", "run_rag_eval"):
        "Celery 任务注册名(@celery_app.task(name=...)), 非 Python 符号; 真实函数是 run_eval_task",
    ("backend/tests/unit/test_workflow_node_p2.py", "error_strategy"):
        "工作流节点配置字段名(数据契约), 非该测试文件的 Python 符号",
}


def _assigned_names(node):
    """取赋值语句绑定的名字(支持 a = ..., a, b = ..., a: int = ...)。"""
    targets = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    elif isinstance(node, ast.AugAssign):
        targets = [node.target]
    names = []
    for target in targets:
        for child in ast.walk(target):
            if isinstance(child, ast.Name):
                names.append(child.id)
    return names


def _bound_names(node):
    """收集函数体内的局部绑定名(参数/赋值/for/with/嵌套 def/导入/except)。"""
    names = set()
    for child in ast.walk(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(child.name)
        elif isinstance(child, ast.arg):
            names.add(child.arg)
        elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id)
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            for alias in child.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
        elif isinstance(child, ast.ExceptHandler) and child.name:
            names.add(child.name)
    return names


def _signature(node, rel):
    """把 ast 函数节点压成签名信息, 供第 8 组做参数比对。"""
    a = node.args
    pos = [p.arg for p in list(a.posonlyargs) + list(a.args)]
    default_count = len(a.defaults)
    has_default = ([False] * (len(pos) - default_count)
                   + [True] * default_count)
    return {
        "name": node.name,
        "path": rel,
        "line": node.lineno,
        "pos": pos,
        "pos_default": has_default,
        "kwonly": [(p.arg, d is not None) for p, d in zip(a.kwonlyargs, a.kw_defaults)],
        "vararg": a.vararg is not None,
        "kwarg": a.kwarg is not None,
    }


def build_python_index():
    """用 ast 静态解析 backend 全部 .py, 返回 (符号索引, 函数签名索引)。

    不 import 任何模块, 避免触发连接数据库/加载模型等副作用。
    符号索引: 模块级 def/async def/class、类方法(Class.method)、模块级赋值、
    from x import y 的重导出、__all__ 列出的名字, 以及仅出现在函数体内的局部名。
    函数签名索引: 仅非测试目录的模块级函数(方法无法按裸名调用, 不入索引)。
    """
    symbols = {}
    functions = {}
    for py in _python_files():
        rel = py.relative_to(ROOT).as_posix()
        try:
            tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"),
                             filename=str(py))
        except (SyntaxError, ValueError, OSError):
            continue
        entry = {"defined": set(), "imported": set(), "local": set()}
        exported = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                entry["defined"].add(node.name)
                if not rel.startswith("backend/tests/"):
                    functions.setdefault(node.name, []).append(_signature(node, rel))
            elif isinstance(node, ast.ClassDef):
                entry["defined"].add(node.name)
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        # 含 @property / 被任意装饰器包裹的方法, 名字仍是方法名
                        entry["defined"].add(f"{node.name}.{sub.name}")
                    elif isinstance(sub, (ast.Assign, ast.AnnAssign)):
                        for name in _assigned_names(sub):
                            entry["defined"].add(f"{node.name}.{name}")
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                names = _assigned_names(node)
                entry["defined"].update(names)
                if "__all__" in names:
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            exported.add(sub.value)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        entry["imported"].add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    entry["imported"].add(alias.asname or alias.name.split(".")[0])
        entry["defined"].update(exported)
        entry["local"] = _bound_names(tree) - entry["defined"] - entry["imported"]
        symbols[rel] = entry
    return symbols, functions


def _resolve_module(raw, symbols):
    """把文档里的文件引用解析为唯一模块。

    返回 (相对路径 or None, 歧义候选列表)。解析不到时由第 5 组负责报“路径失效”。
    """
    raw = raw.strip()
    for cand in (raw, "backend/" + raw):
        if cand in symbols:
            return cand, []
    if "/" not in raw:
        hits = [key for key in symbols if key.endswith("/" + raw)]
        if len(hits) == 1:
            return hits[0], []
        return None, sorted(hits)
    return None, []


def _symbol_candidates(entry, sym):
    """给缺失符号找近似候选, 方便人工判断(不自动改文档)。"""
    pool = sorted(entry["defined"] | entry["imported"])
    if "." in sym:
        cls = sym.split(".", 1)[0]
        pool = [name for name in pool if name.startswith(cls + ".")] or pool
    cands = difflib.get_close_matches(sym, pool, n=3, cutoff=0.6)
    short = sym.rsplit(".", 1)[-1]
    # 再补一层“同词尾”候选: create_document -> upload_document / delete_document
    tail = short.split("_")[-1]
    for name in pool:
        if name in cands:
            continue
        short_name = name.rsplit(".", 1)[-1]
        if short_name == tail or short_name.endswith("_" + tail):
            cands.append(name)
    # 再补一层“同词元”候选: stream -> ChatService.stream_chat
    tokens = {token for token in short.split("_") if len(token) > 3}
    for name in pool:
        if name in cands:
            continue
        if tokens & set(name.rsplit(".", 1)[-1].split("_")):
            cands.append(name)
    return cands[:6]


def _symbol_status(entry, sym):
    if sym in entry["defined"] or sym in entry["imported"]:
        return "defined"
    if sym in entry["local"]:
        return "local"
    return None


# 文档里符号引用的三种写法:
#   `backend/x.py` (`sym`)
#   `backend/x.py::sym`
#   `backend/x.py` — `sym` / `backend/x.py`(说明 `sym`)
_PATH_CHARS = r"[A-Za-z0-9_./-]+"
SYMBOL_PATTERNS = [
    re.compile(rf"`(?P<path>{_PATH_CHARS}\.py)`\s*\(\s*`(?P<sym>[A-Za-z_][A-Za-z0-9_.]*)`"),
    re.compile(rf"`(?P<path>{_PATH_CHARS}\.py)::(?P<sym>[A-Za-z_][A-Za-z0-9_.]*)`"),
    re.compile(rf"`(?P<path>{_PATH_CHARS}\.py)`\s*(?:—|-|的)\s*`(?P<sym>[A-Za-z_][A-Za-z0-9_.]*)`"),
    re.compile(rf"`(?P<path>{_PATH_CHARS}\.py)`\s*[(（][^`\n]{{0,24}}`(?P<sym>[A-Za-z_][A-Za-z0-9_.]*)`"),
]


def check_symbols(report, symbols):
    group = "7. 符号存在性"
    report.group(group)
    skipped_ambiguous = 0
    local_only = 0
    # 便于回答“这个符号是不是写错了文件”: 记录同名符号真实所在模块
    module_locations, method_locations = {}, {}
    for module, entry in symbols.items():
        for name in entry["defined"] | entry["imported"]:
            module_locations.setdefault(name, []).append(module)
            if "." in name:
                method_locations.setdefault(name.rsplit(".", 1)[-1], []).append(
                    f"{module}:{name}")
    for md in sorted(_markdown_files()):
        text = md.read_text(encoding="utf-8", errors="replace")
        rel = md.relative_to(ROOT).as_posix()
        seen = set()
        for lineno, line in enumerate(text.splitlines(), 1):
            for pattern in SYMBOL_PATTERNS:
                for match in pattern.finditer(line):
                    raw_path = match.group("path")
                    sym = match.group("sym")
                    if sym.endswith(".py"):
                        continue  # 括号里其实是在列另一个文件, 不是符号
                    if (raw_path, sym) in seen:
                        continue
                    seen.add((raw_path, sym))
                    module, ambiguous = _resolve_module(raw_path, symbols)
                    if module is None:
                        if ambiguous:
                            skipped_ambiguous += 1
                            report.note(group,
                                        f"{rel}:{lineno}: `{raw_path}` 匹配到 {len(ambiguous)} 个同名文件, 跳过",
                                        verbose_only=True)
                        continue
                    report.check(group)
                    verdict = _symbol_status(symbols[module], sym)
                    if verdict is None:
                        reason = SYMBOL_ALLOWLIST.get((module, sym))
                        if reason:
                            report.note(group,
                                        f"{rel}:{lineno}: 豁免 `{sym}`@{module} — {reason}")
                            continue
                        cands = _symbol_candidates(symbols[module], sym)
                        elsewhere = [m for m in module_locations.get(sym, []) if m != module]
                        if "." not in sym:
                            elsewhere += [item for item in method_locations.get(sym, [])
                                          if item.split(":", 1)[0] != module]
                        hints = []
                        if cands:
                            hints.append(f"近似候选: {cands}")
                        if elsewhere:
                            hints.append(f"同名符号存在于: {sorted(set(elsewhere))[:3]}")
                        hint = ("; " + "; ".join(hints)) if hints else ""
                        report.add(group,
                                   f"{rel}:{lineno}: `{sym}` 未在 {module} 中定义{hint}")
                    elif verdict == "local":
                        local_only += 1
                        report.note(group,
                                    f"{rel}:{lineno}: `{sym}` 仅出现在 {module} 的函数体/局部作用域, 非模块级导出",
                                    verbose_only=True)
    report.note(group, f"同名文件歧义跳过 {skipped_ambiguous} 处; 仅局部作用域命中 {local_only} 处")


def _python_blocks(text):
    """产出 markdown 中 ```python / ```py 代码块: (代码首行行号, 代码文本)。"""
    lines = text.splitlines()
    block = None
    start = 0
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if block is None:
            if re.fullmatch(r"```(?:python|py)", stripped):
                block = []
                start = lineno + 1
        elif stripped.startswith("```"):
            yield start, "\n".join(block)
            block = None
        else:
            block.append(line)


def _block_scope(code, known_paths):
    """代码块首行注释常写 `# backend/xxx.py`, 用它把符号查找限定到该模块。"""
    match = re.search(r"#\s*((?:backend/)?[A-Za-z0-9_./-]+\.py)", code)
    if not match:
        return None
    raw = match.group(1)
    hits = [cand for cand in (raw, "backend/" + raw) if cand in known_paths]
    return hits[0] if len(hits) == 1 else None


def _has_ellipsis_call(node):
    """`foo(...)` 表示“此处省略参数”的教学写法, 不是真实调用。"""
    values = list(node.args) + [kw.value for kw in node.keywords]
    return any(isinstance(value, ast.Constant) and value.value is Ellipsis
               for value in values)


def _call_issues(sig, node):
    """比对一次真实调用与函数签名, 返回问题描述列表。"""
    issues = []
    starred = any(isinstance(arg, ast.Starred) for arg in node.args)
    positional = [arg for arg in node.args if not isinstance(arg, ast.Starred)]
    keywords = [kw for kw in node.keywords if kw.arg is not None]
    has_dstar = any(kw.arg is None for kw in node.keywords)
    knames = [kw.arg for kw in keywords]

    if not starred and not sig["vararg"] and len(positional) > len(sig["pos"]):
        issues.append(f"传入 {len(positional)} 个位置参数, 但只接受 {len(sig['pos'])} 个")

    if not has_dstar:
        allowed = set(sig["pos"]) | {name for name, _ in sig["kwonly"]}
        unknown = sorted(set(knames) - allowed)
        if unknown:
            real = sorted(allowed)
            issues.append(f"未知关键字参数 {unknown}; 真实参数 {real}")

    if not starred and not has_dstar:
        duplicated = sorted(set(knames) & set(sig["pos"][:len(positional)]))
        if duplicated:
            issues.append(f"参数 {duplicated} 同时按位置和关键字传入")
        filled = set(sig["pos"][:len(positional)]) | (set(knames) & set(sig["pos"]))
        missing = [name for name, has_default in zip(sig["pos"], sig["pos_default"])
                   if not has_default and name not in filled]
        missing += [name for name, has_default in sig["kwonly"]
                    if not has_default and name not in knames]
        if missing:
            issues.append(f"缺少必填参数 {missing}")
    return issues


def check_signatures(report, functions):
    group = "8. 调用签名一致性"
    report.group(group)
    known_paths = {sig["path"] for sigs in functions.values() for sig in sigs}
    resolved = 0
    not_found = 0
    ambiguous = 0
    unparsable = 0
    for md in sorted(_markdown_files()):
        text = md.read_text(encoding="utf-8", errors="replace")
        rel = md.relative_to(ROOT).as_posix()
        for start, code in _python_blocks(text):
            try:
                tree = ast.parse(textwrap.dedent(code))
            except SyntaxError:
                unparsable += 1
                continue
            local_defs = {node.name for node in ast.walk(tree)
                          if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                               ast.ClassDef))}
            scope = _block_scope(code, known_paths)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                    continue
                name = node.func.id
                if name in local_defs:
                    continue  # 文档里自己定义的教学示例函数, 不是对真实 API 的调用
                if name in BUILTIN_NAMES:
                    continue  # print()/len() 等内置函数, 不属于项目符号
                if _has_ellipsis_call(node):
                    continue  # foo(...) 是省略参数的示例写法
                candidates = [sig for sig in functions.get(name, [])
                              if scope is None or sig["path"] == scope]
                if not candidates:
                    not_found += 1
                    continue
                if len(candidates) > 1:
                    ambiguous += 1
                    report.note(group,
                                f"{rel}:{start + node.lineno - 1}: `{name}()` 在 {len(candidates)} 个模块中重名, 跳过",
                                verbose_only=True)
                    continue
                report.check(group)
                resolved += 1
                sig = candidates[0]
                for issue in _call_issues(sig, node):
                    report.add(group,
                               f"{rel}:{start + node.lineno - 1}: `{name}()` {issue} "
                               f"(定义于 {sig['path']}:{sig['line']})")
    report.note(group,
                f"调用扫描: 已定位并校验 {resolved} 条; 未定位 {not_found} 条(找不到唯一同名函数), "
                f"名不唯一跳过 {ambiguous} 条, 代码块无法解析 {unparsable} 个")


def check(doc_path, verbose=False):
    try:
        conn = connect()
    except pymysql.MySQLError as exc:
        print(f"ERROR: 数据库连接失败({exc});请检查 MYSQL_HOST/MYSQL_PORT/MYSQL_USER/MYSQL_PASSWORD", file=sys.stderr)
        return 2
    try:
        tables = load_snapshot(conn)
    except pymysql.MySQLError as exc:
        print(f"ERROR: 读取 information_schema 失败({exc})", file=sys.stderr)
        return 2
    finally:
        conn.close()

    text = Path(doc_path).read_text(encoding="utf-8")
    report = Report()
    check_structure(text, tables, report)
    check_indexes(text, tables, report)
    check_tenant(text, tables, report)
    check_json(text, tables, report)
    check_code_paths(report)
    check_login_examples(report)
    symbols, functions = build_python_index()
    check_symbols(report, symbols)
    check_signatures(report, functions)
    report.print(verbose=verbose)
    return 0 if report.total == 0 else 1


def write_doc(doc_path):
    conn = connect()
    tables = load_snapshot(conn)
    text = Path(doc_path).read_text(encoding="utf-8")

    module_table, total = render_module_table(tables)
    section2 = render_sections(tables)

    start1 = text.index("## 1. 一览表(按模块)")
    start2 = text.index("## 2. 详细字段")
    start3 = text.index("## 3. 复合索引摘要")

    head = text[:start1]
    head = head.replace("全部 69 张表", f"全部 {total} 张表")
    head = head.replace("**总表数**:70 张", f"**总表数**:{total} 张")
    head = head.replace("**生成时间**:2026-08-06(dev DB 实际 schema)",
                        "**生成时间**:2026-11-04(dev DB 实际 schema)")

    new_text = (
        head
        + "## 1. 一览表(按模块)\n\n"
        + module_table
        + "\n\n---\n\n"
        + "## 2. 详细字段\n\n"
        + section2
        + "\n\n---\n\n"
        + text[start3:]
    )
    new_text = new_text.replace("**最近更新**:2026-08-06", "**最近更新**:2026-11-04")
    Path(doc_path).write_text(new_text, encoding="utf-8")
    print(f"written {doc_path} tables={total}")


def main():
    parser = argparse.ArgumentParser(description="统一复查入口(默认只读 --check)")
    parser.add_argument("--check", action="store_true", help="比对文档与库/代码, 输出偏差清单(默认)")
    parser.add_argument("--write", action="store_true", help="按库快照重写文档第 1/2 章(必须显式传入)")
    parser.add_argument("--doc", default=str(DEFAULT_DOC), help="文档路径")
    parser.add_argument("--verbose", action="store_true", help="同时打印通过项")
    args = parser.parse_args()
    if args.write:
        write_doc(Path(args.doc))
        if not args.check:
            return
    sys.exit(check(Path(args.doc), verbose=args.verbose))


if __name__ == "__main__":
    main()
