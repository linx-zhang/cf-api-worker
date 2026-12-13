"""账本存储层：按天分行、幂等重算、以及和参考实现的一致性。

关键断言仍然是「一致」：``load_summary``（按天分行路径）的结果必须和
``build_summary``（全量扫表的参考实现）**完全相等**。这条断言是整条改动
唯一能证明"新路径没算错"的证据——比逐字段看代码可靠。

``FakeCache`` 故意把 ``get_or_set`` 实现成"每次都重算"，这样每个用例都真的
走到日行重算，而不是被 60 秒缓存挡住；同时记录每个 key 的 timeout，用来断言
日行用的是"窗口 + 5 天"的过期时间（清理交给已有的过期清理任务）。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta, timezone

from api.app import app
from api.deps import get_db
from services.analytics import ANALYTICS_WINDOW_DAYS, build_summary
from services.analytics_ledger import (
    DAY_KEY_PREFIX,
    DAY_TTL_SECONDS,
    MARKER_KEY,
    PROFILES_KEY,
    beijing_today,
    day_key,
    load_summary,
    refresh_ledger,
    utc_bounds,
)
from services.analytics_merge import window_start


class FakeCache:
    """只实现账本用到的方法；``get_or_set`` 不缓存，逼出真实计算。"""

    def __init__(self):
        self.store: dict = {}
        self.ttl: dict = {}

    async def get(self, key, default=None):
        return self.store.get(key, default)

    async def set(self, key, value, timeout=300):
        self.store[key] = value
        self.ttl[key] = timeout

    async def get_prefix(self, prefix, default=None, limit=500):
        return {
            key[len(prefix):]: value
            for key, value in self.store.items()
            if key.startswith(prefix)
        }

    async def get_or_set(self, key, default, timeout=300):
        value = default() if callable(default) else default
        if hasattr(value, "__await__"):
            value = await value
        self.store[key] = value
        return value


def db_of(api):
    """复用 conftest 已经接好的那个 Database（指向内存 SQLite）。"""
    return app.dependency_overrides[get_db]()


BEIJING = timezone(timedelta(hours=8))


def stamp(minutes_ago: int) -> str:
    """按北京日历日生成测试时间，避开服务器时区与午夜边界。

    ``本站在分析里用北京时间切「今天」``。如果直接写成
    ``datetime.now(UTC) - minutes_ago``，在每天北京时间 00:00-00:30 跑测试时，
    「30 分钟前」会落到前一天，CI 在 UTC 16:00 左右触发就会误报 today=0。
    这里把参照点固定到目标日的北京时间中午，再按分钟回退，保证同一用例的
    "今天"事件始终落在同一个北京日历日，同时让 ``minutes_ago >= 24h`` 的
    事件稳定落到前一天。
    """
    today = date.fromisoformat(beijing_today())
    day = today - timedelta(days=minutes_ago // (24 * 60))
    remainder = minutes_ago % (24 * 60)
    anchor = datetime.combine(day, time(12, 0), tzinfo=BEIJING)
    moment = anchor - timedelta(minutes=remainder)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def add_event(
    api,
    *,
    kind: str = "page_view",
    user_id: int | None = None,
    ip: str | None = None,
    path: str = "/wiki",
    duration_ms: int | None = None,
    minutes_ago: int = 5,
    country: str | None = None,
    city: str | None = None,
):
    api.execute(
        "INSERT INTO activity_events "
        "(user_id, type, path, ts, duration_ms, ip, country, region, city, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
        (user_id, kind, path, 0, duration_ms, ip, country, city, stamp(minutes_ago)),
    )


def seed_mixed_activity(api, user_id: int | None = None) -> None:
    """今天两条 + 昨天一条 + 一条 page_leave，覆盖访客/登录/设备三种身份。"""
    who = user_id
    add_event(api, user_id=who, path="/wiki", minutes_ago=30)
    add_event(api, user_id=who, path="/blog", minutes_ago=25)
    add_event(api, ip="1.2.3.4", path="/wiki", minutes_ago=20, country="SG", city="Singapore")
    add_event(
        api,
        kind="page_leave",
        ip="1.2.3.4",
        path="/wiki",
        duration_ms=12000,
        minutes_ago=18,
    )
    add_event(api, ip="5.6.7.8", path="/space", minutes_ago=24 * 60 + 30)


def run(coro):
    """pytest 没有装异步插件，和 conftest 一样用 asyncio.run 驱动。"""
    return asyncio.run(coro)


def assert_matches_reference(api, days: int = 7) -> dict:
    """日行路径 vs 参考实现，逐字段相等。"""
    db = db_of(api)
    summary = run(load_summary(db, days, cache=FakeCache()))
    reference = run(build_summary(db, days))
    assert summary == reference
    return summary


def day_keys(cache: FakeCache) -> list[str]:
    return sorted(key for key in cache.store if key.startswith(DAY_KEY_PREFIX))


def max_id(api) -> int:
    row = api.conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS max_id FROM activity_events"
    ).fetchone()
    return int(row["max_id"])


def test_cold_start_matches_reference(api):
    user_id = api.seed_user("a@b.c", role="admin")
    seed_mixed_activity(api, user_id)
    summary = assert_matches_reference(api)
    assert summary["today"]["page_views"] >= 3
    assert len(summary["series"]) >= 1


def test_day_rows_are_one_per_day_and_expire_with_the_window(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))  # 日行只由 cron 物化

    keys = day_keys(cache)
    assert keys, "第一轮折叠应该写出至少一行日数据"
    # 一天一行，且每行都以日期结尾
    assert all(key.rsplit(":", 1)[1].count("-") == 2 for key in keys)
    # 过期时间 = 窗口 + 5 天：清理交给已有的「删过期缓存」任务，不再写专用 SQL
    assert all(cache.ttl[key] == DAY_TTL_SECONDS for key in keys)
    assert DAY_TTL_SECONDS > ANALYTICS_WINDOW_DAYS * 24 * 3600


def test_read_never_writes_a_day_row(api):
    """读路径只折内存：查一次不物化任何日行、也不推进 marker。"""
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)

    run(load_summary(db, 7, cache=cache))
    assert day_keys(cache) == []
    assert MARKER_KEY not in cache.store

    # cron 物化之后，新事件也只进内存：日行和 marker 都不动
    run(refresh_ledger(db, cache=cache))
    before_days = {key: dict(value) for key, value in cache.store.items()
                   if key.startswith(DAY_KEY_PREFIX)}
    before_marker = dict(cache.store[MARKER_KEY])
    add_event(api, ip="3.3.3.3", path="/wiki", minutes_ago=2)

    summary = run(load_summary(db, 7, cache=cache))
    assert summary == run(build_summary(db, 7))
    assert cache.store[MARKER_KEY] == before_marker
    for key, row in before_days.items():
        assert cache.store[key] == row


def test_tail_fold_matches_reference(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))
    # 物化之后新来三条：一次读取就应该把它们算进当天
    add_event(api, user_id=user_id, path="/tools", minutes_ago=10)
    add_event(api, ip="1.2.3.4", path="/tools", minutes_ago=8)
    add_event(api, ip="9.9.9.9", path="/", minutes_ago=6)

    summary = run(load_summary(db, 7, cache=cache))
    assert summary == run(build_summary(db, 7))


def test_row_ahead_of_the_marker_is_not_counted_twice(api):
    """cron 写完日行、没写 markar 就中断：那天不能把尾巴再折一遍。"""
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))
    stale_marker = dict(cache.store[MARKER_KEY])

    add_event(api, ip="6.6.6.6", path="/blog", minutes_ago=3)
    run(refresh_ledger(db, cache=cache))  # 日行前进到新 max_id
    cache.store[MARKER_KEY] = stale_marker  # 模拟 marker 落盘失败

    summary = run(load_summary(db, 7, cache=cache))
    assert summary == run(build_summary(db, 7))


def test_persisted_days_then_tail_matches_reference(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))

    add_event(api, ip="4.4.4.4", path="/blog", minutes_ago=4)
    summary = run(load_summary(db, 30, cache=cache))
    assert summary == run(build_summary(db, 30))


def test_recomputing_a_day_is_idempotent(api):
    """重复重算同一天不能翻倍：cron 每小时都会重算被触及的天。"""
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))
    first = run(load_summary(db, 7, cache=cache))
    # 再折一次（同样的行、同样的那天），数字不能变
    run(refresh_ledger(db, cache=cache))
    second = run(load_summary(db, 7, cache=cache))
    assert second == first
    assert second == run(build_summary(db, 7))


def test_marker_advances_only_on_write(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))
    assert cache.store[MARKER_KEY]["max_id"] == max_id(api)

    # 没有新事件：再读一次不该动 marker，也不该重写日行
    before = dict(cache.store)
    run(load_summary(db, 7, cache=cache))
    assert cache.store[MARKER_KEY] == before[MARKER_KEY]


def test_burst_across_days_still_matches_reference(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))
    # 500 多行、跨三天：明细被 cap 时折线和总数仍要正确
    for index in range(520):
        add_event(
            api,
            ip=f"10.0.{index // 250}.{index % 250}",
            path="/wiki" if index % 2 else "/blog",
            minutes_ago=3 + (index % 3) * 24 * 60,
        )

    summary = run(load_summary(db, 30, cache=cache))
    assert summary == run(build_summary(db, 30))

    # 下一次 cron 才把这些行写进日行；marker 记着"哪些天应该有行"
    run(refresh_ledger(db, cache=cache))
    marker = cache.store[MARKER_KEY]
    assert marker["max_id"] == max_id(api)
    assert sorted(marker["days"]) == [
        key[len(DAY_KEY_PREFIX):] for key in day_keys(cache)
    ]


def test_missing_day_row_is_rebuilt_on_read(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)
    run(refresh_ledger(db, cache=cache))
    gone = day_keys(cache)[-1]
    del cache.store[gone]

    summary = run(load_summary(db, 7, cache=cache))
    assert summary == run(build_summary(db, 7))
    assert gone in cache.store


def test_refresh_reports_what_it_folded(api):
    user_id = api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    seed_mixed_activity(api, user_id)

    first = run(refresh_ledger(db, cache=cache))
    assert first["rebuilt"] is True  # 冷启动：marker 不存在
    assert first["cursor"] == max_id(api)
    assert first["days"] == 1 or first["days"] == 2

    add_event(api, ip="2.2.2.2", path="/wiki", minutes_ago=1)
    second = run(refresh_ledger(db, cache=cache))
    assert second["rebuilt"] is False
    assert second["folded"] == 1  # 只有「今天」被重算
    assert second["cursor"] == max_id(api)


def test_profiles_row_is_capped_and_kept_out_of_day_rows(api):
    api.seed_user("a@b.c", role="admin")
    db = db_of(api)
    cache = FakeCache()
    for index in range(5):
        add_event(api, ip=f"1.1.1.{index}", path="/wiki", minutes_ago=5 + index)

    run(refresh_ledger(db, cache=cache))
    profiles = cache.store[PROFILES_KEY]
    assert set(profiles) == {f"ip:1.1.1.{index}" for index in range(5)}
    # 档案不重复进日行（否则 30 天窗口会存 30 份城市/国家）
    for row in run(cache.get_prefix(DAY_KEY_PREFIX)).values():
        assert "user_email" not in (row.get("cells") or {}).get("ip:1.1.1.0", {})


def test_empty_site_reports_zeros_not_an_error(api):
    db = db_of(api)
    summary = run(load_summary(db, 7, cache=FakeCache()))
    assert summary["series"] == []
    assert summary["actors"] == []
    assert summary["has_next"] is False
    assert summary["today"] == {
        "new_users": 0,
        "active_users": 0,
        "anonymous_visitors": 0,
        "page_views": 0,
    }


def test_new_users_today_counts_only_today(api):
    api.seed_user("today@b.c")
    db = db_of(api)
    summary = run(load_summary(db, 7, cache=FakeCache()))
    assert summary["today"]["new_users"] == 1


def test_window_boundary_drops_old_days_from_the_series(api):
    user_id = api.seed_user("a@b.c", role="admin")
    add_event(api, user_id=user_id, path="/wiki", minutes_ago=1)
    # 31 天前：超出保留窗口，两个实现都不该看见
    api.execute(
        "INSERT INTO activity_events (user_id, type, path, ts, created_at) "
        "VALUES (?, 'page_view', '/wiki', 0, datetime('now', '-31 days'))",
        (user_id,),
    )
    db = db_of(api)
    cache = FakeCache()
    summary = run(load_summary(db, 30, cache=cache))
    assert summary == run(build_summary(db, 30))
    assert len(summary["series"]) == 1
    # 窗口外的天不写日行：它反正也快被 retention 删掉了
    run(refresh_ledger(db, cache=cache))
    assert day_keys(cache) == [day_key(beijing_today())]


def test_event_before_the_first_bucket_is_invisible_to_both(api):
    """窗口按「展示日」算，不是滚动 30×24h：边界前一天的事件两边都不该看见。

    这是回归用例——旧的滚动截断会把 (today-29) 那天之前最多 24 小时的事件
    算进参考实现，而账本按天裁剪，两者会在边界上分叉。
    """
    api.seed_user("a@b.c", role="admin")
    first_day = window_start(beijing_today(), ANALYTICS_WINDOW_DAYS)
    day_before = (date.fromisoformat(first_day) - timedelta(days=1)).isoformat()
    # 边界前一天中午（北京）= 当天 04:00 UTC，早于 first_day 00:00 北京
    api.execute(
        "INSERT INTO activity_events (ip, type, path, ts, created_at) "
        "VALUES ('8.8.8.8', 'page_view', '/wiki', 0, ?)",
        (f"{day_before} 04:00:00",),
    )
    db = db_of(api)
    summary = run(load_summary(db, ANALYTICS_WINDOW_DAYS, cache=FakeCache()))
    assert summary == run(build_summary(db, ANALYTICS_WINDOW_DAYS))
    assert summary["series"] == []
    assert summary["actors"] == []


def test_narrow_window_reports_its_own_actor_totals(api):
    """7 天视图的访客明细必须只算 7 天，不能把 30 天账本的累计报出来。"""
    user_id = api.seed_user("a@b.c", role="admin")
    add_event(api, user_id=user_id, path="/wiki", minutes_ago=1)
    # 十天前的一次访问：在 30 天窗口内，但不该进 7 天窗口
    api.execute(
        "INSERT INTO activity_events (user_id, type, path, ts, created_at) "
        "VALUES (?, 'page_view', '/old', 0, datetime('now', '-10 days'))",
        (user_id,),
    )
    db = db_of(api)
    cache = FakeCache()
    wide = run(load_summary(db, 30, cache=cache))
    narrow = run(load_summary(db, 7, cache=cache))
    assert wide == run(build_summary(db, 30))
    assert narrow == run(build_summary(db, 7))
    wide_actor = next(a for a in wide["actors"] if a["key"] == f"u:{user_id}")
    narrow_actor = next(a for a in narrow["actors"] if a["key"] == f"u:{user_id}")
    assert wide_actor["page_views"] == narrow_actor["page_views"] + 1
    assert [p["path"] for p in narrow_actor["paths"]] == ["/wiki"]


def test_utc_bounds_cover_exactly_one_beijing_day():
    start, end = utc_bounds("2026-12-13")
    # 北京 12-13 00:00 == UTC 12-12 16:00
    assert start == "2026-12-12 16:00:00"
    assert end == "2026-12-13 16:00:00"


def test_beijing_today_shifts_by_eight_hours():
    # 2026-11-19 17:30 UTC == 2026-11-20 01:30 北京：跨日了
    moment = datetime(2026, 11, 19, 17, 30, tzinfo=UTC)
    assert beijing_today(moment) == "2026-11-20"