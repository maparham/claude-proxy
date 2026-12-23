"""Which subscription account serves a request: its serving pass's. Users are not tied to a subscription; only passes
are. With no running pass an admin, or anyone while passes are off (tickets.enabled false), is served from an automatic
pick (`auto_account`); anyone else is refused. A request never moves to another account, whatever state its own is in."""
from __future__ import annotations

import sqlite3
import time

from . import limits, tickets

NO_PASS = "no_pass"   # rejected_by: no running pass, passes on, and not an admin
NO_PASS_MSG = "You have no running pass. Buy one on your dashboard to continue."
NO_LINKED_MSG = "No subscription account is linked."


def auto_account(conn: sqlite3.Connection, cfg, user_id: int, now: float) -> str | None:
    """The account serving a pass-less request: the one picked last (users.account), kept while it stays linked and
    active so the prompt cache survives; else the account with the most free room, remembered."""
    row = conn.execute("SELECT u.account FROM users u JOIN credentials c ON c.backend='oauth' AND c.account=u.account "
                       "WHERE u.id=? AND c.state='active'", (user_id,)).fetchone()
    if row is not None:
        return row[0]
    from . import placement   # here, not at the top: placement imports capacity, which needs the whole ticket stack
    account = placement.best_account(conn, cfg, now)
    if account is not None:
        conn.execute("UPDATE users SET account=? WHERE id=?", (account, user_id))
        return account
    # None active: the remembered one, else any linked, so the request meets its "needs login" (a 503), not a refusal.
    row = conn.execute("SELECT c.account FROM credentials c LEFT JOIN users u ON u.id=? AND u.account=c.account "
                       "WHERE c.backend='oauth' ORDER BY u.id IS NULL, c.account LIMIT 1", (user_id,)).fetchone()
    return row[0] if row else None


def auto_served(cfg, user: dict) -> bool:
    """Whether the user's pass-less requests get an automatic pick (auto_account) rather than a refusal."""
    return user.get("role") == "admin" or not cfg.tickets.enabled


def account_for(conn: sqlite3.Connection, cfg, user: dict, now: float | None = None, served: dict | None = None) -> str | None:
    """The account the user's allowed request goes to, None when there is none (refused). `served`: limits.evaluate's,
    naming the pass it picked. Token counts and the model list are allowed without picking a pass; they go where the
    user's next message would most likely go, the first of their running passes in serving order."""
    now = time.time() if now is None else now
    if served and served.get("account"):
        return served["account"]
    run = tickets.running(conn, user["id"], now)
    if run:
        return limits.pass_order(conn, user["id"], run)[0]["account"]
    if auto_served(cfg, user):
        return auto_account(conn, cfg, user["id"], now)
    return None
