# 模块:认证与 RBAC

> Lumen AI Platform 的认证、用户管理、角色权限体系。
> 文档从产品视角描述能做什么,代码实现细节看 [architecture/05-auth-rbac.md](../architecture/05-auth-rbac.md)。

---

## 1. 产品定位

**为什么需要这个模块?**
- 企业部署:不能让所有人都能看 / 改所有数据
- 多部门:销售部只能看客户,研发部只能看工作流
- 合规:谁动了什么需要可追溯
- 安全:防止越权操作(改模型、改其他租户数据)

---

## 2. 功能清单

| 功能 | 描述 | 文档 |
|------|------|------|
| 登录 | 用户名密码 → JWT | 本页 § 3 |
| 当前用户 | 查自己 | 本页 § 4 |
| 用户管理 | CRUD + 启停 | 本页 § 5 |
| 权限管理 | workspace 成员授权 | 本页 § 6 |
| 权限装饰器 | 后端检查 | [architecture/05](../architecture/05-auth-rbac.md#rbac-角色权限) |
| 外部应用认证 | app_key 换 JWT | [external-app-auth](external-app-auth.md) |
| 多租户隔离 | tenant_id 强制过滤 | [architecture/04](../architecture/04-multi-tenant.md) |

---

## 3. 登录

### 3.1 用户故事
> 作为用户,我想用用户名密码登录,系统给我 token,我访问其他 API 都自动带 token。

### 3.2 流程
```
用户输入 admin / admin123
   │
   ▼
POST /api/v1/auth/login
   │
   ▼
后端: 查 users(校验密码)
   │
   ▼
签 JWT(sub, user_id, tenant_id, exp=30min)
   │
   ▼
返回 { access_token, token_type }
   │
   ▼
前端: localStorage.setItem("access_token", token)
```

### 3.3 前端
- 路径: `frontend/app/(auth)/login/page.tsx`
- 默认账号: `admin / admin123` (demo 友好,生产必改)
- 登录成功跳 `/dashboard`

### 3.4 后端
- 路由: `POST /api/v1/auth/login`
- 入参: `application/x-www-form-urlencoded` (OAuth2 标准)
  ```
  username=admin&password=admin123
  ```
- 响应:
  ```json
  {
    "code": 200,
    "message": "Success",
    "data": {
      "access_token": "eyJhbGc...",
      "token_type": "bearer"
    }
  }
  ```
  用户信息另走 `GET /api/v1/auth/me`。

### 3.5 关键代码
- 路由: `backend/lumen_api/v1/auth.py`
- 服务: `backend/lumen_services/auth_service.py::authenticate_user`
- JWT 签发: `backend/lumen_core/security.py::create_access_token`
- 密码哈希: `PassLib + bcrypt`

---

## 4. 当前用户

### 4.1 用法
- 前端右上角显示用户名
- `dashboard/layout.tsx` useEffect 拉 `/auth/me`

### 4.2 后端
- 路由: `GET /api/v1/auth/me`
- 响应: `User` 对象(无 password)

---

## 5. 用户管理

### 5.1 用户故事
> 作为租户管理员,我想给销售团队 5 个账号,每个都能登录。

### 5.2 功能
- 列出当前租户的用户
- 创建用户(用户名 / 邮箱 / 密码 / 是否超管)
- 修改用户(改密码 / 改超管标记 / 启停)
- 删除用户(级联:该用户的会话 / 记忆怎么办?)

### 5.3 UI
- 路径: `frontend/app/dashboard/system/users/page.tsx`
- 表格:用户名 / 邮箱 / 超管 / 状态 / 操作
- 操作:创建 / 编辑 / 删除 / 启停

### 5.4 后端
- 路由: `backend/lumen_api/v1/users.py`
  - `GET /api/v1/users/` — 列表
  - `GET /api/v1/users/{id}` — 详情
  - `POST /api/v1/users/` — 创建
  - `PATCH /api/v1/users/{id}` — 编辑
  - `DELETE /api/v1/users/{id}` — 删除
  - `GET /api/v1/users/assignable` — 可分配列表(给 OwnerUserSelect 用)

### 5.5 关键代码
- 服务: `backend/lumen_services/user_service.py`
- Schema: `backend/lumen_schemas/user.py`
- ORM: `backend/lumen_models/user.py`

### 5.6 业务规则
- 不能删自己
- 不能把超管降级(只剩自己)
- 用户名唯一 / 邮箱唯一
- 密码长度 ≥ 8

---

## 6. 权限管理(workspace 级)

> **2026-12-22 变更**:早期原型的「角色管理」模块(`roles` / `permissions` /
> `role_permissions` 三张表 + `/api/v1/roles/*` 端点 + 前端「角色管理」页)
> 已**整体删除**。三张表**没有 `tenant_id`**(跨租户共享的全局表)、0 行数据、
> 端点还返裸数组(违反 CLAUDE.md §2 响应信封契约)。
> 现在只有**两档**:平台超管 + workspace 资源级授权。

### 6.1 用户故事
> 作为 workspace owner,我想给"销售"同事单独授权"只读客户 + 改客户档案",这样不用把整个租户的管理员权限都给他。

### 6.2 两档权限模型
- **平台超管** — `users.is_superuser = true`,跨租户,所有 permission 直通
- **资源级授权** — `workspace_member_permissions` 表的
  `(workspace_id, user_id, permission)` 三元组

租户隔离(`tenant_id`)与 RBAC 是两套正交的机制,不混用。

### 6.3 Permission token

`resource.action`,共 19 个:

- `workspace.*`:`read` / `update` / `delete` / `transfer_ownership` / `manage_members`
- `kb.*`:`read` / `create` / `update` / `delete`
- `folder.*`:`read` / `create` / `update` / `delete` / `restore`
- `document.*`:`read` / `create` / `update` / `delete` / `move`

implication 链:`kb.update` → `kb.read` → `document.read`;`folder.*` 同模式。

### 6.4 UI
- 路径: `frontend/app/dashboard/workspaces/[id]/members`(成员授权面板)
- 表格:成员 / 生效权限集合 / 操作

### 6.5 后端
- 路由: `backend/lumen_api/v1/workspace_members.py`
  (`GET /workspaces/{id}/members`、`PUT /workspaces/{id}/members/{user_id}` 等)
- 权限判定: `backend/lumen_services/permission_service.py`

### 6.6 关键代码
- 服务: `backend/lumen_services/permission_service.py`
  (`PermissionService.check` / `effective_perms` / `require_workspace_perm`)
- ORM: `backend/lumen_models/workspace_member_permission.py`

---

## 7. 装饰器 / 权限检查

### 7.1 后端
```python
# backend/lumen_api/v1/knowledge.py
from lumen_services.permission_service import require_workspace_perm

@router.put(
    "/{kb_id}",
    dependencies=[Depends(require_workspace_perm("kb.update"))],
):
def update_kb(kb_id: int, ...):
    # 自动校验:当前用户在这个 workspace 上有 kb.update 权限吗?
    ...
```

实体不是 workspace 本身时(KB / folder / document),用
`assert_perm_via_kb` / `assert_perm_via_folder` / `assert_perm_via_document`
—— 它们内部同时做**租户隔离**与权限判定,失败一律 404(不泄露实体是否存在)。

### 7.2 前端(计划中)
- 暂未实现 UI 级 RBAC
- 后续加 `<Authorized permission="agent.create">` 包装

---

## 8. 边界与不做

### 8.1 当前
- ✅ OAuth2 Password Grant
- ✅ JWT 30min(可配)
- ✅ RBAC 装饰器(workspace 级)
- ✅ 多租户隔离
- ❌ Refresh Token(待加)
- ❌ SSO / SAML(企业版待加)
- ❌ 找回密码(无 UI)

### 8.2 计划
- 📋 邀请码接受流程(M38)
- 📋 双 token + 滑动续期
- 📋 设备管理
- 📋 异常登录告警

---

## 9. 排错

| 症状 | 原因 | 修法 |
|------|------|------|
| 登录 401 | 用户名/密码错 | 校验 |
| 登录 422 | 入参格式错 | 用 x-www-form-urlencoded |
| token 401 | token 失效 / 错 | 清 localStorage 重登 |
| 权限 403 | 没授权 / 角色没绑该权限 | 改 `workspace_member_permissions` |
| 跨用户访问 404 | 多租户隔离生效 | 检查 tenant_id |
| WebSocket 4401 | token 失效 | 重新登录 |

详见 [troubleshooting/common-errors.md](../troubleshooting/common-errors.md) 和 [auth-rbac 架构](../architecture/05-auth-rbac.md)。

---

**维护者**:全栈架构师
**最近更新**:2026-08-06
