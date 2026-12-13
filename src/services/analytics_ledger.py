"""Ledger storage: one cache row per display day, plus a small profile table.

Why not one blob: a single ``analytics:ledger:v2`` row had grown to ~103 KB,
which fits D1's 2 MB row limit but not its **100 KB per-statement** limit — so
the row could be read but never written back with an inline literal
(``UPDATE ... SET value = '<103 KB>'`` returns ``SQLITE_TOOBIG``), and the only
recovery was delete-and-rebuild. Splitting per day keeps every write a few
kilobytes.

The layout, all in the existing ``cache_entries`` table:

* ``analytics:day:v3:<YYYY-MM-DD>`` — one display day: total views, the full
  identity list (so the series can report distinct actors), and a per-identity
  cell (views, dwell, first/last, ``{path: [views, dwell]}``). Written with a
  ``DAY_TTL_SECONDS`` timeout, so the nightly expired-row purge *is* the cleanup:
  no custom delete statement, no unbounded accumulation.
* ``analytics:profiles:v3`` — who an identity is (email, ip, geo, colo, asn,
  timezone, first/last seen), capped to what the page can show. Kept apart from
  the day rows so a 30-day window does not store the same city 30 times.
* ``analytics:marker:v3`` — ``{max_id, days}``: the highest event id the day
  rows are guaranteed to cover, and the days that are supposed to have a row.

**Writes happen only in the cron.** The hourly job materialises the day rows; a
request reads the day rows, folds the rows that arrived after the marker in
memory, and renders. So a page view costs one key-range scan over ~30 small rows
plus at most an hour of events, and aggregates no day at all.

Correctness rests on two rules: a day row is written with ``through = max_id``
and the marker is written *after* it, so the marker never promises coverage the
rows lack; and a row whose ``through`` is **ahead** of the marker (an interrupted
run) is rebuilt in memory instead of being folded onto, which is what rules out
a silent double count.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from infra.cache import Cache
from infra.db import Database
from services.analytics import (
    ANALYTICS_CACHE_SECONDS,
    ANALYTICS_MAX_ACTORS,
    ANALYTICS_MAX_PATH_ROWS,
    ANALYTICS_MAX_PATHS_PER_ACTOR,
    ANALYTICS_TZ_OFFSET_HOURS,
    ANALYTICS_WINDOW_DAYS,
    day_slice_sql,
    max_activity_id_sql,
    new_users_today_sql,
    tail_days_sql,
    tail_statements,
)
from services.analytics_merge import (
    empty_ledger,
    merge_tail,
    render_summary,
    window_start,
)

DAY_KEY_PREFIX = "analytics:day:v3:"
PROFILES_KEY = "analytics:profiles:v3"
MARKER_KEY = "analytics:marker:v3"
SUMMARY_KEY_PREFIX = "analytics:summary:v1"

# Window plus slack: a day row must never expire while it is still inside the
# 30-day window, and anything older is out of scope — so the existing
# "delete expired cache rows" job is the whole cleanup story.
DAY_TTL_SECONDS = (ANALYTICS_WINDOW_DAYS + 5) * 24 * 3600

# One day's cell table is capped so a traffic spike cannot rebuild the row-size
# problem this layout exists to avoid (~120 cells stay far below 100 KB).
# ``actors`` keeps the *full* list, so the daily distinct count stays truthful
# even when the detail is trimmed.
MAX_DAY_CELLS = 120

# Profiles are capped at what the page can display; past that nobody reads it,
# and ``has_next`` is computed from the day rows instead.
MAX_PROFILES = ANALYTICS_MAX_ACTORS

_TEXT_FIELDS = (
    "user_email",
    "ip",
    "country",
    "region",
    "city",
    "colo",
    "asn",
    "as_organization",
    "timezone",
)


def beijing_today(now: datetime | None = None) -> str:
    """The site's "today" as ``YYYY-MM-DD``: UTC now shifted to Beijing."""
    moment = now or datetime.now(UTC)
    return (moment + timedelta(hours=ANALYTICS_TZ_OFFSET_HOURS)).date().isoformat()


def day_key(day: str) -> str:
    """Cache key of one day row."""
    return f"{DAY_KEY_PREFIX}{day}"


def utc_bounds(day: str) -> tuple[str, str]:
    """Half-open UTC range of one display day, as stored timestamp strings."""
    start = datetime.fromisoformat(day) - timedelta(hours=ANALYTICS_TZ_OFFSET_HOURS)
    fmt = "%Y-%m-%d %H:%M:%S"
    return start.strftime(fmt), (start + timedelta(days=1)).strftime(fmt)


def _later(left, right):
    """Lexicographic max, matching SQL ``MAX()``."""
    if left is None:
        return right
    if right is None:
        return left
    return max(left, right)


def _earlier(left, right):
    """Lexicographic min, matching SQL ``MIN()``."""
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)


async def _max_id(db: Database) -> int:
    row = await db.fetch_one(max_activity_id_sql())
    return int((row or {}).get("max_id") or 0)


def _cap_cells(cells: dict[str, dict]) -> dict[str, dict]:
    """Keep the busiest cells when a day has more identities than we store."""
    if len(cells) <= MAX_DAY_CELLS:
        return cells
    ranked = sorted(
        cells.items(),
        key=lambda pair: (
            -int(pair[1].get("dwell_ms") or 0),
            -int(pair[1].get("page_views") or 0),
            pair[0],
        ),
    )
    return dict(ranked[:MAX_DAY_CELLS])


def _merge_profile(old: dict | None, new: dict) -> dict:
    """Fold one day's profile into what is already stored for that identity."""
    if old is None:
        return dict(new)
    merged = dict(old)
    merged["user_id"] = old.get("user_id") or new.get("user_id")
    for field in _TEXT_FIELDS:
        merged[field] = _later(old.get(field), new.get(field))
    merged["first_seen"] = _earlier(old.get("first_seen"), new.get("first_seen"))
    merged["last_seen"] = _later(old.get("last_seen"), new.get("last_seen"))
    return merged


def _prune_profiles(profiles: dict[str, dict], first_day: str) -> dict[str, dict]:
    """Drop identities that fell out of the window, then cap by recency."""
    kept = {
        ident: profile
        for ident, profile in profiles.items()
        if str(profile.get("last_seen") or "")[:10] >= first_day
    }
    if len(kept) <= MAX_PROFILES:
        return kept
    # Same order as the page: last_seen desc, identity asc as the tie-break, so
    # the surviving set is exactly the 60 the reference implementation shows.
    ranked = sorted(kept.items(), key=lambda pair: pair[0])
    ranked.sort(key=lambda pair: str(pair[1].get("last_seen") or ""), reverse=True)
    return dict(ranked[:MAX_PROFILES])


async def _build_day(
    db: Database, day: str, *, upto_id: int | None = None
) -> tuple[dict, dict[str, dict]]:
    """Recompute one day; returns the day row and the profiles seen in it.

    ``upto_id`` caps the aggregation at an event id, so a row written under
    marker ``M`` only ever contains rows ``<= M``. Everything after ``M`` is the
    tail, which the read path folds in memory — the cap is what keeps a row
    inserted mid-write from being counted twice.
    """
    bounds = utc_bounds(day)
    if upto_id is not None:
        bounds = (*bounds, int(upto_id))
    rows = {
        name: await db.fetch_all(statement, bounds)
        for name, statement in day_slice_sql(cap_id=upto_id is not None).items()
    }
    # Reuse the folding code instead of restating it: a one-day ledger is the
    # same shape with a window of one. ``max_stored_actors=0`` disables the
    # actor cap here because a day is capped by MAX_DAY_CELLS instead.
    sliced = merge_tail(
        empty_ledger(),
        {"max_id": 0, **rows},
        today=day,
        window_days=1,
        max_stored_actors=0,
    )
    daily = (sliced.get("daily") or {}).get(day) or {"page_views": 0, "actors": []}
    cells: dict[str, dict] = {}
    profiles: dict[str, dict] = {}
    for ident, actor in (sliced.get("actors") or {}).items():
        bucket = (actor.get("days") or {}).get(day)
        if bucket is None:
            continue
        cells[ident] = bucket
        profiles[ident] = {key: value for key, value in actor.items() if key != "days"}
    return (
        {
            "day": day,
            "page_views": int(daily.get("page_views") or 0),
            "actors": list(daily.get("actors") or []),
            "cells": _cap_cells(cells),
            "through": int(upto_id) if upto_id is not None else 0,
        },
        profiles,
    )


async def _write_days(
    db: Database,
    cache: Cache,
    days: list[str],
    profiles: dict[str, dict],
    first_day: str,
    *,
    through: int,
) -> None:
    """Rebuild ``days`` up to event ``through`` and fold their profiles in."""
    for day in days:
        row, day_profiles = await _build_day(db, day, upto_id=through)
        await cache.set(day_key(day), row, DAY_TTL_SECONDS)
        for ident, profile in day_profiles.items():
            profiles[ident] = _merge_profile(profiles.get(ident), profile)


async def advance(db: Database, cache: Cache, today: str) -> dict:
    """Rebuild the days touched since the marker, then move the marker.

    **Only the cron calls this.** The read path folds the tail in memory instead
    (``_ledger_for_read``), so a page view no longer re-aggregates a day.

    The order matters for correctness: day rows (each capped at ``max_id``) are
    written before the marker, so the marker never claims coverage the rows do
    not have. A crash in between leaves rows *ahead* of the marker, which the
    read path detects (``through > marker``) and repairs in memory — never a
    silent double count.

    The marker carries the list of days that are supposed to have a row. Without
    it a row evicted by the TTL purge would be indistinguishable from a day that
    never had traffic, and the read path could not tell what to repair.
    """
    marker = await cache.get(MARKER_KEY, None) or {}
    cursor = int(marker.get("max_id") or 0)
    known = set(marker.get("days") or [])
    max_id = await _max_id(db)
    first_day = window_start(today, ANALYTICS_WINDOW_DAYS)
    if max_id <= cursor:
        return {"cursor": cursor, "folded": 0, "rebuilt": False}

    tail = await db.fetch_all(tail_days_sql(), (cursor, max_id))
    touched = [row["day"] for row in tail if first_day <= row["day"] <= today]

    profiles = await cache.get(PROFILES_KEY, None) or {}
    await _write_days(db, cache, touched, profiles, first_day, through=max_id)
    if touched:
        await cache.set(
            PROFILES_KEY, _prune_profiles(profiles, first_day), timeout=None
        )
    known.update(touched)
    known = {day for day in known if first_day <= day <= today}
    await cache.set(MARKER_KEY, {"max_id": max_id, "days": sorted(known)}, timeout=None)
    return {"cursor": max_id, "folded": len(touched), "rebuilt": not marker}


async def repair_missing_days(
    db: Database, cache: Cache, present: dict[str, dict], today: str
) -> dict[str, dict]:
    """Rebuild every day the marker promised but the cache no longer holds.

    This is the one write the read path may perform, and it only fires when a
    day row vanished (manual deletion, an early purge). The row is built **capped
    at the marker**, so it still holds exactly what the marker claims — rebuilding
    a full day here would include rows the tail is about to fold in as well.

    It is also what makes the TTL the cleanup story: a purged row is simply
    rebuilt on the next read, so no cron job has to reason about the window.
    """
    marker = await cache.get(MARKER_KEY, None) or {}
    promised = int(marker.get("max_id") or 0)
    if not promised:
        return present
    first_day = window_start(today, ANALYTICS_WINDOW_DAYS)
    missing = [
        day
        for day in (marker.get("days") or [])
        if first_day <= day <= today and day not in present
    ]
    if not missing:
        return present
    profiles = await cache.get(PROFILES_KEY, None) or {}
    await _write_days(db, cache, missing, profiles, first_day, through=promised)
    await cache.set(PROFILES_KEY, _prune_profiles(profiles, first_day), timeout=None)
    present.update(await cache.get_prefix(DAY_KEY_PREFIX))
    return present


def assemble(
    rows: dict[str, dict], profiles: dict[str, dict]
) -> tuple[dict, dict[str, set[str]]]:
    """Stitch day rows back into the ledger shape ``render_summary`` expects.

    The identity set of each day is returned alongside, because distinct counts
    cannot be summed: whoever renders must union over the window it was asked
    about.
    """
    daily: dict[str, dict] = {}
    actors: dict[str, dict] = {}
    idents_by_day: dict[str, set[str]] = {}
    for day, row in rows.items():
        acting = list(row.get("actors") or [])
        idents_by_day[day] = set(acting)
        daily[day] = {
            "page_views": int(row.get("page_views") or 0),
            "actors": acting,
        }
        for ident, cell in (row.get("cells") or {}).items():
            profile = profiles.get(ident)
            if profile is None:
                # The profile table is capped, the day rows are not: the numbers
                # stay in ``daily`` (so the series stays right), only the detail
                # row is unavailable.
                continue
            actor = actors.get(ident)
            if actor is None:
                actor = dict(profile)
                actor["days"] = {}
                actors[ident] = actor
            actor["days"][day] = cell
    return {"cursor": 0, "daily": daily, "actors": actors}, idents_by_day


async def _tail_rows(db: Database, cursor: int, max_id: int) -> dict:
    """The three aggregates over ``cursor < id <= max_id``."""
    data: dict = {"max_id": max_id}
    for name, statement in tail_statements(ANALYTICS_WINDOW_DAYS).items():
        data[name] = await db.fetch_all(statement, (cursor, max_id))
    return data


async def _ledger_for_read(db: Database, cache: Cache, today: str) -> dict:
    """Day rows plus whatever arrived since the marker, merged in memory.

    The request path never aggregates a day: the hourly cron materialises the
    day rows. Cost per read is one key-range scan over the day rows plus the
    rows inserted since the last fold — at most an hour of traffic — and it
    writes nothing (except repairing a day row that disappeared entirely).
    """
    marker = await cache.get(MARKER_KEY, None) or {}
    promised = int(marker.get("max_id") or 0)
    if promised:
        rows = await cache.get_prefix(DAY_KEY_PREFIX)
        rows = await repair_missing_days(db, cache, rows, today)
        profiles = dict(await cache.get(PROFILES_KEY, None) or {})
    else:
        # 没有 marker 就没有「日行覆盖到哪里」的承诺，日行不可当基准用。
        rows = {}
        profiles = {}

    # 小时任务可能写完日行、还没写 marker 就中断：那些行已经包含尾巴里的数据，
    # 再折一次就是重复计数。把这一天按事件表重建（不带 id 上限），
    # 并从尾巴里剔除（下面）。
    ahead = {
        day: row
        for day, row in rows.items()
        if int(row.get("through") or 0) > promised
    }
    for day in ahead:
        fresh_row, fresh_profiles = await _build_day(db, day)
        rows[day] = fresh_row
        profiles.update(fresh_profiles)

    ledger, _ = assemble(rows, profiles)

    newest = await _max_id(db)
    if newest > promised:
        tail = await _tail_rows(db, promised, newest)
        if ahead:
            for name in ("day_rows", "path_rows"):
                tail[name] = [row for row in tail[name] if row["day"] not in ahead]
        ledger = merge_tail(
            ledger,
            tail,
            today=today,
            window_days=ANALYTICS_WINDOW_DAYS,
            max_stored_actors=0,
        )
    return ledger


def _count_idents(daily: dict[str, dict], first_day: str, today: str) -> int:
    """Distinct identities seen in ``[first_day, today]``."""
    seen: set[str] = set()
    for day, bucket in daily.items():
        if first_day <= day <= today:
            seen |= set(bucket.get("actors") or [])
    return len(seen)


def _today_block(ledger: dict, today: str, new_users: int) -> dict:
    """Today's numbers, all derivable from the day rows plus one small query."""
    bucket = (ledger.get("daily") or {}).get(today) or {"page_views": 0, "actors": []}
    actors = bucket.get("actors") or []
    return {
        "new_users": new_users,
        "active_users": sum(1 for key in actors if key.startswith("u:")),
        "anonymous_visitors": sum(1 for key in actors if key.startswith("ip:")),
        "page_views": int(bucket.get("page_views") or 0),
    }


async def _summary_from_days(
    db: Database, cache: Cache, days: int, today: str
) -> dict:
    ledger = await _ledger_for_read(db, cache, today)

    rendered = render_summary(
        ledger,
        today=today,
        window_days=days,
        max_actors=ANALYTICS_MAX_ACTORS,
        max_paths_per_actor=ANALYTICS_MAX_PATHS_PER_ACTOR,
        max_path_rows=ANALYTICS_MAX_PATH_ROWS,
    )
    # ``render_summary`` only sees the capped actor table, so on its own it
    # would always answer "no more rows"; ``daily`` knows the full set.
    has_next = (
        _count_idents(ledger.get("daily") or {}, window_start(today, days), today)
        > ANALYTICS_MAX_ACTORS
    )
    new_users_row = await db.fetch_one(new_users_today_sql())
    return {
        "days": days,
        "timezone_offset_hours": ANALYTICS_TZ_OFFSET_HOURS,
        "today": _today_block(
            ledger, today, int((new_users_row or {}).get("new_users") or 0)
        ),
        "series": rendered["series"],
        "actors": rendered["actors"],
        "has_next": has_next,
    }


async def load_summary(
    db: Database,
    days: int,
    *,
    today: str | None = None,
    cache: Cache | None = None,
) -> dict:
    """Serve the admin summary from the day rows, cached for a minute."""
    store = cache or Cache(db)
    day = today or beijing_today()
    return await store.get_or_set(
        f"{SUMMARY_KEY_PREFIX}:{days}",
        lambda: _summary_from_days(db, store, days, day),
        ANALYTICS_CACHE_SECONDS,
    )


async def refresh_ledger(
    db: Database,
    *,
    today: str | None = None,
    cache: Cache | None = None,
) -> dict:
    """Fold the tail into the day rows and move the marker (the cron body)."""
    store = cache or Cache(db)
    day = today or beijing_today()
    stats = await advance(db, store, day)
    rows = await store.get_prefix(DAY_KEY_PREFIX)
    profiles = await store.get(PROFILES_KEY, None) or {}
    return {
        "cursor": stats["cursor"],
        "folded": stats["folded"],
        "rebuilt": stats["rebuilt"],
        "days": len(rows),
        "actors": len(profiles),
    }


__all__ = [
    "DAY_KEY_PREFIX",
    "DAY_TTL_SECONDS",
    "MARKER_KEY",
    "MAX_DAY_CELLS",
    "MAX_PROFILES",
    "PROFILES_KEY",
    "SUMMARY_KEY_PREFIX",
    "advance",
    "assemble",
    "beijing_today",
    "day_key",
    "load_summary",
    "refresh_ledger",
    "repair_missing_days",
    "utc_bounds",
]