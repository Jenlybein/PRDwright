# AGENTS.md

本文件是 Agent 进入仓库的入口。动手前先读本文件、[`docs/agents/conventions.md`](./docs/agents/conventions.md) 与 [`GLOSSARY.md`](./GLOSSARY.md)。

**项目**：PRDwright —— 用大模型生成结构化 PRD 的本地优先平台。输入一段需求，管线走「需求澄清 → 大纲 → 整篇撰写 → 质量审核」，产出可编辑、可迭代的 PRD、接口文档与提示词。模型接入、密钥与系统参数集中在独立管理后台。面向人的说明见 [`README.md`](./README.md)。

## 仓库速查

| 目录 | 技术栈 | 端口 | 说明 |
| --- | --- | --- | --- |
| `backend/` | Python 3.12 · uv · FastAPI · SQLModel · Postgres | 8000 | 全部业务逻辑、鉴权、持久化、LLM 管线 |
| `frontend/` | Vue 3 · Vite | 5173 | 用户端 |
| `frontend_admin/` | Vue 3 · Vite | 5174 | 管理端（与用户端零共享，`npm install` 需 `--legacy-peer-deps`） |
| `skills/` | —— | —— | 生成管线的技能包（`prd-generator` 等），管线知识唯一来源 |
| `deploy/` | Docker Compose · Python | —— | 单机部署、备份、回滚与演练脚本 |
| `scripts/keygen/` | Python | —— | 主密钥生成与轮换 |
| `docs/` | Markdown | —— | 架构文档、ADR 与工程约定 |

```bash
cd backend && uv sync && uv run pytest     # 后端：只准用 uv，无 requirements.txt
cd frontend && npm run test:unit           # 用户端
cd frontend_admin && npm run test:unit     # 管理端
```

## 不可违反的纪律

1. **注释与提交信息用中文，标识符用英文。**
2. **提交与推送前必须经用户确认**（先 `git add -An .` 预演），Agent 不自行 commit。
3. **Python 依赖一律走 `uv`**（安装、运行、删除均使用 `uv`）。
4. **文档中写出的每个仓库路径都必须真实存在**：写完后必须执行 `ls` 与 `git status` 复核，并由 `backend/tests/test_closeout_docs.py` 守卫。
5. **架构文档正向写**：按「目标 → 范围（含本期不做）→ 设计 → 契约 → 取舍」组织，禁止写成「盘点了哪些缺口」。
6. **一次改动必须收口**：代码、架构文档与路线图同步更新，不留滞后。

完整工程约定（分层边界、迁移纪律、SSE 契约、版本链语义、测试陷阱、部署硬约束）见 [`docs/agents/conventions.md`](./docs/agents/conventions.md)。

## Agent 协作文档

- **Issue 追踪**：托管在 GitHub Issues（`Jenlybein/PRDwright`，public），一律用 `gh` CLI 读写，见 [`docs/agents/issue-tracker.md`](./docs/agents/issue-tracker.md)。
- **分诊标签**：五个固定标签 `needs-triage` / `needs-info` / `ready-for-agent` / `ready-for-human` / `wontfix`，见 [`docs/agents/triage-labels.md`](./docs/agents/triage-labels.md)。
- **领域与架构文档**：根目录 [`GLOSSARY.md`](./GLOSSARY.md) 维护统一术语；[`docs/architecture/ARCHITECTURE.md`](./docs/architecture/ARCHITECTURE.md) 为唯一现状架构文档；跨层架构决策归档于 [`docs/adr/`](./docs/adr/)（现为 0001~0005）；[`docs/architecture/README.md`](./docs/architecture/README.md) 为时间线真源；[`docs/architecture/roadmap.md`](./docs/architecture/roadmap.md) 为现状排期。文档组织说明见 [`docs/agents/domain.md`](./docs/agents/domain.md)。
