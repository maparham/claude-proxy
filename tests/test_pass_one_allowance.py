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


# --- Task 2: limits use the one-allowance rule --------------------------------------------------------------------

from claude_proxy import limits  # noqa: E402
from claude_proxy.db import create_user  # noqa: E402
from tests import test_pass_borrow as pb  # noqa: E402

AFTER = RESET7 + 600                                    # ten minutes into the next week
NEXT_RESET = RESET7 + 7 * DAY


@pytest.fixture
def bw(db):
    """test_pass_borrow's account: 1000 weighted tokens a point, 1 point used off a pass, before START (RESET7 - 2 h)."""
    conn, cfg, ids = seeded(db)
    pb.at(conn, pb.START - 1000, 0)
    req(conn, ids["alice"], pb.START - 900, i=1000)
    pb.at(conn, pb.START - 800, 1)
    return conn, cfg, ids


def after_reset(conn, uid=None, t=None, tokens=0, util7=0.0):
    """The new week [RESET7, NEXT_RESET) reported fresh at AFTER, with `tokens` served on pass `t` before."""
    pb.at(conn, AFTER - 60, 0, resets=NEXT_RESET)
    if tokens:
        req(conn, uid, AFTER - 40, i=tokens, ticket=t["id"])
        pb.at(conn, AFTER - 30, util7, resets=NEXT_RESET)


def week_rows(conn, t):
    return [tuple(r) for r in conn.execute("SELECT week_end, rate, capacity FROM pass_week_use WHERE ticket_id=?", (t["id"],))]


def test_small_first_part_week_pass_uses_its_whole_total_on_an_empty_account(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    pb.use(conn, ids["alice"], t, 100, 1.1)              # 0.1 points, past its 2-hour part of the week
    assert pb.check(conn, cfg, ids["alice"]) is None
    assert pb.week(conn, cfg, ids["alice"]).limit == pytest.approx(piece(5, 7 * DAY))


def test_unused_piece_carries_into_the_next_week(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    tokens = int(piece(5, 7 * DAY - 2 * 3600) * 1000) + 30    # past its piece of the second week, under its total
    after_reset(conn, ids["alice"], t, tokens, tokens / 1000)
    st = pb.week(conn, cfg, ids["alice"], now=AFTER)
    assert st.limit == pytest.approx(capacity.pass_total(conn, t))   # the whole pass, less the 0 it used in week 1
    assert pb.check(conn, cfg, ids["alice"], now=AFTER) is None


def test_full_account_gives_min_of_piece_and_left(bw):
    conn, cfg, ids = bw
    cfg.tickets.borrow_margin_pct = 99
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    total, nxt = capacity.pass_total(conn, t), piece(5, 7 * DAY - 2 * 3600)
    after_reset(conn, ids["alice"], t, 10, 0.01)          # left > piece: the piece
    assert pb.week(conn, cfg, ids["alice"], now=AFTER).limit == pytest.approx(min(nxt, total))
    req(conn, ids["alice"], pb.AT, i=int((total - 1.0) * 1000), ticket=t["id"])   # week 1 used all but 1 point
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, pb.AT)
    st = pb.week(conn, cfg, ids["alice"], now=AFTER)      # left < piece: what is left
    assert st.limit == pytest.approx(min(nxt, 1.0)) == pytest.approx(1.0)


def test_a_pass_that_used_its_whole_total_is_used_up(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    req(conn, ids["alice"], pb.AT, i=int(capacity.pass_total(conn, t) * 1000) + 1, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, pb.AT)
    after_reset(conn)
    st = pb.week(conn, cfg, ids["alice"], now=AFTER)
    assert limits.spent(st)
    d = pb.check(conn, cfg, ids["alice"], now=AFTER)
    assert d.status == 402 and "used up" in d.body["error"]["message"]


def test_a_wobbling_reset_keeps_one_week_record(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"])
    pb.use(conn, ids["alice"], t, 300, 1.3)
    assert pb.check(conn, cfg, ids["alice"]) is None
    req(conn, ids["alice"], pb.AT + 50, i=100, ticket=t["id"])
    pb.at(conn, pb.AT + 60, 1.4, resets=RESET7 - 30)      # Anthropic reports the reset 30 s earlier now
    assert pb.check(conn, cfg, ids["alice"], now=pb.AT + 100) is None
    assert len(week_rows(conn, t)) == 1


def test_every_served_request_records_the_week(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    pb.use(conn, ids["alice"], t, 20, 1.02)               # well inside its piece: no borrowing
    assert pb.check(conn, cfg, ids["alice"]) is None
    st = pb.week(conn, cfg, ids["alice"])
    assert st.limit == pytest.approx(pb.OWN)
    assert week_rows(conn, t) == [(RESET7, pytest.approx(1000.0), pytest.approx(st.capacity))]


def test_week_served_on_stale_snapshots_is_recorded(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    req(conn, ids["alice"], pb.AT - 150, i=20, ticket=t["id"])
    now = pb.AT + cfg.quota.stale_after_s + 1000
    assert now < RESET7
    snap(conn, now - 100, 0, "5h", now + 3000)            # the 5-hour report is fresh; the weekly one is stale
    st = pb.week(conn, cfg, ids["alice"], now=now)
    assert st.no_live_data
    assert pb.check(conn, cfg, ids["alice"], now=now) is None
    assert week_rows(conn, t) == [(RESET7, pytest.approx(1000.0), pytest.approx(st.capacity))]


def test_first_request_of_a_week_records_the_rate(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    pb.at(conn, pb.AT - 100, 1)
    st = pb.week(conn, cfg, ids["alice"])
    assert st.current == 0 and st.rate is None and st.capacity is not None   # the zero-use early return
    assert pb.check(conn, cfg, ids["alice"]) is None
    assert week_rows(conn, t) == [(RESET7, pytest.approx(1000.0), pytest.approx(st.capacity))]


def test_borrowing_keeps_bobs_reserved_room(bw):
    conn, cfg, ids = bw
    bob, _ = create_user(conn, "bob")
    t = pb.grant(conn, cfg, ids, ids["alice"])
    b = pb.grant(conn, cfg, ids, bob, length="week", start=pb.START - DAY)

    def bobs():
        att = quota.attribution_cached(conn, cfg.pricing, "7d", now=pb.AT, stale_after_s=cfg.quota.stale_after_s,
                                       account="default")
        rate = quota.observed_rate(conn, cfg.pricing, "7d", pb.AT, account="default")
        scale = capacity._capacity(att, pb.AT)
        week = tickets.week_bounds(conn, cfg, pb.AT, account="default")
        bb = tickets.get(conn, b["id"])
        return (capacity.reserved(conn, cfg, "default", week, att, rate, scale, pb.AT, exclude=t["id"]),
                capacity._own(conn, cfg, bb, [], week, scale, pb.AT))

    pb.at(conn, pb.AT - 200, 1)
    before = bobs()
    pb.use(conn, ids["alice"], t, 100, 1.1)               # alice borrows past her 2-hour part
    assert pb.check(conn, cfg, ids["alice"]) is None
    assert pb.week(conn, cfg, ids["alice"]).limit > pb.week(conn, cfg, ids["alice"]).own
    assert bobs() == pytest.approx(before)
    assert before[1] == pytest.approx(piece(5, DAY + 2 * 3600))


def test_day_pass_unused_first_part_carries_into_the_second(bw):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"])
    tokens = int(pb.NEXT * 1000) + 100                    # past its second part
    after_reset(conn, ids["alice"], t, tokens, tokens / 1000)
    assert pb.week(conn, cfg, ids["alice"], now=AFTER).limit == pytest.approx(pb.OWN + pb.NEXT)


# --- Task 2 fix round 1 -------------------------------------------------------------------------------------------

def test_a_moved_pass_reserves_what_its_own_limit_still_holds(bw):
    """A pass moved this week with less left than its piece: reserved() holds back exactly own - current, the move
    carry counted once (it is in used_before and in the use since the move)."""
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week", start=pb.START - 5 * DAY)
    moved = pb.AT - 500
    conn.execute("INSERT INTO ticket_moves(ticket_id, moved_at, from_account, to_account, from_share_pct, carry_7d_pts, "
                 "used_before) VALUES(?,?,?,?,?,?,?)", (t["id"], moved, "default", "default", 5, 0.3,
                                                        capacity.pass_total(conn, t) - 1.0))
    pb.use(conn, ids["alice"], t, 100, 1.1)               # 0.1 since the move, on top of the 0.3 carried
    cfg.tickets.borrow_margin_pct = 100                   # own alone
    st = pb.week(conn, cfg, ids["alice"])
    assert st.own == pytest.approx(1.0 * st.capacity / 100 + 0.3) and st.current == pytest.approx(0.4)
    att = quota.attribution_cached(conn, cfg.pricing, "7d", now=pb.AT, stale_after_s=cfg.quota.stale_after_s, account="default")
    rate = quota.observed_rate(conn, cfg.pricing, "7d", pb.AT, account="default")
    week = tickets.week_bounds(conn, cfg, pb.AT, account="default")
    assert capacity.reserved(conn, cfg, "default", week, att, rate, st.capacity, pb.AT) == pytest.approx(st.own - st.current)


def test_stale_estimate_at_what_is_left_is_not_used_up(bw):
    """used_up hands over for good, so it needs live data: a stale estimate at the whole left only waits."""
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="month")
    req(conn, ids["alice"], pb.AT, i=int((capacity.pass_total(conn, t) - 0.05) * 1000), ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, pb.AT)
    after_reset(conn, ids["alice"], t, 100, 0.1)           # 0.1 points this week, past the 0.05 left
    now = AFTER + cfg.quota.stale_after_s + 1000
    snap(conn, now - 100, 0, "5h", now + 3000)             # the weekly report is stale
    st = pb.week(conn, cfg, ids["alice"], now=now)
    assert st.no_live_data and st.exceeded and not st.spent and not limits.spent(st)
    assert not limits.used_up(conn, cfg, ids["alice"], now)


def test_two_requests_in_a_week_reuse_the_past_weeks_memo(bw, monkeypatch):
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week")
    req(conn, ids["alice"], pb.AT, i=100, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, pb.AT)
    after_reset(conn, ids["alice"], t, 50, 0.05)
    calls = []
    real = capacity._weighted_since
    monkeypatch.setattr(capacity, "_weighted_since", lambda *a, **kw: calls.append(a) or real(*a, **kw))
    assert pb.check(conn, cfg, ids["alice"], now=AFTER) is None
    n = len(calls)
    assert n > 0
    assert pb.check(conn, cfg, ids["alice"], now=AFTER + 5) is None   # the first wrote this week's row
    assert len(calls) == n


def test_pass_weeks_is_one_entry_with_whole_use(env, monkeypatch):
    from claude_proxy import limits
    conn, cfg, ids = env
    t = grant(conn, cfg, ids, "week", WEEK_START - 3 * DAY)          # across the reset: three days before it, four after
    req(conn, ids["alice"], WEEK_START - DAY, i=400, ticket=t["id"])   # 0.4 points in the week before
    capacity.write_week_use(conn, t["id"], WEEK_START, 1000.0, 100.0, WEEK_START - 60)
    req(conn, ids["alice"], NOW - 60, i=100, ticket=t["id"])           # 0.1 this week
    monkeypatch.setattr(quota, "observed_rate", lambda *a, **kw: 1000.0)
    w = limits.pass_weeks(conn, cfg, t, NOW)
    total = capacity.pass_total(conn, t)
    assert len(w["weeks"]) == 1 and w["weeks"][0]["state"] == "current" and w["weeks"][0]["share"] == 1.0
    assert w["ticket_pct"] == pytest.approx(100 * 0.5 / total)


def test_status_line_says_used_up_for_now_when_the_week_is_full():
    from claude_proxy.web import _ticket_weeks_text
    weeks = {"weeks": [{"pct": 100, "state": "current", "share": 1.0}], "ticket_pct": 40, "ends_in": 3 * DAY, "length": "week"}
    assert _ticket_weeks_text(weeks, "").startswith("used up for now (100%) · ")
    weeks["weeks"][0]["pct"] = 60
    assert _ticket_weeks_text(weeks, "").startswith("40% used")


@pytest.mark.parametrize("length", ["day", "week", "month"])
def test_terms_have_no_parts_for_any_length(env, length):
    conn, cfg, ids = env
    start = RESET7 - 3600   # a month or a week pass would cross resets
    for lang in ("en", "fa"):
        w = tickets.TERMS[lang]
        text = tickets.terms_text(conn, cfg, lang, length, start, now=NOW, account="default")
        date = tickets.terms_date(start + LENGTHS[length] * DAY, lang)
        assert w["split_one"].format(date=date) in text and w["tz"] in text
        assert "parts" not in text and "قسمت" not in text
        assert w["open"] in tickets.terms_text(conn, cfg, lang, length, None, account="default")   # not dated yet


def test_used_up_for_good_is_not_said_used_up_for_now():
    from claude_proxy.web import _ticket_weeks_text
    weeks = {"weeks": [{"pct": 100, "state": "current", "share": 1.0}], "ticket_pct": 100, "ends_in": 3600, "length": "week", "spent": True}
    assert _ticket_weeks_text(weeks, "") == "100% used (expires in 1h:0m)"


def test_pass_weeks_counts_a_move_s_use_before_once(bw):
    from claude_proxy import limits
    conn, cfg, ids = bw
    t = pb.grant(conn, cfg, ids, ids["alice"], length="week", start=pb.START - 5 * DAY)
    total = capacity.pass_total(conn, t)
    before = total - 1.0
    conn.execute("INSERT INTO ticket_moves(ticket_id, moved_at, from_account, to_account, from_share_pct, carry_7d_pts, "
                 "used_before) VALUES(?,?,?,?,?,?,?)", (t["id"], pb.AT - 500, "default", "default", 5, 0.3, before))
    pb.use(conn, ids["alice"], t, 100, 1.1)               # 0.1 since the move, on top of the 0.3 carried
    st = pb.week(conn, cfg, ids["alice"])
    w = limits.pass_weeks(conn, cfg, t, pb.AT, st)
    assert w["ticket_pct"] == pytest.approx(100 * (before + 0.1 * 100 / st.capacity) / total)


# --- Final review fixes -------------------------------------------------------------------------------------------

def test_use_in_the_deploy_week_with_no_record_still_counts_next_week(env, monkeypatch):
    """Deployed mid-week after the pass used its use that week, then idle until the reset: no week row exists for the
    deploy week, yet its use before deploy counts next week (the uncovered gap up to the week's start)."""
    conn, cfg, ids = env
    monkeypatch.setattr(quota, "observed_rate", lambda *a, **kw: 1000.0)
    t = grant(conn, cfg, ids, "month", WEEK_START - 9 * DAY)
    req(conn, ids["alice"], WEEK_START + DAY, i=400, ticket=t["id"])     # used before deploy, in the deploy week
    assert capacity.seed_legacy(conn, cfg, NOW) == 1                       # deploy; no request served after it
    t = tickets.get(conn, t["id"])
    assert t["legacy_since"] == WEEK_START
    left = capacity.pass_left(conn, cfg, t, RESET7, RESET7 + 60)
    assert left == pytest.approx(capacity.pass_total(conn, t) - t["legacy_pts"] - 0.4)


def test_a_week_with_no_requests_and_no_record_counts_nothing(env, monkeypatch):
    conn, cfg, ids = env
    monkeypatch.setattr(quota, "observed_rate", lambda *a, **kw: 500.0)    # the last record's rate wins
    t = grant(conn, cfg, ids, "month", RESET7 - 2 * DAY)
    req(conn, ids["alice"], RESET7 - DAY, i=400, ticket=t["id"])
    capacity.write_week_use(conn, t["id"], RESET7, 1000.0, 100.0, RESET7 - 60)
    # It served nothing in the week after (no record), and the week after that it is still 0.4 used.
    total = capacity.pass_total(conn, t)
    assert capacity.pass_left(conn, cfg, t, RESET7 + 7 * DAY, RESET7 + 7 * DAY + 60) == pytest.approx(total - 0.4)
    # Used in that unrecorded week: counted at the last record's rate.
    req(conn, ids["alice"], RESET7 + DAY, i=300, ticket=t["id"])
    capacity.clear_left_memo()
    assert capacity.pass_left(conn, cfg, t, RESET7 + 7 * DAY, RESET7 + 7 * DAY + 60) == pytest.approx(total - 0.7)


def test_gateway_marks_the_change_live_with_tickets_off(cfg, db):
    """A pass started while tickets were off must not be seeded as legacy when they are turned on later."""
    import httpx
    from claude_proxy.gateway import Gateway
    cfg.tickets.enabled = False
    Gateway(cfg, db[1], http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    assert db[1].execute("SELECT value FROM settings WHERE key=?", (capacity.ONE_ALLOWANCE_KEY,)).fetchone() is not None
