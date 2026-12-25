"""A pass is one allowance (spec 2026-12-25-pass-one-allowance): week records, the legacy seed and pass_left."""
import pytest

from claude_proxy import capacity, quota, tickets
from claude_proxy.config import LENGTHS
from tests.test_pass_borrow import at
from tests.test_tickets_limits import RESET7, piece, req, snap
from tests.tickets_helpers import DAY, NOW, WEEK_START, seeded, user


@pytest.fixture
def env(db):
    """Fresh snapshots at NOW: the week is [WEEK_START, RESET7)."""
    conn, cfg, ids = seeded(db)
    at(conn, NOW - 100, 0)
    return conn, cfg, ids


def grant(conn, cfg, ids, length, start):
    """Alice's Lite pass (share 5), sold at NOW and moved to run from `start`."""
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", length, "USD", now=NOW - 50,
                      terms_version="v1")
    conn.execute("UPDATE tickets SET starts_at=?, ends_at=? WHERE id=?", (start, start + LENGTHS[length] * DAY, t["id"]))
    return tickets.get(conn, t["id"])


def bonus(conn, t, share, start, end, cancelled=False):
    conn.execute("INSERT INTO ticket_bonuses(ticket_id, share_pct, starts_at, ends_at, granted_at, cancelled_at) "
                 "VALUES(?,?,?,?,?,?)", (t["id"], share, start, end, start, start + 1 if cancelled else None))


def test_total_counts_live_bonuses_only(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", NOW - DAY)
    bonus(conn, t, 2, NOW, NOW + DAY)
    bonus(conn, t, 9, NOW, NOW + 2 * DAY, cancelled=True)
    assert capacity.pass_total(conn, t) == pytest.approx(piece(5, 7 * DAY) + piece(2, DAY))


def test_unused_week_leaves_its_piece(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", RESET7 - 2 * DAY)
    assert capacity.pass_left(conn, cfg, t, RESET7, RESET7 + 60) == pytest.approx(capacity.pass_total(conn, t))


def test_past_week_use_is_fixed_at_its_recorded_rate_and_capacity(env, monkeypatch):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", RESET7 - 2 * DAY)
    req(conn, ids["alice"], RESET7 - DAY, i=400, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, RESET7 - 60)
    total = capacity.pass_total(conn, t)
    assert capacity.pass_left(conn, cfg, t, RESET7, RESET7 + 60) == pytest.approx(total - 0.4)
    monkeypatch.setattr(quota, "observed_rate", lambda *a, **kw: 500.0)
    monkeypatch.setattr(capacity, "_capacity", lambda att, now: 80.0)
    capacity._left_memo.clear()
    assert capacity.pass_left(conn, cfg, t, RESET7, RESET7 + 120) == pytest.approx(total - 0.4)


def test_rate_less_week_uses_attributed_points(env, monkeypatch):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", RESET7 - 2 * DAY)
    monkeypatch.setattr(quota, "attributed_since", lambda *a, **kw: 0.3)
    capacity.write_week_use(conn, t["id"], RESET7, None, 100.0, RESET7 - 60)
    assert capacity.pass_left(conn, cfg, t, RESET7, RESET7 + 60) == pytest.approx(capacity.pass_total(conn, t) - 0.3)


def test_reset_shifted_by_hours_refills_nothing(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", RESET7 - 2 * DAY)
    req(conn, ids["alice"], RESET7 - DAY, i=400, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, RESET7 - 60)
    shifted = RESET7 + 5 * 3600
    snap(conn, shifted + 3600, 0, "7d", shifted + 7 * DAY)          # Anthropic now reports the week as starting 5 h later
    week = tickets.week_bounds(conn, cfg, shifted + 3700, account=t["account"])
    assert week[0] == shifted
    total = capacity.pass_total(conn, t)
    assert capacity.pass_left(conn, cfg, t, week[0], shifted + 3700) == pytest.approx(total - 0.4)
    # The hours between the old and the new reset are measured by the next week's record: its span starts where the last ended.
    req(conn, ids["alice"], RESET7 + 3600, i=200, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], shifted + 7 * DAY, 1000.0, 100.0, shifted + 7 * DAY - 60)
    assert capacity.pass_left(conn, cfg, t, shifted + 7 * DAY, shifted + 7 * DAY + 60) == pytest.approx(total - 0.6)


def test_write_week_use_matches_a_row_within_the_reset_tolerance(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", RESET7 - 2 * DAY)
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, RESET7 - 600)
    capacity.write_week_use(conn, t["id"], RESET7 + quota.RESET_TOLERANCE_S, 900.0, 90.0, RESET7 - 60)
    rows = [tuple(r) for r in conn.execute("SELECT week_end, rate, capacity, updated_at FROM pass_week_use WHERE ticket_id=?",
                                           (t["id"],))]
    assert rows == [(RESET7, 900.0, 90.0, RESET7 - 60)]


def test_seed_legacy_counts_old_weeks_as_their_pieces(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "month", WEEK_START - 9 * DAY)
    assert capacity.seed_legacy(conn, cfg, NOW) == 1
    t = tickets.get(conn, t["id"])
    assert (t["legacy_since"], t["legacy_pts"]) == (WEEK_START, pytest.approx(piece(5, 9 * DAY)))
    assert capacity.seed_legacy(conn, cfg, NOW) == 0
    assert capacity.pass_left(conn, cfg, t, WEEK_START, NOW) == pytest.approx(capacity.pass_total(conn, t) - piece(5, 9 * DAY))


def test_seed_legacy_skips_fresh_databases_and_new_passes(env):
    conn, cfg, ids = env
    assert capacity.seed_legacy(conn, cfg, NOW) == 0
    t = grant(conn, cfg, ids, "week", WEEK_START + DAY)
    assert capacity.seed_legacy(conn, cfg, NOW) == 0
    assert tickets.get(conn, t["id"])["legacy_since"] is None


def test_reset_shifted_earlier_by_hours_refills_nothing(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", RESET7 - 2 * DAY)
    req(conn, ids["alice"], RESET7 - DAY, i=400, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, RESET7 - 6 * 3600)
    shifted = RESET7 - 5 * 3600
    snap(conn, shifted + 3600, 0, "7d", shifted + 7 * DAY)          # Anthropic now reports the week as starting 5 h earlier
    now = shifted + 3700
    week = tickets.week_bounds(conn, cfg, now, account=t["account"])
    assert week[0] == shifted
    assert capacity.pass_left(conn, cfg, t, week[0], now) == pytest.approx(capacity.pass_total(conn, t) - 0.4)


def test_seed_is_one_shot_so_a_pass_sold_after_deploy_keeps_its_weeks(env):
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "month", WEEK_START + DAY)
    assert capacity.seed_legacy(conn, cfg, NOW) == 0                  # deploy: nothing older than this week
    req(conn, ids["alice"], NOW + DAY, i=400, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, RESET7 - 60)
    req(conn, ids["alice"], RESET7 + DAY, i=200, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7 + 7 * DAY, 1000.0, 100.0, RESET7 + 7 * DAY - 60)
    later = RESET7 + 7 * DAY + 3600                                   # a restart more than a week later
    snap(conn, later - 100, 0, "7d", RESET7 + 14 * DAY)
    assert tickets.week_bounds(conn, cfg, later, account=t["account"])[0] == RESET7 + 7 * DAY
    assert capacity.seed_legacy(conn, cfg, later) == 0
    t = tickets.get(conn, t["id"])
    assert t["legacy_since"] is None
    assert capacity.pass_left(conn, cfg, t, RESET7 + 7 * DAY, later) == pytest.approx(capacity.pass_total(conn, t) - 0.6)
