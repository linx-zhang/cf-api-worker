"""一次性数据修复：把 latin-1 双编码落库的地名还原成正确文本。

背景：``entry.py`` 早期把 ``request.cf`` 的 city/region 原样写进请求头，
ASGI 适配层按 latin-1 解码字节串，于是 "Póvoa de Varzim" 落库成
"PÃ³voa de Varzim"。修复只在写入端（现在先 ``encodeURIComponent``），
历史行交给本脚本：取 ``hex()`` 原值 → latin-1 取字节 → 按 UTF-8 重解。

用法（在仓库根执行，需要已 ``wrangler login``）::

    python scripts/repair_geo_mojibake.py            # 只看候选
    python scripts/repair_geo_mojibake.py --apply    # 真的写回
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRANGLER = ROOT / "node_modules" / ".bin" / "wrangler.cmd"
DATABASE = "api-worker-db"
COLUMNS = ("city", "region", "country")


def _d1(sql: str) -> list[dict]:
    result = subprocess.run(
        [str(WRANGLER), "d1", "execute", DATABASE, "--remote", "--json", "--command", sql],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"wrangler failed: {result.stderr[-800:]}")
    payload = json.loads(result.stdout)
    return payload[0]["results"]


def _fix(value: str) -> str | None:
    """Mojibake → 正确文本；不是双编码就返回 None。"""
    try:
        repaired = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None
    return repaired if repaired != value else None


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
            updates.append(f"UPDATE activity_events SET {', '.join(assignments)} WHERE id = {row['id']}")

    if not updates:
        print("没有需要修复的行。")
        return
    print(f"\n共 {len(updates)} 行待修；{'写回' if apply else '只预览'}")
    if apply:
        _d1("; ".join(updates) + ";")


if __name__ == "__main__":
    main()