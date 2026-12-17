# api-worker · 上线与运维速查

给 AI 助手和未来的自己看的操作手册。**先读这一页和根目录 `ARCHITECTURE.md`，不要凭记忆猜命令。**
业务契约看 `docs/api.md` / `docs/schema.md`；完整上线清单与前端契约表见前端仓库 `AGENTS.md`。

Cloudflare Workers 通用能力（KV / R2 / DO 等）以官方文档为准，见文末附录。**本项目部署用 `uv run --frozen pywrangler deploy`，不要照搬附录里的 `npx wrangler deploy`。**

## 0. 本项目一句话

个人站后端：FastAPI + D1，入口 `src/entry.py`，D1 `api-worker-db`（id `dbea30d3-6a51-4c5c-a389-4f454f81ce9f`）。两个 cron（UTC）：`15 18 * * *` 日更清理、`0 * * * *` 每小时折分析账本。线上 `https://api-worker.linx-zhang.workers.dev`。

| | Windows | Linux（例） |
|---|---|---|
| 本仓 | `D:\this_code\cloudflare-workers\api-worker` | `~/repositories/tools/cf-api-worker` |
| 配对前端 | `D:\this_code\test\我的笔记\linx-zhang.github.io` | `~/repositories/tools/linx-zhang.github.io` |

## 1. 上线前必跑（CI 验、手工部署）

push `main`、PR、手动触发会跑 `.github/workflows/ci.yml`：`uv sync --frozen`、pytest、`ruff check src tests scripts`、`scripts/check-layers.py`、`scripts/check-api-doc.py`；`tests/test_migrations.py` 另查迁移文件命名/编号连续/非空。**CI 只验不部署，也不碰线上 D1。**

用例数量、路由行数**以命令输出为准**，不要把文档里的旧数字当闸门。

**提交信息禁止带 AI 工具署名 trailer**：`Co-authored-by: Grok Build`、`Cursor`、`Claude` 这类尾行一律不许写，作者只保留 `Linx <133340140+linx-zhang@users.noreply.github.com>`。提交前扫一眼 `git log -1 --pretty=%B`；已经进了 main 只能 amend + `git push --force-with-lease` 重写历史。

**工具链**：`UV_PYTHON=3.14`；**uv ≥ 0.13.4**（`pywrangler` 硬性要求；系统 uv 偏旧时升级或把新版 uv 放在 PATH 前面）。

### Linux / bash

```bash
export UV_PYTHON=3.14
cd ~/repositories/tools/cf-api-worker

uv run --frozen pytest -q
uv run --frozen ruff check src tests scripts
uv run --frozen python scripts/check-layers.py    # Layer check OK
uv run --frozen python scripts/check-api-doc.py   # routes 与 docs/api.md 行数应相等

# 仅在新增 migrations/*.sql 时；不要加 --yes
yes | npx wrangler d1 migrations apply api-worker-db --remote

uv run --frozen pywrangler deploy                 # 记下 Current Version ID
curl -sS "https://api-worker.linx-zhang.workers.dev/"
curl -sS "https://api-worker.linx-zhang.workers.dev/api/posts?limit=3&offset=0"
```

### Windows / PowerShell

PATH 必须含 `C:\Windows\System32` 和 nodejs（缺了会在 Pyodide 启动器里报 `findstr` / `No node executable`）：

```powershell
$env:Path = "C:\Users\LinxZhang\.local\bin;C:\Program Files\nodejs;C:\Windows\System32;C:\Windows;" + $env:Path
$env:UV_PYTHON = "3.14"
Set-Location -LiteralPath "D:\this_code\cloudflare-workers\api-worker"

uv run --frozen pytest -q
uv run --frozen ruff check src tests scripts
uv run --frozen python scripts/check-layers.py
uv run --frozen python scripts/check-api-doc.py

# 仅在新增 migrations/*.sql 时；不要加 --yes（会吐 help 并崩溃），改用 y 管道
"y" | .\node_modules\.bin\wrangler.cmd d1 migrations apply api-worker-db --remote

& ".venv\Scripts\pywrangler.exe" sync --upgrade   # 仅在改依赖时
& ".venv\Scripts\pywrangler.exe" deploy

Invoke-WebRequest "https://api-worker.linx-zhang.workers.dev/"
Invoke-WebRequest "https://api-worker.linx-zhang.workers.dev/api/posts?limit=3&offset=0"
```

## 2. 本地开发与 bootstrap

```bash
# 1) 密钥（gitignore）
# .dev.vars 需含 JWT_SECRET=...

# 2) 迁移本地 D1
npx wrangler d1 migrations apply api-worker-db --local

# 3) 空库写入本地专用管理员邀请码（禁止 --remote）
bash scripts/agent/seed-local.sh
# → invite_code=LOCAL-DEV-BOOT，role=admin

# 4) 启动
uv run --frozen pywrangler dev --ip 0.0.0.0 --port 8787
# 前端：VITE_API_BASE=http://127.0.0.1:8787 npm run dev
```

`npm run seed:local` 等价于上面的 seed 脚本。`scripts/agent/2026-12-17-seed-local-invite.sql` 使用 `INSERT OR IGNORE`，可重复执行。

## 3. 坑

- **uv ≥ 0.13.4**：否则 `pywrangler` 直接退出。
- **解释器要 3.14**：`compatibility_date` 已越过 Pyodide 3.14 分界日（`2026-09-08`），`pylock.toml` 要求 `>=3.14.2`。配 3.12 会报 incompatible。
- `pylock.toml` 是 gitignore 的生成物，删了会自动重建；入库的是 `uv.lock`。
- D1 SQL **必须单行**（多行报 `incomplete input`）；`PRAGMA auto_vacuum/page_count/freelist_count` 被拒，`page_size` 可读。
- 分页参数是 `limit`/`offset`（不是 `page`/`limit`）；业务路由统一在 `/api` 下（`app.py` 的 `API_PREFIX`，前端拼 `API_ROOT`），根路径只留给 `/` 健康检查与 `/docs`、`/openapi.json`。
- 时间一律 UTC datetime 字符串 `YYYY-MM-DD HH:MM:SS`；唯一例外是消耗品周期（`consumable_cycles.started_on/ended_on`）与 `due_on`，它们是客户端本地日 `YYYY-MM-DD`，接口用 `today` 参数对齐时区。软删写 `datetime('now')`，读用 `deleted_at IS NULL`。
- 422 状态常量统一用 `starlette.status.HTTP_422_UNPROCESSABLE_CONTENT`；旧的 `HTTP_422_UNPROCESSABLE_ENTITY` 已弃用。
- 测试里伪造 JWT 的 HS256 密钥至少写 32 字节（现用 `not-the-secret-but-32-bytes-long-0123456789`），短密钥会让 PyJWT 报 `InsecureKeyLengthWarning`。
- **契约常量**：真源在 `src/api/models.py`（及 deps/activity）；前端手抄 + CI `check-contract.mjs`。改常量**先 push 本仓库**。后端 CI 暂不跑该检查——已知缺口，见前端 `AGENTS.md` §6。

## 4. 结构约定

- **分层闸门**：`core ← infra ← services ← api/tasks`，`entry` 在最上层只做装配。CI 用 `scripts/check-layers.py` 查 AST import。加文件前先读 `ARCHITECTURE.md`。
- 纯规则抽在 `src/core/`；定时任务在 `src/tasks/`。日更：activity 30 天 → cache → memos 墓碑 180 天 → 消耗品 90 天（先 cycles 后 items）→ 失效简历分享；日更**不折**分析账本。`users` / `resumes` / `posts` / `comments` / `invite_codes` 永不清理。
- **分析页读成本**：`services/analytics_ledger.py` 按北京展示日分行（`analytics:day:v3:*`）+ 档案行 + marker；写入只在小时 cron，读路径只折内存。改结构要换 key 后缀。细节与断言见该模块 docstring 与 `tests/test_analytics_ledger.py`。

## 附录：Cloudflare Workers 通用文档

STOP. Workers API / 限额可能过期。改绑定或触碰平台能力前先查：

- https://developers.cloudflare.com/workers/
- MCP: `https://docs.mcp.cloudflare.com/mcp`
- 限额：各产品 `/platform/limits/`（如 `/workers/platform/limits`）

本地 Explorer（`wrangler dev` 打印的 base）可查 bindings / D1 / 请求追踪；完整 OpenAPI：`GET /cdn-cgi/local/explorer/api`（很大，最后手段）。

本项目**不用**附录式 `npx wrangler deploy` 作为上线命令；以第 1 节 `pywrangler deploy` 为准。
