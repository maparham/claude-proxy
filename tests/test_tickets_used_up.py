"""Tickets bought to start now run beside the running one, limits added up; used-up tickets give way to a new one at
once; only a ticket not used yet, running on its own, can be upgraded."""
import pytest

from claude_proxy import capacity, limits, orders, tickets
from claude_proxy.db import create_user
from tests.test_tickets_limits import check, fresh, req
from tests.tickets_helpers import DAY, NOW, seeded, user


def day(conn, cfg, ids, now, tier="lite"):
    return tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), tier, "day", "USD", now=now, terms_version="v1")


@pytest.fixture
def env(db):
    """Alice on a Lite day ticket from NOW - 300, the 7d rate known: 1000 tokens a point."""
    conn, cfg, ids = seeded(db)
    fresh(conn, NOW - 600)
    req(conn, ids["alice"], NOW - 500, i=1000)
    fresh(conn, NOW - 400, util5=1, util7=1)
    return conn, cfg, ids, day(conn, cfg, ids, NOW - 300)


def use_up(conn, ids):
    req(conn, ids["alice"], NOW - 200, i=2000)   # 2 points: past a day ticket's 5/7


def test_a_used_up_ticket_hands_over_to_the_queued_one(env):
    conn, cfg, ids, t = env
    nxt = day(conn, cfg, ids, NOW - 250, tier="standard")   # bought before the first was used up: queued after it
    assert nxt["starts_at"] == t["ends_at"]
    use_up(conn, ids)
    assert limits.used_up(conn, cfg, ids["alice"], NOW - 100)
    assert check(conn, cfg, ids["alice"], now=NOW - 100) is None
    old, new = tickets.get(conn, t["id"]), tickets.get(conn, nxt["id"])
    assert (old["used_up_at"], old["effective_end"]) == (NOW - 100, NOW - 100)
    assert (new["starts_at"], new["effective_end"]) == (NOW - 100, NOW - 100 + DAY)   # the whole day, from now
    assert tickets.covering(conn, ids["alice"], NOW - 50)["id"] == nxt["id"]
    assert conn.execute("SELECT action FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()[0] == "ticket_used_up"


def test_a_ticket_bought_while_the_last_is_used_up_starts_now(env):
    conn, cfg, ids, t = env
    use_up(conn, ids)
    d = check(conn, cfg, ids["alice"], now=NOW - 150)   # nothing queued: nothing to hand over
    assert (d.status, d.kind, d.retry_after) == (402, "share_7d", None)   # nothing to wait for: buy, don't retry
    assert "used up" in d.body["error"]["message"]
    p = tickets.preview(conn, cfg, user(conn, ids["alice"]), "lite", "day", "USD", NOW - 100)
    assert (p["starts_at"], p["queued"], p["replaces"], p["available"]) == (NOW - 100, False, [t["id"]], True)
    nxt = day(conn, cfg, ids, NOW - 100)
    assert nxt["starts_at"] == NOW - 100 and tickets.get(conn, t["id"])["used_up_at"] == NOW - 100
    assert check(conn, cfg, ids["alice"], now=NOW - 50) is None
    with pytest.raises(tickets.TicketError, match="used up"):
        tickets.add_bonus(conn, cfg, ids["admin"], t["id"], share_pct=2, now=NOW - 50)


def test_a_ticket_with_time_and_use_left_queues_as_before(env):
    conn, cfg, ids, t = env
    assert not limits.used_up(conn, cfg, ids["alice"], NOW - 100)
    assert day(conn, cfg, ids, NOW - 100)["starts_at"] == t["ends_at"]


def test_a_week_piece_used_up_before_the_reset_is_not_the_ticket_used_up(db):
    """A month ticket's weekly piece refills at the reset: it waits, it is not replaced."""
    conn, cfg, ids = seeded(db)
    cfg.tickets.borrow_margin_pct = 100          # no borrowing ahead: the piece alone (2026-12-25: any pass may borrow)
    fresh(conn, NOW - 600)
    req(conn, ids["alice"], NOW - 500, i=1000)
    fresh(conn, NOW - 400, util5=1, util7=1)
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "month", "USD", now=NOW - 300, terms_version="v1")
    req(conn, ids["alice"], NOW - 200, i=5000)
    assert check(conn, cfg, ids["alice"], now=NOW - 100).kind == "share_7d"
    assert not limits.used_up(conn, cfg, ids["alice"], NOW - 100)


def test_only_an_unused_ticket_can_be_upgraded(env):
    conn, cfg, ids, t = env
    t = tickets.get(conn, t["id"])
    req(conn, ids["alice"], NOW - 250, path="/v1/messages/count_tokens")   # counting tokens is not using the ticket
    assert tickets.upgrade_quote(conn, cfg, t, "standard", "USD", NOW - 200)["tier"] == "standard"
    req(conn, ids["alice"], NOW - 150, i=10)
    with pytest.raises(tickets.TicketError, match="has been used"):
        tickets.upgrade_quote(conn, cfg, t, "standard", "USD", NOW - 100)


def test_a_pass_started_now_runs_beside_the_first_with_limits_of_its_own(env):
    """As if another user held it: the second pass counts only what it served, so it starts with all of its limits.
    The first is at its weekly limit but refills before it ends (not used up), so it keeps running."""
    conn, cfg, ids, t = env
    cfg.tickets.borrow_margin_pct = 100          # no borrowing ahead: at its piece, it waits for the reset
    conn.execute("UPDATE tickets SET ends_at=? WHERE id=?", (NOW + 4 * DAY, t["id"]))   # past the reset at NOW + 3 days
    req(conn, ids["alice"], NOW - 200, i=2500)   # past its ~2.145 piece, under its ~2.86 total
    req(conn, ids["alice"], NOW - 190, i=0)
    assert not limits.used_up(conn, cfg, ids["alice"], NOW - 100)
    p = tickets.preview(conn, cfg, user(conn, ids["alice"]), "standard", "week", "USD", NOW - 100, start_now=True)
    assert (p["starts_at"], p["replaces"]) == (NOW - 100, [])
    t2 = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "week", "USD", now=NOW - 100,
                       terms_version="v1", start_now=True)
    assert t2["starts_at"] == NOW - 100 and tickets.get(conn, t["id"])["used_up_at"] is None   # both run
    assert [x["id"] for x in tickets.running(conn, ids["alice"], NOW - 50)] == [t["id"], t2["id"]]
    served, sts = limits.serving(conn, cfg, ids["alice"], NOW - 50)
    assert served["id"] == t2["id"]   # the first is at its limit: requests spill over to the second
    st = {s.kind: s for s in sts}
    assert st["share_5h"].value == "25" and st["share_5h"].tier == "Standard" and st["share_5h"].current == 0
    week_end = tickets.week_bounds(conn, cfg, NOW - 50, account="default")[1]
    assert st["share_7d"].limit == pytest.approx(25 * (min(t2["ends_at"], week_end) - (NOW - 100)) / DAY / 7)
    assert st["share_7d"].current == 0
    out = {}
    assert limits.evaluate(conn, cfg, ids["alice"], "claude-sonnet-5", "/v1/messages", now=NOW - 50, served=out) is None
    assert out == {"ticket_id": t2["id"], "account": "default"}
    with pytest.raises(tickets.TicketError, match="on its own"):
        tickets.upgrade_quote(conn, cfg, tickets.get(conn, t["id"]), "standard", "USD", NOW - 50)


def test_the_oldest_pass_serves_first_unless_the_user_pins_another(env):
    """A pinned pass serves first; at a limit it reaches while serving, requests go on to the other pass. Switched to
    while at a limit (pass_pin_hold), requests wait for it instead, until it serves again."""
    conn, cfg, ids, t = env
    cfg.tickets.borrow_margin_pct = 100          # no borrowing ahead: the piece alone (2026-12-25: any pass may borrow)
    t2 = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "week", "USD", now=NOW - 100,
                       terms_version="v1", start_now=True)
    assert limits.serving(conn, cfg, ids["alice"], NOW - 50)[0]["id"] == t["id"]
    conn.execute("UPDATE users SET pass_pin=? WHERE id=?", (t2["id"], ids["alice"]))
    assert limits.serving(conn, cfg, ids["alice"], NOW - 50)[0]["id"] == t2["id"]
    conn.execute("UPDATE users SET pass_pin_hold=? WHERE id=?", (NOW - 60, ids["alice"]))
    assert limits.evaluate(conn, cfg, ids["alice"], "claude-sonnet-5", "/v1/messages", now=NOW - 50) is None
    assert conn.execute("SELECT pass_pin_hold FROM users WHERE id=?", (ids["alice"],)).fetchone()[0] == 0   # served: let go
    req(conn, ids["alice"], NOW - 40, i=15000, ticket=t2["id"])   # the pinned one reached its ~10.7 piece (of 25): on to the oldest
    assert limits.serving(conn, cfg, ids["alice"], NOW - 30)[0]["id"] == t["id"]
    conn.execute("UPDATE users SET pass_pin_hold=? WHERE id=?", (NOW - 35, ids["alice"]))   # switched to while at its limit
    t_, sts = limits.serving(conn, cfg, ids["alice"], NOW - 30)
    assert t_ is None and any(st.exceeded for st in sts)                             # requests wait for it
    d = limits.evaluate(conn, cfg, ids["alice"], "claude-sonnet-5", "/v1/messages", now=NOW - 30)
    assert d is not None and d.status == 429
    # a pass that starts after the switch serves instead of waiting behind it (bought, granted, Start now, its start time)
    t3 = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "USD", now=NOW - 20,
                       terms_version="v1", start_now=True)
    assert limits.serving(conn, cfg, ids["alice"], NOW - 10)[0]["id"] in (t["id"], t3["id"])


def test_an_order_to_start_now_is_granted_beside_the_running_ticket(env):
    conn, cfg, ids, t = env
    o = orders.create(conn, cfg, tier="lite", length="day", currency="USD", name="alice", email="a@example.com",
                      user_id=ids["alice"], notify=False, now=NOW - 100, terms_version="v1", start_now=True)
    assert o["start_now"] == 1
    g = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "day", "USD", order_id=o["id"], now=NOW - 90)
    assert g["starts_at"] == NOW - 90


def test_timeline_stacks_overlapping_tickets_relative_to_the_tallest(env):
    conn, cfg, ids, t = env
    assert tickets.timeline(conn, cfg, ids["alice"], NOW) is None   # one ticket: no chart
    t2 = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "week", "USD", now=NOW - 100,
                       terms_version="v1", start_now=True)
    t3 = day(conn, cfg, ids, NOW - 50)   # queued after the last
    tl = tickets.timeline(conn, cfg, ids["alice"], NOW)
    assert [p["tier"] for p in tl["passes"]] == ["lite", "standard", "lite"]
    assert [(s["from"], s["to"], [b["i"] for b in s["stack"]]) for s in tl["segments"]] == [
        (NOW, t["ends_at"], [0, 1]), (t["ends_at"], t2["ends_at"], [1]), (t2["ends_at"], t3["ends_at"], [2])]
    assert [b["w"] for b in tl["segments"][0]["stack"]] == pytest.approx([5 / 30, 25 / 30])
    assert tl["plan"] == "Claude Pro" and tl["segments"][0]["plan_x"] == 0.3   # Lite 0.05 + Standard 0.25 Pro weeks


def test_cancelling_a_pass_beside_another_keeps_the_queue_behind_the_other(db):
    conn, cfg, ids = seeded(db)
    fresh(conn, NOW - 100)
    g = lambda length, now, **kw: tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", length, "EUR",  # noqa: E731
                                                now=now, terms_version="v1", confirm_stale_rate=True, **kw)
    a, q = g("week", NOW), g("day", NOW + 100)   # q queued after a
    b, c = g("day", NOW + 200, start_now=True), g("day", NOW + 300, start_now=True)
    tickets.cancel(conn, cfg, ids["admin"], b["id"], now=NOW + 400)   # a still runs: q stays behind it
    assert tickets.get(conn, q["id"])["starts_at"] == a["ends_at"]
    tickets.cancel(conn, cfg, ids["admin"], a["id"], now=NOW + 500)   # c still runs: q closes up to c's end, not to now
    assert tickets.get(conn, q["id"])["starts_at"] == c["ends_at"]


def test_a_used_up_pool_hands_over_to_a_pass_queued_before_a_side_pass_ends(env):
    conn, cfg, ids, t = env
    q = day(conn, cfg, ids, NOW - 250)
    tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "day", "USD", now=NOW - 240,
                  terms_version="v1", start_now=True)   # ends after q starts
    side = tickets.running(conn, ids["alice"], NOW - 200)[-1]
    req(conn, ids["alice"], NOW - 200, i=4000)
    assert not limits.used_up(conn, cfg, ids["alice"], NOW - 100)   # the side pass has its own limits left
    req(conn, ids["alice"], NOW - 150, i=4000, ticket=side["id"])
    assert limits.used_up(conn, cfg, ids["alice"], NOW - 100)
    assert limits.hand_over(conn, cfg, ids["alice"], NOW - 100)
    assert tickets.get(conn, q["id"])["starts_at"] == NOW - 100


def test_replacing_a_used_up_pass_at_the_ceiling_frees_its_share_and_cuts_its_bonus(db):
    conn, cfg, ids = seeded(db)
    cfg.tickets.max_sold_pct = 30
    fresh(conn, NOW - 600)
    req(conn, ids["alice"], NOW - 500, i=1000)
    fresh(conn, NOW - 400, util5=1, util7=1)
    t = day(conn, cfg, ids, NOW - 300, tier="standard")                                     # 25%
    b = tickets.add_bonus(conn, cfg, ids["admin"], t["id"], share_pct=5, now=NOW - 250)["bonus"]   # 30%: the ceiling
    req(conn, ids["alice"], NOW - 200, i=5000)                                               # 5 points: past ~4.3
    assert limits.used_up(conn, cfg, ids["alice"], NOW - 100)
    p = tickets.preview(conn, cfg, user(conn, ids["alice"]), "standard", "day", "USD", NOW - 100)
    assert (p["replaces"], p["available"]) == ([t["id"]], True)
    nxt = day(conn, cfg, ids, NOW - 100, tier="standard")
    assert nxt["starts_at"] == NOW - 100
    assert tickets.sold_at(conn, "default", NOW - 100) == 25
    assert conn.execute("SELECT ends_at FROM ticket_bonuses WHERE id=?", (b["id"],)).fetchone()[0] == NOW - 100
    assert tickets.active_bonuses(conn, t["id"], NOW - 50) == []


def test_hand_over_changes_nothing_when_the_queued_pass_no_longer_fits(env):
    """Moved up to now, the queued pass's bonus would land beside bob's pass: over the ceiling."""
    conn, cfg, ids, t = env
    cfg.tickets.max_sold_pct, cfg.tickets.max_sold_5h_pct, cfg.tickets.sell_margin_pct = 30, 31, 0   # 5h: room for bob beside the 1% used
    bob, _ = create_user(conn, "bob")
    tickets.grant(conn, cfg, ids["admin"], user(conn, bob), "standard", "day", "USD", now=NOW - 300, terms_version="v1")   # ends with t
    q = day(conn, cfg, ids, NOW - 250)
    tickets.add_bonus(conn, cfg, ids["admin"], q["id"], share_pct=20, starts_at=q["starts_at"], ends_at=q["starts_at"] + 3600,
                      now=NOW - 240)
    use_up(conn, ids)
    assert limits.used_up(conn, cfg, ids["alice"], NOW - 100)
    assert tickets.hand_over(conn, cfg, ids["alice"], NOW - 100) is False
    assert tickets.get(conn, t["id"])["used_up_at"] is None
    assert tickets.get(conn, q["id"])["starts_at"] == t["ends_at"]
    assert check(conn, cfg, ids["alice"], now=NOW - 100).kind == "share_7d"


def test_requests_spill_to_the_next_pass_and_come_back_when_the_first_refills_at_the_reset(db):
    from tests.test_tickets_limits import RESET7, week_snap
    conn, cfg, ids = seeded(db)
    cfg.tickets.borrow_margin_pct = 100          # no borrowing ahead: the piece alone (2026-12-25: any pass may borrow)
    fresh(conn, NOW - 600)
    req(conn, ids["alice"], NOW - 500, i=1000)
    fresh(conn, NOW - 400, util5=1, util7=1)
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "USD", now=NOW - 300, terms_version="v1")
    req(conn, ids["alice"], NOW - 200, i=3000)   # 3 points: past its ~2.1 piece of this week
    t2 = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "week", "USD", now=NOW - 100,
                       terms_version="v1", start_now=True)
    assert limits.serving(conn, cfg, ids["alice"], NOW - 50)[0]["id"] == t2["id"]
    week_snap(conn, RESET7 + 3600, 1)
    assert limits.serving(conn, cfg, ids["alice"], RESET7 + 3600)[0]["id"] == t["id"]


async def test_a_used_up_pass_with_one_queued_that_cannot_move_up_is_not_replaced_by_a_new_one(db, cfg, monkeypatch):
    """The account is too full for the queued pass to start early: a new pass would queue after it, so the dashboard
    offers the start choice (no `replaces`) rather than "starts at once, in place of this one"."""
    import time
    from tests.test_orders_web import client
    from tests.test_tickets_limits import snap
    from tests.test_tickets_web import env as web_env
    from tests.test_web import bearer
    gw, conn, cfg, ids, keys = web_env.__wrapped__(db, cfg)
    now = time.time()
    reset = now + 3 * DAY   # refills after the day pass ends: it can be used up
    snap(conn, now - 9000, 0, "7d", reset)
    req(conn, ids["alice"], now - 8900, i=1000)
    snap(conn, now - 8800, 1, "7d", reset)
    snap(conn, now - 60, 0, "5h", now + 3000)
    cfg.tickets.max_sold_pct = 40
    cfg.tickets.max_sold_5h_pct = cfg.tickets.max_sold_pct   # b's move adds nothing to this week's reserved: only the 5-hour check can refuse it
    bob, _ = create_user(conn, "bob")
    g = lambda uid, tier, at: tickets.grant(conn, cfg, ids["admin"], user(conn, uid), tier, "day", "USD", now=at, terms_version="v1")  # noqa: E731
    # The capacity gate (2026-11-04 spec) is stubbed fresh for these three grants only: the test's own snapshot
    # history is spaced for the usage/rate checks below, not for the gate's 30-minute staleness window, and adding
    # snapshots just for that would shift the attribution windows those checks rely on.
    monkeypatch.setattr(tickets, "week_bounds", lambda conn, cfg, now, account: (now - DAY, now + 6 * DAY))
    monkeypatch.setattr(capacity, "fresh", lambda att, now: True)
    monkeypatch.setattr(capacity, "_att", lambda conn, cfg, now, account: {
        "utilization_pct": 0.0, "stale": False, "resets_at": now + 6 * DAY, "ticket_shares": {}, "unattributed": 0.0})
    g(bob, "standard", now - 7200)                      # 25%, until 22 hours from now
    a = g(ids["alice"], "lite", now - 3600)             # 5%
    b = g(ids["alice"], "standard", now - 1800)         # 25%, queued after a: 50% beside bob's if moved up now
    monkeypatch.undo()
    req(conn, ids["alice"], now - 200, i=30000, ticket=a["id"])
    snap(conn, now - 100, 31, "7d", reset)
    async with client(gw) as c:
        me = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()
    assert me["current"]["used_up"] and tickets.get(conn, b["id"])["starts_at"] == a["ends_at"]   # no hand-over: no room
    assert me["replaces"] is False and me["next_start"] == tickets.get(conn, b["id"])["effective_end"]
    from tests.test_web import admin_client
    async with admin_client(gw) as c:   # the admin's list says used up too, not active
        states = {x["id"]: x["state"] for x in (await c.get("/api/admin/tickets")).json()["tickets"]}
    assert (states[a["id"]], states[b["id"]]) == ("used_up", "queued")


def test_a_ticket_to_start_now_takes_the_place_of_used_up_ones_so_it_fits(env):
    """A paid "Now" order granted after the running ticket was used up: it replaces that ticket, whose share no longer
    counts, rather than failing for capacity beside it (and leaving a paid order with no ticket)."""
    conn, cfg, ids, t = env
    use_up(conn, ids)
    cfg.tickets.max_sold_pct = 25   # the used-up 5% beside a new 25% would not fit
    nxt = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "day", "USD", now=NOW - 100,
                        terms_version="v1", start_now=True)
    assert nxt["starts_at"] == NOW - 100 and tickets.get(conn, t["id"])["used_up_at"] == NOW - 100


def test_a_ticket_to_start_now_runs_beside_one_with_use_left(env):
    conn, cfg, ids, t = env
    nxt = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "day", "USD", now=NOW - 100,
                        terms_version="v1", start_now=True)
    assert nxt["starts_at"] == NOW - 100 and tickets.get(conn, t["id"])["used_up_at"] is None


@pytest.mark.parametrize("start_now", [True, False])
def test_an_order_in_place_of_a_used_up_ticket_is_judged_without_it(env, start_now):
    """The grant ends the used-up ticket, so its share must not make the order, or the price list, read sold out."""
    conn, cfg, ids, t = env
    use_up(conn, ids)
    cfg.tickets.max_sold_pct = 25   # the used-up 5% beside a new 25% would not fit
    exclude = [x["id"] for x in tickets.next_start(conn, cfg, ids["alice"], NOW - 100, True)[1]]
    prices = tickets.price_table(conn, cfg, NOW - 100, "USD", exclude=exclude)
    assert next(x for x in prices["tiers"] if x["tier"] == "standard")["lengths"]["day"]["sold_out"] is False
    o = orders.create(conn, cfg, tier="standard", length="day", currency="USD", name="alice", email="a@example.com",
                      user_id=ids["alice"], notify=False, now=NOW - 100, terms_version="v1", start_now=start_now)
    g = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "day", "USD", order_id=o["id"], now=NOW - 90)
    assert g["starts_at"] == NOW - 90 and tickets.get(conn, t["id"])["used_up_at"] == NOW - 90


def test_a_visitor_order_still_counts_every_ticket(env):
    conn, cfg, ids, t = env
    use_up(conn, ids)
    cfg.tickets.max_sold_pct = cfg.tickets.max_sold_5h_pct = 25
    with pytest.raises(orders.OrderError, match="sold out"):
        orders.create(conn, cfg, tier="standard", length="day", currency="USD", name="v", email="v@example.com",
                      ip="1.2.3.4", notify=False, now=NOW - 100, terms_version="v1")


def test_a_queued_pass_starts_now_beside_the_running_one_and_the_queue_behind_it_moves_up(env):
    conn, cfg, ids, t = env
    q = day(conn, cfg, ids, NOW - 250)
    q2 = day(conn, cfg, ids, NOW - 240)
    assert (q["starts_at"], q2["starts_at"]) == (t["ends_at"], t["ends_at"] + DAY)
    s = tickets.start_now(conn, cfg, ids["alice"], q["id"], NOW - 100)
    assert (s["starts_at"], s["effective_end"]) == (NOW - 100, NOW - 100 + DAY)   # the whole day, from now
    assert [x["id"] for x in tickets.running(conn, ids["alice"], NOW - 50)] == [t["id"], q["id"]]
    assert tickets.get(conn, q2["id"])["starts_at"] == NOW - 100 + DAY   # follows the moved pass, the latest end
    assert conn.execute("SELECT action FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()[0] == "ticket_start_now"
    with pytest.raises(tickets.TicketError, match="not queued"):
        tickets.start_now(conn, cfg, ids["alice"], q["id"], NOW - 50)


def test_a_queued_pass_without_room_now_keeps_its_date(env):
    conn, cfg, ids, t = env
    q = day(conn, cfg, ids, NOW - 250)
    cfg.tickets.max_sold_5h_pct = 6   # the running Lite pass's 5-hour share plus another would pass it
    with pytest.raises(tickets.CapacityError):
        tickets.start_now(conn, cfg, ids["alice"], q["id"], NOW - 100)
    assert tickets.get(conn, q["id"])["starts_at"] == t["ends_at"]


def test_a_queued_pass_started_now_replaces_a_used_up_running_one(env):
    conn, cfg, ids, t = env
    q = day(conn, cfg, ids, NOW - 250)
    use_up(conn, ids)
    s = tickets.start_now(conn, cfg, ids["alice"], q["id"], NOW - 100)
    assert s["starts_at"] == NOW - 100
    assert tickets.get(conn, t["id"])["used_up_at"] == NOW - 100   # ends as it starts, as on a start-now purchase
    assert [x["id"] for x in tickets.running(conn, ids["alice"], NOW - 50)] == [q["id"]]


def test_a_pinned_pass_that_is_used_up_for_good_never_holds(env, monkeypatch):
    """Held at a 5-hour limit that resets only after the pass ends: it is used up (limits.gone), so requests go to the
    other pass instead of waiting for nothing."""
    conn, cfg, ids, t = env
    t2 = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "standard", "week", "USD", now=NOW - 100,
                       terms_version="v1", start_now=True)
    t2 = tickets.get(conn, t2["id"])
    conn.execute("UPDATE users SET pass_pin=?, pass_pin_hold=? WHERE id=?", (t2["id"], NOW - 60, ids["alice"]))
    real = limits.pass_states

    def states(conn_, cfg_, p, now):
        if p["id"] != t2["id"]:
            return real(conn_, cfg_, p, now)
        return [limits.LimitState("share_5h", "*", "40", "pct", exceeded=True, resets_at=p["effective_end"] + 60),
                limits.LimitState("share_7d", "*", "40", "pct")]
    monkeypatch.setattr(limits, "pass_states", states)
    assert limits.gone(t2, states(conn, cfg, t2, NOW), NOW)
    assert limits.serving(conn, cfg, ids["alice"], NOW - 50)[0]["id"] == t["id"]


def test_a_trial_starts_in_place_of_a_used_up_pass(env):
    from claude_proxy import trials
    conn, cfg, ids, t = env
    alice = user(conn, ids["alice"])
    trials.admin_grant(conn, cfg, ids["admin"], alice, NOW - 250, confirm=True)
    assert trials.autostart(conn, cfg, alice["id"], NOW - 240) is None            # the pass still has use left:
    assert trials.open_claim(conn, alice["id"], NOW - 240) is not None            # the claim waits
    use_up(conn, ids)
    assert check(conn, cfg, alice["id"], now=NOW - 100) is None                   # the next request starts the trial
    old, new = tickets.get(conn, t["id"]), tickets.covering(conn, alice["id"], NOW - 50)
    assert (old["used_up_at"], old["effective_end"]) == (NOW - 100, NOW - 100)
    assert new["trial"] == 1 and new["starts_at"] == NOW - 100
    assert trials.open_claim(conn, alice["id"], NOW - 50) is None


def test_a_second_trial_after_a_used_up_trial(env):
    from claude_proxy import trials
    conn, cfg, ids, t = env
    alice = user(conn, ids["alice"])
    tickets.cancel(conn, cfg, ids["admin"], t["id"], now=NOW - 290)
    trials.admin_grant(conn, cfg, ids["admin"], alice, NOW - 280, confirm=True)
    first = trials.start(conn, cfg, alice["id"], NOW - 270)
    req(conn, alice["id"], NOW - 200, i=20000, ticket=first["id"])   # far past the trial's share
    assert limits.used_up(conn, cfg, alice["id"], NOW - 100)
    with pytest.raises(trials.TrialError, match="confirm to grant anyway"):
        trials.admin_grant(conn, cfg, ids["admin"], alice, NOW - 100)
    trials.admin_grant(conn, cfg, ids["admin"], alice, NOW - 100, confirm=True)
    second = trials.start(conn, cfg, alice["id"], NOW - 90)                       # the user's own start
    assert second["trial"] == 1 and second["id"] != first["id"]
    assert tickets.get(conn, first["id"])["used_up_at"] == NOW - 90
