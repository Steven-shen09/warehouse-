# 仓库物品借还管理系统

基于 Flask + SQLite 的轻量级仓库物品借还管理应用，支持多角色审批流程。

## 功能特性

- **物品管理**：添加、编辑、删除物品，跟踪库存数量
- **借还管理**：普通用户提交借出申请，管理员/审核员处理归还
- **批量借出**：普通用户可通过复选框多选物品，一次提交多个借出申请
- **部分归还**：归还时可指定数量，未归还部分继续借出（自动拆分为两条记录）
- **多级审批**：一级审批（审核员）→ 二级审批（上级审核员，金额 ≥ ¥5,000）
- **用户管理**：管理员创建/停用用户，重置密码
- **逾期检测**：自动标记逾期记录
- **统计概览**：物品种类、借出数量、逾期等统计

## 角色权限

| 操作 | 普通用户 | 审核员 | 上级审核员 | 管理员 |
|------|---------|--------|-----------|-------|
| 查看物品列表 | ✓ | ✓ | ✓ | ✓ |
| 添加/编辑/删除物品 | - | ✓ | ✓ | ✓ |
| 提交借出申请 | ✓ | - | - | - |
| 查看自己的记录 | ✓ | - | - | - |
| 查看所有记录 | - | ✓ | ✓ | ✓ |
| 一级审批 | - | ✓ | - | ✓ |
| 二级审批 | - | - | ✓ | ✓ |
| 执行归还 | - | ✓ | ✓ | ✓ |
| 用户管理 | - | - | - | ✓ |

## 快速开始

### 环境要求
- Python 3.8+
- Flask 3.0.0

### 安装与运行

```bash
pip install -r requirements.txt
python app.py
```

服务启动后访问 `http://localhost:5000`。

### 预置账号

| 用户名 | 密码 | 角色 |
|-------|------|------|
| admin | admin123 | 系统管理员 |
| approver1 | 123456 | 审核员 |
| senior1 | 123456 | 上级审核员 |
| user1 | 123456 | 普通用户 |

## HTMX 路由（服务端渲染 HTML）

| 路由 | 方法 | 功能 |
|------|------|------|
| GET /htmx/items | GET | 物品列表（含搜索/分类筛选） |
| GET /htmx/items/&lt;id&gt;/borrow | GET | 单个物品借出表单 |
| GET /htmx/items/batch-borrow-form | GET | 批量借出表单（参数 item_ids） |
| POST /htmx/items/batch-borrow | POST | 提交批量借出申请 |
| POST /htmx/items | POST | 创建物品 |
| PUT /htmx/items/&lt;id&gt; | PUT | 编辑物品 |
| DELETE /htmx/items/&lt;id&gt; | DELETE | 删除物品 |
| GET /htmx/records | GET | 借还记录列表 |
| GET /htmx/records/&lt;id&gt;/return-form | GET | 归还表单 |
| PUT /htmx/records/&lt;id&gt;/return | PUT | 执行归还（支持部分归还） |
| PUT /htmx/records/&lt;id&gt;/approve | PUT | 一级审批 |
| PUT /htmx/records/&lt;id&gt;/senior-approve | PUT | 二级审批 |
| GET /htmx/pending-approval | GET | 待审批列表 |
| GET /htmx/pending-senior | GET | 待上级审批列表 |
| GET /htmx/users | GET | 用户管理列表 |
| GET /htmx/stats | GET | 统计概览 |

## 技术栈

- **后端**：Flask 3.0.0 + SQLite（WAL 模式）
- **前端**：Bootstrap 5.3.3 + HTMX 2.0.4 + Bootstrap Icons
- **架构**：服务端渲染 HTML 片段，HTMX 驱动交互
- **认证**：Flask session（服务端会话）

## 项目结构

```
warehouse/
├── app.py                  # Flask 应用入口，含 API 与 HTMX 路由
├── requirements.txt        # Python 依赖
├── start.bat               # Windows 启动脚本
├── warehouse.db            # SQLite 数据库文件
├── templates/
│   ├── index.html          # 主页面（导航 + 基础框架）
│   ├── _items_page.html    # 物品列表模板
│   ├── _item_form.html     # 物品新增/编辑表单
│   ├── _borrow_form.html   # 借出申请表单
│   ├── _batch_borrow_form.html # 批量借出表单
│   ├── _records_list.html  # 借还记录列表
│   ├── _pending_list.html  # 待审核列表
│   ├── _pending_senior.html# 待上级审核列表
│   ├── _users_list.html    # 用户管理
│   ├── _user_form.html     # 创建用户/重置密码表单
│   ├── _return_form.html   # 归还表单
│   ├── _reject_form.html   # 拒绝原因表单
│   ├── _approval_history.html# 审批历史
│   └── _stats_view.html    # 统计概览
├── image/                  # 截图等图片资源
└── README.md               # 项目文档
```

## 数据库

四张表：`users`（用户）、`items`（物品）、`records`（借还记录）、`approvals`（审批日志）

状态流转：`待审核` → `待上级审核`（金额 ≥ ¥5,000）/ `借出中` → `逾期` / `已归还` / `已拒绝`

## API 接口

所有 API 返回 JSON 格式。

### 认证
- `POST /auth/login` — 登录
- `POST /auth/logout` — 登出
- `GET /auth/me` — 获取当前用户信息
- `PUT /auth/change_password` — 修改密码

### 物品
- `GET /api/items` — 物品列表（含可用数量）
- `POST /api/items` — 添加物品（需管理员/审核员）
- `PUT /api/items/<id>` — 编辑物品（需管理员/审核员）
- `DELETE /api/items/<id>` — 删除物品（需管理员/审核员）

### 借还记录
- `GET /api/records` — 记录列表（支持 status/keyword 筛选）
- `POST /api/records` — 提交借出申请（仅普通用户）
- `PUT /api/records/<id>/return` — 归还物品
- `PUT /api/records/<id>` — 编辑记录
- `DELETE /api/records/<id>` — 删除记录（仅管理员）

### 审批
- `PUT /api/records/<id>/approve` — 一级审批（审核员/管理员）
- `PUT /api/records/<id>/senior-approve` — 二级审批（上级审核员/管理员）
- `GET /api/approvals/<record_id>` — 查看审批日志

### 统计
- `GET /api/stats` — 统计概览

### 用户管理（仅管理员）
- `GET /api/users` — 用户列表
- `POST /api/users` — 创建用户
- `PUT /api/users/<id>/toggle` — 启用/停用
- `PUT /api/users/<id>/reset_password` — 重置密码
