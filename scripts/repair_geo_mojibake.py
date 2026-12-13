"""一次性数据修复：把 latin-1 双编码落库的地名还原成正确文本。

背景：``entry.py`` 早期把 ``request.cf`` 的 city/region 原样写进请求头，
ASGI 适配层按 latin-1 解码字节串，于是 "Póvoa de Varzim" 落库成
"PÃ³voa de Varzim"。修复只在写入端（现在先 ``encodeURIComponent``），
历史行交给本脚本：取 ``hex()`` 原值 → latin-1 取字节 → 按 UTF-8 重解。

**别漏了派生缓存**：分析页读的不是 ``activity_events``，而是
``cache_entries`` 里的派生数据（早期是单个 100 KB 的账本
``analytics:ledger:v2``，现在是按天分行的 ``analytics:day:v3:*`` 加一份
``analytics:profiles:v3``，都永不回源重扫）。只修行不改缓存，页面照样显示
乱码——这是第一次修完仍然看到 "Dhangaá¸?hiÌ?Ì?" 的原因。所以 ``--apply`` 会
连带修好缓存里的字符串（按天分行后每行只有几 KB，可以直接 UPDATE），并删掉
派生的 ``analytics:summary:v1:*``（下次请求重算）。

用法（在仓库根执行，需要已 ``wrangler login``）::

    python scripts/repair_geo_mojibake.py            # 只看候选
    python scripts/repair_geo_mojibake.py --apply    # 真的写回
"""

from __future__ import annotations

import base64
import json
import pickle
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRANGLER = ROOT / "node_modules" / ".bin" / "wrangler.cmd"
DATABASE = "api-worker-db"
COLUMNS = ("city", "region", "country")
# 账本里这些键存的是地名；其余字段（路径、邮箱、日期）不碰。
CACHE_KEYS = ("city", "region", "country", "as_organization")


def _d1(sql: str, *, as_file: bool = False) -> list[dict]:
    """跑一条（或一批）SQL。``as_file`` 用于超长语句。

    Windows 的进程参数上限是 32767 字符，账本一行有 100 KB 以上（base64 后），
    直接塞 ``--command`` 会 ``WinError 206``，所以大语句先落盘再 ``--file``。
    """
    target = ["--command", sql]
    tmp = None
    if as_file:
        import tempfile

        tmp = Path(tempfile.mkdtemp()) / "repair.sql"
        tmp.write_text(sql, encoding="utf-8")
        target = ["--file", str(tmp)]
    result = subprocess.run(
        [str(WRANGLER), "d1", "execute", DATABASE, "--remote", "--json", *target],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
        check=False,
    )
    if tmp is not None:
        tmp.unlink(missing_ok=True)
    if result.returncode != 0:
        raise SystemExit(f"wrangler failed: {result.stderr[-800:]}")
    # ``--file`` 会在 JSON 前打几行上传进度（``--command`` 不会），所以从第一个
    # ``[`` 开始解析，而不是整段 stdout。
    text = result.stdout
    start = text.find("[")
    if start < 0:
        raise SystemExit(f"wrangler 没返回 JSON：{text[-800:]}")
    payload = json.loads(text[start:])
    return payload[0]["results"]


def _fix(value: str) -> str | None:
    """Mojibake → 正确文本；不是双编码就返回 None。"""
    try:
        repaired = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None
    return repaired if repaired != value else None


def _fix_payload(node, dropped: list[str]):
    """递归修一个 pickle 出来的账本值；返回 (新值, 是否有改动)。"""
    if isinstance(node, str):
        fixed = _fix(node)
        return (node if fixed is None else fixed), fixed is not None
    if isinstance(node, dict):
        changed = False
        out = {}
        for key, value in node.items():
            new_value, touched = _fix_payload(value, dropped)
            out[key] = new_value
            changed = changed or touched
        return (node if not changed else out), changed
    if isinstance(node, list):
        changed = False
        out = []
        for value in node:
            new_value, touched = _fix_payload(value, dropped)
            out.append(new_value)
            changed = changed or touched
        return (node if not changed else out), changed
    return node, False


# D1 把单条 SQL 的文本长度卡在 100 KB 以内（超了是 SQLITE_TOOBIG）。按天分行
# 之后每行只有几 KB，可以直接写回；超过阈值的（历史 v2 账本）删键重建。
MAX_STATEMENT_BYTES = 90_000


def repair_cache(apply: bool) -> None:
    """派生缓存：字符串就地修，太大的行和 summary 直接删掉重算。

    覆盖三代键：``analytics:day:v3:*`` / ``analytics:profiles:v3``（当前，
    按天分行）、``analytics:ledger:v2``（历史单行账本）、
    ``analytics:summary:v1:*``（派生结果，删掉即可）。
    """
    rows = _d1(
        "SELECT key, value FROM cache_entries WHERE key LIKE '%analytics:day:v3:%' "
        "OR key LIKE '%analytics:profiles:v3' OR key LIKE '%analytics:ledger:%' "
        "OR key LIKE '%analytics:summary:%'"
    )
    statements: list[str] = []
    for row in rows:
        key = row["key"]
        if "analytics:summary:" in key:
            statements.append(f"DELETE FROM cache_entries WHERE key = '{key}'")
            print(f"{key}: 删除（由账本派生，下次请求重算）")
            continue
        try:
            payload = pickle.loads(base64.b64decode(row["value"]))
        except Exception as exc:  # noqa: BLE001 - 不是我们写的格式就跳过
            print(f"{key}: 跳过（解不开：{exc}）")
            continue
        fixed, changed = _fix_payload(payload, [])
        if not changed:
            print(f"{key}: 无需修复")
            continue
        encoded = base64.b64encode(
            pickle.dumps(fixed, protocol=pickle.HIGHEST_PROTOCOL)
        ).decode("ascii")
        statement = f"UPDATE cache_entries SET value = '{encoded}' WHERE key = '{key}'"
        if len(statement.encode("utf-8")) > MAX_STATEMENT_BYTES:
            statements.append(f"DELETE FROM cache_entries WHERE key = '{key}'")
            print(f"{key}: 太大（{len(encoded)} B），删除后由下次请求从事件表重建")
            continue
        statements.append(statement)
        print(f"{key}: 缓存内字符串已修正（{len(encoded)} B）")
    if not statements:
        return
    print(f"\n缓存改动 {len(statements)} 条；{'写回' if apply else '只预览'}")
    if apply:
        _d1("; ".join(statements) + ";", as_file=True)


def main() -> None:
    apply = "--apply" in sys.argv
    selects = ", ".join(f"hex({column}) AS {column}_hex" for column in COLUMNS)
    rows = _d1(
        "SELECT id, "
        + selects
        + " FROM activity_events WHERE city GLOB '*[^ -~]*' OR region GLOB '*[^ -~]*' "
        "OR country GLOB '*[^ -~]*' ORDER BY id"
    )

    updates: list[str] = []
    for row in rows:
        assignments: list[str] = []
        for column in COLUMNS:
            raw = row.get(f"{column}_hex")
            if not raw:
                continue
            stored = bytes.fromhex(raw).decode("utf-8")
            fixed = _fix(stored)
            if fixed is None:
                continue
            assignments.append(f"{column} = CAST(x'{fixed.encode('utf-8').hex()}' AS TEXT)")
            print(f"#{row['id']} {column}: {stored!r} -> {fixed!r}")
        if assignments:
            updates.append(
                f"UPDATE activity_events SET {', '.join(assignments)} WHERE id = {row['id']}"
            )

    if updates:
        print(f"\n共 {len(updates)} 行待修；{'写回' if apply else '只预览'}")
        if apply:
            _d1("; ".join(updates) + ";")
    else:
        print("activity_events 没有需要修复的行。")

    repair_cache(apply)


if __name__ == "__main__":
    main()