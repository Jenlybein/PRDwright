# PRDwright

[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)](backend/pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.142+-009688?logo=fastapi&logoColor=white)](backend/)
[![Vue](https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vuedotjs&logoColor=white)](frontend/)
[![Vite](https://img.shields.io/badge/Vite-8-646CFF?logo=vite&logoColor=white)](frontend/package.json)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind%20CSS-4-06B6D4?logo=tailwindcss&logoColor=white)](frontend/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](deploy/compose.yaml)
[![Docker Compose](https://img.shields.io/badge/Docker%20Compose-Ready-2496ED?logo=docker&logoColor=white)](deploy/README.md)
[![uv](https://img.shields.io/badge/uv-Managed-DE5FE9?logo=uv&logoColor=white)](backend/pyproject.toml)

> 用大模型生成结构化产品需求文档（PRD）、接口文档与开发提示词的**本地优先**平台，自带独立管理后台与审计能力。

输入一段需求或导入已有文档，PRDwright 通过「需求澄清 → 大纲 → 整篇撰写 → 质量审核」管线产出可编辑、可版本化、可整包导出的三份交付物。模型接入、密钥加密存储与系统参数全部集中在管理后台，后端使用 PostgreSQL，支持本机开发与 Docker Compose 单机部署。

---

## 核心能力

- **四种入口模式**：
  - **从零创建**：完整流程（表单 + 多轮需求澄清 + 摘要回填）或快捷流程（一句话直出 PRD，再按待确认清单补齐）。
  - **导入已有素材**：粘贴已有 PRD 生成接口文档与提示词，或粘贴 PRD + 接口文档直接生成提示词。
- **三份联动产物**：PRD、接口文档、提示词套件。每份文档均支持不可变版本历史、手动编辑、基于审核结论的一键修复、针对待确认项的对话澄清，以及上游变更后的过期提醒。
- **异步任务与断线续传**：生成、审核、修复均以独立后台任务运行，通过 SSE 实时推送进度与正文，页面刷新或切换后自动恢复现场。
- **独立管理后台**：用户与邀请码管理、模型供应商与密钥配置、用量配额、任务监控与完整操作审计日志。

---

## 仓库结构

| 目录 | 技术栈 | 默认端口 | 说明 |
| --- | --- | --- | --- |
| `backend/` | Python 3.12 · [uv](https://docs.astral.sh/uv/) · FastAPI · SQLModel · Postgres | 8000 | 业务逻辑、鉴权、数据库迁移、任务队列与 LLM 管线 |
| `frontend/` | Vue 3 · Vite · Tailwind CSS | 5173 | 用户端：需求输入、对话澄清、流式生成、审阅与交付 |
| `frontend_admin/` | Vue 3 · Vite | 5174 | 管理端（与用户端零共享）：模型配置、用户、邀请码、审计 |
| `skills/` | Markdown · YAML | —— | 管线内置技能包（模板、写作规范、接口规范等知识真源） |
| `deploy/` | Docker Compose · Python | —— | 单机容器化部署、备份恢复、回滚与演练脚本 |
| `scripts/keygen/` | Python | —— | 主密钥生成与轮换工具 |
| `docs/` | Markdown | —— | 架构文档、路线图、ADR 决策记录与工程约定 |

---

## 快速开始

### 方式一：本地开发

#### 前置条件

- Python ≥ 3.12 与 [uv](https://docs.astral.sh/uv/)
- Node ≥ 22.18（或 ≥ 24.12）
- PostgreSQL 实例（需提前准备好数据库；也可直接用 `deploy/compose.yaml` 里的 `postgres` 服务）

#### 1. 启动后端

```bash
cd backend

# 安装依赖（严格按 uv.lock）
uv sync

# 首次运行：生成本地主密钥（写入 backend/secrets/master.key）
uv run python ../scripts/keygen/generate_keys.py

# 配置环境变量：复制模板并取消注释、填写 DATABASE_URL
cp .env.example .env

# 启动服务（自动执行 Alembic 数据库迁移）
uv run uvicorn backend.main:app --reload
```

启动后可访问接口文档：<http://localhost:8000/docs>。

> 本项目仅支持 PostgreSQL，未配置 `DATABASE_URL` 时后端会拒绝启动。连接串格式见 [`backend/.env.example`](./backend/.env.example)。

#### 2. 启动用户端

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173
```

#### 3. 启动管理后台

```bash
cd frontend_admin
npm install --legacy-peer-deps
npm run dev        # http://localhost:5174
```

#### 4. 初始化账号与模型

1. 首次启动会使用 `INVITE_CODE`（默认 `123456`，可在 `backend/.env` 中修改）播种首个管理员注册所需的邀请码。
2. 注册并登录管理后台，进入「模型配置」录入模型供应商与 API 密钥（本地 Ollama / vLLM 等无需鉴权的接口可在密钥框填 `not-needed`）。
3. 回到用户端即可开始创建方案并生成文档。

### 方式二：Docker Compose 单机部署

生产或测试环境的容器化启动、反向代理、定期备份与回滚步骤见 [`deploy/README.md`](./deploy/README.md) 与 [`deploy/ROLLBACK.md`](./deploy/ROLLBACK.md)。

---

## 密钥与安全说明

- **模型密钥不写进 `.env`**：所有供应商密钥均在管理后台录入，由服务端使用 Fernet 对称加密后以密文存入数据库。列表接口只返回「已配置 / 未配置」状态，查看明文需触发独立的 `reveal-key` 操作并记入审计日志。
- **主密钥独立存放**：位于 `backend/secrets/master.key`（权限 `600`，已加入 `.gitignore`），不入库也不进 `.env`。**主密钥丢失会导致库内所有已录入密钥无法解密**，备份时请与数据库分开妥善保存。轮换主密钥请运行：
  ```bash
  cd backend && uv run python ../scripts/keygen/generate_keys.py --rotate
  ```
- **`.env` 只放启动项**：端口、数据库连接串、日志格式、鉴权开关等需要重启才生效的配置在 `backend/.env` 中管理；模型参数、配额、审核开关等运行期可调项统一在管理后台配置。
- **数据隔离与审计**：管理后台全部写操作均记录审计日志；用户端数据导出（ZIP）不包含全局配置表，密钥密文不会随导出包外泄。

---

## 测试与检查

```bash
# 后端单测（含文档路径与架构守卫）
cd backend && uv run pytest

# 用户端单测、类型检查与构建
cd frontend && npm run test:unit && npm run type-check && npm run build

# 管理端单测、类型检查与构建
cd frontend_admin && npm run test:unit && npm run type-check && npm run build
```

---

## 文档导航

### 面向开发者与维护者

- **系统架构与契约**：[`docs/architecture/ARCHITECTURE.md`](./docs/architecture/ARCHITECTURE.md)
- **路线图与演进排期**：[`docs/architecture/roadmap.md`](./docs/architecture/roadmap.md)
- **状态流转设计**：[`docs/architecture/state-flow-design.md`](./docs/architecture/state-flow-design.md)
- **架构演进时间线**：[`docs/architecture/README.md`](./docs/architecture/README.md)
- **架构决策记录（ADR）**：[`docs/adr/`](./docs/adr/)
- **部署与回滚手册**：[`deploy/README.md`](./deploy/README.md) · [`deploy/ROLLBACK.md`](./deploy/ROLLBACK.md)

### 面向 Agent 与协作规范

- **Agent 入口**：[`AGENTS.md`](./AGENTS.md)
- **产品与领域词表**：[`GLOSSARY.md`](./GLOSSARY.md)
- **工程约定**：[`docs/agents/conventions.md`](./docs/agents/conventions.md)
- **Issue 与文档协作**：[`docs/agents/`](./docs/agents/)
