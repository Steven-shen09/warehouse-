# 仓库物品借还管理系统

基于 Flask + SQLite 的轻量级仓库物品借还管理应用，支持多角色审批流程。

## 功能特性

- **物品管理**：添加、编辑、删除物品，跟踪库存数量
- **借还管理**：普通用户提交借出申请，管理员/审核员处理归还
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

## 技术栈

- **后端**：Flask 3.0.0 + SQLite
- **前端**：Bootstrap 5.3.3（CSS + JS Bundle）、Bootstrap Icons
- **认证**：Flask session（服务端会话）

## 项目结构

```
warehouse/
├── app.py              # Flask 应用入口，含所有 API 路由与业务逻辑
├── requirements.txt    # Python 依赖
├── start.bat           # Windows 启动脚本
├── warehouse.db        # SQLite 数据库文件
├── templates/
│   └── index.html      # 单页应用前端（HTML + CSS + JavaScript）
└── image/              # 截图等图片资源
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
