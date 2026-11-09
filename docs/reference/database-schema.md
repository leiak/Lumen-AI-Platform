# 数据模型参考

> Lumen AI Platform 全部 78 张表的速查表。
> 想知道某张表存在哪、归哪个模块管、有哪些索引,查这里。

**生成时间**:2026-11-04(dev DB 实际 schema)

**总表数**:78 张
**charset**:utf8mb4 + utf8mb4_0900_ai_ci

---

## 1. 一览表(按模块)

| 模块 | 表数 | 表 |
|------|------|-----|
| **鉴权 / RBAC** | 7 | `users`, `tenants`, `roles`, `permissions`, `role_permissions`, `audit_logs`, `operation_logs` |
| **Chat / Agent** | 5 | `agents`, `agent_knowledge_bases`, `agent_tools`, `conversations`, `messages` |
| **Agent Team** | 4 | `agent_teams`, `agent_team_members`, `agent_team_routes`, `agent_team_runs` |
| **Memory** | 2 | `conversation_memories`, `global_memories` |
| **Knowledge Base** | 4 | `knowledge_bases`, `documents`, `document_chunks`, `document_folders` |
| **FAQ** | 1 | `faq_entries` |
| **Model Config** | 2 | `model_configs`, `multimodal_embedding_configs` |
| **Image Generation** | 2 | `generated_images`, `image_assets` |
| **TTS** | 1 | `generated_audios` |
| **Subtitle** | 1 | `subtitles` |
| **Video** | 1 | `generated_videos` |
| **Stock Assets** | 2 | `stock_assets`, `stock_musics` |
| **PPT** | 1 | `ppt_tasks` |
| **Workflow** | 6 | `workflows`, `workflow_runs`, `workflow_node_runs`, `workflow_schedules`, `workflow_templates`, `workflow_versions` |
| **Failed Tasks** | 1 | `failed_tasks` |
| **NLP Training** | 3 | `nlp_classification`, `nlp_annotation`, `nlp_qa` |
| **Vision Training** | 2 | `vision_classification`, `vision_image` |
| **Skill / Marketplace** | 3 | `skills`, `installed_skills`, `skill_marketplace` |
| **Playbook** | 1 | `playbooks` |
| **MCP** | 3 | `mcp_servers`, `mcp_tools`, `mcp_tool_executions` |
| **Notification** | 1 | `notifications` |
| **External App (Widget)** | 2 | `external_apps`, `external_visitors` |
| **Customer CRM** | 3 | `customers`, `customer_field_definitions`, `customer_follow_ups` |
| **Wx Publisher** | 6 | `wx_accounts`, `wx_templates`, `wx_drafts`, `wx_draft_sections`, `wx_materials`, `wx_publish_records` |
| **Text2SQL** | 2 | `text2sql_data_sources`, `text2sql_queries` |
| **Eval (M37)** | 4 | `eval_datasets`, `eval_dataset_items`, `eval_runs`, `eval_run_results` |
| **LLM / Embedding 日志** | 2 | `llm_call_logs`, `embedding_call_logs` |
| **Settings** | 4 | `system_settings`, `security_settings`, `system_configs`, `query_logs` |
| **Workspace** | 2 | `workspaces`, `workspace_member_permissions` |

---

## 2. 详细字段

### 2.1 鉴权 / RBAC

#### `users`
```sql
username              varchar(50)   NOT NULL
email                 varchar(100)  NOT NULL
hashed_password       varchar(255)  NOT NULL
full_name             varchar(100)  NULL
is_active             tinyint(1)    NULL
is_superuser          tinyint(1)    NULL
tenant_id             int           NOT NULL  FK -> tenants.id
users_dedup_email     varchar(255)  NULL  VIRTUAL GENERATED
users_dedup_username  varchar(50)   NULL  VIRTUAL GENERATED
id                    int           NOT NULL  PK  AUTO_INCREMENT
created_at            datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at            datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_users_email`(email), `ix_users_id`(id), `ix_users_tenant_id`(tenant_id), `ix_users_username`(username), `PRIMARY`(id) UNIQUE
**外键**: `users_ibfk_1`(tenant_id -> tenants.id)

#### `tenants`
```sql
name        varchar(100)  NOT NULL
code        varchar(50)   NOT NULL
status      tinyint(1)    NULL
max_users   int           NULL
id          int           NOT NULL  PK  AUTO_INCREMENT
created_at  datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at  datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_tenants_code`(code) UNIQUE, `ix_tenants_id`(id), `ix_tenants_name`(name), `PRIMARY`(id) UNIQUE

#### `roles`
```sql
name             varchar(50)   NOT NULL
description      varchar(200)  NULL
is_active        tinyint(1)    NULL
roles_dedup_key  varchar(50)   NULL  VIRTUAL GENERATED
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_roles_id`(id), `PRIMARY`(id) UNIQUE

#### `permissions`
```sql
name        varchar(50)  NOT NULL
resource    varchar(50)  NULL
action      varchar(50)  NULL
id          int          NOT NULL  PK  AUTO_INCREMENT
created_at  datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at  datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_permissions_id`(id), `name`(name) UNIQUE, `PRIMARY`(id) UNIQUE

#### `role_permissions`
```sql
role_id        int  NOT NULL  PK  FK -> roles.id
permission_id  int  NOT NULL  PK  FK -> permissions.id
```
**索引**: `permission_id`(permission_id), `PRIMARY`(role_id, permission_id) UNIQUE
**外键**: `role_permissions_ibfk_1`(role_id -> roles.id), `role_permissions_ibfk_2`(permission_id -> permissions.id)

RBAC 三件套。MVP 阶段 `roles` 表暂空(用 `is_superuser` 简化为二档)。详见 [RBAC 文档](../architecture/05-auth-rbac.md)。

#### `audit_logs`
```sql
user_id        int           NULL  FK -> users.id
tenant_id      int           NULL  FK -> tenants.id
username       varchar(100)  NULL
action         varchar(50)   NOT NULL
resource_type  varchar(50)   NULL
resource_id    varchar(100)  NULL
details        json          NULL
ip_address     varchar(50)   NULL
user_agent     varchar(500)  NULL
status         varchar(20)   NULL
error_message  text          NULL
duration_ms    int           NULL
id             int           NOT NULL  PK  AUTO_INCREMENT
created_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_audit_action_time`(action, created_at), `idx_audit_tenant_time`(tenant_id, created_at), `idx_audit_user_time`(user_id, created_at), `ix_audit_logs_id`(id), `ix_audit_logs_tenant_id`(tenant_id), `ix_audit_logs_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `audit_logs_ibfk_1`(user_id -> users.id), `audit_logs_ibfk_2`(tenant_id -> tenants.id)

#### `operation_logs`
```sql
tenant_id      int           NULL  FK -> tenants.id
module         varchar(50)   NOT NULL
action         varchar(50)   NOT NULL
operator       varchar(100)  NULL
target         varchar(200)  NULL
method         varchar(20)   NULL
path           varchar(500)  NULL
request_data   json          NULL
response_data  json          NULL
status_code    int           NULL
duration_ms    int           NULL
level          varchar(20)   NULL
id             int           NOT NULL  PK  AUTO_INCREMENT
created_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_oplog_module`(module, created_at), `idx_oplog_tenant_time`(tenant_id, created_at), `ix_operation_logs_id`(id), `ix_operation_logs_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `operation_logs_ibfk_1`(tenant_id -> tenants.id)

审计日志(管理员操作)。**当前为空表**,schema 已就位,集成待补。

---

### 2.2 Chat / Agent

#### `agents`
```sql
name                  varchar(100)  NOT NULL
description           text          NULL
prompt_template       text          NOT NULL
model_name            varchar(50)   NULL
temperature           int           NULL
tenant_id             int           NOT NULL  FK -> tenants.id
is_active             tinyint(1)    NULL
config                json          NULL
kb_retrieval_config   json          NULL
memory_policy         varchar(32)   NOT NULL
memory_window_size    int           NOT NULL
memory_max_tokens     int           NOT NULL
memory_compression    tinyint(1)    NOT NULL
tool_choice           varchar(32)   NOT NULL
tool_choice_required  tinyint(1)    NOT NULL
allowed_tools         json          NULL
id                    int           NOT NULL  PK  AUTO_INCREMENT
created_at            datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at            datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_agents_id`(id), `ix_agents_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `agents_ibfk_1`(tenant_id -> tenants.id)

#### `agent_knowledge_bases`
```sql
agent_id           int       NOT NULL  FK -> agents.id
knowledge_base_id  int       NOT NULL  FK -> knowledge_bases.id
id                 int       NOT NULL  PK  AUTO_INCREMENT
created_at         datetime  NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime  NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_agent_knowledge_bases_agent_id`(agent_id), `ix_agent_knowledge_bases_id`(id), `ix_agent_knowledge_bases_knowledge_base_id`(knowledge_base_id), `PRIMARY`(id) UNIQUE
**外键**: `agent_knowledge_bases_ibfk_1`(agent_id -> agents.id), `agent_knowledge_bases_ibfk_2`(knowledge_base_id -> knowledge_bases.id)

#### `agent_tools`
```sql
agent_id     int           NOT NULL  FK -> agents.id
tool_name    varchar(100)  NOT NULL
tool_config  json          NULL
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_agent_tools_agent_id`(agent_id), `ix_agent_tools_id`(id), `PRIMARY`(id) UNIQUE
**外键**: `agent_tools_ibfk_1`(agent_id -> agents.id)

#### `conversations`
```sql
title                varchar(200)  NULL
user_id              int           NULL  FK -> users.id
tenant_id            int           NOT NULL  FK -> tenants.id
agent_id             int           NULL  FK -> agents.id
team_id              int           NULL  FK -> agent_teams.id
external_app_id      int           NULL  FK -> external_apps.id
external_visitor_id  int           NULL  FK -> external_visitors.id
created_at           datetime      NULL
updated_at           datetime      NULL
deleted_at           datetime      NULL
last_run_id          int           NULL  FK -> agent_team_runs.id
id                   int           NOT NULL  PK  AUTO_INCREMENT
```
**索引**: `agent_id`(agent_id), `ix_conversations_external_app_id`(external_app_id), `ix_conversations_external_visitor_id`(external_visitor_id), `ix_conversations_id`(id), `ix_conversations_team_id`(team_id), `ix_conversations_user_id`(user_id), `last_run_id`(last_run_id), `PRIMARY`(id) UNIQUE, `tenant_id`(tenant_id)
**外键**: `conversations_ibfk_1`(tenant_id -> tenants.id), `conversations_ibfk_2`(external_app_id -> external_apps.id), `conversations_ibfk_3`(last_run_id -> agent_team_runs.id), `conversations_ibfk_4`(external_visitor_id -> external_visitors.id), `conversations_ibfk_5`(user_id -> users.id), `conversations_ibfk_6`(team_id -> agent_teams.id), `conversations_ibfk_7`(agent_id -> agents.id)

#### `messages`
```sql
conversation_id  int          NOT NULL  FK -> conversations.id
role             varchar(20)  NOT NULL
content          text         NOT NULL
msg_metadata     text         NULL
run_id           int          NULL  FK -> agent_team_runs.id
created_at       datetime     NULL
id               int          NOT NULL  PK  AUTO_INCREMENT
updated_at       datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_messages_conv_created`(conversation_id, created_at), `ix_messages_id`(id), `ix_messages_run_id`(run_id), `PRIMARY`(id) UNIQUE
**外键**: `messages_ibfk_1`(conversation_id -> conversations.id), `messages_ibfk_2`(run_id -> agent_team_runs.id)

---

### 2.3 Knowledge Base

#### `knowledge_bases`
```sql
name                       varchar(100)  NOT NULL
description                text          NULL
tenant_id                  int           NOT NULL  FK -> tenants.id
workspace_id               int           NULL  FK -> workspaces.id  FK -> workspaces.id
embedding_model            varchar(50)   NULL
embedding_model_config_id  int           NULL  FK -> model_configs.id
multimodal_enabled         int           NOT NULL
multimodal_config_id       int           NULL  FK -> multimodal_embedding_configs.id  FK -> multimodal_embedding_configs.id
status                     varchar(20)   NULL
search_weights             json          NULL
default_parser             varchar(20)   NULL
chunk_size                 int           NULL
chunk_overlap              int           NULL
id                         int           NOT NULL  PK  AUTO_INCREMENT
created_at                 datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at                 datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_kb_multimodal_config`(multimodal_config_id), `idx_kb_workspace`(workspace_id), `ix_knowledge_bases_embedding_model_config_id`(embedding_model_config_id), `ix_knowledge_bases_id`(id), `ix_knowledge_bases_multimodal_config_id`(multimodal_config_id), `ix_knowledge_bases_tenant_id`(tenant_id), `ix_knowledge_bases_workspace_id`(workspace_id), `PRIMARY`(id) UNIQUE
**外键**: `fk_kb_multimodal_config`(multimodal_config_id -> multimodal_embedding_configs.id), `fk_kb_workspace`(workspace_id -> workspaces.id), `knowledge_bases_ibfk_1`(tenant_id -> tenants.id), `knowledge_bases_ibfk_2`(workspace_id -> workspaces.id), `knowledge_bases_ibfk_3`(embedding_model_config_id -> model_configs.id), `knowledge_bases_ibfk_4`(multimodal_config_id -> multimodal_embedding_configs.id)

#### `documents`
```sql
filename                   varchar(255)  NOT NULL
file_path                  varchar(500)  NOT NULL
file_type                  varchar(100)  NULL
file_size                  int           NULL
asset_storage_key          varchar(500)  NULL
storage_backend            varchar(20)   NULL
doc_type                   varchar(20)   NOT NULL
sheet_count                int           NULL
page_count                 int           NULL
content                    text          NULL
doc_metadata               json          NULL
status                     varchar(20)   NULL
error_message              text          NULL
chunk_count                int           NULL
knowledge_base_id          int           NOT NULL  FK -> knowledge_bases.id
folder_id                  int           NULL  FK -> document_folders.id  FK -> document_folders.id
created_by                 int           NULL  FK -> users.id
embedding_model_config_id  int           NULL  FK -> model_configs.id
id                         int           NOT NULL  PK  AUTO_INCREMENT
created_at                 datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at                 datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_documents_folder`(folder_id), `ix_documents_created_by`(created_by), `ix_documents_embedding_model_config_id`(embedding_model_config_id), `ix_documents_folder_id`(folder_id), `ix_documents_id`(id), `ix_documents_knowledge_base_id`(knowledge_base_id), `PRIMARY`(id) UNIQUE
**外键**: `documents_ibfk_1`(knowledge_base_id -> knowledge_bases.id), `documents_ibfk_2`(folder_id -> document_folders.id), `documents_ibfk_3`(created_by -> users.id), `documents_ibfk_4`(embedding_model_config_id -> model_configs.id), `fk_documents_folder`(folder_id -> document_folders.id)

#### `document_chunks`
```sql
content           text          NOT NULL
chunk_index       int           NULL
vector_id         varchar(100)  NULL
chunk_metadata    json          NULL
document_id       int           NOT NULL  FK -> documents.id
modality          varchar(20)   NOT NULL
sheet_name        varchar(100)  NULL
page_number       int           NULL
image_caption     text          NULL
embedding_status  varchar(20)   NOT NULL
id                int           NOT NULL  PK  AUTO_INCREMENT
created_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_doc_chunks_doc_page`(document_id, page_number), `idx_doc_chunks_doc_sheet`(document_id, sheet_name), `ix_document_chunks_document_id`(document_id), `ix_document_chunks_embedding_status`(embedding_status), `ix_document_chunks_id`(id), `ix_document_chunks_modality`(modality), `ix_document_chunks_page_number`(page_number), `ix_document_chunks_sheet_name`(sheet_name), `ix_document_chunks_vector_id`(vector_id), `PRIMARY`(id) UNIQUE
**外键**: `document_chunks_ibfk_1`(document_id -> documents.id)

**`document_chunks` 没有向量列**:向量在 FAISS index 里持久化,`document_chunks` 只存文本 + 元数据。

#### `document_folders`
```sql
knowledge_base_id  int           NOT NULL  FK -> knowledge_bases.id
parent_id          int           NULL  FK -> document_folders.id
name               varchar(100)  NOT NULL
description        text          NULL
order_index        int           NOT NULL
created_by         int           NULL  FK -> users.id
deleted_at         datetime      NULL
id                 int           NOT NULL  PK  AUTO_INCREMENT
created_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `idx_folders_deleted_at`(deleted_at), `idx_folders_kb`(knowledge_base_id), `idx_folders_parent`(parent_id), `ix_document_folders_id`(id), `PRIMARY`(id) UNIQUE
**外键**: `document_folders_ibfk_1`(knowledge_base_id -> knowledge_bases.id), `document_folders_ibfk_2`(parent_id -> document_folders.id), `document_folders_ibfk_3`(created_by -> users.id)

---

### 2.4 Workflow

#### `workflows`
```sql
name         varchar(100)  NOT NULL
description  text          NULL
definition   json          NOT NULL
tenant_id    int           NOT NULL  FK -> tenants.id
is_active    tinyint(1)    NULL
version      int           NOT NULL  DEFAULT 0
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_workflow_tenant_active_created`(tenant_id, is_active, created_at), `ix_workflows_id`(id), `ix_workflows_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `workflows_ibfk_1`(tenant_id -> tenants.id)

**注意**:`definition` 是 JSON(整张画布的快照)。

#### `workflow_runs`
```sql
workflow_id     int          NOT NULL  FK -> workflows.id
status          varchar(20)  NULL
trigger_source  varchar(20)  NOT NULL  DEFAULT 'manual'
input_data      json         NULL
output_data     json         NULL
error_message   text         NULL
started_at      datetime     NULL  DEFAULT CURRENT_TIMESTAMP
finished_at     datetime     NULL
id              int          NOT NULL  PK  AUTO_INCREMENT
created_at      datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at      datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_workflow_run_workflow_started`(workflow_id, started_at), `idx_workflow_run_workflow_status`(workflow_id, status), `ix_workflow_runs_id`(id), `ix_workflow_runs_workflow_id`(workflow_id), `PRIMARY`(id) UNIQUE
**外键**: `workflow_runs_ibfk_1`(workflow_id -> workflows.id)

#### `workflow_node_runs`
```sql
run_id           int           NOT NULL  FK -> workflow_runs.id
node_id          varchar(100)  NOT NULL
node_type        varchar(50)   NOT NULL
status           varchar(20)   NULL
input_data       json          NULL
output_data      json          NULL
error_message    text          NULL
started_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
finished_at      datetime      NULL
execution_order  int           NULL
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_node_run_run_node`(run_id, node_id) UNIQUE, `ix_workflow_node_runs_id`(id), `ix_workflow_node_runs_run_id`(run_id), `PRIMARY`(id) UNIQUE
**外键**: `workflow_node_runs_ibfk_1`(run_id -> workflow_runs.id)

#### `workflow_schedules`
```sql
workflow_id      int           NOT NULL  FK -> workflows.id
tenant_id        int           NOT NULL  FK -> tenants.id
name             varchar(100)  NOT NULL
cron_expression  varchar(100)  NOT NULL
input_data       json          NULL
is_active        tinyint(1)    NULL
last_run_at      datetime      NULL
next_run_at      datetime      NULL
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_schedule_workflow_active`(workflow_id, is_active), `ix_workflow_schedules_id`(id), `ix_workflow_schedules_tenant_id`(tenant_id), `ix_workflow_schedules_workflow_id`(workflow_id), `PRIMARY`(id) UNIQUE
**外键**: `workflow_schedules_ibfk_1`(workflow_id -> workflows.id), `workflow_schedules_ibfk_2`(tenant_id -> tenants.id)

#### `workflow_templates`
```sql
name           varchar(100)  NOT NULL
description    text          NULL
category       varchar(50)   NOT NULL
tags           json          NULL
workflow_json  json          NOT NULL
author_id      int           NOT NULL  FK -> users.id
author_name    varchar(100)  NULL
tenant_id      int           NULL  FK -> tenants.id
downloads      int           NOT NULL
id             int           NOT NULL  PK  AUTO_INCREMENT
created_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_wftemplate_category`(category), `ix_workflow_templates_author_id`(author_id), `ix_workflow_templates_category`(category), `ix_workflow_templates_id`(id), `ix_workflow_templates_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `workflow_templates_ibfk_1`(author_id -> users.id), `workflow_templates_ibfk_2`(tenant_id -> tenants.id)

#### `workflow_versions`
```sql
workflow_id          int           NOT NULL  FK -> workflows.id
version              int           NOT NULL
definition_snapshot  json          NOT NULL
change_summary       varchar(500)  NULL
created_by_user_id   int           NULL  FK -> users.id
id                   int           NOT NULL  PK  AUTO_INCREMENT
created_at           datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at           datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by_user_id`(created_by_user_id), `idx_workflow_version_unique`(workflow_id, version) UNIQUE, `ix_workflow_versions_id`(id), `ix_workflow_versions_workflow_id`(workflow_id), `PRIMARY`(id) UNIQUE
**外键**: `workflow_versions_ibfk_1`(workflow_id -> workflows.id), `workflow_versions_ibfk_2`(created_by_user_id -> users.id)

---

### 2.5 Eval (M37)

#### `eval_datasets`
```sql
kb_id        int           NOT NULL  FK -> knowledge_bases.id
tenant_id    int           NULL  FK -> tenants.id
name         varchar(200)  NOT NULL
description  text          NULL
source       varchar(20)   NOT NULL
is_active    int           NOT NULL
created_by   int           NULL  FK -> users.id
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `ix_eval_datasets_id`(id), `ix_eval_datasets_kb_active`(kb_id, is_active), `ix_eval_datasets_kb_id`(kb_id), `ix_eval_datasets_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `eval_datasets_ibfk_1`(kb_id -> knowledge_bases.id), `eval_datasets_ibfk_2`(tenant_id -> tenants.id), `eval_datasets_ibfk_3`(created_by -> users.id)

#### `eval_dataset_items`
```sql
dataset_id        int          NOT NULL  FK -> eval_datasets.id
query             text         NOT NULL
expected_doc_ids  json         NOT NULL
expected_answer   text         NULL
answer_keywords   json         NULL
category          varchar(64)  NULL
difficulty        varchar(20)  NULL
notes             text         NULL
id                int          NOT NULL  PK  AUTO_INCREMENT
created_at        datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at        datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_eval_dataset_items_category`(category), `ix_eval_dataset_items_dataset_id`(dataset_id), `ix_eval_dataset_items_ds_category`(dataset_id, category), `ix_eval_dataset_items_id`(id), `PRIMARY`(id) UNIQUE
**外键**: `eval_dataset_items_ibfk_1`(dataset_id -> eval_datasets.id)

#### `eval_runs`
```sql
dataset_id       int          NOT NULL  FK -> eval_datasets.id
config_json      json         NOT NULL
status           varchar(20)  NOT NULL
total_items      int          NOT NULL
completed_items  int          NOT NULL
metrics_json     json         NULL
report_markdown  text         NULL
error_message    text         NULL
started_at       datetime     NULL
finished_at      datetime     NULL
created_by       int          NULL  FK -> users.id
trace_id         varchar(36)  NULL
id               int          NOT NULL  PK  AUTO_INCREMENT
created_at       datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `idx_eval_run_ds_time`(dataset_id, created_at), `idx_eval_run_status_time`(status, created_at), `ix_eval_runs_dataset_id`(dataset_id), `ix_eval_runs_id`(id), `ix_eval_runs_trace_id`(trace_id), `PRIMARY`(id) UNIQUE
**外键**: `eval_runs_ibfk_1`(dataset_id -> eval_datasets.id), `eval_runs_ibfk_2`(created_by -> users.id)

#### `eval_run_results`
```sql
run_id                  int       NOT NULL  FK -> eval_runs.id
item_id                 int       NOT NULL  FK -> eval_dataset_items.id
query                   text      NOT NULL
retrieved_doc_ids       json      NOT NULL
retrieval_scores        json      NOT NULL
retrieved_contexts      json      NULL
answer                  text      NULL
retrieval_metrics       json      NOT NULL
answer_metrics          json      NULL
llm_judge_calls         json      NULL
latency_ms              int       NULL
embedding_call_log_ids  json      NULL
error_message           text      NULL
id                      int       NOT NULL  PK  AUTO_INCREMENT
created_at              datetime  NULL  DEFAULT CURRENT_TIMESTAMP
updated_at              datetime  NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_eval_result_run_item`(run_id, item_id), `ix_eval_run_results_id`(id), `ix_eval_run_results_item_id`(item_id), `ix_eval_run_results_run_id`(run_id), `PRIMARY`(id) UNIQUE
**外键**: `eval_run_results_ibfk_1`(run_id -> eval_runs.id), `eval_run_results_ibfk_2`(item_id -> eval_dataset_items.id)

---

### 2.6 External App

#### `external_apps`
```sql
tenant_id                int           NOT NULL  FK -> tenants.id
name                     varchar(100)  NOT NULL
app_key                  varchar(64)   NOT NULL
app_secret_hash          varchar(255)  NOT NULL
allowed_origins          json          NOT NULL
allowed_agent_ids        json          NOT NULL
allowed_team_ids         json          NOT NULL
scopes                   varchar(255)  NOT NULL
rate_limit_per_min       int           NOT NULL
is_active                tinyint(1)    NOT NULL
description              text          NULL
created_by               int           NULL  FK -> users.id
last_used_at             datetime      NULL
external_apps_dedup_key  varchar(64)   NULL  VIRTUAL GENERATED
id                       int           NOT NULL  PK  AUTO_INCREMENT
created_at               datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at               datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `app_key`(app_key) UNIQUE, `created_by`(created_by), `ix_external_apps_id`(id), `ix_external_apps_tenant_active`(tenant_id, is_active), `ix_external_apps_tenant_created`(tenant_id, created_at), `ix_external_apps_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `external_apps_ibfk_1`(tenant_id -> tenants.id), `external_apps_ibfk_2`(created_by -> users.id)

#### `external_visitors`
```sql
app_id            int           NOT NULL  FK -> external_apps.id
visitor_id        varchar(64)   NOT NULL
display_name      varchar(100)  NULL
visitor_metadata  json          NULL
first_seen_at     datetime      NOT NULL
last_seen_at      datetime      NOT NULL
id                int           NOT NULL  PK  AUTO_INCREMENT
created_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_external_visitors_app_id`(app_id), `ix_external_visitors_app_lastseen`(app_id, last_seen_at), `ix_external_visitors_id`(id), `PRIMARY`(id) UNIQUE, `uq_external_visitors_app_visitor`(app_id, visitor_id) UNIQUE
**外键**: `external_visitors_ibfk_1`(app_id -> external_apps.id)

---

### 2.7 LLM / Embedding 日志

#### `llm_call_logs`(M26)

详见 [llm-call-logs.md](../modules/llm-call-logs.md) § 3.1。

**51 列**,完整字段见下方清单。
```sql
call_id                 varchar(36)   NOT NULL
parent_call_id          varchar(36)   NULL
trace_id                varchar(36)   NOT NULL
call_type               varchar(64)   NOT NULL
call_index              int           NOT NULL
tenant_id               int           NULL  FK -> tenants.id
user_id                 int           NULL  FK -> users.id
username                varchar(100)  NULL
client_app              varchar(50)   NULL
conversation_id         int           NULL  FK -> conversations.id
message_id              int           NULL  FK -> messages.id
agent_id                int           NULL  FK -> agents.id
team_id                 int           NULL  FK -> agent_teams.id
team_member_id          int           NULL
workflow_id             int           NULL  FK -> workflows.id
workflow_run_id         int           NULL  FK -> workflow_runs.id
workflow_node_id        varchar(64)   NULL
image_id                int           NULL  FK -> generated_images.id
model_type              varchar(50)   NULL
model_name              varchar(100)  NOT NULL
model_config_id         int           NULL  FK -> model_configs.id
temperature             float         NULL
max_tokens              int           NULL
system_messages         json          NULL
user_message            text          NULL
messages                json          NULL
tools                   json          NULL
extra_params            json          NULL
input_chars             int           NULL
input_tokens_estimate   int           NULL
response_content        text          NULL
finish_reason           varchar(50)   NULL
tool_calls              json          NULL
output_chars            int           NULL
output_tokens_estimate  int           NULL
token_usage             json          NULL
started_at              datetime      NOT NULL
finished_at             datetime      NULL
duration_ms             int           NULL
first_token_latency_ms  int           NULL
status                  varchar(20)   NULL
error_type              varchar(100)  NULL
error_message           text          NULL
retry_count             int           NULL
request_ip              varchar(50)   NULL
user_agent              varchar(500)  NULL
extra                   json          NULL
archived_at             datetime      NULL
id                      int           NOT NULL  PK  AUTO_INCREMENT
created_at              datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at              datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_lcl_conv_time`(conversation_id, created_at), `idx_lcl_model_time`(model_name, created_at), `idx_lcl_module_time`(call_type, created_at), `idx_lcl_status_time`(status, created_at), `idx_lcl_tenant_time`(tenant_id, created_at), `idx_lcl_trace`(trace_id, call_index), `idx_lcl_workflow`(workflow_id, workflow_run_id), `ix_llm_call_logs_agent_id`(agent_id), `ix_llm_call_logs_call_id`(call_id) UNIQUE, `ix_llm_call_logs_conversation_id`(conversation_id), `ix_llm_call_logs_id`(id), `ix_llm_call_logs_image_id`(image_id), `ix_llm_call_logs_message_id`(message_id), `ix_llm_call_logs_model_config_id`(model_config_id), `ix_llm_call_logs_parent_call_id`(parent_call_id), `ix_llm_call_logs_status`(status), `ix_llm_call_logs_team_id`(team_id), `ix_llm_call_logs_tenant_id`(tenant_id), `ix_llm_call_logs_trace_id`(trace_id), `ix_llm_call_logs_user_id`(user_id), `ix_llm_call_logs_workflow_id`(workflow_id), `ix_llm_call_logs_workflow_run_id`(workflow_run_id), `PRIMARY`(id) UNIQUE
**外键**: `llm_call_logs_ibfk_1`(tenant_id -> tenants.id), `llm_call_logs_ibfk_10`(model_config_id -> model_configs.id), `llm_call_logs_ibfk_2`(user_id -> users.id), `llm_call_logs_ibfk_3`(conversation_id -> conversations.id), `llm_call_logs_ibfk_4`(message_id -> messages.id), `llm_call_logs_ibfk_5`(agent_id -> agents.id), `llm_call_logs_ibfk_6`(team_id -> agent_teams.id), `llm_call_logs_ibfk_7`(workflow_id -> workflows.id), `llm_call_logs_ibfk_8`(workflow_run_id -> workflow_runs.id), `llm_call_logs_ibfk_9`(image_id -> generated_images.id)

**保留**:90 天软删 + 180 天硬删(retention scheduler)。

#### `embedding_call_logs`(M27)

详见 [llm-call-logs.md](../modules/llm-call-logs.md) § 3.2。

不存向量、不存完整文本。
```sql
call_id            varchar(36)   NOT NULL
parent_call_id     varchar(36)   NULL
trace_id           varchar(36)   NOT NULL
call_type          varchar(64)   NOT NULL
call_index         int           NOT NULL
tenant_id          int           NULL  FK -> tenants.id
user_id            int           NULL  FK -> users.id
username           varchar(100)  NULL
client_app         varchar(50)   NULL
conversation_id    int           NULL  FK -> conversations.id
agent_id           int           NULL  FK -> agents.id
team_id            int           NULL  FK -> agent_teams.id
workflow_id        int           NULL  FK -> workflows.id
workflow_run_id    int           NULL  FK -> workflow_runs.id
workflow_node_id   varchar(64)   NULL
knowledge_base_id  int           NULL  FK -> knowledge_bases.id
model_type         varchar(50)   NULL
model_name         varchar(100)  NOT NULL
model_config_id    int           NULL  FK -> model_configs.id
text_preview       varchar(200)  NULL
text_chars         int           NULL
is_batch           tinyint(1)    NOT NULL
batch_size         int           NULL
embedding_dim      int           NULL
embedding_bytes    int           NULL
started_at         datetime      NOT NULL
finished_at        datetime      NULL
duration_ms        int           NULL
status             varchar(20)   NULL
error_type         varchar(100)  NULL
error_message      text          NULL
retry_count        int           NULL
request_ip         varchar(50)   NULL
user_agent         varchar(500)  NULL
extra              json          NULL
archived_at        datetime      NULL
id                 int           NOT NULL  PK  AUTO_INCREMENT
created_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_ecl_call_type_time`(call_type, created_at), `idx_ecl_kb`(knowledge_base_id, created_at), `idx_ecl_model_time`(model_config_id, created_at), `idx_ecl_status_time`(status, created_at), `idx_ecl_tenant_time`(tenant_id, created_at), `idx_ecl_trace`(trace_id, call_index), `ix_embedding_call_logs_agent_id`(agent_id), `ix_embedding_call_logs_call_id`(call_id) UNIQUE, `ix_embedding_call_logs_conversation_id`(conversation_id), `ix_embedding_call_logs_id`(id), `ix_embedding_call_logs_knowledge_base_id`(knowledge_base_id), `ix_embedding_call_logs_model_config_id`(model_config_id), `ix_embedding_call_logs_parent_call_id`(parent_call_id), `ix_embedding_call_logs_status`(status), `ix_embedding_call_logs_team_id`(team_id), `ix_embedding_call_logs_tenant_id`(tenant_id), `ix_embedding_call_logs_trace_id`(trace_id), `ix_embedding_call_logs_user_id`(user_id), `ix_embedding_call_logs_workflow_id`(workflow_id), `ix_embedding_call_logs_workflow_run_id`(workflow_run_id), `PRIMARY`(id) UNIQUE
**外键**: `embedding_call_logs_ibfk_1`(tenant_id -> tenants.id), `embedding_call_logs_ibfk_2`(user_id -> users.id), `embedding_call_logs_ibfk_3`(conversation_id -> conversations.id), `embedding_call_logs_ibfk_4`(agent_id -> agents.id), `embedding_call_logs_ibfk_5`(team_id -> agent_teams.id), `embedding_call_logs_ibfk_6`(workflow_id -> workflows.id), `embedding_call_logs_ibfk_7`(workflow_run_id -> workflow_runs.id), `embedding_call_logs_ibfk_8`(knowledge_base_id -> knowledge_bases.id), `embedding_call_logs_ibfk_9`(model_config_id -> model_configs.id)

---

### 2.8 Notification

#### `notifications`
```sql
id             int           NOT NULL  PK  AUTO_INCREMENT
user_id        int           NOT NULL  FK -> users.id
type           varchar(32)   NOT NULL
title          varchar(200)  NOT NULL
body           text          NULL
resource_type  varchar(32)   NULL
resource_id    int           NULL
metadata_json  json          NULL
read_at        datetime      NULL
created_at     datetime      NOT NULL
```
**索引**: `ix_notifications_user_id`(user_id), `ix_notifications_user_unread_created`(user_id, read_at, created_at), `PRIMARY`(id) UNIQUE
**外键**: `notifications_ibfk_1`(user_id -> users.id)

`(user_id, read_at, created_at)` — 一个索引顶三个查询

---

### 2.9 其他重要表

#### `model_configs`
```sql
name                     varchar(100)  NOT NULL
model_type               varchar(50)   NOT NULL
model_name               varchar(100)  NOT NULL
base_url                 varchar(500)  NULL
api_key                  varchar(200)  NULL
api_version              varchar(50)   NULL
temperature              float         NULL
max_tokens               int           NULL
timeout                  int           NULL
is_default               tinyint(1)    NULL
is_active                tinyint(1)    NULL
is_chat                  tinyint(1)    NULL
is_embedding             tinyint(1)    NULL
is_image_generation      tinyint(1)    NULL
is_tts                   tinyint(1)    NULL
is_subtitle_generation   tinyint(1)    NULL
is_video                 tinyint(1)    NULL
tenant_id                int           NULL
description              text          NULL
model_configs_dedup_key  varchar(300)  NULL  VIRTUAL GENERATED
id                       int           NOT NULL  PK  AUTO_INCREMENT
created_at               datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at               datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_model_configs_id`(id), `PRIMARY`(id) UNIQUE, `uq_model_configs_tenant_type_name`(tenant_id, model_type, model_name) UNIQUE

**备注**: 系统模型池

#### `multimodal_embedding_configs`
```sql
name            varchar(100)  NOT NULL
description     text          NULL
provider        varchar(50)   NOT NULL
model_name      varchar(100)  NOT NULL
config          json          NULL
dimension       int           NULL
base_url        varchar(500)  NULL
api_key         varchar(200)  NULL
enabled         tinyint(1)    NOT NULL
is_default      tinyint(1)    NOT NULL
tenant_id       int           NULL
mec_dedup_name  varchar(255)  NULL  VIRTUAL GENERATED
id              int           NOT NULL  PK  AUTO_INCREMENT
created_at      datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at      datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_mec_provider_enabled`(provider, enabled), `ix_multimodal_embedding_configs_id`(id), `ix_multimodal_embedding_configs_is_default`(is_default), `ix_multimodal_embedding_configs_provider`(provider), `ix_multimodal_embedding_configs_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE, `uq_mec_tenant_name`(tenant_id, name) UNIQUE

#### `skill_marketplace`
```sql
name         varchar(100)  NOT NULL
category     varchar(50)   NOT NULL
type         varchar(20)   NOT NULL  DEFAULT 'prompt'
description  text          NULL
content      text          NULL
type_config  json          NULL
version      varchar(20)   NULL
provider     varchar(100)  NULL
downloads    int           NULL
rating       varchar(10)   NULL
meta_data    json          NULL
is_verified  int           NULL
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
id           int           NOT NULL  PK  AUTO_INCREMENT
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_marketplace_category`(category), `ix_skill_marketplace_category`(category), `ix_skill_marketplace_id`(id), `ix_skill_marketplace_type`(type), `PRIMARY`(id) UNIQUE

**备注**: 15 个 seed + 用户贡献

#### `skills`
```sql
name              varchar(100)  NOT NULL
description       text          NULL
category          varchar(50)   NULL
content           text          NULL
type              varchar(20)   NULL
is_builtin        tinyint(1)    NULL
is_active         tinyint(1)    NULL
version           varchar(20)   NULL
tenant_id         int           NULL  FK -> tenants.id
created_at        datetime      NULL
updated_at        datetime      NULL
skills_dedup_key  varchar(100)  NULL  VIRTUAL GENERATED
id                int           NOT NULL  PK  AUTO_INCREMENT
```
**索引**: `ix_skills_id`(id), `ix_skills_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `skills_ibfk_1`(tenant_id -> tenants.id)

#### `installed_skills`
```sql
tenant_id             int          NOT NULL  FK -> tenants.id
marketplace_skill_id  int          NOT NULL  FK -> skill_marketplace.id
skill_id              int          NULL  FK -> skills.id
status                varchar(20)  NULL
installed_at          datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at            datetime     NULL  DEFAULT CURRENT_TIMESTAMP
id                    int          NOT NULL  PK  AUTO_INCREMENT
created_at            datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_installed_tenant_marketplace`(tenant_id, marketplace_skill_id) UNIQUE, `ix_installed_skills_id`(id), `ix_installed_skills_tenant_id`(tenant_id), `marketplace_skill_id`(marketplace_skill_id), `PRIMARY`(id) UNIQUE, `skill_id`(skill_id)
**外键**: `installed_skills_ibfk_1`(tenant_id -> tenants.id), `installed_skills_ibfk_2`(marketplace_skill_id -> skill_marketplace.id), `installed_skills_ibfk_3`(skill_id -> skills.id)

**备注**: 跨租户复用

#### `playbooks`
```sql
tenant_id     int           NOT NULL  FK -> tenants.id
name          varchar(100)  NOT NULL
description   text          NULL
yaml_content  text          NOT NULL
style_tokens  json          NULL
scope         json          NULL
is_builtin    tinyint(1)    NOT NULL
created_by    int           NULL  FK -> users.id
id            int           NOT NULL  PK  AUTO_INCREMENT
created_at    datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at    datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `ix_playbooks_id`(id), `ix_playbooks_name`(name), `ix_playbooks_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE, `uq_playbook_tenant_name`(tenant_id, name) UNIQUE
**外键**: `playbooks_ibfk_1`(tenant_id -> tenants.id), `playbooks_ibfk_2`(created_by -> users.id)

#### `stock_assets`
```sql
name         varchar(120)  NOT NULL
category     varchar(40)   NOT NULL
tags         json          NULL
file_path    varchar(500)  NOT NULL
mime_type    varchar(50)   NOT NULL
file_size    int           NOT NULL
width        int           NULL
height       int           NULL
source       varchar(20)   NOT NULL
pexels_id    int           NULL
tenant_id    int           NULL
description  text          NULL
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_stock_assets_category`(category), `ix_stock_assets_category_created`(category, created_at), `ix_stock_assets_id`(id), `ix_stock_assets_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE

**备注**: 30 张预置 + 用户上传

#### `stock_musics`
```sql
name              varchar(120)  NOT NULL
category          varchar(40)   NOT NULL
description       text          NULL
file_path         varchar(500)  NOT NULL
mime_type         varchar(50)   NOT NULL
file_size         int           NOT NULL
duration_seconds  float         NOT NULL
source            varchar(20)   NOT NULL
tenant_id         int           NULL
id                int           NOT NULL  PK  AUTO_INCREMENT
created_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_stock_musics_category`(category), `ix_stock_musics_category_created`(category, created_at), `ix_stock_musics_id`(id), `ix_stock_musics_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE

#### `image_assets`
```sql
document_id        int           NOT NULL  FK -> documents.id
chunk_id           int           NULL  FK -> document_chunks.id
original_doc_page  int           NULL
storage_key        varchar(500)  NOT NULL
width              int           NULL
height             int           NULL
mime_type          varchar(50)   NULL
file_size          int           NULL
caption            text          NULL
embedding_status   varchar(20)   NOT NULL
id                 int           NOT NULL  PK  AUTO_INCREMENT
created_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_image_assets_doc_created`(document_id, created_at), `ix_image_assets_chunk_id`(chunk_id), `ix_image_assets_document_id`(document_id), `ix_image_assets_id`(id), `PRIMARY`(id) UNIQUE
**外键**: `image_assets_ibfk_1`(document_id -> documents.id), `image_assets_ibfk_2`(chunk_id -> document_chunks.id)

#### `generated_images`
```sql
tenant_id        int           NOT NULL  FK -> tenants.id
user_id          int           NOT NULL  FK -> users.id
model_config_id  int           NOT NULL  FK -> model_configs.id
batch_id         varchar(36)   NULL
prompt           text          NOT NULL
negative_prompt  text          NULL
size             varchar(20)   NOT NULL
n                int           NOT NULL
quality          varchar(20)   NULL
style            varchar(20)   NULL
params           json          NULL
file_path        varchar(500)  NOT NULL
file_size        int           NOT NULL
mime_type        varchar(50)   NOT NULL
width            int           NULL
height           int           NULL
thumbnail        mediumblob    NULL
status           varchar(20)   NOT NULL
error_message    text          NULL
duration_ms      int           NULL
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_gen_images_tenant_status_created`(tenant_id, status, created_at), `ix_generated_images_batch_id`(batch_id), `ix_generated_images_id`(id), `ix_generated_images_model_config_id`(model_config_id), `ix_generated_images_tenant_id`(tenant_id), `ix_generated_images_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `generated_images_ibfk_1`(tenant_id -> tenants.id), `generated_images_ibfk_2`(user_id -> users.id), `generated_images_ibfk_3`(model_config_id -> model_configs.id)

#### `generated_audios`
```sql
tenant_id        int           NOT NULL  FK -> tenants.id
user_id          int           NOT NULL  FK -> users.id
conversation_id  int           NULL  FK -> conversations.id
model_config_id  int           NOT NULL  FK -> model_configs.id
playbook_id      int           NULL  FK -> playbooks.id
text             text          NOT NULL
voice            varchar(100)  NOT NULL
speed            varchar(10)   NOT NULL
format           varchar(10)   NOT NULL
params           json          NULL
file_path        varchar(500)  NOT NULL
file_size        int           NOT NULL
mime_type        varchar(50)   NOT NULL
duration_ms      int           NULL
char_count       int           NOT NULL
cost_usd         varchar(20)   NULL
status           varchar(20)   NOT NULL
error_message    text          NULL
started_at       datetime      NULL
finished_at      datetime      NULL
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_gen_audios_tenant_status_created`(tenant_id, status, created_at), `ix_generated_audios_conversation_id`(conversation_id), `ix_generated_audios_id`(id), `ix_generated_audios_model_config_id`(model_config_id), `ix_generated_audios_playbook_id`(playbook_id), `ix_generated_audios_tenant_id`(tenant_id), `ix_generated_audios_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `generated_audios_ibfk_1`(tenant_id -> tenants.id), `generated_audios_ibfk_2`(user_id -> users.id), `generated_audios_ibfk_3`(conversation_id -> conversations.id), `generated_audios_ibfk_4`(model_config_id -> model_configs.id), `generated_audios_ibfk_5`(playbook_id -> playbooks.id)

#### `subtitles`
```sql
tenant_id    int          NOT NULL  FK -> tenants.id
user_id      int          NOT NULL  FK -> users.id
tts_job_id   int          NULL  FK -> generated_audios.id
source_type  varchar(20)  NOT NULL
language     varchar(10)  NOT NULL
format       varchar(10)  NOT NULL
content      text         NOT NULL
cue_count    int          NOT NULL
duration_ms  int          NOT NULL
char_count   int          NOT NULL
id           int          NOT NULL  PK  AUTO_INCREMENT
created_at   datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_subtitles_id`(id), `ix_subtitles_tenant_created`(tenant_id, created_at), `ix_subtitles_tenant_id`(tenant_id), `ix_subtitles_tts_job_id`(tts_job_id), `ix_subtitles_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `subtitles_ibfk_1`(tenant_id -> tenants.id), `subtitles_ibfk_2`(user_id -> users.id), `subtitles_ibfk_3`(tts_job_id -> generated_audios.id)

#### `generated_videos`
```sql
tenant_id           int           NOT NULL  FK -> tenants.id
user_id             int           NOT NULL  FK -> users.id
conversation_id     int           NULL  FK -> conversations.id
model_config_id     int           NULL  FK -> model_configs.id
playbook_id         int           NULL  FK -> playbooks.id
source_audio_id     int           NULL  FK -> generated_audios.id
source_subtitle_id  int           NULL  FK -> subtitles.id
source_images       json          NULL
resolution          varchar(20)   NOT NULL
fps                 int           NOT NULL
params              json          NULL
file_path           varchar(500)  NOT NULL
file_size           int           NOT NULL
mime_type           varchar(50)   NOT NULL
duration_ms         int           NULL
thumbnail           mediumblob    NULL
status              varchar(20)   NOT NULL
error_message       text          NULL
started_at          datetime      NULL
finished_at         datetime      NULL
id                  int           NOT NULL  PK  AUTO_INCREMENT
created_at          datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at          datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_gen_videos_tenant_status_created`(tenant_id, status, created_at), `ix_generated_videos_conversation_id`(conversation_id), `ix_generated_videos_id`(id), `ix_generated_videos_model_config_id`(model_config_id), `ix_generated_videos_playbook_id`(playbook_id), `ix_generated_videos_source_audio_id`(source_audio_id), `ix_generated_videos_source_subtitle_id`(source_subtitle_id), `ix_generated_videos_tenant_id`(tenant_id), `ix_generated_videos_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `generated_videos_ibfk_1`(tenant_id -> tenants.id), `generated_videos_ibfk_2`(user_id -> users.id), `generated_videos_ibfk_3`(conversation_id -> conversations.id), `generated_videos_ibfk_4`(model_config_id -> model_configs.id), `generated_videos_ibfk_5`(playbook_id -> playbooks.id), `generated_videos_ibfk_6`(source_audio_id -> generated_audios.id), `generated_videos_ibfk_7`(source_subtitle_id -> subtitles.id)

#### `ppt_tasks`
```sql
task_id          varchar(64)                                        NOT NULL
tenant_id        int                                                NOT NULL  FK -> tenants.id
user_id          int                                                NOT NULL  FK -> users.id
conversation_id  int                                                NULL  FK -> conversations.id
title            varchar(255)                                       NOT NULL
status           enum('pending','processing','completed','failed')  NOT NULL
mode             enum('frontend','backend')                         NOT NULL
style            varchar(32)                                        NOT NULL
include_charts   int                                                NOT NULL
file_url         varchar(512)                                       NULL
error            text                                               NULL
schema_json      text                                               NULL
id               int                                                NOT NULL  PK  AUTO_INCREMENT
created_at       datetime                                           NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime                                           NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_ppt_tasks_conversation_id`(conversation_id), `ix_ppt_tasks_id`(id), `ix_ppt_tasks_task_id`(task_id) UNIQUE, `ix_ppt_tasks_tenant_id`(tenant_id), `ix_ppt_tasks_tenant_status`(tenant_id, status), `ix_ppt_tasks_user_created`(user_id, created_at), `ix_ppt_tasks_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `ppt_tasks_ibfk_1`(tenant_id -> tenants.id), `ppt_tasks_ibfk_2`(user_id -> users.id), `ppt_tasks_ibfk_3`(conversation_id -> conversations.id)

#### `text2sql_data_sources`
```sql
tenant_id        int           NOT NULL  FK -> tenants.id
name             varchar(100)  NOT NULL
db_name          varchar(64)   NOT NULL
table_allowlist  json          NULL
field_allowlist  json          NULL
max_rows         int           NOT NULL
timeout_ms       int           NOT NULL
description      text          NULL
is_active        int           NOT NULL
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_text2sql_data_sources_id`(id), `ix_text2sql_data_sources_tenant_id`(tenant_id), `ix_text2sql_ds_tenant_active`(tenant_id, is_active), `PRIMARY`(id) UNIQUE
**外键**: `text2sql_data_sources_ibfk_1`(tenant_id -> tenants.id)

**备注**: 加密存 connection_uri

#### `text2sql_queries`
```sql
tenant_id         int          NOT NULL  FK -> tenants.id
user_id           int          NOT NULL  FK -> users.id
data_source_id    int          NOT NULL  FK -> text2sql_data_sources.id
question          text         NOT NULL
generated_sql     text         NULL
attempts          int          NOT NULL
status            varchar(20)  NOT NULL
error_type        varchar(40)  NULL
error_message     text         NULL
rows_json         json         NULL
columns_json      json         NULL
row_count         int          NULL
truncated         int          NOT NULL
explanation       text         NULL
confidence        int          NULL
duration_ms       int          NULL
generate_call_id  varchar(36)  NULL
explain_call_id   varchar(36)  NULL
id                int          NOT NULL  PK  AUTO_INCREMENT
created_at        datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at        datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_text2sql_queries_data_source_created`(data_source_id, created_at), `ix_text2sql_queries_data_source_id`(data_source_id), `ix_text2sql_queries_generate_call_id`(generate_call_id), `ix_text2sql_queries_id`(id), `ix_text2sql_queries_tenant_id`(tenant_id), `ix_text2sql_queries_tenant_status_created`(tenant_id, status, created_at), `ix_text2sql_queries_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `text2sql_queries_ibfk_1`(tenant_id -> tenants.id), `text2sql_queries_ibfk_2`(user_id -> users.id), `text2sql_queries_ibfk_3`(data_source_id -> text2sql_data_sources.id)

**备注**: 树形追问

#### `wx_accounts`
```sql
tenant_id                int           NOT NULL  FK -> tenants.id
user_id                  int           NOT NULL  FK -> users.id
app_id                   varchar(50)   NOT NULL
app_secret_encrypted     blob          NOT NULL
name                     varchar(100)  NOT NULL
account_type             varchar(20)   NOT NULL
is_mock                  tinyint(1)    NOT NULL
access_token             varchar(512)  NULL
access_token_expires_at  datetime      NULL
ip_whitelist             text          NULL
last_verified_at         datetime      NULL
is_active                tinyint(1)    NOT NULL
wx_accounts_dedup_key    varchar(50)   NULL  VIRTUAL GENERATED
id                       int           NOT NULL  PK  AUTO_INCREMENT
created_at               datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at               datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_wx_accounts_tenant_active`(tenant_id, is_active), `ix_wx_accounts_id`(id), `ix_wx_accounts_tenant_id`(tenant_id), `ix_wx_accounts_user_id`(user_id), `PRIMARY`(id) UNIQUE, `uk_wx_accounts_tenant_appid`(tenant_id, app_id) UNIQUE
**外键**: `wx_accounts_ibfk_1`(tenant_id -> tenants.id), `wx_accounts_ibfk_2`(user_id -> users.id)

**备注**: 公众号账号

#### `wx_templates`
```sql
tenant_id      int           NOT NULL  FK -> tenants.id
name           varchar(100)  NOT NULL
category       varchar(50)   NOT NULL
description    varchar(500)  NULL
html_body      longtext      NOT NULL
css_variables  json          NOT NULL
preview_html   longtext      NULL
thumbnail      mediumblob    NULL
is_system      tinyint(1)    NOT NULL
created_by     int           NOT NULL  FK -> users.id
usage_count    int           NOT NULL
id             int           NOT NULL  PK  AUTO_INCREMENT
created_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `idx_wx_templates_tenant_category`(tenant_id, category), `ix_wx_templates_category`(category), `ix_wx_templates_id`(id), `ix_wx_templates_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `wx_templates_ibfk_1`(tenant_id -> tenants.id), `wx_templates_ibfk_2`(created_by -> users.id)

#### `wx_drafts`
```sql
tenant_id         int           NOT NULL  FK -> tenants.id
user_id           int           NOT NULL  FK -> users.id
account_id        int           NULL  FK -> wx_accounts.id
template_id       int           NULL  FK -> wx_templates.id
title             varchar(200)  NOT NULL
summary           varchar(500)  NULL
author            varchar(50)   NULL
content_markdown  longtext      NOT NULL
content_html      longtext      NULL
cover_image_id    int           NULL  FK -> generated_images.id
cover_url         varchar(500)  NULL
status            varchar(20)   NOT NULL
kb_id             int           NULL  FK -> knowledge_bases.id
tags              json          NULL
scheduled_at      datetime      NULL
published_at      datetime      NULL
wechat_media_id   varchar(100)  NULL
error_message     text          NULL
id                int           NOT NULL  PK  AUTO_INCREMENT
created_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at        datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_wx_drafts_tenant_status`(tenant_id, status), `idx_wx_drafts_tenant_updated`(tenant_id, updated_at), `ix_wx_drafts_account_id`(account_id), `ix_wx_drafts_cover_image_id`(cover_image_id), `ix_wx_drafts_id`(id), `ix_wx_drafts_kb_id`(kb_id), `ix_wx_drafts_scheduled_at`(scheduled_at), `ix_wx_drafts_status`(status), `ix_wx_drafts_template_id`(template_id), `ix_wx_drafts_tenant_id`(tenant_id), `ix_wx_drafts_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `wx_drafts_ibfk_1`(tenant_id -> tenants.id), `wx_drafts_ibfk_2`(user_id -> users.id), `wx_drafts_ibfk_3`(account_id -> wx_accounts.id), `wx_drafts_ibfk_4`(template_id -> wx_templates.id), `wx_drafts_ibfk_5`(cover_image_id -> generated_images.id), `wx_drafts_ibfk_6`(kb_id -> knowledge_bases.id)

#### `wx_draft_sections`
```sql
tenant_id           int           NOT NULL  FK -> tenants.id
draft_id            int           NOT NULL  FK -> wx_drafts.id
order_index         int           NOT NULL
heading             varchar(200)  NULL
content_markdown    longtext      NOT NULL
content_html        longtext      NULL
ai_prompt           text          NULL
ai_model_config_id  int           NULL  FK -> model_configs.id
id                  int           NOT NULL  PK  AUTO_INCREMENT
created_at          datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at          datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ai_model_config_id`(ai_model_config_id), `ix_wx_draft_sections_draft_id`(draft_id), `ix_wx_draft_sections_id`(id), `ix_wx_draft_sections_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE, `uk_wx_draft_sections_draft_order`(draft_id, order_index) UNIQUE
**外键**: `wx_draft_sections_ibfk_1`(tenant_id -> tenants.id), `wx_draft_sections_ibfk_2`(draft_id -> wx_drafts.id), `wx_draft_sections_ibfk_3`(ai_model_config_id -> model_configs.id)

#### `wx_materials`
```sql
tenant_id    int           NOT NULL  FK -> tenants.id
user_id      int           NOT NULL  FK -> users.id
title        varchar(200)  NOT NULL
content      longtext      NOT NULL
source_type  varchar(20)   NOT NULL
kb_chunk_id  int           NULL  FK -> document_chunks.id
tags         json          NULL
is_used      tinyint(1)    NOT NULL
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_wx_materials_tenant_source`(tenant_id, source_type), `ix_wx_materials_id`(id), `ix_wx_materials_kb_chunk_id`(kb_chunk_id), `ix_wx_materials_source_type`(source_type), `ix_wx_materials_tenant_id`(tenant_id), `ix_wx_materials_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `wx_materials_ibfk_1`(tenant_id -> tenants.id), `wx_materials_ibfk_2`(user_id -> users.id), `wx_materials_ibfk_3`(kb_chunk_id -> document_chunks.id)

#### `wx_publish_records`
```sql
tenant_id        int           NOT NULL  FK -> tenants.id
draft_id         int           NOT NULL  FK -> wx_drafts.id
account_id       int           NOT NULL  FK -> wx_accounts.id
user_id          int           NOT NULL  FK -> users.id
wechat_media_id  varchar(100)  NULL
wechat_msg_id    varchar(100)  NULL
status           varchar(20)   NOT NULL
error_code       varchar(50)   NULL
error_message    text          NULL
duration_ms      int           NULL
started_at       datetime      NULL
completed_at     datetime      NULL
id               int           NOT NULL  PK  AUTO_INCREMENT
created_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at       datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `account_id`(account_id), `ix_wx_publish_records_draft_id`(draft_id), `ix_wx_publish_records_id`(id), `ix_wx_publish_records_status`(status), `ix_wx_publish_records_tenant_id`(tenant_id), `ix_wx_publish_records_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `wx_publish_records_ibfk_1`(tenant_id -> tenants.id), `wx_publish_records_ibfk_2`(draft_id -> wx_drafts.id), `wx_publish_records_ibfk_3`(account_id -> wx_accounts.id), `wx_publish_records_ibfk_4`(user_id -> users.id)

#### `customers`
```sql
tenant_id          int           NOT NULL  FK -> tenants.id
owner_user_id      int           NOT NULL  FK -> users.id
created_by         int           NOT NULL  FK -> users.id
name               varchar(100)  NOT NULL
phone              varchar(50)   NULL
email              varchar(200)  NULL
wechat             varchar(100)  NULL
avatar_url         varchar(500)  NULL
gender             varchar(10)   NULL
birthday           date          NULL
address            varchar(500)  NULL
company_name       varchar(200)  NULL
company_position   varchar(100)  NULL
industry           varchar(100)  NULL
company_size       varchar(50)   NULL
company_website    varchar(500)  NULL
level              varchar(20)   NOT NULL
source             varchar(50)   NULL
tags               json          NULL
custom_fields      json          NULL
remark             text          NULL
last_follow_up_at  datetime      NULL
next_follow_up_at  datetime      NULL
is_active          tinyint(1)    NOT NULL
id                 int           NOT NULL  PK  AUTO_INCREMENT
created_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `idx_customers_tenant_active_updated`(tenant_id, is_active, updated_at), `idx_customers_tenant_level`(tenant_id, level), `idx_customers_tenant_next_follow`(tenant_id, next_follow_up_at), `idx_customers_tenant_owner`(tenant_id, owner_user_id), `idx_customers_tenant_phone`(tenant_id, phone), `ix_customers_company_name`(company_name), `ix_customers_id`(id), `ix_customers_industry`(industry), `ix_customers_last_follow_up_at`(last_follow_up_at), `ix_customers_level`(level), `ix_customers_name`(name), `ix_customers_next_follow_up_at`(next_follow_up_at), `ix_customers_owner_user_id`(owner_user_id), `ix_customers_phone`(phone), `ix_customers_source`(source), `ix_customers_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `customers_ibfk_1`(tenant_id -> tenants.id), `customers_ibfk_2`(owner_user_id -> users.id), `customers_ibfk_3`(created_by -> users.id)

**备注**: 客户档案

#### `customer_field_definitions`
```sql
tenant_id      int           NOT NULL  FK -> tenants.id
field_key      varchar(50)   NOT NULL
field_label    varchar(100)  NOT NULL
field_type     varchar(20)   NOT NULL
options        json          NULL
required       tinyint(1)    NOT NULL
order_index    int           NOT NULL
is_active      tinyint(1)    NOT NULL
created_by     int           NOT NULL  FK -> users.id
cfd_dedup_key  varchar(50)   NULL  VIRTUAL GENERATED
id             int           NOT NULL  PK  AUTO_INCREMENT
created_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `created_by`(created_by), `idx_customer_fields_tenant_active`(tenant_id, is_active, order_index), `ix_customer_field_definitions_id`(id), `ix_customer_field_definitions_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE, `uk_customer_fields_tenant_key`(tenant_id, field_key) UNIQUE
**外键**: `customer_field_definitions_ibfk_1`(tenant_id -> tenants.id), `customer_field_definitions_ibfk_2`(created_by -> users.id)

**备注**: 6 种字段类型

#### `customer_follow_ups`
```sql
tenant_id          int          NOT NULL  FK -> tenants.id
customer_id        int          NOT NULL  FK -> customers.id
user_id            int          NOT NULL  FK -> users.id
follow_up_type     varchar(30)  NOT NULL
content            text         NOT NULL
next_step          text         NULL
next_follow_up_at  datetime     NULL
ai_suggested       tinyint(1)   NOT NULL
id                 int          NOT NULL  PK  AUTO_INCREMENT
created_at         datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_follow_ups_customer_created`(customer_id, created_at), `ix_customer_follow_ups_customer_id`(customer_id), `ix_customer_follow_ups_follow_up_type`(follow_up_type), `ix_customer_follow_ups_id`(id), `ix_customer_follow_ups_tenant_id`(tenant_id), `ix_customer_follow_ups_user_id`(user_id), `PRIMARY`(id) UNIQUE
**外键**: `customer_follow_ups_ibfk_1`(tenant_id -> tenants.id), `customer_follow_ups_ibfk_2`(customer_id -> customers.id), `customer_follow_ups_ibfk_3`(user_id -> users.id)

**备注**: 跟进记录

#### `faq_entries`
```sql
knowledge_base_id          int           NOT NULL  FK -> knowledge_bases.id
question                   text          NOT NULL
answer                     text          NOT NULL
category                   varchar(50)   NULL
tags                       json          NULL
vector_id                  varchar(100)  NULL
document_id                int           NOT NULL  FK -> documents.id
chunk_id                   int           NOT NULL  FK -> document_chunks.id
embedding_model_config_id  int           NULL  FK -> model_configs.id
created_by                 int           NULL  FK -> users.id
id                         int           NOT NULL  PK  AUTO_INCREMENT
created_at                 datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at                 datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `chunk_id`(chunk_id), `created_by`(created_by), `document_id`(document_id), `embedding_model_config_id`(embedding_model_config_id), `ix_faq_entries_category`(category), `ix_faq_entries_id`(id), `ix_faq_entries_kb`(knowledge_base_id), `ix_faq_entries_kb_category`(knowledge_base_id, category), `ix_faq_entries_knowledge_base_id`(knowledge_base_id), `PRIMARY`(id) UNIQUE
**外键**: `faq_entries_ibfk_1`(knowledge_base_id -> knowledge_bases.id), `faq_entries_ibfk_2`(document_id -> documents.id), `faq_entries_ibfk_3`(chunk_id -> document_chunks.id), `faq_entries_ibfk_4`(embedding_model_config_id -> model_configs.id), `faq_entries_ibfk_5`(created_by -> users.id)

#### `nlp_qa`
```sql
question    text      NOT NULL
answer      text      NOT NULL
tenant_id   int       NOT NULL  FK -> tenants.id
id          int       NOT NULL  PK  AUTO_INCREMENT
created_at  datetime  NULL  DEFAULT CURRENT_TIMESTAMP
updated_at  datetime  NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_nlp_qa_id`(id), `ix_nlp_qa_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `nlp_qa_ibfk_1`(tenant_id -> tenants.id)

**备注**: FAQ 风格问答对

#### `nlp_classification`
```sql
name         varchar(100)  NOT NULL
description  text          NULL
keywords     json          NULL
tenant_id    int           NOT NULL  FK -> tenants.id
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_nlp_classification_id`(id), `ix_nlp_classification_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `nlp_classification_ibfk_1`(tenant_id -> tenants.id)

#### `nlp_annotation`
```sql
content            text      NOT NULL
classification_id  int       NOT NULL  FK -> nlp_classification.id
tenant_id          int       NOT NULL  FK -> tenants.id
id                 int       NOT NULL  PK  AUTO_INCREMENT
created_at         datetime  NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime  NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `classification_id`(classification_id), `ix_nlp_annotation_id`(id), `ix_nlp_annotation_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `nlp_annotation_ibfk_1`(classification_id -> nlp_classification.id), `nlp_annotation_ibfk_2`(tenant_id -> tenants.id)

#### `vision_classification`
```sql
name         varchar(100)  NOT NULL
description  varchar(500)  NULL
tenant_id    int           NOT NULL  FK -> tenants.id
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_vision_classification_id`(id), `ix_vision_classification_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `vision_classification_ibfk_1`(tenant_id -> tenants.id)

#### `vision_image`
```sql
filename           varchar(255)  NOT NULL
file_path          varchar(500)  NOT NULL
classification_id  int           NOT NULL  FK -> vision_classification.id
features           json          NULL
tenant_id          int           NOT NULL  FK -> tenants.id
id                 int           NOT NULL  PK  AUTO_INCREMENT
created_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_vision_image_classification_id`(classification_id), `ix_vision_image_id`(id), `ix_vision_image_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `vision_image_ibfk_1`(classification_id -> vision_classification.id), `vision_image_ibfk_2`(tenant_id -> tenants.id)

#### `mcp_servers`
```sql
id            int           NOT NULL  PK  AUTO_INCREMENT
tenant_id     int           NOT NULL  FK -> tenants.id
name          varchar(100)  NOT NULL
url           varchar(500)  NOT NULL
auth_token    varchar(500)  NULL
status        varchar(20)   NULL
capabilities  json          NULL
config        json          NULL
created_at    datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at    datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_mcp_tenant_name`(tenant_id, name) UNIQUE, `ix_mcp_servers_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `mcp_servers_ibfk_1`(tenant_id -> tenants.id)

#### `mcp_tools`
```sql
id             int           NOT NULL  PK  AUTO_INCREMENT
tenant_id      int           NOT NULL  FK -> tenants.id
server_id      int           NOT NULL  FK -> mcp_servers.id
name           varchar(100)  NOT NULL
description    text          NULL
input_schema   json          NOT NULL
output_schema  json          NULL
is_enabled     int           NULL
created_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at     datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_mcp_tool_name`(tenant_id, name) UNIQUE, `idx_mcp_tool_tenant_server`(tenant_id, server_id), `ix_mcp_tools_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE, `server_id`(server_id)
**外键**: `mcp_tools_ibfk_1`(tenant_id -> tenants.id), `mcp_tools_ibfk_2`(server_id -> mcp_servers.id)

#### `mcp_tool_executions`
```sql
id                 int          NOT NULL  PK  AUTO_INCREMENT
tenant_id          int          NOT NULL  FK -> tenants.id
tool_id            int          NOT NULL  FK -> mcp_tools.id
server_id          int          NOT NULL  FK -> mcp_servers.id
input_data         json         NOT NULL
output_data        json         NULL
error              text         NULL
status             varchar(20)  NULL
execution_time_ms  int          NULL
created_at         datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_mcp_exec_created`(created_at), `idx_mcp_exec_tenant_tool`(tenant_id, tool_id), `ix_mcp_tool_executions_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE, `server_id`(server_id), `tool_id`(tool_id)
**外键**: `mcp_tool_executions_ibfk_1`(tenant_id -> tenants.id), `mcp_tool_executions_ibfk_2`(tool_id -> mcp_tools.id), `mcp_tool_executions_ibfk_3`(server_id -> mcp_servers.id)

#### `agent_teams`
```sql
name               varchar(100)  NOT NULL
description        text          NULL
manager_agent_id   int           NOT NULL  FK -> agents.id
tenant_id          int           NOT NULL  FK -> tenants.id
is_active          tinyint(1)    NOT NULL
route_policy       varchar(32)   NOT NULL
aggregator_prompt  text          NULL
config             json          NULL
id                 int           NOT NULL  PK  AUTO_INCREMENT
created_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at         datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_agentteam_tenant_active`(tenant_id, is_active), `ix_agent_teams_id`(id), `ix_agent_teams_manager_agent_id`(manager_agent_id), `ix_agent_teams_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `agent_teams_ibfk_1`(manager_agent_id -> agents.id), `agent_teams_ibfk_2`(tenant_id -> tenants.id)

#### `agent_team_members`
```sql
team_id     int          NOT NULL  FK -> agent_teams.id
agent_id    int          NOT NULL  FK -> agents.id
role        varchar(64)  NOT NULL
priority    int          NOT NULL
is_active   tinyint(1)   NOT NULL
config      json         NULL
id          int          NOT NULL  PK  AUTO_INCREMENT
created_at  datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at  datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_member_team_agent`(team_id, agent_id), `ix_agent_team_members_agent_id`(agent_id), `ix_agent_team_members_id`(id), `ix_agent_team_members_team_id`(team_id), `PRIMARY`(id) UNIQUE
**外键**: `agent_team_members_ibfk_1`(team_id -> agent_teams.id), `agent_team_members_ibfk_2`(agent_id -> agents.id)

#### `agent_team_routes`
```sql
team_id     int       NOT NULL  FK -> agent_teams.id
agent_id    int       NOT NULL  FK -> agents.id
keywords    json      NOT NULL
priority    int       NOT NULL
id          int       NOT NULL  PK  AUTO_INCREMENT
created_at  datetime  NULL  DEFAULT CURRENT_TIMESTAMP
updated_at  datetime  NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_agent_team_routes_agent_id`(agent_id), `ix_agent_team_routes_id`(id), `ix_agent_team_routes_team_id`(team_id), `PRIMARY`(id) UNIQUE
**外键**: `agent_team_routes_ibfk_1`(team_id -> agent_teams.id), `agent_team_routes_ibfk_2`(agent_id -> agents.id)

#### `agent_team_runs`
```sql
team_id               int           NOT NULL  FK -> agent_teams.id
conversation_id       int           NOT NULL  FK -> conversations.id
user_id               int           NOT NULL  FK -> users.id
tenant_id             int           NOT NULL  FK -> tenants.id
thread_id             varchar(128)  NOT NULL
checkpoint_ns         varchar(128)  NOT NULL
status                varchar(32)   NOT NULL
interrupt_payload     json          NULL
final_answer          text          NULL
msg_metadata          json          NULL
latest_checkpoint_id  varchar(64)   NULL
awaiting_since_at     datetime      NULL
token_count           int           NOT NULL
latency_ms            int           NOT NULL
error_message         text          NULL
id                    int           NOT NULL  PK  AUTO_INCREMENT
created_at            datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at            datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `conversation_id`(conversation_id), `idx_run_team_status`(team_id, status, created_at), `idx_run_thread`(tenant_id, thread_id), `ix_agent_team_runs_id`(id), `PRIMARY`(id) UNIQUE, `user_id`(user_id)
**外键**: `agent_team_runs_ibfk_1`(tenant_id -> tenants.id), `agent_team_runs_ibfk_2`(team_id -> agent_teams.id), `agent_team_runs_ibfk_3`(conversation_id -> conversations.id), `agent_team_runs_ibfk_4`(user_id -> users.id)

#### `conversation_memories`
```sql
id               int          NOT NULL  PK  AUTO_INCREMENT
tenant_id        int          NOT NULL  FK -> tenants.id
conversation_id  int          NOT NULL
role             varchar(20)  NOT NULL
content          text         NOT NULL
meta_data        text         NULL
created_at       datetime     NOT NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_conversation_created`(conversation_id, created_at), `idx_tenant_conversation`(tenant_id, conversation_id), `ix_conversation_memories_conversation_id`(conversation_id), `ix_conversation_memories_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `conversation_memories_ibfk_1`(tenant_id -> tenants.id)

#### `global_memories`
```sql
id               int          NOT NULL  PK  AUTO_INCREMENT
tenant_id        int          NOT NULL  FK -> tenants.id
conversation_id  int          NULL
role             varchar(20)  NOT NULL
content          text         NOT NULL
meta_data        text         NULL
created_at       datetime     NOT NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_global_tenant_conv_created`(tenant_id, conversation_id, created_at), `idx_global_tenant_created`(tenant_id, created_at), `ix_global_memories_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `global_memories_ibfk_1`(tenant_id -> tenants.id)

#### `workspaces`
```sql
tenant_id    int           NOT NULL  FK -> tenants.id
name         varchar(100)  NOT NULL
description  text          NULL
owner_id     int           NULL  FK -> users.id
icon         varchar(50)   NULL
color        varchar(20)   NULL
id           int           NOT NULL  PK  AUTO_INCREMENT
created_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at   datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_workspaces_tenant`(tenant_id), `ix_workspaces_id`(id), `owner_id`(owner_id), `PRIMARY`(id) UNIQUE, `uq_workspaces_tenant_name`(tenant_id, name) UNIQUE
**外键**: `workspaces_ibfk_1`(tenant_id -> tenants.id), `workspaces_ibfk_2`(owner_id -> users.id)

#### `workspace_member_permissions`
```sql
workspace_id  int          NOT NULL  FK -> workspaces.id
user_id       int          NOT NULL  FK -> users.id
permission    varchar(64)  NOT NULL
granted_by    int          NULL  FK -> users.id
id            int          NOT NULL  PK  AUTO_INCREMENT
created_at    datetime     NULL  DEFAULT CURRENT_TIMESTAMP
updated_at    datetime     NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `granted_by`(granted_by), `idx_wmp_user`(user_id), `idx_wmp_ws`(workspace_id), `ix_workspace_member_permissions_id`(id), `PRIMARY`(id) UNIQUE, `uq_wmp_ws_user_perm`(workspace_id, user_id, permission) UNIQUE
**外键**: `workspace_member_permissions_ibfk_1`(workspace_id -> workspaces.id), `workspace_member_permissions_ibfk_2`(user_id -> users.id), `workspace_member_permissions_ibfk_3`(granted_by -> users.id)

#### `failed_tasks`
```sql
id                   bigint        NOT NULL  PK  AUTO_INCREMENT
tenant_id            int           NULL  FK -> tenants.id
task_id              varchar(64)   NOT NULL
task_name            varchar(200)  NOT NULL
queue                varchar(50)   NULL
args_json            json          NULL
kwargs_json          json          NULL
traceback_text       text          NULL
retry_count          int           NOT NULL
max_retries_reached  tinyint(1)    NOT NULL
first_failed_at      datetime      NOT NULL
last_failed_at       datetime      NOT NULL
trace_id             varchar(32)   NULL
acknowledged_at      datetime      NULL
acknowledged_by      int           NULL  FK -> users.id
created_at           datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at           datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `acknowledged_by`(acknowledged_by), `ix_failed_tasks_task_id`(task_id) UNIQUE, `ix_failed_tasks_task_name`(task_name), `ix_failed_tasks_tenant_id`(tenant_id), `ix_failed_tasks_trace_id`(trace_id), `ix_failed_tasks_unacknowledged`(acknowledged_at, last_failed_at), `PRIMARY`(id) UNIQUE, `uq_failed_tasks_task_id`(task_id) UNIQUE
**外键**: `failed_tasks_ibfk_1`(tenant_id -> tenants.id), `failed_tasks_ibfk_2`(acknowledged_by -> users.id)

#### `system_settings`
```sql
id                  int           NOT NULL  PK  AUTO_INCREMENT
system_name         varchar(100)  NULL
system_description  text          NULL
default_model       int           NULL  FK -> model_configs.id
embedding_model     int           NULL  FK -> model_configs.id
chat_history_days   int           NULL
tenant_id           int           NULL
```
**索引**: `fk_system_settings_default_model`(default_model), `fk_system_settings_embedding_model`(embedding_model), `ix_system_settings_id`(id), `ix_system_settings_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `fk_system_settings_default_model`(default_model -> model_configs.id), `fk_system_settings_embedding_model`(embedding_model -> model_configs.id)

**备注**: per-tenant

#### `security_settings`
```sql
id                           int         NOT NULL  PK  AUTO_INCREMENT
enforce_password_complexity  tinyint(1)  NULL
min_password_length          int         NULL
login_fail_lock_count        int         NULL
token_expire_minutes         int         NULL
tenant_id                    int         NULL
```
**索引**: `ix_security_settings_id`(id), `ix_security_settings_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE

**备注**: per-tenant

#### `system_configs`
```sql
key         varchar(100)  NOT NULL
value       json          NOT NULL
id          int           NOT NULL  PK  AUTO_INCREMENT
created_at  datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at  datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `ix_system_configs_id`(id), `ix_system_configs_key`(key) UNIQUE, `PRIMARY`(id) UNIQUE

**备注**: platform-wide KV(M34)

#### `query_logs`
```sql
tenant_id     int           NULL  FK -> tenants.id
query_type    varchar(50)   NOT NULL
table_name    varchar(100)  NULL
query_sql     text          NULL
query_params  json          NULL
duration_ms   int           NULL
row_count     int           NULL
cache_hit     int           NULL
id            int           NOT NULL  PK  AUTO_INCREMENT
created_at    datetime      NULL  DEFAULT CURRENT_TIMESTAMP
updated_at    datetime      NULL  DEFAULT CURRENT_TIMESTAMP
```
**索引**: `idx_querylog_tenant_time`(tenant_id, created_at), `idx_querylog_type`(query_type, created_at), `ix_query_logs_id`(id), `ix_query_logs_tenant_id`(tenant_id), `PRIMARY`(id) UNIQUE
**外键**: `query_logs_ibfk_1`(tenant_id -> tenants.id)

---

## 3. 复合索引摘要

按"查询模式"组织的索引,看一遍就知道哪些查询有索引兜底:

| 查询模式 | 索引 |
|---------|------|
| List,按租户过滤,按时间排序 | `(tenant_id, created_at)` |
| List,按状态过滤 | `(tenant_id, status, created_at)` |
| 按对话拉消息 | `(conversation_id, created_at)` |
| 按 trace 拉全链路 LLM | `(trace_id, call_index)` |
| 按 conversation 拉 LLM 历史 | `(conversation_id, created_at)` |
| 未读通知 | `(user_id, read_at, created_at)` |
| 按 doc 拉 chunks | `(document_id, page_number)`, `(document_id, sheet_name)` |
| 按 KB 拉 docs | `knowledge_base_id`(单列索引) |
| Agent → KB 多对多 | `agent_id`, `knowledge_base_id` 两个普通索引(无 UNIQUE,应用层去重) |
| 按 tenant + active 列 | `(tenant_id, is_active)` |
| 按外部 app + visitor | `UNIQUE(app_id, visitor_id)` |

**该不该建索引的判断**:
- WHERE 子句里的列
- JOIN 的列
- ORDER BY 的列(在复合索引里)
- 外键列(自动建的就不重复)

---

## 4. server_default 铁律

新加时间列**必须**:
```python
created_at: Mapped[datetime] = mapped_column(
    DateTime, server_default=func.now(), nullable=False
)
```

**为什么**:
- 早期 fixture 直插 SQL 跳过 ORM 默认值 → 27 张表 586 行 NULL → Pydantic 严格 schema 500
- 早期的一次性扫兜底脚本已废弃(仓库内已无法定位),时间戳默认值由 ORM `server_default`(如 `backend/lumen_models/base.py:9-10`)与迁移承担
- **新加列必须带 `server_default=func.now()` + `nullable=False`**,否则又会被 Pydantic datetime 严格 schema 拦 500

详见 [数据恢复](../troubleshooting/data-recovery.md)。

---

## 5. 软删除 / 硬删除

**软删除**(`is_active` / `deleted_at`):
- `agents` / `knowledge_bases` / `conversations` / `roles` / `mcp_servers` / ...
- 列表 API 默认过滤 `is_active=true` / `deleted_at IS NULL`
- 关联绑定(如 `agent_knowledge_bases`)不主动删,直接断引用

**硬删除**:
- 仅在用户明确删 / 自动 retention(LLM 日志)
- 多数表**没有** `ON DELETE CASCADE`,手工按 FK 顺序删

详见 [批量清理](../troubleshooting/data-recovery.md#4-批量清理)。

---

## 6. 租户隔离

**多数业务表有 `tenant_id` 列**。所有查询必须有 `tenant_id == current_user.tenant_id` 过滤。
详见 [多租户隔离](../architecture/04-multi-tenant.md)。

**例外**:
- `system_configs`(platform-wide **单例**)
- `stock_assets` 中 `tenant_id IS NULL`(内置素材,所有人可见)

**无 `tenant_id` 的表**(通过父表/租户上下文间接隔离):
`agent_knowledge_bases`, `agent_team_members`, `agent_team_routes`, `agent_tools`,
`document_chunks`, `document_folders`, `documents`, `eval_dataset_items`,
`eval_run_results`, `eval_runs`, `external_visitors`, `faq_entries`, `image_assets`,
`messages`, `notifications`, `permissions`, `role_permissions`, `roles`,
`skill_marketplace`, `system_configs`, `tenants`, `workflow_node_runs`,
`workflow_runs`, `workflow_versions`, `workspace_member_permissions`

---

## 7. JSON 字段

| 表 | JSON 字段 | 含义 |
|----|----------|------|
| `agents` | `config`, `kb_retrieval_config`, `allowed_tools` | 运行配置 / KB 检索 / 工具白名单 |
| `agent_teams` | `config` | 团队配置 |
| `agent_team_members` | `config` | 成员配置 |
| `agent_team_routes` | `keywords` | 路由关键词 |
| `agent_team_runs` | `interrupt_payload`, `msg_metadata` | 中断与消息元数据 |
| `agent_tools` | `tool_config` | 工具配置 |
| `knowledge_bases` | `search_weights` | {vector, bm25, title, recency} 四元组 |
| `documents` | `doc_metadata` | 解析中间产物 |
| `document_chunks` | `chunk_metadata` | chunk 元数据 |
| `workflows` | `definition` | 画布完整快照 |
| `workflow_runs` | `input_data`, `output_data` | 当次运行输入/输出 |
| `workflow_node_runs` | `input_data`, `output_data` | 节点运行输入/输出 |
| `workflow_schedules` | `input_data` | 定时触发参数 |
| `workflow_templates` | `tags`, `workflow_json` | 模板标签与工作流快照 |
| `workflow_versions` | `definition_snapshot` | 版本定义快照 |
| `mcp_servers` | `capabilities`, `config` | 能力声明 / 连接配置 |
| `mcp_tools` | `input_schema`, `output_schema` | 工具入参/出参 schema |
| `mcp_tool_executions` | `input_data`, `output_data` | 调用入参/出参 |
| `multimodal_embedding_configs` | `config` | 多模态 embedding 连接/参数配置 |
| `external_apps` | `allowed_origins`, `allowed_agent_ids`, `allowed_team_ids` | 数组 |
| `external_visitors` | `visitor_metadata` | 外部访客属性 |
| `text2sql_data_sources` | `table_allowlist`, `field_allowlist` | 表白名单 / 字段白名单 |
| `text2sql_queries` | `rows_json`, `columns_json` | 查询结果行列 |
| `eval_datasets` | — | 无 JSON 列 |
| `eval_dataset_items` | `expected_doc_ids`, `answer_keywords` | 期望文档 / 答案关键词 |
| `eval_runs` | `config_json`, `metrics_json` | 运行配置 / 指标 |
| `eval_run_results` | `retrieved_doc_ids`, `retrieval_scores`, `retrieved_contexts`, `retrieval_metrics`, `answer_metrics`, `llm_judge_calls`, `embedding_call_log_ids` | 检索与评测明细 |
| `customers` | `tags`, `custom_fields` | 标签 / 自定义字段 |
| `customer_field_definitions` | `options` | 字段选项 |
| `faq_entries` | `tags` | 标签 |
| `generated_images` | `params` | 生成参数 |
| `generated_audios` | `params` | 生成参数 |
| `generated_videos` | `source_images`, `params` | 源图 / 生成参数 |
| `vision_image` | `features` | 图像特征 |
| `nlp_classification` | `keywords` | 分类关键词 |
| `notifications` | `metadata_json` | 通知附加信息 |
| `audit_logs` | `details` | 审计详情 |
| `operation_logs` | `request_data`, `response_data` | 请求/响应体 |
| `playbooks` | `style_tokens`, `scope` | 风格 token / 作用域 |
| `query_logs` | `query_params` | 查询参数 |
| `skill_marketplace` | `type_config`, `meta_data` | 类型配置 / 元数据 |
| `stock_assets` | `tags` | 标签 |
| `system_configs` | `value` | 任意 JSON |
| `failed_tasks` | `args_json`, `kwargs_json` | 任务参数 |
| `wx_drafts` | `tags` | 标签 |
| `wx_materials` | `tags` | 标签 |
| `wx_templates` | `css_variables` | 样式变量 |
| `llm_call_logs` | `system_messages`, `messages`, `tools`, `extra_params`, `tool_calls`, `token_usage`, `extra` | 见 LLM 日志模块 |
| `embedding_call_logs` | `extra` | 附加信息 |

**性能**:JSON 字段过滤效率低(LONGTEXT 扫描)。要频繁过滤的字段**应该**独立成列。

---

## 8. 不在本表清单的存储

| 存储 | 位置 | 用法 |
|------|------|------|
| FAISS index | `backend/storage/vector_store/` | KB 向量 |
| ES 索引 | `lumen-platform-elasticsearch:9200` | 文档全文检索 |
| 上传文件 | `backend/storage/documents/` | 原始文档 |
| 生成图片 | `backend/storage/generated_images/` | 图片生成 |
| 生成音频 | `backend/storage/generated_audios/` | TTS |
| 生成视频 | `backend/storage/generated_videos/` | 视频合成 |
| 临时文件 | `backend/storage/_tmp/` | 解析中间产物 |

**DB 和文件必须同时备份**(详见 [数据恢复 §1.4](../troubleshooting/data-recovery.md))。

---

## 9. 列长度 / 类型规范

| 类型 | 用途 | 例子 |
|------|------|------|
| `String(36)` | UUID | `call_id`, `trace_id` |
| `String(64)` | 短 Key | `app_key`, `visitor_id` |
| `String(100)` | 名称 | `name`, `username` |
| `String(255)` | URL / 文件名 | `app_secret_hash`, `filename` |
| `String(500)` | UA / 长文本 | `user_agent` |
| `Text` | 长文本 | `content`, `description` |
| `JSON` | 结构化 | `messages`, `definition` |
| `Integer` | 普通 id | `id`, `tenant_id` |
| `DateTime` | 时间戳 | `created_at` |
| `Boolean` | 开关 | `is_active`, `is_default` |
| `Float` | 数值 | `accuracy`, `temperature` |

---

## 10. 看 schema 的最快方式

```sql
-- 列出所有表
SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = 'ai_platform';

-- 某张表的字段
DESCRIBE agents;

-- 某张表的索引
SHOW INDEX FROM agents;

-- 某张表的外键
SELECT
  TABLE_NAME, COLUMN_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
FROM information_schema.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = 'ai_platform' AND REFERENCED_TABLE_NAME IS NOT NULL
  AND TABLE_NAME = 'agents';
```

生成完整 DDL:

```bash
docker exec lumen-platform-mysql mysqldump --no-data -uroot -prootpassword ai_platform > schema.sql
```

---

## 11. 已知 schema 问题

| 问题 | 影响 | 修法 |
|------|------|------|
| 早期表 `created_at` 无 `DEFAULT` | fixture 直插 SQL 后 NULL | `ensure_timestamp_defaults.py` |
| 多数表无 `ON DELETE CASCADE` | 父表删不动 | 手动按 FK 顺序 |
| `mcp_tool_executions` 表为空 | 使用率不高 | 不删,可能后续用 |
| `audit_logs` / `operation_logs` 空 | 审计集成待补 | 未来 RBAC |
| `roles` / `permissions` 空 | RBAC 简化版 | 未来 RBAC |
| `ppt_tasks` 老表 | M 早期遗留 | 看是否清理 |
| `nlp_qa` / `faq_entries` 等表 | 培训模块在小流量 | 保留 |

---

**相关文档**
- [数据恢复](../troubleshooting/data-recovery.md)
- [数据迁移与升级](../troubleshooting/data-recovery.md#6-迁移与升级)
- [多租户隔离](../architecture/04-multi-tenant.md)
- [知识库 (KB schema)](../modules/knowledge-base.md)
- [LLM 调用日志](../modules/llm-call-logs.md)

**维护者**:全栈架构师
**最近更新**:2026-11-04
