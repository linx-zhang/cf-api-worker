"""Client activity ingestion (page views, heartbeats, page leaves).

Two entry points share one sink:

- ``POST /activity`` — signed-in users, one batch per ``RATE_LIMIT_SECONDS``
  throttled by the newest row of that user.
- ``POST /activity/visitor`` — anonymous visitors. Same table, ``user_id``
  NULL, throttled by ip and restricted to public content paths.

Both stamp the network context (ip / country / region / city) at write time.
Geography is read from Cloudflare, never reverse-geocoded later: the answer
that matters is "where was this request seen from", and asking again tomorrow
would only produce a different answer.
"""

from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from api.deps import client_ip, get_db, require_permission
from api.models import ActivityBatchIn, AnonymousActivityBatchIn
from api.responses import ApiError, success
from core.constants import (
    CODE_INVALID_ACTIVITY_PATH,
    CODE_INVALID_CLIENT_ADDRESS,
    CODE_RATE_LIMITED,
    DETAIL_ACTIVITY_ADDRESS_MISSING,
    DETAIL_ACTIVITY_PATH_REJECTED,
    DETAIL_ACTIVITY_RATE_LIMITED,
    DETAIL_ACTIVITY_RECORDED,
    DETAIL_ACTIVITY_VISITOR_LIMITED,
)
from core.permissions import ACTIVITY_WRITE_SELF
from infra.db import Database
from services.visitor_paths import is_public_path

router = APIRouter()

# D1 caps bound parameters per statement, so rows are inserted in chunks.
_INSERT_CHUNK = 10  # 9 bound values per row
_INSERT_COLUMNS = (
    "user_id, type, path, ts, duration_ms, ip, country, region, city, "
    "colo, asn, as_organization, timezone, created_at"
)

# Minimum gap between two accepted batches of the same user. The check reads the
# newest ``activity_events`` row for that user, so it is shared by every isolate
# and colo instead of living in per-process memory.
RATE_LIMIT_SECONDS = 10

# Anonymous traffic is unauthenticated and therefore spam-able; a longer window
# and a smaller batch ceiling are the cheapest defence that still records a
# visit faithfully (page_view + page_leave land ~30s or more apart).
VISITOR_RATE_LIMIT_SECONDS = 30


# Cloudflare reports these placeholders when it cannot locate the request.
_UNKNOWN_COUNTRIES = frozenset({"", "XX", "T1"})


def _geo_header(request: Request, name: str) -> str | None:
    """One ``x-cf-*`` header, decoded back into text.

    ``entry.py`` percent-encodes these before putting them on the request, because
    header values travel as byte strings and the ASGI adapter decodes them as
    latin-1 — a raw "Dhangaḍhi̇̄" or "深圳市" would come back as mojibake. Old rows
    written before that fix are untouched here (they were already stored broken).
    """
    raw = request.headers.get(name)
    if not raw:
        return None
    return unquote(raw).strip() or None


def _network_context(request: Request) -> dict[str, object]:
    """ip + geo + network as seen by Cloudflare for this request.

    ``x-cf-*`` headers are injected by ``entry.py`` from ``request.cf``
    (city/region/colo/asn/timezone are not available as plain headers) and are
    percent-encoded there; see :func:`_geo_header`. ``cf-ipcountry`` is
    Cloudflare's own header and stays as the fallback for country.
    """
    country = (
        (_geo_header(request, "x-cf-country") or request.headers.get("cf-ipcountry") or "")
        .strip()
        .upper()
    )
    asn = _geo_header(request, "x-cf-asn")
    return {
        "ip": client_ip(request),
        "country": None if country in _UNKNOWN_COUNTRIES else country[:2],
        "region": _geo_header(request, "x-cf-region"),
        "city": _geo_header(request, "x-cf-city"),
        "colo": (_geo_header(request, "x-cf-colo") or "").upper()[:3] or None,
        "asn": asn if asn and asn.isdigit() else None,
        "as_organization": _geo_header(request, "x-cf-as-organization"),
        "timezone": _geo_header(request, "x-cf-timezone"),
    }


async def _seconds_since_last_batch(
    db: Database, column: str, value: object, event_type: str | None = None
) -> int | None:
    """Age of the newest batch for ``column = value``, or ``None`` if none."""
    where = f"{column} = ?"
    params: list[object] = [value]
    if event_type is not None:
        where += " AND type = ?"
        params.append(event_type)
    row = await db.fetch_one(
        "SELECT strftime('%s', 'now') - strftime('%s', MAX(created_at)) AS age "
        f"FROM activity_events WHERE {where}",
        tuple(params),
    )
    age = row["age"] if row else None
    return None if age is None else max(0, int(age))


async def _page_leave_bypass_allowed(
    db: Database, column: str, value: object, window: int
) -> bool:
    """One page_leave may pass per throttle window, not unlimited many.

    The normal batch throttle would drop the unload event whenever a heartbeat
    or page_view landed seconds earlier. Keeping the duration is worth one
    extra batch per window; a client that keeps sending page_leave is stopped
    by this second check instead of writing forever.
    """
    age = await _seconds_since_last_batch(db, column, value, "page_leave")
    return age is None or age >= window


async def _insert_events(db: Database, rows: list[tuple]) -> None:
    for start in range(0, len(rows), _INSERT_CHUNK):
        chunk = rows[start : start + _INSERT_CHUNK]
        values = ", ".join(
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))" for _ in chunk
        )
        params = [value for row in chunk for value in row]
        await db.execute(
            f"INSERT INTO activity_events ({_INSERT_COLUMNS}) VALUES {values}",
            params,
        )


def _event_rows(payload, user_id: int | None, context: dict) -> list[tuple]:
    return [
        (
            user_id,
            event.type,
            event.path,
            event.ts,
            event.duration_ms,
            context["ip"],
            context["country"],
            context["region"],
            context["city"],
            context["colo"],
            context["asn"],
            context["as_organization"],
            context["timezone"],
        )
        for event in payload.events
    ]


@router.post("")
async def record_activity(
    payload: ActivityBatchIn,
    request: Request,
    user: dict = Depends(require_permission(ACTIVITY_WRITE_SELF)),
    db: Database = Depends(get_db),
) -> JSONResponse:
    """Store 1-50 client events for the current user.

    Batches are throttled to one per ``RATE_LIMIT_SECONDS`` per user. A batch
    containing ``page_leave`` gets one extra chance per window so an unload
    right after a heartbeat still carries its ``duration_ms``; repeated
    page_leave batches are then held to the same rate.
    """
    has_page_leave = any(event.type == "page_leave" for event in payload.events)
    age = await _seconds_since_last_batch(db, "user_id", user["id"])
    if (
        age is not None
        and age < RATE_LIMIT_SECONDS
        and (
            not has_page_leave
            or not await _page_leave_bypass_allowed(
                db, "user_id", user["id"], RATE_LIMIT_SECONDS
            )
        )
    ):
        raise ApiError(
            CODE_RATE_LIMITED,
            DETAIL_ACTIVITY_RATE_LIMITED,
            status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(RATE_LIMIT_SECONDS - age)},
        )

    rows = _event_rows(payload, user["id"], _network_context(request))
    await _insert_events(db, rows)

    # Cache "last active" on the user row: the daily retention purge deletes
    # activity_events rows, and MAX() keeps this value monotonic when batches race.
    await db.execute(
        "UPDATE users SET last_active_at = "
        "MAX(COALESCE(last_active_at, datetime('now')), datetime('now')) "
        "WHERE id = ?",
        (user["id"],),
    )
    return success({"accepted": len(rows)}, detail=DETAIL_ACTIVITY_RECORDED)


@router.post("/visitor")
async def record_visitor_activity(
    payload: AnonymousActivityBatchIn,
    request: Request,
    db: Database = Depends(get_db),
) -> JSONResponse:
    """Store 1-20 events for a visitor without an account.

    No authentication on purpose: this is what produces the only real
    "audience" data the site has. Everything that limits abuse happens here —
    public-path allow list, ip throttle, no heartbeats — and nothing is written
    for a request that fails any of them.
    """
    for event in payload.events:
        if not is_public_path(event.path):
            raise ApiError(
                CODE_INVALID_ACTIVITY_PATH,
                DETAIL_ACTIVITY_PATH_REJECTED,
                status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

    context = _network_context(request)
    ip = context["ip"]
    if ip is None:
        raise ApiError(
            CODE_INVALID_CLIENT_ADDRESS,
            DETAIL_ACTIVITY_ADDRESS_MISSING,
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

    has_page_leave = any(event.type == "page_leave" for event in payload.events)
    age = await _seconds_since_last_batch(db, "ip", ip)
    if (
        age is not None
        and age < VISITOR_RATE_LIMIT_SECONDS
        and (
            not has_page_leave
            or not await _page_leave_bypass_allowed(
                db, "ip", ip, VISITOR_RATE_LIMIT_SECONDS
            )
        )
    ):
        raise ApiError(
            CODE_RATE_LIMITED,
            DETAIL_ACTIVITY_VISITOR_LIMITED,
            status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(VISITOR_RATE_LIMIT_SECONDS - age)},
        )

    rows = _event_rows(payload, None, context)
    await _insert_events(db, rows)
    return success({"accepted": len(rows)}, detail=DETAIL_ACTIVITY_RECORDED)
