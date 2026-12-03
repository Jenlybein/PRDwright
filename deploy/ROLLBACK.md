# PRDwright 回滚预案

本手册面向发布与值班人员，提供可直接照做的回滚步骤与验证判据。

---

## 1. 两条核心边界（动手前必读）

1. **回滚 ≠ 并行运行**：回滚必须是**串行动作（停新 → 按需恢复数据 → 起旧）**。因为 `api` 启动即执行迁移、删列不可逆、且运行态在单进程内存中，严禁让新旧两个 `api` 容器同时连同一个数据库。
2. **数据库回滚 ≠ 文档版本历史**：页面上的「恢复历史版本」只是追加一条新版本记录，不停服务、不丢数据；本文的数据库回滚会把整库退回某个备份时间点，**回滚点之后的所有写入都会丢失**。两者不能互相替代。

---

## 2. 场景决策表

| 场景 | 适用情况 | 涉及动作 |
| --- | --- | --- |
| **场景 A**（§5） | 仅应用代码/前端有问题，本次发布**未跑过数据库迁移**（`alembic_version` 未变） | 停栈 → 指回旧镜像 tag → `--no-build` 启动 |
| **场景 B**（§6） | 本次发布**跑过迁移**、迁移中途失败，或新代码写坏了多张表数据 | 停栈 → 起 db → `pg_restore` 整库恢复 → 校验 → 起旧镜像 |
| **场景 C**（§7） | 表结构未变，**仅单张表**被误操作（如误删/误改），其余表正常 | 备份现状 → 停 api → `TRUNCATE` → `--data-only` 单表恢复 → 同步序列 |

> **判断原则**：`alembic_version` 或表结构只要变过，就**必须走场景 B**，禁止只回退镜像。拿不准时一律走场景 B。

---

## 3. 发布前必做备份清单

切换发布前在 `deploy/` 目录完成以下备份，并把关键值记入发布记录：

| 对象 | 操作命令 | 保留要求 |
| --- | --- | --- |
| **数据库备份** | `make backup`（生成 `.dump` + `.sha256`） | 至少 90 天且留最近 3 次切换，另存一份异地副本 |
| **旧镜像 tag** | `docker tag prdwright-api:local prdwright-api:rollback-<日期>`（`web` 同理）<br>`docker save prdwright-api:rollback-<日期> prdwright-web:rollback-<日期> -o prdwright-images-<日期>.tar` | 至少 30 天，至下次发布验收通过 |
| **代码与基线** | `git tag release-<日期>`；记录 `git rev-parse --short HEAD`、旧镜像 ID、`alembic_version` 与表数 | 永久 |
| **`deploy/.env`** | 存入密码管理器或离线加密介质（**不进数据库备份包**） | 与对应版本同寿命 |
| **`master.key`** | 单独离线导出（**不进数据库备份包**） | **永久保留每一把** |

### 单独导出与恢复 `master.key`（仅换机或密钥卷受损时需要）

```bash
# 导出到仓库外离线目录
mkdir -p "$HOME/prdwright-offline-secrets"
docker run --rm -v prdwright_secrets:/secrets:ro -v "$HOME/prdwright-offline-secrets:/out" \
  postgres:16 tar -C /secrets -cf /out/master.key-<日期>.tar master.key

# 恢复回密钥卷（必须校正属主 10001 与权限 600）
docker run --rm -v prdwright_secrets:/secrets -v "$HOME/prdwright-offline-secrets:/in:ro" \
  postgres:16 sh -c "tar -C /secrets -xf /in/master.key-<日期>.tar && chown 10001:10001 /secrets/master.key && chmod 600 /secrets/master.key"
```

---

## 4. 回滚前记录基线

动手前执行以下命令并保留输出，作为回滚后验证对照：

```bash
cd deploy
git rev-parse --short HEAD
docker compose ps --format '{{.Service}} {{.Image}} {{.State}}'
docker compose exec -T db psql -U prdwright -d prdwright \
  -c "select version_num from alembic_version" \
  -c "select count(*) from pg_tables where schemaname='public'"
curl -fsS http://localhost/readyz
```

---

## 5. 场景 A：只回退应用镜像（数据库未变）

**A1. 停栈（保留数据卷，勿加 `-v`）**

```bash
cd deploy
make down
```

**A2. 将旧镜像 tag 指回 Compose 默认名**

```bash
docker tag prdwright-api:rollback-<日期> prdwright-api:local
docker tag prdwright-web:rollback-<日期> prdwright-web:local
```

**A3. 启动服务（必须加 `--no-build`，严禁用 `make up` 或 `--build`）**

```bash
docker compose up -d --no-build
```

**A4. 验证就绪与运行镜像 ID**

```bash
docker compose ps
curl -fsS http://localhost/readyz

# 确认容器实际运行的镜像 ID 与 rollback-<日期> 一致
docker inspect -f '{{.Image}}' $(docker compose ps -q api)
docker image inspect -f '{{.Id}}' prdwright-api:rollback-<日期>
```

> PowerShell 将 `$(docker compose ps -q api)` 替换为 `(docker compose ps -q api)`。

**验收判据**：`/readyz` 返回 `ready`、两行镜像 ID 完全一致、`alembic_version` 未变、日志无报错、人工抽检登录与管理后台正常。

---

## 6. 场景 B：应用 + 数据库一起回退

> **铁律**：备份与旧镜像必须成对恢复。若恢复旧备份后误启动了新代码镜像，`api` 启动时会自动重新跑新迁移，导致回滚失败。

**B1. 停栈（保留卷）**

```bash
cd deploy
make down
```

**B2. 仅启动数据库并等待健康**

```bash
docker compose up -d db
docker compose ps db
```

**B3. 恢复整库备份（确保 `api` 处于停止状态）**

```bash
# Linux / macOS / WSL
docker run --rm --network prdwright_net \
  -e PGPASSWORD="$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2-)" \
  -v "$PWD/backups:/backup:ro" postgres:16 \
  pg_restore --clean --if-exists --no-owner --no-privileges \
  -h db -U prdwright -d prdwright -v /backup/prdwright-<日期>.dump
```

Windows PowerShell：

```powershell
$pw = (Select-String -Path .env -Pattern '^POSTGRES_PASSWORD=' | ForEach-Object { $_.Line.Split('=',2)[1] })
docker run --rm --network prdwright_net `
  -e "PGPASSWORD=$pw" -v "${PWD}\backups:/backup:ro" postgres:16 `
  pg_restore --clean --if-exists --no-owner --no-privileges -h db -U prdwright -d prdwright -v /backup/prdwright-<日期>.dump
```

**判据**：退出码 `0` 且无 `ERROR` 行。

**B4. 核对迁移版本与表数量（跳过此步禁止启动 `api`）**

```bash
docker compose exec -T db psql -U prdwright -d prdwright \
  -c "select version_num from alembic_version" \
  -c "select count(*) from pg_tables where schemaname='public'"
```

确认输出与备份自检记录的 `alembic_version` 和表数完全一致（若为换机恢复，按 §3 同步放回对应的 `master.key`）。

**B5. 指回旧镜像并启动（不构建）**

```bash
docker tag prdwright-api:rollback-<日期> prdwright-api:local
docker tag prdwright-web:rollback-<日期> prdwright-web:local
docker compose up -d --no-build
```

**B6. 最终验证**

```bash
curl -fsS http://localhost/readyz
docker compose exec -T db psql -U prdwright -d prdwright -c "select version_num from alembic_version"
docker compose logs api --tail 50
```

确认 `/readyz` 为 `ready`、`alembic_version` 仍保持备份版本（未被新代码再次迁移）、前端与后台抽检正常。

---

## 7. 场景 C：只回退某一张表

**C1. 先备份当前库，再停 `api`**

```bash
cd deploy
make backup
docker compose stop api
```

**C2. 清空目标表并仅恢复该表数据**

> `pg_restore` 不允许 `--clean` 与 `--data-only` 同时使用，必须先 `TRUNCATE` 再恢复数据。

```bash
docker compose exec -T db psql -U prdwright -d prdwright \
  -c "TRUNCATE TABLE <表名> RESTART IDENTITY;"

docker run --rm --network prdwright_net \
  -e PGPASSWORD="$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2-)" \
  -v "$PWD/backups:/backup:ro" postgres:16 \
  pg_restore --data-only --no-owner --no-privileges --table=<表名> -v \
  -h db -U prdwright -d prdwright /backup/prdwright-<日期>.dump
```

**C3. 同步自增序列（表含自增主键时必做，否则后续插入会报主键冲突）**

```bash
docker compose exec -T db psql -U prdwright -d prdwright \
  -c "SELECT setval(pg_get_serial_sequence('<表名>','id'), COALESCE((SELECT max(id) FROM <表名>), 1));"
```

**C4. 校验行数并重启 `api`**

```bash
docker compose exec -T db psql -U prdwright -d prdwright -c "select count(*) from <表名>"
docker compose start api
curl -fsS http://localhost/readyz
```

---

## 8. 恢复演练

本机开发环境可随时执行幂等演练（自动在本地 Postgres 建临时库 `prdwright_drill` → 迁移 → 造数 → `pg_dump` → 删库 → `pg_restore` → 核对 → 清理，不碰生产卷与 `deploy/backups/`）：

```bash
cd deploy
make drill
```

本机开发库实测耗时约 5~9 秒（15 表小数据量，归档约 40 KB）。**本机演练仅验证链路可用**；生产环境重大发布前，应在非生产库上用真实备份做一次恢复验证并记录耗时。

---

## 9. 红线清单（严禁执行）

1. 严禁 `docker compose down -v`（会永久删除数据库卷与主密钥卷）。
2. 严禁用 `docker compose up -d --build` 或 `make up` 冒充回滚。
3. 严禁在表结构已迁移后只回退镜像（场景 A）。
4. 严禁恢复旧备份后启动新代码镜像。
5. 严禁在生产库上用 `alembic downgrade` 做回滚。
6. 严禁在 `api` 运行时执行 `pg_restore --clean` 或单表 `TRUNCATE`。
7. 严禁把 `deploy/.env` 或 `master.key` 打进数据库备份包。
8. 严禁在验收通过前删除旧镜像 tag、旧备份或历史 `master.key`。

---

## 附：回滚记录单

| 字段 | 记录 |
| --- | --- |
| 日期 / 时间 | |
| 触发原因 | |
| 选用场景 | A / B / C |
| 目标代码 commit / tag | |
| 目标镜像 ID | |
| 使用的备份文件与 sha256 | |
| 备份 / 恢复后 `alembic_version` 与表数 | |
| 总耗时（停栈到 `/readyz` 就绪） | |
| 操作人 / 复核人 | |
| 结论 | 已恢复 / 需升级处置 |
