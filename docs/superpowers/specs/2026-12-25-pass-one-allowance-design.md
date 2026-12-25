# A pass is one allowance: no split at the weekly reset

- **Date:** 2026-12-25
- **Status:** draft, waiting for approval.
- **Builds on:** `2026-10-30-pass-borrow-across-reset.md` (borrowing, free room, `pass_borrows`),
  `2026-11-04-pass-capacity-in-points.md` (`reserved`, `room`, selling), `2026-10-13-ticket-weekly-pieces.md` (pieces).
- **Overrides:** 10-13 §1.1 ("pieces cannot be borrowed from") for every pass, and 10-30's "day passes only" and
  "nothing carries further". 10-30's free-room rule and margin stay as they are.

## Why

A pass that crosses Anthropic's weekly reset is split into parts, and whatever is left of a part at the reset is lost.
A small part, like an 11% first part, runs out before the user has done much, and then they wait for the reset. With
few users on the account, the room this protects is almost always free anyway. The goal is to make passes less
restrictive and to raise user satisfaction: a pass should feel like one allowance, usable whenever the user likes
until it ends.

## Goals, non-goals, anti-goals

- **Goal:** every pass (day, week, month) is one pool. Unused allowance carries past each reset, and use in one week
  can draw on later weeks.
- **Goal:** no setting to switch. The rule loosens by itself while the account has room and tightens as it fills.
- **Goal:** the dashboard, order dialog and emails stop talking about parts.
- **Non-goal:** the 5-hour limit. It still caps bursts at the pass's 5-hour share.
- **Non-goal:** changing how passes are sold (`sold_by_week`, the room check at purchase).
- **Anti-goal:** one user's carried-over or borrowed use pushes another pass below what it's guaranteed, or pushes the
  account into Anthropic's block. That would be a failure even if everything else works.
- **Anti-goal:** a pass using more than its total.

## Approaches considered

1. **One allowance, guarded by free room (picked).** Each week the pass has a guaranteed floor (its piece, as today)
   and may go beyond it as far as the week's free room allows, up to what's left of the pass. It's safe at any number of
   users and needs no toggle. It costs the most to build: a per-week record of use for every pass, not only day passes.
2. **A switch that turns the split off.** Simpler, but nothing protects other users once the account gets busy, and
   someone has to remember to turn it back on. Rejected.
3. **Merge only small parts (under 20%).** The first idea. It helps only the small-part case, and the split stays for
   everything else. Rejected once the user asked to drop the split entirely.

## The rule

Units: as `_pass_cap` measures it, i.e. **pass points before capacity scaling**. A pass's **total** is `_pass_cap` over
its whole span (its share × days ÷ 7, plus its share bonuses). Using unscaled points keeps the total fixed while capacity
and the observed rate change from week to week.

For the current week:

- **Left (R):** total − what the pass used in its past weeks (§Records), floored at 0.
- **Piece:** `_pass_cap` over the pass's span in this week, as today.
- **Own (the guaranteed floor):** min(piece, R). This is what `reserved()` holds for the pass. It replaces
  "piece − debt".
- **Limit:** `min(R, max(own, u + F))`, where u is its use this week and F is the free room of 10-30 §1 (U, others'
  reserved, margin `tickets.borrow_margin_pct`). Here u, F and the limit are converted to unscaled points with this
  week's capacity, then compared.

What follows from that:
- **Carry-over:** an unused piece adds to R, so later weeks can go past their piece by using it, while there's room.
- **Borrowing ahead:** a week can go past its piece into later weeks' share, while there's room. Later weeks' own then
  shrinks (min(piece, R)), so less is reserved for them.
- **Busy account:** F is 0, the limit is own, and the pass behaves as it does today, except that its own may be smaller
  if it borrowed ahead.
- **No borrowing:** with a stale snapshot, no rate, the young-account path, or margin ≥ 100, the limit is own (10-30 §2).
- **Computed only when needed:** F is computed only when u ≥ own, as today.

## Records: what a past week used

Use in a past week has to be fixed at the time, because the rate and capacity change after the reset (10-30 §3's
reasoning). Generalize `pass_borrows` into a per-week record for **every** pass, written by `limits.evaluate` whenever a
pass serves a request (not only while borrowing), last write before the reset wins:
`(ticket_id, week_end, rate, capacity, updated_at)`.

- **A past week's use:** the pass's weighted tokens in (that week's span within the pass, week_end] ÷ rate, converted
  to unscaled points with the stored capacity. Moves count their carry, as `_ticket_7d` does today.
- **A past week with no record:** the pass didn't serve in it, so its use is 0.
- **Passes running at deploy:** their past weeks have no records. Each one counts as its **whole piece used** (the old
  rule: what was left then is gone). Carry-over starts at the first week after deploy. *(My call: it's conservative and
  never gives a pass more than it had under the old rule.)*
- **Existing day-pass rows** (own_pts, rate): convert them in the migration, or treat a running day pass like the other
  passes running at deploy. *(Left to the builder; either is fine.)*
- **A week served with no rate** (the young-account path, where `_ticket_7d` uses `quota.attributed_since`): the record
  stores the attributed points used so far, in unscaled points, at each write, in place of the rate. That week's use is
  the last value written. *(My call: young accounts are exactly the low-user case this is for, so counting such a week
  as its full piece would quietly bring the split back. Counting it as 0 could go past the total.)*
- **A pass moved to another account** (`tickets.move`): the two accounts' weeks don't line up. At the move, freeze what
  the pass has used so far (its past weeks plus the current week up to the move) as one number in unscaled points,
  converted by the plan factor that `move` already applies to `share_pct`. Store it on the move row. After the move,
  R = total (in the new terms) − frozen − the use recorded in the new account's weeks after the move. The move's
  existing `carry_7d_pts` keeps its job for the current week's limit only, and is not counted again in R. *(My call:
  every token is counted once, in exactly one place.)*

Reading the records for all passes on the account (for `reserved`) stays batched: one query for the records, one for
bonuses, as 10-30 §3 asks.

## What else changes

- **`spent` / `gone` / `used_up`:** a pass is used up when R reaches 0 (or its 7-day limit is hit and it ends before the
  reset). A pass at its limit because the account is busy is "used up for now" and continues at the reset, as today's
  message says.
- **`pass_weeks` / `ticket_weeks`:** the statusline and dashboard show one meter, the whole pass's use
  ((total − R + u) ÷ total). The per-week list can stay internal, or go if nothing else reads it.
- **Dashboard (`app.js`, the pass card ~line 1016):** no split bar and no "second part" line for any pass. Every pass
  reads the way a day pass across the reset reads today.
- **Order dialog and emails (`order_split`, `tickets._terms`, `i18n.js` `ord.split*`, `ord.terms_l1`):** every length
  gets the one-allowance line ("Your whole pass is usable until it ends") in English and Persian. *(My call: no line
  about busy accounts. The floor equals today's guarantee, so nothing promised before is taken away.)*
- **Selling:** unchanged. Future weeks are still capped by their promised pieces, which stays conservative, because a
  pass that borrowed ahead reserves less than its piece.
- **Admin's week view (`week_use`):** "may still draw" uses the new own.

## Tests the builder should cover

1. With the account empty, an 11%-first-part week pass uses its whole total before the reset (5-hour limit aside).
2. A piece left unused in week 1 is usable in week 2, on top of week 2's piece, while there's room.
3. With F = 0, a pass gets exactly min(piece, R).
4. Another pass's guaranteed own is never reduced by someone else's borrowing (the free-room check holds).
5. A pass that borrowed its whole total early has R = 0, and `spent` is true even though weeks remain.
6. Changing the rate or capacity after the reset doesn't change a past week's recorded use.
7. A pass running at deploy: its past weeks count as fully used, and its current week behaves as before.
8. Day passes follow the general rule (the two-part case of it), so an unused first part now carries into the second.
   Rewrite the day-pass tests that expect the leftover to be lost. *(My call: day passes get carry-over too. One rule for
   every pass is the point of the change.)*
10. A pass moved mid-pass counts every token once: frozen use at the move, plus the new account's records after it.
11. On a young account (no rate), a past week's use comes from its recorded attributed points.
9. The order dialog, emails and dashboard show no parts in either language.

## Left to the builder

- The table shape (alter `pass_borrows` or replace it) and the migration.
- Whether `pass_weeks` keeps its per-week list.
- Whether to write the per-week record on every served request or throttle it (e.g. once a minute per pass), as long
  as the last write before the reset is close enough to the reset.
