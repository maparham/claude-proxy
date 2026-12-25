"""Pass capacity in points of the Anthropic week (2026-11-04 spec).

A pass takes share × days ÷ 7 points of each week it covers (its piece). The gateway sells only what Anthropic reports
as unused this week and no running or queued pass has reserved, less a margin (the room); later weeks, which have no
usage yet, are capped by their promised pieces. The 5-hour bucket keeps a per-moment ceiling (tickets.check_capacity).
The helpers used by per-pass enforcement (_capacity, _pass_cap, _legacy_debt, _week_use, _weighted_since) live here so that
limits and the selling rule measure a pass the same way; limits imports them back.
"""
from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass

from . import db, quota, tickets, usage
from .config import Config
from .forwarder import COUNT_TOKENS_PATH

DAY = 86400
WEEK = 7 * DAY


def _capacity(att, now) -> float:
    """The points of a bucket available to the gateway (2026-10-18 spec): 100 less what it can't pin on its users,
    until the window resets. Every share limit is a share of this, not of the whole account."""
    if att["unattributed"] is None or (att["resets_at"] and att["resets_at"] <= now):
        return 100.0
    return min(100.0, max(0.0, 100.0 - att["unattributed"]))


def _weighted_since(conn, cfg, user_id, since, now, ticket_id: int | None = None, pass_key_id: int | None = None) -> float:
    """The user's weighted Anthropic tokens that ended in (since, now], weighed as quota.observed_rate weighs them;
    with `ticket_id`, only those that pass served; with `pass_key_id`, only that key's (a chatbot's share of its pass)."""
    span = ("user_id=? AND provider='anthropic' AND rejected_by IS NULL AND path!=? AND api_key_id IS NULL "
            "AND ended_at>? AND ended_at<=?")
    params = (user_id, COUNT_TOKENS_PATH, since, now)
    if ticket_id is not None:
        span, params = span + " AND ticket_id=?", (*params, ticket_id)
    if pass_key_id is not None:
        span, params = span + " AND pass_key_id=?", (*params, pass_key_id)
    models = [m for (m,) in conn.execute(f"SELECT DISTINCT model FROM requests WHERE {span}", params)]
    w, args = quota.weighted_sql(cfg.pricing, models)
    return float(conn.execute(f"SELECT COALESCE(SUM({w}), 0) FROM requests WHERE {span}", (*args, *params)).fetchone()[0])


def _pass_cap(conn, t, start, end, now) -> float:
    """The weekly points one pass gives between `start` and `end` (both inside one Anthropic week), before capacity
    scaling: its share × the days of the span it covers ÷ 7, plus its active bonus pieces. A span already over
    (`end` <= now) counts every bonus that ran in it: those pieces were there to use while it ran."""
    cap = t["share_pct"] * max(0.0, min(end, t["effective_end"]) - max(start, t["starts_at"])) / DAY / 7
    bonuses = tickets.active_bonuses(conn, t["id"], now) if end > now else [dict(r) for r in conn.execute(
        "SELECT * FROM ticket_bonuses WHERE ticket_id=? AND cancelled_at IS NULL AND share_pct>0 AND starts_at<? AND ends_at>?",
        (t["id"], end, start))]
    for b in bonuses:
        cap += b["share_pct"] * max(0.0, min(end, b["ends_at"]) - max(start, b["starts_at"])) / DAY / 7
    return cap


def _legacy_debt(conn, cfg, t, week_start, capacity, now) -> float:
    """What the pass borrowed from the week starting at `week_start` in the week before (2026-10-30 spec, §3), in
    points: measured as it was recorded then (pass_borrows), so the reset's new capacity and rate don't move it. A
    day pass is the only one that borrows, and it has no third part, so nothing ever carries further."""
    if t["starts_at"] >= week_start - quota.RESET_TOLERANCE_S:
        return 0.0
    row = conn.execute("SELECT week_end, own_pts, rate FROM pass_borrows WHERE ticket_id=? AND ABS(week_end - ?)<=? "
                       "ORDER BY ABS(week_end - ?) LIMIT 1", (t["id"], week_start, quota.RESET_TOLERANCE_S, week_start)).fetchone()
    if row is None:
        return 0.0
    used = _weighted_since(conn, cfg, t["user_id"], max(week_start - 7 * DAY, t["starts_at"]), row["week_end"], t["id"]) / row["rate"]
    return max(0.0, used - row["own_pts"])


def pass_total(conn, t) -> float:
    """A pass's whole allowance in pass points (2026-12-25 one-allowance spec): its share × the days it runs ÷ 7, plus
    every non-cancelled share bonus's share × its days ÷ 7. Unscaled, so capacity changes never move it."""
    total = t["share_pct"] * max(0.0, t["effective_end"] - t["starts_at"]) / DAY / 7
    for share, s, e in conn.execute("SELECT share_pct, starts_at, ends_at FROM ticket_bonuses WHERE ticket_id=? AND "
                                    "cancelled_at IS NULL AND share_pct>0", (t["id"],)):
        total += share * max(0.0, e - s) / DAY / 7
    return total


def write_week_use(conn, t_id: int, week_end: float, rate: float | None, capacity_: float, now: float) -> None:
    """Record the rate and capacity a pass's week is measured at. One row per week however Anthropic's reported reset
    time wavers: the row within quota.RESET_TOLERANCE_S of `week_end` is that week's, as pass_borrows was written."""
    row = conn.execute("SELECT week_end FROM pass_week_use WHERE ticket_id=? AND ABS(week_end - ?)<=? "
                       "ORDER BY ABS(week_end - ?) LIMIT 1", (t_id, week_end, quota.RESET_TOLERANCE_S, week_end)).fetchone()
    conn.execute("INSERT INTO pass_week_use(ticket_id, week_end, rate, capacity, updated_at) VALUES(?,?,?,?,?) "
                 "ON CONFLICT(ticket_id, week_end) DO UPDATE SET rate=excluded.rate, capacity=excluded.capacity, "
                 "updated_at=excluded.updated_at", (t_id, row[0] if row else week_end, rate, capacity_, now))


# pass_left's use of the weeks before `week_start`, per pass. A week that is over never changes, so this is keyed on what
# can change it: the pass's rows (count, newest write), its latest move and its seed. Cleared by clear_left_memo().
_left_memo: dict[tuple, float] = {}
LEFT_MEMO_MAX = 10000


def clear_left_memo() -> None:
    _left_memo.clear()


def pass_left(conn, cfg, t, week_start: float, now: float) -> float:
    """The pass points left of the pass's total at `week_start` (2026-12-25 one-allowance spec), at least 0: its total less
    what it used before, its seeded legacy (unless a later move froze it in used_before) and what it had used before
    its latest move. No 7-day grid: every week row of the pass but the current week's measures from the row before it
    (or its floor), at the rate and capacity recorded for that week, so a reset Anthropic moves by hours, later or
    earlier, neither drops nor double counts anything. Use no row covers up to `week_start` (a week served before
    deploy, then idle) counts at the last row's rate and capacity, else today's. The move carry never adds here."""
    # `t` is a dict (tickets.get / TICKET_COLS rows): legacy_* are read with t.get, absent before the migration.
    move = conn.execute("SELECT MAX(id) FROM ticket_moves WHERE ticket_id=?", (t["id"],)).fetchone()[0]
    # Keyed on the rows it counts only: the current week's row, rewritten on every request served, never busts it.
    bound = week_start + WEEK - quota.RESET_TOLERANCE_S
    rows_n, rows_upd = conn.execute("SELECT COUNT(*), MAX(updated_at) FROM pass_week_use WHERE ticket_id=? AND week_end<?",
                                    (t["id"], bound)).fetchone()
    legacy_pts, legacy_since = t.get("legacy_pts"), t.get("legacy_since")
    key = (id(conn), t["id"], week_start, rows_n, rows_upd, move, legacy_pts, legacy_since, t["starts_at"], t["user_id"])
    used = _left_memo.get(key)
    if used is None:
        m = conn.execute("SELECT moved_at, used_before FROM ticket_moves WHERE ticket_id=? AND used_before IS NOT NULL "
                         "ORDER BY moved_at DESC, id DESC LIMIT 1", (t["id"],)).fetchone()
        floor = max(t["starts_at"], legacy_since or 0, m[0] if m else 0)
        # A move after the seed froze the legacy in its used_before (in the new account's points): counted there only.
        legacy = 0.0 if m and legacy_since is not None and m[0] >= legacy_since else (legacy_pts or 0.0)
        used = legacy + (m[1] if m else 0.0)
        def span(start, end, rate, cap) -> float:
            if cap <= 0:
                return 0.0
            if rate:
                pts = _weighted_since(conn, cfg, t["user_id"], start, end, t["id"]) / rate
            else:
                pts = quota.attributed_since(conn, cfg.pricing, "7d", t["user_id"], start, end, t["id"], account=t["account"])
            return pts * 100 / cap

        prev, last = floor, None
        for week_end, rate, cap in conn.execute(
                "SELECT week_end, rate, capacity FROM pass_week_use WHERE ticket_id=? AND week_end>? AND week_end<? "
                "ORDER BY week_end", (t["id"], floor, bound)).fetchall():
            used += span(prev, week_end, rate, cap)
            prev, last = week_end, (rate, cap)
        if week_start - prev > quota.RESET_TOLERANCE_S:
            # A week it used but no row records (served before deploy, then idle until the reset): its use up to this
            # week's start counts at the latest rate and capacity known, the last row's, else today's.
            if last is None:
                last = (quota.observed_rate(conn, cfg.pricing, "7d", now, account=t["account"]),
                        _capacity(_att(conn, cfg, now, t["account"]), now))
            used += span(prev, week_start, *last)
            prev = week_start
        if prev <= now - quota.RESET_TOLERANCE_S:   # the last span is closed; an open one can still grow
            if len(_left_memo) >= LEFT_MEMO_MAX:
                _left_memo.clear()
            _left_memo[key] = used
    return max(0.0, pass_total(conn, t) - used)


def move_add_back(conn, t, piece_start: float, c7: float) -> float:
    """c7 (account points) when the pass's latest move recorded its use before (used_before) and falls inside the
    current piece: pass_left counts that use through used_before, and the use this week counts it again as the carry,
    so the left adds it back. A move before the one-allowance change (used_before NULL) adds nothing, as before."""
    m = conn.execute("SELECT moved_at, used_before FROM ticket_moves WHERE ticket_id=? ORDER BY moved_at DESC, id DESC LIMIT 1",
                     (t["id"],)).fetchone()
    return c7 if m is not None and m[1] is not None and m[0] > piece_start else 0.0


ONE_ALLOWANCE_KEY = "one_allowance_since"


def seed_legacy(conn, cfg, now: float) -> int:
    """At start: count the weeks over before this change as the old rule did (2026-12-25 one-allowance spec), so what a
    pass left unused in them stays gone. One-shot: the first run records the deploy time (settings one_allowance_since)
    and only passes started before it are ever seeded, so a pass sold after deploy keeps all its weeks whenever the
    gateway restarts. Each such pass, running or queued and started before its account's week at deploy, gets
    legacy_since = that week's start (projected back in 7-day steps on a later start) and legacy_pts = its pieces before it, plus what it borrowed from the current
    week in the last (pass_borrows, in pass points). A pass skipped because its account's week is unknown is retried on
    later starts. Idempotent; fresh databases seed nothing. Returns the passes seeded."""
    conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (ONE_ALLOWANCE_KEY, str(int(now))))
    since_deploy = int(conn.execute("SELECT value FROM settings WHERE key=?", (ONE_ALLOWANCE_KEY,)).fetchone()[0])
    rows = [dict(r) for r in conn.execute(
        f"SELECT {tickets.TICKET_COLS} FROM tickets t WHERE t.cancelled_at IS NULL AND t.legacy_since IS NULL "
        f"AND t.starts_at < ? AND {db.TICKET_EFFECTIVE_END} > ?", (since_deploy, now))]
    weeks: dict[str, tuple[float, float] | None] = {}
    n = 0
    for t in rows:
        if t["account"] not in weeks:
            weeks[t["account"]] = tickets.week_bounds(conn, cfg, now, account=t["account"])
        week = weeks[t["account"]]
        if week is None:
            continue
        since = week[0]
        while since > since_deploy:   # the week the change went live in, projected back from a later start
            since -= WEEK
        if t["starts_at"] >= since:
            continue
        pts, ws = 0.0, since - WEEK
        while ws + WEEK > t["starts_at"]:
            pts += _pass_cap(conn, t, ws, ws + WEEK, now)
            ws -= WEEK
        scale = _capacity(_att(conn, cfg, now, t["account"]), now)
        if scale > 0:   # at today's capacity: pass_borrows recorded no capacity
            pts += _legacy_debt(conn, cfg, t, since, 100.0, now) * 100 / scale
        conn.execute("UPDATE tickets SET legacy_since=?, legacy_pts=? WHERE id=? AND legacy_since IS NULL", (since, pts, t["id"]))
        n += 1
    return n


def _week_use(conn, cfg, ticket_ids, since, now, rate: float | None = None) -> dict[int, float]:
    """Each pass's weighted Anthropic tokens that ended in (since, now], in one query, weighed as _weighted_since weighs them.
    A pass moved to this account inside the span counts only what ended after its latest move, and with `rate` (this
    account's) what it used before the move comes on top as tokens (its carry), as limits._ticket_7d measures it."""
    if not ticket_ids:
        return {}
    moves = _carries(conn, ticket_ids, since, now)
    span = (f"ticket_id IN ({','.join('?' * len(ticket_ids))}) AND provider='anthropic' AND rejected_by IS NULL AND path!=? "
            "AND api_key_id IS NULL AND ended_at>? AND ended_at<=?")
    params = (*ticket_ids, COUNT_TOKENS_PATH, since, now)
    models = [m for (m,) in conn.execute(f"SELECT DISTINCT model FROM requests WHERE {span}", params)]
    w, args = quota.weighted_sql(cfg.pricing, models)
    after = ("ended_at > COALESCE((SELECT MAX(m.moved_at) FROM ticket_moves m WHERE m.ticket_id=requests.ticket_id "
             "AND m.moved_at>? AND m.moved_at<=?), ?)")
    out = {r[0]: float(r[1]) for r in conn.execute(f"SELECT ticket_id, COALESCE(SUM({w}), 0) FROM requests WHERE {span} "
                                                   f"AND {after} GROUP BY ticket_id", (*args, *params, since, now, since))}
    if rate:
        for tid, (c7, _, _) in moves.items():
            out[tid] = out.get(tid, 0.0) + c7 * rate
    return out


def _carries(conn, ticket_ids, since, now=None) -> dict[int, tuple[float, float, float]]:
    """Per pass moved after `since` (and at or before `now`), its latest move's (carry_7d_pts, carry_5h_pts, moved_at):
    what it had used of the window it was moved in, in its new account's points (tickets.move)."""
    ids = tuple(ticket_ids)
    if not ids:
        return {}
    out: dict[int, tuple[float, float, float]] = {}
    for r in conn.execute(f"SELECT ticket_id, carry_7d_pts, carry_5h_pts, moved_at FROM ticket_moves WHERE ticket_id IN "
                          f"({','.join('?' * len(ids))}) AND moved_at>? AND moved_at<=? ORDER BY moved_at, id",
                          (*ids, since, float("inf") if now is None else now)):
        out[r[0]] = (float(r[1]), float(r[2]), float(r[3]))   # the latest wins
    return out


def _attributed(att: dict, carries: dict, ticket_id: int) -> float:
    """A pass's points of the window by attribution, without a rate: what this account's reports pin on it, plus what it
    used before it was moved here."""
    return att["ticket_shares"].get(ticket_id, 0.0) + carries.get(ticket_id, (0.0, 0.0, 0.0))[0]


# Requests carry the pass that served them as they are recorded since the 2026-10-28 migration (c909c73, live by
# 16:42 UTC). Its backfill of older requests is not exact: it skipped cancelled passes and deleted users, and gave
# requests of passes running side by side to the earliest. Token counts trust only passes started after it.
TAGGED_SINCE = 1793205720


def pass_tokens(conn, cfg, tickets_, now: float) -> dict[int, dict | None]:
    """The tokens each pass served over its whole life, weighted and raw, for the dashboard's pass cards and the
    admin's Tickets table: the Anthropic requests it served through the login (third-party and API-key requests are
    not served by a pass), refused ones and count_tokens left out. None for a pass whose history may be incomplete,
    as a partial count would mislead: one started before TAGGED_SINCE, or before the retention cutoff."""
    tickets_ = list(tickets_)
    if not tickets_:
        return {}
    since = TAGGED_SINCE if cfg.keep_usage else max(TAGGED_SINCE, now - cfg.retention_days * DAY)
    ids = tuple(t["id"] for t in tickets_)
    span = f"ticket_id IN ({','.join('?' * len(ids))}) AND rejected_by IS NULL AND path!=?"
    params = (*ids, COUNT_TOKENS_PATH)
    models = [m for (m,) in conn.execute(f"SELECT DISTINCT model FROM requests WHERE {span}", params)]
    w, args = quota.weighted_sql(cfg.pricing, models)
    sums = {r[0]: {"weighted": float(r[1]), "raw": int(r[2])} for r in conn.execute(
        f"SELECT ticket_id, COALESCE(SUM({w}), 0), COALESCE(SUM({usage.raw_tokens_sql()}), 0) FROM requests "
        f"WHERE {span} GROUP BY ticket_id", (*args, *params))}
    return {t["id"]: sums.get(t["id"], {"weighted": 0.0, "raw": 0}) if t["starts_at"] >= since else None for t in tickets_}


def fresh(att: dict, now: float) -> bool:
    """Anthropic's weekly report is usable for selling: a snapshot younger than stale_after_s (att["stale"] is False)
    whose window has not reset yet (spec §1, Fresh)."""
    return att["utilization_pct"] is not None and not att["stale"] and bool(att["resets_at"]) and att["resets_at"] > now


def pieces(week: tuple[float, float], share: float, starts_at: float, ends_at: float) -> dict[float, float]:
    """The unscaled points `share` over [starts_at, ends_at) takes from each Anthropic week, keyed by week start.
    Weeks project from `week` in 7-day steps, so every caller keys the same week with the same number."""
    ws = week[0]
    start = ws + math.floor((starts_at - ws) / WEEK) * WEEK
    out: dict[float, float] = {}
    while start < ends_at:
        overlap = max(0.0, min(start + WEEK, ends_at) - max(start, starts_at))
        if overlap > 0:
            out[start] = out.get(start, 0.0) + share * overlap / DAY / 7
        start += WEEK
    return out


SOLD_END = "t.ends_at + 86400 * COALESCE((SELECT SUM(b.extra_days) FROM ticket_bonuses b WHERE b.ticket_id=t.id AND b.cancelled_at IS NULL), 0)"


def _sold_rows(conn: sqlite3.Connection, account: str, since: float) -> list[tuple[float, float, float]]:
    """(share, starts_at, sold end) of every non-cancelled pass and share bonus of the account still selling time after
    `since`. A pass's sold end is ends_at plus its bonus days: used_up_at never shrinks it (spec §1, Sold period)."""
    rows = [(r[0], r[1], r[2]) for r in conn.execute(
        f"SELECT t.share_pct, t.starts_at, {SOLD_END} FROM tickets t WHERE t.account=? AND t.cancelled_at IS NULL "
        f"AND {SOLD_END} > ?", (account, since))]
    rows += [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT b.share_pct, b.starts_at, b.ends_at FROM ticket_bonuses b JOIN tickets t ON t.id=b.ticket_id "
        "WHERE t.account=? AND t.cancelled_at IS NULL AND b.cancelled_at IS NULL AND b.share_pct>0 AND b.ends_at>?",
        (account, since))]
    return rows


def sold_by_week(conn: sqlite3.Connection, account: str, week: tuple[float, float]) -> dict[float, float]:
    """Σ unscaled pieces over sold periods per week, from the current week on (spec §2 check 2, §6). No exclude: what
    a replaced pass was sold for in the weeks ahead stays sold there."""
    out: dict[float, float] = {}
    for share, s, e in _sold_rows(conn, account, week[0]):
        for w, p in pieces(week, share, max(s, week[0]), e).items():
            out[w] = out.get(w, 0.0) + p
    return out


def _ids(exclude) -> tuple[int, ...]:
    return () if exclude is None else (exclude,) if isinstance(exclude, int) else tuple(exclude)


def reserved(conn: sqlite3.Connection, cfg: Config, account: str, week: tuple[float, float], att: dict,
         rate: float | None, scale: float, now: float, exclude=()) -> float:
    """What running and queued passes may still draw from the current week (spec §1): per pass, its piece over
    the week (every overlapping share bonus counted) scaled to the gateway's capacity, at most what is left of its
    total (_own), less its use this week. Use is weighted tokens at the observed rate, or the pass's attributed points without a rate. Ended passes,
    used up or not, reserve nothing."""
    week_start, week_end = week
    ex = _ids(exclude)
    others = [dict(r) for r in conn.execute(
        f"SELECT {tickets.TICKET_COLS} FROM tickets t WHERE t.account=? AND t.cancelled_at IS NULL "
        f"AND t.starts_at<? AND {db.TICKET_EFFECTIVE_END}>?", (account, week_end, now)) if r["id"] not in ex]
    if not others:
        return 0.0
    ids = [p["id"] for p in others]
    uses = _week_use(conn, cfg, ids, week_start, now, rate) if rate else {}
    carries = {} if rate else _carries(conn, ids, week_start, now)
    bonuses = _bonuses(conn, ids)
    total = 0.0
    for p in others:
        own = _own(conn, cfg, p, bonuses.get(p["id"], []), week, scale, now)
        use = uses.get(p["id"], 0.0) / rate if rate else _attributed(att, carries, p["id"])
        total += max(0.0, own - use)
    return total


def _bonuses(conn, ids) -> dict[int, list]:
    out: dict[int, list] = {}
    for b in conn.execute(f"SELECT ticket_id, share_pct, starts_at, ends_at FROM ticket_bonuses WHERE ticket_id IN "
                          f"({','.join('?' * len(ids))}) AND cancelled_at IS NULL AND share_pct>0", ids):
        out.setdefault(b["ticket_id"], []).append(b)
    return out


def _own(conn, cfg, p, bonuses, week, scale, now) -> float:
    """A pass's points of the current week: its piece over the week (share bonuses not yet over counted: an ended
    one's piece is gone, as _pass_cap has it) scaled to the gateway's capacity, at most what is left of its total
    (pass_left, scaled, plus a move's carry as limits._ticket_7d adds it back), so reserved() holds own - use exactly."""
    span = lambda s, e: max(0.0, min(week[1], e) - max(week[0], s)) / DAY / 7   # noqa: E731
    part = p["share_pct"] * span(p["starts_at"], p["effective_end"])
    part += sum(b["share_pct"] * span(b["starts_at"], b["ends_at"]) for b in bonuses if b["ends_at"] > now)
    piece_start = max(week[0], p["starts_at"])
    c7 = _carries(conn, [p["id"]], piece_start).get(p["id"], (0.0, 0.0, 0.0))[0]
    left = pass_left(conn, cfg, p, week[0], now) * scale / 100 + move_add_back(conn, p, piece_start, c7)
    return min(part * scale / 100, left)


def week_use(conn: sqlite3.Connection, cfg: Config, account: str, now: float) -> dict:
    """The admin's view of this week's points (passes tab): who used them, as Anthropic's figure splits by attribution
    (passes, each user's use off a pass, use outside the gateway), and per pass overlapping the week its points of it,
    what it used and what it may still draw (reserved()'s terms). Empty without a known week."""
    week = tickets.week_bounds(conn, cfg, now, account=account)
    if week is None:
        return {"by": None, "passes": {}}
    att = _att(conn, cfg, now, account)
    rate = quota.observed_rate(conn, cfg.pricing, "7d", now, account=account)
    scale = _capacity(att, now)
    rows = [dict(r) for r in conn.execute(
        f"SELECT {tickets.TICKET_COLS} FROM tickets t WHERE t.account=? AND t.cancelled_at IS NULL "
        f"AND t.starts_at<? AND {db.TICKET_EFFECTIVE_END}>?", (account, week[1], week[0]))]
    ids = [p["id"] for p in rows]
    bonuses = _bonuses(conn, ids) if ids else {}
    uses = _week_use(conn, cfg, ids, week[0], now, rate) if rate and ids else {}
    carries = {} if rate else _carries(conn, ids, week[0], now)
    ts = att["ticket_shares"]
    passes = {}
    for p in rows:
        own = _own(conn, cfg, p, bonuses.get(p["id"], []), week, scale, now)
        use = uses.get(p["id"], 0.0) / rate if rate else _attributed(att, carries, p["id"])
        passes[p["id"]] = {"sold": own, "used": ts.get(p["id"], 0.0),
                           "reserved": max(0.0, own - use) if p["effective_end"] > now else 0.0}
    if att["utilization_pct"] is None:
        return {"by": None, "passes": passes}
    on_pass: dict[int, float] = {}
    for tid, pts in ts.items():
        uid = next((p["user_id"] for p in rows if p["id"] == tid), None)
        if uid is None:
            row = conn.execute("SELECT user_id FROM tickets WHERE id=?", (tid,)).fetchone()
            uid = row[0] if row else None
        on_pass[uid] = on_pass.get(uid, 0.0) + pts
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM users")}
    off = [{"name": names.get(uid, "?"), "pts": v - on_pass.get(uid, 0.0)} for uid, v in att["shares"].items()]
    return {"by": {"passes": sum(ts.values()), "outside": att["unattributed"] or 0.0,
                   "users": sorted([u for u in off if u["pts"] >= 0.05], key=lambda u: -u["pts"])},
            "passes": passes}


def room(conn: sqlite3.Connection, cfg: Config, account: str, week, att: dict, rate: float | None, scale: float,
         now: float, ceiling: float, margin: float, exclude=()) -> float:
    """ceiling − U − Σ reserved − margin (spec §1, Free room), not floored: negative means the week is over-committed."""
    return ceiling - att["utilization_pct"] - reserved(conn, cfg, account, week, att, rate, scale, now, exclude) - margin


SUB_END_SLACK_S = 60   # a pass ending at the weekly reset, as the next snapshot moves it by a few seconds, still fits
NO_REPORT = "No fresh usage report from Anthropic; try again in a few minutes."


def _day(t: float) -> str:
    return time.strftime("%d.%m", time.gmtime(t))


@dataclass
class Context:
    """One look at the account for judging hypothetical passes (preview, sold-out flags, price lists)."""
    week: tuple[float, float] | None
    fresh: bool
    scale: float
    used: float | None
    reserved: float
    room: float | None          # max_sold_pct − U − reserved − sell_margin_pct, not floored; None without a fresh report
    sold: dict[float, float]    # sold_by_week, no exclude
    exclude: tuple


def _att(conn, cfg, now, account: str):
    return quota.attribution_cached(conn, cfg.pricing, "7d", now=now, stale_after_s=cfg.quota.stale_after_s, account=account)


def context(conn: sqlite3.Connection, cfg: Config, account: str, now: float, exclude=()) -> Context:
    week = tickets.week_bounds(conn, cfg, now, account=account)
    att = _att(conn, cfg, now, account)
    ok = week is not None and fresh(att, now)
    scale = _capacity(att, now)
    if week is None:
        return Context(None, False, scale, att["utilization_pct"], 0.0, None, {}, _ids(exclude))
    rate = quota.observed_rate(conn, cfg.pricing, "7d", now, account=account)
    res = reserved(conn, cfg, account, week, att, rate, scale, now, exclude)
    room_ = cfg.tickets.max_sold_pct - att["utilization_pct"] - res - cfg.tickets.sell_margin_pct if ok else None
    return Context(week, ok, scale, att["utilization_pct"], res, room_, sold_by_week(conn, account, week), _ids(exclude))


def _week_full(w: float, total: float, ceiling: float) -> str:
    return f"The week of {_day(w)} would hold {total:.1f}% with this pass, over max_sold_pct ({ceiling:g}%)."


def _no_room(free: float, need: float) -> str:
    return f"This week has {max(0.0, free):.1f} points free and the pass needs {need:.1f}."


def reserved_5h(conn: sqlite3.Connection, account: str, att: dict, scale: float, now: float, exclude=()) -> float:
    """Σ over running passes (but `exclude`) of the 5-hour allowance each has reserved in Anthropic's current window (may still draw):
    its 5-hour share with bonuses, scaled as _ticket_5h scales it, less the points it moved there, and for a pass moved
    here inside the window what it used before the move (its 5-hour carry), as _ticket_5h counts it."""
    ex = _ids(exclude)
    rows = [r for r in conn.execute(f"SELECT t.id, COALESCE(t.share_5h_pct, t.share_pct) FROM tickets t WHERE t.account=? "
                                    f"AND t.cancelled_at IS NULL AND t.starts_at<=? AND {db.TICKET_EFFECTIVE_END}>?",
                                    (account, now, now)) if r[0] not in ex]
    since = att["window_start"] if att["window_start"] is not None else now - 5 * 3600
    carries = _carries(conn, [r[0] for r in rows], since, now)
    total = 0.0
    for r in rows:
        limit = (r[1] + tickets.bonus_share(conn, r[0], now)) * scale / 100
        used = att["ticket_shares"].get(r[0], 0.0) + carries.get(r[0], (0.0, 0.0, 0.0))[1]
        total += max(0.0, limit - used)
    return total


def check_5h_room(conn: sqlite3.Connection, cfg: Config, account: str, share_5h: float, starts_at: float, now: float,
                  exclude=()) -> None:
    """A pass (or added 5-hour share) starting inside Anthropic's current 5-hour window must find its whole 5-hour
    allowance free there: max_sold_5h_pct − U − Σ reserved_5h − sell_margin_pct ≥ share_5h (2026-11-07), else a buyer
    bought just after the window filled would wait for the reset. The need is the share as sold, not scaled by
    _capacity: use the gateway can't pin on a user shrinks every pass's limit, so a window filled that way must refuse
    too. Skipped without a fresh 5-hour report (the weekly check already refuses a stale one), or for a start at or
    after the window's reset."""
    if share_5h <= 1e-12:
        return
    room = five_hour_room(conn, cfg, account, now, exclude)
    if room is None or starts_at >= room["resets_at"]:
        return
    need, free = share_5h, room["free"]
    if need > free + 1e-9:
        raise tickets.FiveHourFull(f"The current 5-hour window has {max(0.0, free):.1f} points free and the pass needs "
                                    f"{need:.1f}; it resets at {time.strftime('%H:%M', time.gmtime(room['resets_at']))} UTC.", room["resets_at"])


def five_hour_room(conn: sqlite3.Connection, cfg: Config, account: str, now: float, exclude=()) -> dict | None:
    """Anthropic's current 5-hour window as check_5h_room sees it: points used (Anthropic's figure), reserved by running
    passes (what they may still draw), the margin, and what is free to sell (may be negative), out of max_sold_5h_pct.
    None without a fresh 5-hour report or once the window has reset."""
    att = quota.attribution_cached(conn, cfg.pricing, "5h", now=now, stale_after_s=cfg.quota.stale_after_s, account=account)
    if not (att["utilization_pct"] is not None and not att["stale"] and att["resets_at"] and now < att["resets_at"]):
        return None
    used = att["utilization_pct"]
    reserved = reserved_5h(conn, account, att, _capacity(att, now), now, exclude)
    margin = cfg.tickets.sell_margin_pct
    return {"used": used, "reserved": reserved, "margin": margin, "resets_at": att["resets_at"],
            "free": cfg.tickets.max_sold_5h_pct - used - reserved - margin}


def check_sub_end(conn: sqlite3.Connection, week, ends_at: float, now: float, account: str) -> None:
    """A pass may not run past the Anthropic subscription's end (the admin's date, else the weekly reset): a week
    pass is refused in a subscription's last week, a day pass in its last day, a month pass in its last month."""
    end = tickets.subscription_end(conn, week, now, account)
    if end is not None and ends_at > end + SUB_END_SLACK_S:
        set_ = tickets.subscription_end_set(conn, account)
        why = ("" if set_ is not None and set_ > now else " (the weekly reset; no end date is set)" if set_ is None
               else " (the weekly reset; the end date set has passed)")
        raise tickets.SubscriptionEnds(f"The subscription ends {time.strftime('%Y-%m-%d %H:%M', time.gmtime(end))} UTC"
                                       f"{why}, before this pass would end.", end)


def check(conn: sqlite3.Connection, cfg: Config, account: str, share: float, share_5h: float, starts_at: float,
          ends_at: float, now: float, exclude=(), ctx: Context | None = None, sub_end: bool = True,
          room: bool = True) -> None:
    """The three checks of spec §2 for a pass (or bonus share) not written yet; CapacityError names the first that fails.
    `sub_end=False`: skip check_sub_end (the admin grants past the subscription's end anyway; tickets.preview).
    `room=False`: skip this week's room (WeekFull; the admin oversells anyway, tickets.preview)."""
    ctx = ctx or context(conn, cfg, account, now, exclude)
    if not ctx.fresh:
        raise tickets.CapacityError(NO_REPORT)
    if sub_end:
        check_sub_end(conn, ctx.week, ends_at, now, account)
    ps = pieces(ctx.week, share, starts_at, ends_at)
    ws = ctx.week[0]
    need = ps.get(ws, 0.0) * ctx.scale / 100
    if room and need > 1e-12 and need > ctx.room + 1e-9:
        raise tickets.WeekFull(_no_room(ctx.room, need))
    for w, p in sorted(ps.items()):
        if w > ws and ctx.sold.get(w, 0.0) + p > cfg.tickets.max_sold_pct + 1e-9:
            raise tickets.CapacityError(_week_full(w, ctx.sold.get(w, 0.0) + p, cfg.tickets.max_sold_pct))
    tickets.check_capacity(conn, cfg, account, share_5h, int(starts_at), int(ends_at), list(ctx.exclude) or None)
    check_5h_room(conn, cfg, account, share_5h, starts_at, now, ctx.exclude)


class Guard:
    """Spec §2 for a change written row by row (a bonus with share and days, a queue move): take it before the change,
    call verify() after every row is written, inside the caller's transaction or savepoint. The change is judged by what
    it adds: more reserved this week must fit the room that was there, a later week it raises must stay under max_sold_pct,
    and the 5-hour sum over its period must stay under max_sold_5h_pct. A change that adds nothing to reserved and raises
    no later week passes the first two without needing a fresh report."""

    def __init__(self, conn: sqlite3.Connection, cfg: Config, account: str, now: float):
        self.conn, self.cfg, self.account, self.now = conn, cfg, account, now
        self.week = tickets.week_bounds(conn, cfg, now, account=account)
        self.reserved0, self.sold0 = self._state() if self.week else (0.0, {})

    def _state(self) -> tuple[float, dict[float, float]]:
        att = _att(self.conn, self.cfg, self.now, self.account)
        rate = quota.observed_rate(self.conn, self.cfg.pricing, "7d", self.now, account=self.account)
        return (reserved(self.conn, self.cfg, self.account, self.week, att, rate, _capacity(att, self.now), self.now),
                sold_by_week(self.conn, self.account, self.week))

    def verify(self, starts_at: float, ends_at: float) -> None:
        if self.week is not None:
            reserved1, sold1 = self._state()
            ws, ceiling = self.week[0], self.cfg.tickets.max_sold_pct
            added = reserved1 - self.reserved0
            later = [w for w in sorted(sold1) if w > ws and sold1[w] > self.sold0.get(w, 0.0) + 1e-9]
            if added > 1e-9 or later:
                att = _att(self.conn, self.cfg, self.now, self.account)
                if not fresh(att, self.now):
                    raise tickets.CapacityError(NO_REPORT)
                free = ceiling - att["utilization_pct"] - self.reserved0 - self.cfg.tickets.sell_margin_pct
                if added > 1e-9 and added > free + 1e-9:
                    raise tickets.CapacityError(_no_room(free, added))
                for w in later:
                    if sold1[w] > ceiling + 1e-9:
                        raise tickets.CapacityError(_week_full(w, sold1[w], ceiling))
        elif ends_at > starts_at:
            raise tickets.CapacityError(NO_REPORT)
        if ends_at > starts_at:
            tickets.verify_capacity(self.conn, self.cfg, self.account, int(starts_at), int(ends_at))


def _returned(conn, cfg, account: str, week, att: dict, rate: float | None, now: float) -> float:
    """Unused points of passes that ended this week: their sold piece of the week, their non-cancelled share bonuses'
    pieces of it included (sold_by_week counts those too), less their use."""
    ws, we = week
    rows = [dict(r) for r in conn.execute(
        f"SELECT {tickets.TICKET_COLS}, {SOLD_END} AS sold_end FROM tickets t WHERE t.account=? AND t.cancelled_at IS NULL "
        f"AND t.starts_at<? AND {db.TICKET_EFFECTIVE_END}<=? AND {db.TICKET_EFFECTIVE_END}>?", (account, we, now, ws))]
    ids = [p["id"] for p in rows]
    bonuses: dict[int, list] = {}
    if ids:
        for b in conn.execute(f"SELECT ticket_id, share_pct, starts_at, ends_at FROM ticket_bonuses WHERE ticket_id IN "
                              f"({','.join('?' * len(ids))}) AND cancelled_at IS NULL AND share_pct>0", ids):
            bonuses.setdefault(b["ticket_id"], []).append(b)
    uses = _week_use(conn, cfg, ids, ws, now, rate) if rate and rows else {}
    carries = {} if rate else _carries(conn, ids, ws, now)
    total = 0.0
    for p in rows:
        piece = pieces(week, p["share_pct"], max(ws, p["starts_at"]), p["sold_end"]).get(ws, 0.0)
        for b in bonuses.get(p["id"], []):
            piece += pieces(week, b["share_pct"], max(ws, b["starts_at"]), b["ends_at"]).get(ws, 0.0)
        use = uses.get(p["id"], 0.0) / rate if rate else _attributed(att, carries, p["id"])
        total += max(0.0, piece - use)
    return total


def summary(conn: sqlite3.Connection, cfg: Config, account: str, now: float) -> dict:
    """The capacity panel (spec §6)."""
    from . import limits   # here, not at the top: limits imports capacity
    ctx = context(conn, cfg, account, now)
    att = _att(conn, cfg, now, account)
    rate = quota.observed_rate(conn, cfg.pricing, "7d", now, account=account) if ctx.week else None
    ws = ctx.week[0] if ctx.week else None
    later = {w: v for w, v in ctx.sold.items() if ws is not None and ws < w < now + 30 * DAY}
    peak = max(later.items(), key=lambda kv: kv[1]) if later else None
    five = tickets.steps(conn, account, now, now + 30 * DAY)
    # Hand-set weekly shares are measured on the account serving pass-less requests (limits._share_state): those on this one.
    hand = sum(float(r["value"]) for r in conn.execute("SELECT l.user_id, l.value FROM limits l JOIN users u ON u.id=l.user_id "
                                                       "WHERE l.kind='share_7d' AND u.account=?", (account,))
               if not limits._gated(conn, cfg, r["user_id"]))
    wu = week_use(conn, cfg, account, now)
    return {
        "week": {"start": ws, "end": ctx.week[1] if ctx.week else None, "fresh": ctx.fresh, "used": ctx.used,
                 "reserved": ctx.reserved, "margin": cfg.tickets.sell_margin_pct,
                 "free": max(0.0, ctx.room) if ctx.room is not None else 0.0,
                 "sold": ctx.sold.get(ws, 0.0) if ws is not None else 0.0,
                 "returned": _returned(conn, cfg, account, ctx.week, att, rate, now) if ctx.week else 0.0,
                 "max_sold_pct": cfg.tickets.max_sold_pct},
        "peak_week": {"start": peak[0], "sold": peak[1]} if peak else None,
        "five_hour": {"now": tickets.sold_at(conn, account, now), "window": five_hour_room(conn, cfg, account, now),
                      "peak_30d": max(v for _, v in five), "steps_30d": five,
                      "max_sold_5h_pct": cfg.tickets.max_sold_5h_pct},
        "hand_set_7d_pct": hand,
        "used_by": wu["by"],
        "reserved_by": _reserved_by(conn, cfg, wu["passes"]),
    }


def _reserved_by(conn, cfg, passes: dict) -> list[dict]:
    """The week's reserved points pass by pass (the Capacity bar's reserved piece split up), most first: each pass's
    holder, tier as it runs now, length, and points it may still draw. Passes reserving under 0.05 points are left out."""
    ids = [tid for tid, v in passes.items() if v["reserved"] >= 0.05]
    if not ids:
        return []
    rows = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT t.*, u.name AS user_name FROM tickets t LEFT JOIN users u ON u.id=t.user_id "
        f"WHERE t.id IN ({','.join('?' * len(ids))})", ids)}
    out = []
    for tid in ids:
        t = rows[tid]
        tier = tickets.tier_now(conn, t)
        out.append({"id": tid, "user": t["user_name"] or "?", "tier": tier,
                    "tier_label": cfg.tickets.tiers[tier].label if tier in cfg.tickets.tiers else tier,
                    "length": t["length"], "trial": bool(t.get("trial")), "pts": passes[tid]["reserved"]})
    return sorted(out, key=lambda r: -r["pts"])
