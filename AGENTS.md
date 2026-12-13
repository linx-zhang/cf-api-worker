# Cloudflare Workers

STOP. Your knowledge of Cloudflare Workers APIs and limits may be outdated. Always retrieve current documentation before any Workers, KV, R2, D1, Durable Objects, Queues, Vectorize, AI, or Agents SDK task.

## Docs

- https://developers.cloudflare.com/workers/
- MCP: `https://docs.mcp.cloudflare.com/mcp`

For all limits and quotas, retrieve from the product's `/platform/limits/` page. eg. `/workers/platform/limits`

## Commands

| Command | Purpose |
|---------|---------|
| `npx wrangler dev` | Local development |
| `npx wrangler deploy` | Deploy to Cloudflare |
| `npx wrangler types` | Generate TypeScript types |

Run `wrangler types` after changing bindings in wrangler.jsonc.

## Local Explorer (Debugging & Inspection)

When running `npx wrangler dev`, a Local Explorer API is available for inspecting and debugging local Workers, bindings, and storage state. The API base URL is printed in the terminal when the dev server starts.

Key endpoints (relative to the dev server URL):

| Endpoint | Description |
|----------|-------------|
| `GET /cdn-cgi/local/explorer/api/local/workers` | List local Workers and their bindings |
| `GET /cdn-cgi/local/explorer/api/storage/kv/namespaces` | List KV namespaces |
| `GET /cdn-cgi/local/explorer/api/d1/database` | List D1 databases |
| `GET /cdn-cgi/local/explorer/api/r2/buckets` | List R2 buckets |
| `GET /cdn-cgi/local/explorer/api/workers/durable_objects/namespaces` | List Durable Object namespaces |
| `GET /cdn-cgi/local/explorer/api/workflows` | List Workflows |
| `POST /cdn-cgi/local/explorer/api/local/observability/query` | Run a read-only SQL query (SELECT/WITH only) over captured request traces and console logs. Tables: `spans`, `logs` (read attributes via `json(attributes)`). Example: `curl -X POST <base>/cdn-cgi/local/explorer/api/local/observability/query -H 'Content-Type: application/json' -d '{"sql":"SELECT service, name, outcome, duration_ms FROM spans WHERE parent_id IS NULL LIMIT 20"}'` |
| `POST /cdn-cgi/local/explorer/api/local/observability/clear` | Clear all captured traces and logs |

If the routes above don't cover what you need, fetch the full OpenAPI schema (large - use only as a last resort): `GET /cdn-cgi/local/explorer/api`

Use the Local Explorer to debug issues by inspecting storage state (KV keys, D1 rows, R2 objects, DO storage), viewing Worker bindings, and querying request traces and logs captured during the dev session.

## Node.js Compatibility

https://developers.cloudflare.com/workers/runtime-apis/nodejs/

## Errors

- **Error 1102** (CPU/Memory exceeded): Retrieve limits from `/workers/platform/limits/`
- **All errors**: https://developers.cloudflare.com/workers/observability/errors/

## Product Docs

Retrieve API references and limits from:
`/kv/` · `/r2/` · `/d1/` · `/durable-objects/` · `/queues/` · `/vectorize/` · `/workers-ai/` · `/agents/`

## Best Practices (conditional)

If the application uses Durable Objects or Workflows, refer to the relevant best practices:

- Durable Objects: https://developers.cloudflare.com/durable-objects/best-practices/rules-of-durable-objects/
- Workflows: https://developers.cloudflare.com/workflows/build/rules-of-workflows/

---

# 本项目：Python Worker（上面的 `npx wrangler deploy` 不适用，以本节为准）

个人站 `api-worker`：FastAPI + D1，入口 `src/entry.py`，D1 `api-worker-db`，两个 cron（UTC）：`15 18 * * *` 日更清理、`0 * * * *` 每小时折分析账本。分层与改动落点先读根目录 `ARCHITECTURE.md`。

## 上线前必跑（Windows，PowerShell；CI 验、手工部署）

push `main`、PR、手动触发会跑 `.github/workflows/ci.yml`：`uv sync --frozen`、pytest、`ruff check src tests scripts`、`scripts/check-layers.py`、`scripts/check-api-doc.py`；`tests/test_migrations.py` 另查迁移文件命名/编号连续/非空。**CI 只验不部署，也不碰线上 D1**。

```powershell
$env:Path = "C:\Users\LinxZhang\.local\bin;C:\Program Files\nodejs;C:\Windows\System32;C:\Windows;" + $env:Path
$env:UV_PYTHON = "3.14"
Set-Location -LiteralPath "D:\this_code\cloudflare-workers\api-worker"

uv run --frozen pytest -q              # 168 passed
uv run --frozen ruff check src tests scripts   # All checks passed
uv run --frozen python scripts/check-layers.py  # 应输出 Layer check OK
uv run --frozen python scripts/check-api-doc.py  # routes: 55 doc rows: 55

# 仅在新增 migrations/*.sql 时；不要加 --yes（会吐 help 并崩溃），改用 y 管道
"y" | .\node_modules\.bin\wrangler.cmd d1 migrations apply api-worker-db --remote

& ".venv\Scripts\pywrangler.exe" sync --upgrade   # 仅在改依赖时；--upgrade 才能让 pydantic-core 挑到有 wheel 的版本
& ".venv\Scripts\pywrangler.exe" deploy           # 记下输出的 Current Version ID

Invoke-WebRequest "https://api-worker.linx-zhang.workers.dev/api/posts?limit=3&offset=0"   # 200
```

## 坑

- **PATH 必须含 `C:\Windows\System32` 和 nodejs**：Pyodide 启动器要 `findstr`，缺了会在编译依赖阶段报 `'findstr' is not recognized` / `No node executable found on the path`——看起来像 Python 错误，其实是 PATH 问题。
- **解释器要 3.14**：`compatibility_date` 已越过 Pyodide 3.14 分界日（`2026-09-08`），`pywrangler` 按 3.14 编依赖，`pylock.toml` 要求 `>=3.14.2`，配 3.12 会报 "The requested interpreter resolved to Python 3.12.16, which is incompatible..."。`UV_PYTHON=3.14` + `.python-version=3.14`。
- `pylock.toml` 是 gitignore 的生成物，删了会自动重建；入库的是 `uv.lock`。
- D1 SQL **必须单行**（多行报 `incomplete input`）；`PRAGMA auto_vacuum/page_count/freelist_count` 被拒，`page_size` 可读。
- 分页参数是 `limit`/`offset`（不是 `page`/`limit`）；业务路由统一在 `/api` 下（`app.py` 的 `API_PREFIX`，前端拼 `API_ROOT`），根路径只留给 `/` 健康检查与 `/docs`、`/openapi.json`。
- 时间一律 UTC datetime 字符串 `YYYY-MM-DD HH:MM:SS`；唯一例外是消耗品周期（`consumable_cycles.started_on/ended_on`）与 `due_on`，它们是客户端本地日 `YYYY-MM-DD`，接口用 `today` 参数对齐时区。软删写 `datetime('now')`，读用 `deleted_at IS NULL`。
- 422 状态常量统一用 `starlette.status.HTTP_422_UNPROCESSABLE_CONTENT`；旧的 `HTTP_422_UNPROCESSABLE_ENTITY` 已弃用，会重新带回 warning。
- 测试里伪造 JWT 的 HS256 密钥至少写 32 字节（现用 `not-the-secret-but-32-bytes-long-0123456789`），短密钥会让 PyJWT 报 `InsecureKeyLengthWarning`，把 `pytest -q` 的干净输出破坏掉。

## 结构约定

- **分层闸门**：`core ← infra ← services ← api/tasks`，`entry` 在最上层只做装配。CI 用 `scripts/check-layers.py` 查 AST import，`api` import `tasks`、低层反向 import 高层都会红；加文件前先读 `ARCHITECTURE.md`。
- `src/api/models.py` 是契约常量真源；前端 `src/constants.ts` 是手抄副本，前端 CI 的 `scripts/check-contract.mjs` 会 clone 本仓库比对——**改常量先 push 本仓库**。
- 纯规则（时间校验、权限码矩阵）抽在 `src/core/`，测试在 `tests/` 直跑 pytest，不碰 workerd。
- 定时任务在 `src/tasks/`，日更按 activity 保留 30 天 → cache 清理 → memos 墓碑 180 天 → 消耗品 cycles/items 墓碑 90 天（先 cycles 后 items）→ 失效简历分享短链立即删的顺序挂在 `cron.py`；日更**不折**分析账本，小时触发器只跑账本。`users`、`resumes`、`posts`、`comments`、`invite_codes` 永不清理。
- **分析页读成本**：`services/analytics_ledger.py` 把 30 天窗口按**北京展示日**切成一行一天存在 `cache_entries`（`analytics:day:v3:<YYYY-MM-DD>`，行里带 `through` = 该行完整覆盖到的最大事件 id），访客档案单放一行（`analytics:profiles:v3`，上限 60 个），进度存在 `analytics:marker:v3`（`{max_id, days}`）。**写入只发生在小时 cron**：`advance()` 只重算被新行触及的那几天（`tail_days_sql` 按展示日 `GROUP BY`），写完日行再写 marker。**读路径只折内存**：`Cache.get_prefix` 一次范围扫描取回日行，`MAX(id) > marker` 时用 `tail_statements()` 折 `cursor < id <= MAX(id)` 的尾巴（最多一小时的量），`render_summary` 按窗口求和——查一次不重算任何一天、不写库（唯一例外是 `repair_missing_days`：日行整行消失时按 marker 上限补建）。**为什么不重复计数**：日行按 marker 上限聚合（`day_slice_sql(cap_id=True)`，`AND id <= ?`），marker 后写，所以尾巴与日行永不重叠；日行 `through` 超前于 marker 说明 cron 在写行与写 marker 之间中断，那天改为按事件表在内存重建并从尾巴里剔除。**为什么不是一行大 blob**：旧 `analytics:ledger:v2` 长到 105,920 B，超过 D1 单条 SQL 语句 100 KB 上限（`SQLITE_TOOBIG`），能读不能写回。**清理**：日行 TTL = 窗口 + 5 天（`DAY_TTL_SECONDS`），靠已有的过期缓存清理回收，不写显式清理 SQL。`services/analytics.py` 的 `build_summary` 只是参考实现，`tests/test_analytics_ledger.py` 对 `days=7` 与 `days=30` 都断言日行路径与参考路径逐字段相等，并断言「读不写日行/不推进 marker」「日行超前 marker 不重复计数」「缺行自愈」。改结构要换 key 后缀（v1 窗口累计、v2 单行账本、v3 按天分行）。单日身份超过 `MAX_DAY_CELLS`（120）只截明细、保留完整身份集合（日活数字仍然准）；窗口按北京展示日算（`_window_since`），不是滚动 30×24h。

完整的上线清单、契约 13 项对照表、已知缺口，见前端仓库根目录 `AGENTS.md`。

