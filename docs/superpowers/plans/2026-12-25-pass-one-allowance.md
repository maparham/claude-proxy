# Pass One Allowance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every pass is one allowance. Unused allowance carries past each weekly reset, any week can draw on later
weeks while the account has free room, and no UI or terms text mentions parts.

**Architecture:** A new per-week use record (`pass_week_use`) fixes what a pass used in each past week. From it,
`capacity.pass_left` gives what is left of the pass at a week's start, in unscaled pass points. `limits._ticket_7d`
and `capacity._own` replace "piece − debt" with `own = min(piece, left)` and allow `min(left, max(own, u + F))` for
every pass. `pass_weeks` collapses to one entry, so the existing "one part" UI and status-line paths render every pass.

**Tech Stack:** Python 3, SQLite, pytest; vanilla JS dashboard (`static/app.js`, `static/i18n.js`).

**Spec:** `docs/superpowers/specs/2026-12-25-pass-one-allowance-design.md`

## Global Constraints

- Work directly on `master`. No branches or worktrees, subagents included. Commit only your own paths.
- Units: "pass points" = `_pass_cap` units (share × days ÷ 7, before capacity scaling). Convert to account points
  with `× capacity / 100`, back with `× 100 / capacity`.
- The 5-hour limit, `sold_by_week` and the purchase room check are unchanged.
- The free-room rule and `tickets.borrow_margin_pct` stay exactly as in the 10-30 spec (§1–§2 no-borrow cases included).
- The user-facing copy for every length, English and Persian, is the existing `ord.split_open` / `TERMS[*]["open"]`
  ("Your whole pass is usable until it ends." / "کل بسته شما تا پایانش قابل استفاده است.").
- Run tests with: `cd /Users/mahmoudparham/projects/claude_proxy && uv run pytest -q`.

## Review Focus

1. **Anthropic moves the weekly reset by hours:** past weeks are found from the pass's own records, not a 7-day grid,
   so nothing refills. Test: `test_reset_shifted_by_hours_refills_nothing` (Task 1).
2. **A week served on stale snapshots:** it is still recorded (rate path), so its use isn't given back. Test:
   `test_week_served_on_stale_snapshots_is_recorded` (Task 2).
3. **A pass with left = 0 mid-pass:** it reads "used up" (402, no retry wait), not "back at the reset". Test:
   `test_a_pass_that_used_its_whole_total_is_used_up` (Task 2).
4. **Bonuses:** a share bonus granted later raises the total, and a cancelled one doesn't count. Test:
   `test_total_counts_live_bonuses_only` (Task 1).
5. **A stopped pass on a busy account:** the status line still warns "used up for now". Test:
   `test_status_line_says_used_up_for_now_when_the_week_is_full` (Task 4).

---

### Task 1: Week records, legacy seed and `pass_left`

**Files:**
- Modify: `src/claude_proxy/db.py` (DDL list near line 498, `_migrate`)
- Modify: `src/claude_proxy/capacity.py` (after `_debt`, ~line 75)
- Modify: `src/claude_proxy/gateway.py:47` (call the seed at startup, beside `seed_prices`)
- Test: `tests/test_pass_one_allowance.py` (new)

**Interfaces:**
- Produces:
  - Table `pass_week_use(ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE, week_end INTEGER NOT NULL,
    rate REAL, capacity REAL NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(ticket_id, week_end))`. `rate` is NULL
    only when the account has no observed 7-day rate at all.
  - Columns `ticket_moves.used_before REAL` (pass points, NULL for moves before this change), `tickets.legacy_pts REAL`
    and `tickets.legacy_since INTEGER` (both NULL unless seeded).
  - `pass_borrows` stays. It is now read only by the seed (`_legacy_debt`) and never written.
  - `capacity.seed_legacy(conn, cfg, now) -> int`. It runs at startup, is idempotent, and returns the passes seeded.
    For every non-cancelled pass with `db.TICKET_EFFECTIVE_END > now`, `legacy_since IS NULL`, and a start before its
    account's current week start (`tickets.week_bounds`), it sets:
    - `legacy_since` = that week start;
    - `legacy_pts` = Σ `_pass_cap` over the pass's span before `legacy_since`, plus
      `_legacy_debt(conn, cfg, t, legacy_since, 100, now) × 100 / _capacity(att, now)`.
    That is the old rule for weeks already over (what was left then is gone). The week current at deploy and every week
    after it are measured, so carry-over starts with the deploy week. *(This is slightly more generous than the spec's
    "first week after deploy", and it removes the need for a cutoff setting. Fresh databases seed nothing.)*
  - `capacity.pass_total(conn, t) -> float`: pass points over the pass's whole span, plus every non-cancelled share
    bonus's `share_pct × days ÷ 7`.
  - `capacity.pass_left(conn, cfg, t, week_start: float, now: float) -> float`: pass points left at `week_start`, ≥ 0.
  - `capacity.write_week_use(conn, t_id: int, week_end: float, rate: float | None, capacity_: float, now: float) -> None`:
    an upsert that matches an existing row within `quota.RESET_TOLERANCE_S` of `week_end`, as the old `pass_borrows`
    write did.
  - `capacity._debt` is renamed `_legacy_debt` (same body).

`pass_left` algorithm (the one the tests pin). It never uses a 7-day grid; the pass's own rows chain its past spans:
```
floor = max(t.starts_at, t.legacy_since or 0, m.moved_at for the latest move m with used_before not NULL)
used  = (t.legacy_pts or 0) + (m.used_before or 0)
prev  = floor
for row in pass_week_use rows of t with floor < week_end <= week_start + RESET_TOLERANCE_S, ordered by week_end:
    span  = (prev, row.week_end]
    used += _weighted_since(..., span, t.id) / row.rate * 100 / row.capacity          if row.rate
            quota.attributed_since(..., span, t.id) * 100 / row.capacity           otherwise
    prev  = row.week_end
return max(0, pass_total(t) - used)
```
- Carry (`carry_7d_pts`) is never added here. Moves are frozen in `used_before` (Task 3).
- Memoize `pass_left` in-process, keyed `(ticket_id, week_start, count and max(updated_at) of its rows,
  latest move id)`. A week that is over never changes, so `reserved()` stays cheap even though it calls `pass_left`
  for every pass. This stands in for the spec's batched queries.

- [ ] **Step 1: Write failing tests** in `tests/test_pass_one_allowance.py`, reusing `seeded`, `grant`, `req`, `at`, `piece`
  from `tests/test_pass_borrow.py` / `tests/test_tickets_limits.py`:
  - `test_total_counts_live_bonuses_only`: a week pass (share 5) plus a bonus of 2 for 1 day, plus a cancelled bonus of 9
    → `pass_total == piece(5, 7*DAY) + piece(2, DAY)`.
  - `test_unused_week_leaves_its_piece`: a week pass starting 2 days before `RESET7`, no rows →
    `pass_left(at RESET7) == pytest.approx(pass_total)`.
  - `test_past_week_use_is_fixed_at_its_recorded_rate_and_capacity`: 400 tokens in week 1, row at rate 1000 and capacity
    100 → left == total − 0.4, still after `quota.observed_rate` is monkeypatched to 500 and `_capacity` to 80.
  - `test_rate_less_week_uses_attributed_points`: a row with `rate=None, capacity=100` and `quota.attributed_since`
    monkeypatched to 0.3 → left == total − 0.3.
  - `test_reset_shifted_by_hours_refills_nothing`: a row at `RESET7`, then snapshots reporting a reset 5 hours later →
    left at the new week start is still total − week 1's use.
  - `test_seed_legacy_counts_old_weeks_as_their_pieces`: a pass started 9 days before the current week start, no rows,
    run `seed_legacy` → `legacy_pts == piece(5, 9*DAY)`, and a second run seeds 0.
  - `test_seed_legacy_skips_fresh_databases_and_new_passes`: a pass starting inside the current week → `legacy_since IS NULL`.

- [ ] **Step 2: Run** `uv run pytest tests/test_pass_one_allowance.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement** the DDL, migration (add the columns if missing), `seed_legacy` and its call in
  `gateway.py`, `pass_total`, `pass_left` with its memo, `write_week_use`, and the rename (update callers).

- [ ] **Step 4: Run** the new tests, then the full suite. Expected: new tests PASS, the rest unchanged.

- [ ] **Step 5: Commit** `db.py capacity.py gateway.py tests/test_pass_one_allowance.py`: "Pass week-use records and pass_left (one-allowance spec)".

### Task 2: Limits use the one-allowance rule

**Files:**
- Modify: `src/claude_proxy/limits.py` (`LimitState` ~line 60, `_ticket_7d` 275–333, `pass_states` docstring, `evaluate` ~690–700)
- Modify: `src/claude_proxy/capacity.py` (`_own`, ~line 232)
- Test: `tests/test_pass_one_allowance.py`; update `tests/test_pass_borrow.py`, `tests/test_review_limits.py` and any other test that encodes the split

**Interfaces:**
- Consumes: `capacity.pass_left`, `capacity.write_week_use` (Task 1).
- Produces: `LimitState.capacity: float | None` (set by `_ticket_7d`); `LimitState.own` = min(piece, left) in account
  points; `LimitState.own_pts` removed; `st.spent` = exceeded and `st.current >= left × capacity / 100 − 1e-9`.

Rule in `_ticket_7d` (any length):
```
left_pts = pass_left(conn, cfg, t, week_start, now) * capacity / 100
own      = min(cap * capacity / 100, left_pts)
limit    = own; if borrow and live data and st.current >= own and left_pts > own and (F := _free_room(...)) is not None:
               limit = min(left_pts, max(own, st.current + F))
```
`left_pts` adds the move carry `c7` when the latest move (with `used_before`) falls inside the current week: `used_before`
already counts the pre-move use and `st.current` counts it again as `c7`.

In `evaluate`, replace the `pass_borrows` write with `write_week_use` every time a pass is picked to serve, with the
account's `quota.observed_rate(..., "7d", ...)` (NULL only when there is none) and `wk.capacity`. Write on stale
snapshots too. Make `_ticket_7d` always set `st.capacity`, including on its zero-use early return. `capacity._own` becomes
`min(part, pass_left(...)) * scale / 100`, where `part` is its existing piece with future bonuses.

- [ ] **Step 1: Write failing tests** in `tests/test_pass_one_allowance.py`:
  - `test_small_first_part_week_pass_uses_its_whole_total_on_an_empty_account`: a week pass starting 2 hours before
    `RESET7`, 0.1 points used → `week(...).limit == pytest.approx(piece(5, 7*DAY))`.
  - `test_unused_piece_carries_into_the_next_week`: a week pass, no use in week 1. After the reset, with use past its
    piece, limit == left (the whole pass less 0).
  - `test_full_account_gives_min_of_piece_and_left`: `borrow_margin_pct = 99` → limit == min(piece, left).
  - `test_a_pass_that_used_its_whole_total_is_used_up`: use == total before the last week → `spent(st)` is True, and `evaluate` returns 402.
  - `test_a_wobbling_reset_keeps_one_week_record`: two evaluates whose snapshots report resets 30 s apart → one `pass_week_use` row.
  - `test_every_served_request_records_the_week`: one allowed request with no borrowing → one row with rate 1000.
  - `test_week_served_on_stale_snapshots_is_recorded`: the newest snapshot is older than `stale_after_s` and there is a rate → evaluate writes a row.
  - `test_first_request_of_a_week_records_the_rate`: the zero-use early return path still writes the observed rate, not NULL.
  - `test_borrowing_keeps_bobs_reserved_room`: `capacity.reserved` restricted to bob, before and after alice borrows → equal, and bob's own is unchanged.
  - `test_day_pass_unused_first_part_carries_into_the_second`: a day pass using 0 before the reset → after the reset, `left == OWN + NEXT`.

- [ ] **Step 2: Run** the new tests. Expected: FAIL.

- [ ] **Step 3: Implement** the rule above. Remove the `t["length"] == "day"` conditions and the `pass_borrows` write and reads.

- [ ] **Step 4: Run** the full suite. Fix tests that encode the split by updating their expectations to the new rule,
  not by changing code. For example, "only a day pass borrows" now borrows, and "debt carries nowhere" becomes
  "left floors at 0". Delete tests whose whole subject is gone (pass_borrows rows). List every changed or deleted test
  in the commit message. Expected: all PASS.

- [ ] **Step 5: Commit** `limits.py capacity.py tests/`: "Every pass is one allowance: carry-over and borrowing ahead within free room".

### Task 3: Moving a pass freezes its past use

**Files:**
- Modify: `src/claude_proxy/tickets.py` (`move`, ~lines 1298–1312)
- Test: `tests/test_pass_move.py`

**Interfaces:**
- Consumes: `capacity.pass_total`, `capacity.pass_left` (Task 1).
- Produces: `ticket_moves.used_before = (pass_total(old t) − pass_left(old t, old week_start, now) + u × 100 / cap_old)
  × f7o / f7n` in pass points for a started pass (u and cap_old are the old account's `_ticket_7d` current and
  capacity), else 0. This freezes the current week too, as the spec says. `carry_7d_pts` keeps its job for the current
  week's limit only (Task 2 adds it back to `left_pts`). Keep the `UPDATE pass_borrows` line: legacy rows must stay in
  the account's units.

- [ ] **Step 1: Write failing tests** in `tests/test_pass_move.py`:
  - `test_move_freezes_past_weeks_use`: a week pass that used 0.4 in a past week, moved between accounts with the same
    plan factor → `used_before == pytest.approx(0.4)`, and on the new account `pass_left == total − 0.4`.
  - `test_move_counts_each_token_once`: 0.2 used this week before the move, 0.1 after → at the next reset on the new
    account, left == total − past − 0.3. During the move week, the limit on an empty account == left before the move − 0.2 + 0.2 (the carry isn't counted twice).
  - `test_move_on_a_rate_less_account_counts_each_token_once`: the same with no observed rate.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement** as in Interfaces.
- [ ] **Step 4: Run** the full suite. The existing `pass_borrows` move tests (lines ~72, ~180) still hold. Expected: all PASS.
- [ ] **Step 5: Commit** `tickets.py tests/test_pass_move.py`: "A moved pass freezes its past use (one-allowance spec)".

### Task 4: One meter and no parts in the UI, status line and terms

**Files:**
- Modify: `src/claude_proxy/limits.py` (`pass_weeks`, 356–410)
- Modify: `src/claude_proxy/web.py` (`_ticket_weeks_text`, 2790–2806)
- Modify: `src/claude_proxy/tickets.py` (`TERMS` l1/split/halves, `_terms` 99–140, `order_split` 229–245; `price_table`'s `week_split` at ~1635 follows `order_split`)
- Check: `src/claude_proxy/passcard.py:111` (`split_now` follows `order_split`, so no code change is expected)
- Modify: `src/claude_proxy/static/app.js` (`passParts`/weeks helpers 445–490, pass card 1016–1035, grant dialog 1934)
- Modify: `src/claude_proxy/static/i18n.js` (en + fa: `ord.terms_l1`, `ord.split`, `ord.split_week`, `lim.part_*` keys left unused)
- Test: `tests/test_pass_one_allowance.py`, existing `tests/test_tickets_limits.py`, `tests/test_i18n.py`

**Interfaces:**
- Consumes: `LimitState` from Task 2, `capacity.pass_total`/`pass_left`.
- Produces: `pass_weeks(...)` → `{"weeks": [{"pct": 100*current.current/current.limit, "state": "current", "share": 1.0}],
  "ticket_pct": min(100, 100*(total − left + u)/total), "ends_in": ..., "length": ...}`. `ticket_pct` is computed in
  pass points (u = current.current × 100 / current.capacity); `pct` is computed in account points.
  `order_split` → `[1.0]` for every length (keep `resets`).

- [ ] **Step 1: Write failing tests:**
  - `test_pass_weeks_is_one_entry_with_whole_use`: a week pass across a reset, 0.4 of its points used in a past week
    and 0.1 this week → `len(weeks) == 1` and `ticket_pct == pytest.approx(100*0.5/total)`.
  - `test_status_line_says_used_up_for_now_when_the_week_is_full`: weeks `[{"pct": 100, "state": "current"}]`,
    ticket_pct 40 → `_ticket_weeks_text` starts with "used up for now (100%) · ".
  - `test_terms_have_no_parts_for_any_length`: for each of day, week and month, in en and fa, `tickets.terms_text(...)`
    contains the `split_one` sentence (dated) and not the `split` one; without quota data, the `open` sentence.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - `_ticket_weeks_text`: one entry → the "used up for now" prefix when `pct >= 100`, else the ticket text.
  - `_terms`: no code change. `order_split` returning `[1.0]` takes the existing one-part branch, which keeps the dated
    `split_one` line and the timezone line. The no-data branch uses `w["open"]` for every length.
  - `app.js`: delete the `dayAcross`/`inParts`/split-bar code paths and the `day ?` branch at 1934. Keep the one-part
    path.
  - Remove the i18n keys and `TERMS` entries nothing uses any more, from both languages.
- [ ] **Step 4: Run** the full suite, then check the dashboard locally (see memory: seeded dev gateway on :18081). A
  week pass across a reset shows one meter and no split bar, in English and Persian. Expected: all PASS, and no "part"
  text on the pass card or in the order dialog.
- [ ] **Step 5: Commit** the files above: "One meter and no parts on the dashboard, status line and terms".
