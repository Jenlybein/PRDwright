# PRDwright 单机部署手册

本目录提供全平台统一（Linux / macOS / Windows）的 Docker Compose 单机部署方案：三个服务（`db` / `api` / `web`）、单一入口（宿主 `80` 端口）、三个 Docker 命名卷（不挂载宿主机目录，避免 Windows 文件锁与 fsync 语义异常）。

**首次部署四步走**：准备 `.env` → 生成主密钥 → 起栈 → 登录管理后台配置模型供应商。

---

## 1. 前置条件

- Docker Engine 或 Docker Desktop（Linux 容器模式），Docker Compose v2+
- 宿主机 `80` 端口空闲（若被占用，可在 `.env` 修改 `PRDWRIGHT_HTTP_PORT`）
- 宿主机无需安装 Python / Node / `pg_dump`（执行备份或演练脚本时需本机有 `uv`）
- 磁盘预留约 1.5 GB（两个镜像合计约 1.3 GB）

以下命令默认在 `deploy/` 目录下执行：

```bash
cd deploy
```

---

## 2. 首次部署

### 2.1 创建 `.env`

```bash
# Linux / macOS / WSL
cp .env.example .env

# Windows PowerShell
Copy-Item .env.example .env
```

打开 `.env`，至少修改以下三项（其余项有默认值与中文注释）：

| 变量 | 说明 |
| --- | --- |
| `POSTGRES_PASSWORD` | PostgreSQL 密码（必填，Compose 自动拼接 `DATABASE_URL`） |
| `INIT_ADMIN_PASSWORD` | 首个管理员密码（用户表为空时自动建号） |
| `INVITE_CODE` | 注册邀请码（邀请码表为空时自动播种） |

### 2.2 构建镜像并生成主密钥（只需一次）

主密钥用于加密数据库里的模型供应商密钥，缺少时 `api` 会拒绝启动（绝不自动生成）。

```bash
make build
make keygen
```

Windows PowerShell（无 `make`）可直接执行展开命令：

```powershell
docker compose build
docker run --rm --user 10001:10001 -e PRDWRIGHT_MASTER_KEY_PATH=/secrets/master.key -v prdwright_secrets:/secrets --entrypoint python prdwright-api:local /app/scripts/keygen/generate_keys.py
```

> **重要提醒**：
> 1. 必须保留 `--user 10001:10001`，否则文件属主为 root，应用进程（uid 10001）无法读取。
> 2. 已有密钥时勿重复覆盖；轮换密钥请使用 `--rotate` 参数。
> 3. **主密钥必须与数据库备份分开保管**，丢失主密钥会导致已录入的所有模型密钥无法解密。

### 2.3 启动服务并检查就绪

```bash
make up          # 无 make 时：docker compose up -d --build
make ps
curl -fsS http://localhost/readyz
```

返回 `{"status":"ready",...}` 即启动成功。

| 访问地址 | 用途 |
| --- | --- |
| `http://<地址>/` | 用户端 |
| `http://<地址>/admin/` | 管理后台 |
| `http://<地址>/api/...` | 后端 API 与 SSE 流 |
| `http://<地址>/healthz` | 存活探针（恒 200） |
| `http://<地址>/readyz` | 就绪探针（校验数据库可写 + 技能包可加载，异常返回 503） |
| `http://<地址>/health` | 人工体检详情（数据库 / 模型供应商 / 技能包，恒 200） |

### 2.4 配置模型供应商

1. 使用 `.env` 中的 `INIT_ADMIN_USER` / `INIT_ADMIN_PASSWORD` 登录 `http://<地址>/admin/`。
2. 进入「模型配置」新增供应商，填入接口地址、模型名与 API 密钥（本地 Ollama / vLLM 等无密钥接口填 `not-needed`），点击「测试连通」并设为「使用中」。
3. 回到用户端即可开始生成文档。

> 未配模型前 `/readyz` 仍为 200（探针刻意不探测外网模型接口），`/health` 的 `llm` 项会显示 `false`。

---

## 3. 常用运维命令

| 目的 | `make` 命令 | 等价原始命令（Windows PowerShell 可用） |
| --- | --- | --- |
| 构建并起栈 | `make up` | `docker compose up -d --build` |
| 停栈（保留数据） | `make down` | `docker compose down` |
| 重启 api（优雅排空） | `make restart` | `docker compose restart api` |
| 跟踪 api 日志 | `make logs` | `docker compose logs -f api` |
| 查看容器状态 | `make ps` | `docker compose ps` |
| 进入 api 容器 | `make shell` | `docker compose exec api sh` |
| 查看命名卷 | `make volumes` | `docker volume ls --filter name=prdwright` |
| 备份数据库 | `make backup` | `uv run --project ../backend python backup.py` |
| 本机回滚演练 | `make drill` | `uv run --project ../backend python drill.py` |

> **危险命令警告**：`docker compose down -v` 会连同数据库卷与主密钥卷一并永久删除，普通停栈、重启或升级**严禁**加 `-v`。

---

## 4. 数据卷与日志位置

| 命名卷 | 挂载方 | 内容 | 丢失影响 |
| --- | --- | --- | --- |
| `prdwright_pgdata` | `db` | PostgreSQL 数据目录 | **全部业务数据丢失** |
| `prdwright_logs` | `api` | 轮转日志文件 | 丢失历史文本日志（`app_logs` 表另存一份） |
| `prdwright_secrets` | `api`（只读） | `master.key` | 库内所有模型密钥无法解密 |

排查实时数据库可使用：

```bash
docker compose exec db psql -U prdwright -d prdwright
```

---

## 5. 备份、升级与回滚

### 5.1 数据库备份

升级或执行数据库迁移前，**必须先成功完成备份**：

```bash
make backup
```

脚本会在一次性 `postgres:16` 容器内执行 `pg_dump -Fc`，自动校验 `pg_restore --list`、表数量与 `alembic_version`，并在 `deploy/backups/` 下生成：
- `prdwright-<日期>.dump`
- `prdwright-<日期>.dump.sha256`

无论服务运行还是停止均可执行备份（前提是已构建过 `api` 镜像且本机有 `postgres:16` 镜像）。退出码含义：`2` 前置检查失败、`3` 导出失败、`4` 自检失败、`5` 校验和写入失败。

校验备份文件完整性：

```bash
# Linux / macOS / WSL
cd backups && sha256sum -c prdwright-<日期>.dump.sha256

# Windows PowerShell
Get-FileHash .\backups\prdwright-<日期>.dump -Algorithm SHA256
Get-Content .\backups\prdwright-<日期>.dump.sha256
```

### 5.2 优雅重启与升级

`make restart` 触发 `api` 优雅排空（见 `backend/src/backend/services/job_drain.py`）：`/readyz` 转 503 → 停止接新任务 → 最多等待 `PRDWRIGHT_DRAIN_TIMEOUT`（默认 30 秒）→ 超时在途任务标为 `cancelled` → 刷盘退出。Compose 的 `stop_grace_period` 为 45 秒，必须大于排空上限。

标准升级流程：

```bash
# 1. 备份数据库并给旧镜像打回滚 tag（见 ROLLBACK.md §3）
make backup
# 2. 拉取新代码
git pull
# 3. 重建并启动（启动时自动运行 Alembic 迁移）
make up
```

### 5.3 回滚与演练

完整回滚手册（含只回退镜像、整库+镜像回退、单表回退、主密钥导出/恢复及红线清单）见 [`ROLLBACK.md`](./ROLLBACK.md)。本机开发库可执行 `make drill` 验证备份恢复闭环。

> 历史遗留的旧 SQLite `.db` 备份与 `prdwright_data` 卷已不再被支持或自动迁移，请单独归档留存。

---

## 6. 挂载在 `nginx-proxy` 后面（HTTPS）

若宿主机使用 `nginx-proxy` + `acme-companion` 提供 HTTPS，需创建覆盖文件加入 `web-proxy` 网络：

```bash
# 一次性复制并填好 VIRTUAL_HOST / LETSENCRYPT_HOST / LETSENCRYPT_EMAIL（不提交 git）
cp compose.proxy.example.yaml compose.proxy.yaml

# 此后每次构建或启动都必须同时指定两个文件
make up COMPOSE_FILES="compose.yaml compose.proxy.yaml"
```

若漏带 `compose.proxy.yaml` 重建容器，会丢失 `VIRTUAL_HOST` 与 `web-proxy` 网络，导致 `ERR_SSL_UNRECOGNIZED_NAME_ALERT` 或 `502`。可通过以下两行自查：

```bash
docker inspect prdwright-web-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep VIRTUAL_HOST
docker inspect prdwright-web-1 --format '{{range $k, $v := .NetworkSettings.Networks}}{{println $k}}{{end}}'
```

> 启用 HTTPS 后，将 `.env` 中的 `AUTH_COOKIE_SECURE` 设为 `true`；纯 HTTP 环境必须保持 `false`。

---

## 7. 常见问题排查

| 现象 | 原因与处理 |
| --- | --- |
| `api` 反复重启，报找不到或读不到主密钥 | 未运行 `make keygen`，或生成时未带 `--user 10001:10001` 导致权限错误 |
| 端口 80 被占用 | 在 `.env` 中设置 `PRDWRIGHT_HTTP_PORT=8080` 后重启 |
| `/` 正常，`/api/` 返回 502 | `api` 未就绪或崩溃，执行 `make logs` 查看启动日志 |
| `/readyz` 持续返回 503 | 查看响应体 `checks` 字段定位是 `database` 连接问题还是 `skills` 资产缺失 |
| 登录返回 200 但下个请求仍 401 | 纯 HTTP 访问但开启了 `AUTH_COOKIE_SECURE=true`，改为 `false` |
| `api` 报数据库 60s 未就绪 | 检查 `docker compose logs db`，常见原因为 `.env` 密码与已初始化的 `pgdata` 卷不一致 |

---

## 8. 目录文件清单

| 文件 | 作用 |
| --- | --- |
| `deploy/compose.yaml` | 主编排文件（`db` / `api` / `web`、命名卷、探针、排空宽限） |
| `deploy/compose.proxy.example.yaml` | `nginx-proxy` HTTPS 接入覆盖模板 |
| `deploy/.env.example` | 环境变量模板与中文说明 |
| `deploy/docker/api.Dockerfile` & `deploy/docker/api-entrypoint.sh` | 后端镜像与启动入口（单 worker、非 root、主密钥校验） |
| `deploy/docker/web.Dockerfile` & `deploy/docker/nginx.conf` | 前端静态镜像与 Nginx 路由（含 SSE 不缓冲配置） |
| `deploy/backup.py` | 备份与自检脚本 |
| `deploy/drill.py` | 本机开发库备份恢复演练脚本 |
| `deploy/Makefile` | 常用命令简写 |
| `deploy/ROLLBACK.md` | 完整回滚预案与记录单 |
| `deploy/backups/` | 备份产物输出目录（内容已 `.gitignore`） |
