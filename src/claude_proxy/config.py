from __future__ import annotations

import fnmatch
import logging
import os
import re
import tomllib
from dataclasses import dataclass, field, fields, replace

from .plans import DEFAULT_FACTORS

logger = logging.getLogger("claude_proxy")

def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def gateway_home() -> str | None:
    """`~/.claude-gateway` if it exists: the default home of the database and the credential key."""
    path = os.path.join(os.path.expanduser("~"), ".claude-gateway")
    return path if os.path.isdir(path) else None


def _default_db() -> str:
    if os.environ.get("CLAUDE_PROXY_DB"):
        return os.environ["CLAUDE_PROXY_DB"]
    home = gateway_home()
    return os.path.join(home, "claude_proxy.db") if home else "claude_proxy.db"


class ConfigError(Exception):
    pass


@dataclass
class ListenerConfig:
    host: str = field(default_factory=lambda: _env("CLAUDE_PROXY_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(_env("CLAUDE_PROXY_PORT", "8080")))
    dashboard_host: str = field(default_factory=lambda: _env("CLAUDE_PROXY_DASHBOARD_HOST", "127.0.0.1"))
    dashboard_port: int = field(default_factory=lambda: int(_env("CLAUDE_PROXY_DASHBOARD_PORT", "8081")))
    # Set when the dashboard is served over TLS (e.g. behind Caddy) so the session cookie is Secure.
    secure_cookies: bool = field(default_factory=lambda: _env("CLAUDE_PROXY_SECURE_COOKIES", "0") == "1")
    # Where people reach the two listeners (e.g. through a tunnel); needed for sign-up and `claude-gateway on`
    # authorizing in the browser: the install command, the authorize link and the origin Clerk tokens must come from.
    public_url: str = ""
    dashboard_url: str = ""
    # Optional: another host (e.g. the apex domain) that serves the public home page; its sign-in links and install
    # commands go on to dashboard_url, since Clerk's tokens are made for that origin only.
    home_url: str = ""
    # Optional: a second address for the API (e.g. a relay in the users' own country, reached when public_url is
    # blocked or down). gclaude learns it from the dashboard and starts on it when public_url does not answer.
    relay_url: str = ""


@dataclass
class UpstreamConfig:
    base_url: str = field(default_factory=lambda: _env("CLAUDE_PROXY_UPSTREAM", "https://api.anthropic.com"))
    timeout_s: float = 600.0


@dataclass
class CredentialConfig:
    client_id: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_CLIENT_ID", "9d1c250a-e61b-44d9-88ed-5944d1962f5e"))
    # Values as used by Claude Code 2.1.280 for a claude.ai (subscription) login.
    authorize_url: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_AUTHORIZE_URL", "https://claude.com/cai/oauth/authorize"))
    token_url: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_TOKEN_URL", "https://platform.claude.com/v1/oauth/token"))
    scopes: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_SCOPES",
        "org:create_api_key user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload user:plugins"))
    refresh_scopes: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_REFRESH_SCOPES",
        "user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload user:plugins"))
    beta_flag: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_BETA", "oauth-2025-04-20"))
    usage_url: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_USAGE_URL", "https://api.anthropic.com/api/oauth/usage"))
    profile_url: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_PROFILE_URL", "https://api.anthropic.com/api/oauth/profile"))
    redirect_uri: str = field(default_factory=lambda: _env("CLAUDE_PROXY_OAUTH_REDIRECT_URI", "https://platform.claude.com/oauth/code/callback"))
    # Sent only on the gateway's own calls (refresh, usage poll, profile). Proxied requests keep the client's User-Agent.
    user_agent: str = field(default_factory=lambda: _env("CLAUDE_PROXY_USER_AGENT", "claude-code/2.1.280"))


@dataclass
class QuotaConfig:
    poll_idle_s: int = 600       # poll only when no header snapshot arrived for this long
    poll_min_interval_s: int = 180
    poll_max_backoff_s: int = 1800
    stale_after_s: int = 1800    # share limits are skipped when the newest snapshot is older


@dataclass
class SignupConfig:
    """Self-service accounts (sign-up design, 2026-09-26): people sign in with Clerk; a new account gets no credit."""
    enabled: bool = False              # False: Clerk sign-in still links existing accounts, but creates none
    clerk_publishable_key: str = ""    # public; the secret key is CLERK_SECRET_KEY in the environment
    # Clerk "proxy" mode: the browser reaches Clerk's Frontend API at this URL on the dashboard (<dashboard_url>/__clerk),
    # which the gateway forwards to Clerk; from Iran Clerk's own host freezes. Empty: the browser talks to Clerk directly.
    clerk_proxy_url: str = ""
    installer_url: str = "https://raw.githubusercontent.com/maparham/claude-proxy/master/install.sh"
    installer_ps1_url: str = "https://raw.githubusercontent.com/maparham/claude-proxy/master/install.ps1"   # Windows

    def clerk_secret(self) -> str | None:
        return os.environ.get("CLERK_SECRET_KEY") or None


@dataclass
class LimitsConfig:
    # Requests one user may have in flight at once. Limits see only finished requests plus these, so a cost or token
    # limit can be overshot by at most this many requests.
    max_inflight: int = 8


@dataclass
class ApiConfig:
    """API keys on prepaid credit (2026-10-21 spec). No longer used: API keys are pass app keys since the 2026-11-19
    spec. Still parsed so config files with an [api] section keep loading."""
    enabled: bool = False
    max_inflight: int = 4    # per account, unless the admin set its own on the API tab
    rpm: int = 60            # requests per minute per account, likewise


LENGTHS = {"day": 1, "week": 7, "month": 30}   # ticket lengths in days (paid-tickets design, section 3)
ESTIMATE_DAYS = 30   # how far back the daily usage estimates read; retention must keep at least this much


@dataclass
class Tier:
    """A size of slice sold as tickets: its size in Claude Pro weeks and its default USD prices per length.

    `size` is the weekly size: a full Claude Pro week is 1, and on an account whose plan factor is f a pass takes
    size × 100 / f percent of the week (plans.shares). `size_5h` sizes Anthropic's 5-hour window the same way, None
    meaning the same as `size`. The database's sizes (Pricing tab) govern; these only seed a tier that has none."""
    label: str
    size: float
    default_usd: dict[str, float] = field(default_factory=dict)
    size_5h: float | None = None

    def __post_init__(self):
        if isinstance(self.size, bool) or not isinstance(self.size, (int, float)) or not 0 < self.size <= 1000:
            raise TypeError("size must be a number of Claude Pro weeks above 0 and at most 1000")
        if self.size_5h is not None and (isinstance(self.size_5h, bool) or not isinstance(self.size_5h, (int, float))
                                         or not 0 < self.size_5h <= 1000):
            raise TypeError("size_5h must be a number of Claude Pro weeks above 0 and at most 1000")
        if set(self.default_usd) != set(LENGTHS):
            raise TypeError(f"default_usd needs exactly the keys {', '.join(LENGTHS)}")
        for k, v in self.default_usd.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                raise TypeError(f"default_usd.{k} must be a price above 0")


@dataclass
class Currency:
    round_to: float = 0.01

    def __post_init__(self):
        if isinstance(self.round_to, bool) or not isinstance(self.round_to, (int, float)) or self.round_to <= 0:
            raise TypeError("round_to must be a step above 0, e.g. 0.50")


def _default_tiers() -> dict[str, Tier]:
    return {
        "lite": Tier("Lite", 0.05, {"day": 3, "week": 8, "month": 20}),   # 5% of a Claude Pro account
        "standard": Tier("Standard", 0.25, {"day": 12, "week": 35, "month": 100}),
    }


@dataclass
class TicketsConfig:
    """Paid tickets (design 2026-10-03). `enabled` is set when the config file has a [tickets] section."""
    enabled: bool = False
    how_to_buy: str = ""
    how_to_buy_fa: str = ""       # the same in Persian, for buyers who ordered from the Persian page; else how_to_buy
    max_sold_pct: float = 80      # ceiling on what tickets and bonuses may reserve; the rest is headroom; >100 oversells the week
    borrow_margin_pct: float = 5  # points a pass across the weekly reset never borrows into (2026-10-30); 100: no borrowing
    max_sold_5h_pct: float = 100  # ceiling on the summed 5-hour shares of passes running at once (2026-11-04); >100 oversubscribes
    sell_margin_pct: float = 5    # points of the week never sold: requests in flight, rate error, whole-percent reports (2026-11-04)
    tiers: dict[str, Tier] = field(default_factory=_default_tiers)
    currencies: dict[str, Currency] = field(default_factory=dict)   # USD is built in and must not appear here
    turnstile_site_key: str = ""  # public; with TURNSTILE_SECRET, visitors can order from the home page (order requests)

    def turnstile_secret(self) -> str | None:
        return os.environ.get("TURNSTILE_SECRET") or None

    def turnstile_on(self) -> bool:
        return bool(self.turnstile_site_key and self.turnstile_secret())


@dataclass
class EmailConfig:
    """[email] (order requests design, section 6): the SMTP server the order emails go out through."""
    smtp_host: str
    from_: str                    # `from` in the TOML file
    admin_to: str
    smtp_port: int = 587          # 587: STARTTLS; 465: implicit TLS
    smtp_user: str = ""           # empty: no AUTH
    from_fa: str = ""             # the sender of Persian (right-to-left) emails; empty: `from`
    label: str = ""               # the server's name on the Orders tab; empty: smtp_host
    password_env: str = "SMTP_PASSWORD"
    alt: EmailConfig | None = None   # [email.alt]: a second SMTP server, same senders; the admin picks which goes first

    def password(self) -> str | None:
        return os.environ.get(self.password_env) or None

    def name(self) -> str:
        return self.label or self.smtp_host


@dataclass
class ZarinpalConfig:
    """[zarinpal] (payments design, section 2). The merchant ID is a secret: ZARINPAL_MERCHANT_ID in the environment."""
    sandbox: bool = False
    vat_percent: float = 0   # VAT added on top of every price, in every currency; receipts carve it out of the total ("includes … VAT")

    def merchant_id(self) -> str | None:
        return os.environ.get("ZARINPAL_MERCHANT_ID") or None


@dataclass
class TelegramConfig:
    """[telegram] (Telegram bot design, section 2). The bot token and the webhook secret are secrets:
    TELEGRAM_BOT_TOKEN and TELEGRAM_WEBHOOK_SECRET in the environment."""
    bot_username: str = ""
    admin_chat_id: int = 0   # the private admin group (a negative id)
    # Where Telegram delivers updates; empty: <dashboard_url>/telegram/webhook. Set when the dashboard is served from
    # Iran (design 2026-11-14-iran-hosting), which Telegram's servers cannot reach.
    webhook_url: str = ""

    def token(self) -> str | None:
        return os.environ.get("TELEGRAM_BOT_TOKEN") or None

    def webhook_secret(self) -> str | None:
        return os.environ.get("TELEGRAM_WEBHOOK_SECRET") or None


@dataclass
class ChatbotsConfig:
    """[chatbots] (site chatbots design 2026-11-29): a chat box for any website, answering from its crawled pages."""
    enabled: bool = False
    public_url: str = ""   # where the widget and chat app are served (bot.rahkar.pro); https when enabled
    port: int = 0          # the chat app's own listener; 0: not started
    default_model: str = "claude-haiku-5-5"
    turnstile_site_key: str = ""   # public; empty: the chat panel uses [tickets] turnstile_site_key (setting that turns on home-page orders)


@dataclass
class DBConfig:
    path: str = field(default_factory=_default_db)


@dataclass
class Price:
    """USD per million tokens."""
    input: float
    output: float
    cache_write_5m: float | None = None
    cache_write_1h: float | None = None
    cache_read: float | None = None

    def __post_init__(self):
        if self.cache_write_5m is None:
            self.cache_write_5m = self.input * 1.25
        if self.cache_write_1h is None:
            self.cache_write_1h = self.input * 2.0
        if self.cache_read is None:
            self.cache_read = self.input * 0.1


def _default_prices() -> dict[str, Price]:
    # Anthropic first-party API list prices (cached 2026-06-24) and Meta Model API prices.
    # Order matters: the first glob that matches the model wins.
    return {
        "claude-fable-5-2*": Price(8.0, 40.0, cache_read=0.20),
        "claude-mythos-5-2*": Price(8.0, 40.0, cache_read=0.20),
        "claude-fable-5-1*": Price(10.0, 50.0, cache_read=0.25),
        "claude-mythos-5-1*": Price(10.0, 50.0, cache_read=0.25),
        "claude-fable-5*": Price(10.0, 50.0),
        "claude-opus-5-5*": Price(4.0, 20.0, cache_read=0.20),
        "claude-opus-5*": Price(5.0, 25.0),
        # Opus 4 and 4.1 list at three times Opus 4.5 and later: claude-opus-4-0, -4-1-…, -4-2025….
        "claude-opus-4-0*": Price(15.0, 75.0),
        "claude-opus-4-1*": Price(15.0, 75.0),
        "claude-opus-4-2*": Price(15.0, 75.0),
        "claude-opus-4*": Price(5.0, 25.0),
        "claude-sonnet-5-5*": Price(2.0, 10.0, cache_read=0.10),
        "claude-sonnet-5*": Price(2.0, 10.0),
        "claude-sonnet-4*": Price(3.0, 15.0),
        # Haiku 5.5 costs 5x this on prompts over 100K tokens;
        # these estimates have one price per model, so they undercount such prompts.
        "claude-haiku-5-5*": Price(0.10, 0.50, cache_read=0.01),
        "claude-haiku-4*": Price(1.0, 5.0),
        "muse-spark-1.3-contributor*": Price(0.10, 0.20, cache_write_5m=0.10, cache_write_1h=0.10, cache_read=0.002),
        "muse-spark*": Price(1.25, 4.25, cache_write_5m=1.25, cache_write_1h=1.25, cache_read=0.15),
    }


@dataclass
class Pricing:
    prices: dict[str, Price] = field(default_factory=_default_prices)
    # Weighted tokens are API-equivalent cost expressed in units of this model's input tokens.
    reference_model: str = "claude-sonnet-5"

    def price_for(self, model: str | None) -> Price | None:
        m = (model or "").lower()
        for pattern, price in self.prices.items():
            if fnmatch.fnmatchcase(m, pattern.lower()):
                return price
        return None

    def reference_input(self) -> float:
        p = self.price_for(self.reference_model)
        return p.input if p else 1.0

    def newest_models(self) -> dict[str, str]:
        """The highest version of each family Claude Code's /model offers (fable, opus, sonnet) that has a price here,
        as a model id: the price pattern without its trailing *. gclaude makes these its defaults, so adding a price for
        a new model is all it takes to offer it. Patterns that aren't a model id and a * (dated or other globs) don't count."""
        best: dict[str, tuple[tuple[int, ...], str]] = {}
        for pattern in self.prices:
            m = re.fullmatch(r"(claude-(fable|opus|sonnet)-(\d+)(?:-(\d{1,2}))?)\*", pattern.lower())
            if m:
                version = tuple(int(g) for g in m.groups()[2:] if g is not None)
                if m.group(2) not in best or version > best[m.group(2)][0]:
                    best[m.group(2)] = (version, m.group(1))
        return {family: model for family, (_, model) in best.items()}

    def family_costs(self) -> dict[str, float]:
        """Output price per million tokens of the first-listed (newest) price of each family Claude Code's /model
        offers: fable, opus, sonnet. The dashboard quotes their ratios: how much faster one burns a pass than another."""
        out: dict[str, float] = {}
        for pattern, price in self.prices.items():
            m = re.match(r"claude-(fable|opus|sonnet)-", pattern.lower())
            if m and m.group(1) not in out:
                out[m.group(1)] = price.output
        return out


@dataclass
class Route:
    """A third-party provider that speaks the Anthropic Messages wire format."""
    name: str
    base_url: str
    api_key_env: str
    models: list[str]
    model_map: dict[str, str] = field(default_factory=dict)
    strip_headers: list[str] = field(default_factory=lambda: ["anthropic-beta"])
    # Top-level request fields the provider rejects (e.g. Anthropic-only "context_management").
    drop_body_fields: list[str] = field(default_factory=list)
    auth_header: str = "authorization"  # "authorization" (Bearer) or "x-api-key"
    # Per listed model name: {"context": tokens, "output": tokens, "display_name": str}. Supplied by the admin;
    # /v1/models reports the sizes so OpenCode knows the real context window (spec 3.1).
    model_info: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self):
        for name, info in self.model_info.items():
            unknown = set(info) - {"context", "output", "display_name"}
            if unknown:
                raise TypeError(f"model_info[{name!r}]: unknown keys {sorted(unknown)}")
            if ("context" in info) != ("output" in info):
                raise TypeError(f"model_info[{name!r}]: give both context and output, or neither")
            for k in ("context", "output"):
                v = info.get(k)
                if k in info and (isinstance(v, bool) or not isinstance(v, int) or v <= 0):
                    raise TypeError(f"model_info[{name!r}].{k} must be a positive whole number of tokens")

    def listed_models(self) -> list[str]:
        """Globs can't be enumerated, so the models /v1/models lists are the model_map and model_info keys.
        A model that matches `models` but is in neither is still routed, just not listed."""
        return list(dict.fromkeys([*self.model_map, *self.model_info]))

    def matches(self, model: str | None) -> bool:
        return bool(model) and any(fnmatch.fnmatchcase(model, p) for p in self.models)

    def upstream_model(self, model: str) -> str:
        return self.model_map.get(model, model)

    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) or None


def _default_routes() -> list[Route]:
    return [Route(
        name="meta",
        base_url="https://api.meta.ai",
        api_key_env="META_API_KEY",
        models=["muse-spark*"],
        model_map={"muse-spark": "muse-spark-1.3"},
        # 1M window as listed for muse-spark-1.3 by Promptfoo's Meta provider docs and OpenRouter; Meta publishes
        # no output limit for 1.3, so 32000 is a conservative cap.
        model_info={"muse-spark": {"context": 1048576, "output": 32000, "display_name": "Muse Spark 1.3"}},
    )]


_TIER_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")   # an ISO 4217 code, which the dashboard formats amounts with


def _load_tickets(toml_path: str, data: dict) -> TicketsConfig:
    t = TicketsConfig(enabled=True)
    data = dict(data)
    try:
        tiers = data.pop("tiers", None)
        if tiers is not None:
            for tier_id in tiers:
                if not _TIER_ID.match(tier_id):
                    raise ConfigError(f"{toml_path}: tier id {tier_id!r} must be lowercase letters, digits and underscores")
                for k in ("compare", "compare_ratio"):   # the shared plan can change any time, so the admin keeps these current
                    if k in tiers[tier_id]:
                        raise ConfigError(f"{toml_path}: [tickets.tiers.{tier_id}].{k} is set on the dashboard's Pricing tab now; remove it")
                for k, new in (("share_pct", "size"), ("share_5h_pct", "size_5h")):   # passes are sized in Pro weeks now
                    if k in tiers[tier_id]:
                        raise ConfigError(f"{toml_path}: [tickets.tiers.{tier_id}].{k} is now `{new}`, in Claude Pro weeks "
                                          "(share × plan factor ÷ 100)")
            t.tiers = {k: Tier(**v) for k, v in tiers.items()}
        t.currencies = {k.upper(): Currency(**v) for k, v in data.pop("currencies", {}).items()}
    except (TypeError, AttributeError) as e:   # AttributeError: a key that should be a table, e.g. `currencies = 5`
        raise ConfigError(f"{toml_path}: bad [tickets] entry: {e}") from e
    if "USD" in t.currencies:
        raise ConfigError(f"{toml_path}: USD is built in; do not configure it under [tickets.currencies]")
    for code in t.currencies:
        if not _CURRENCY.match(code):
            raise ConfigError(f"{toml_path}: currency {code!r} must be three letters, such as EUR")
    if "enabled" in data:
        raise ConfigError(f"{toml_path}: [tickets].enabled is not a setting: tickets are on while the [tickets] section exists; "
                          "remove the [tickets] section to switch them off")
    plain = [f.name for f in fields(TicketsConfig) if f.name not in ("enabled", "tiers", "currencies")]
    for k, v in data.items():
        if k not in plain:
            raise ConfigError(f"{toml_path}: unknown key [tickets].{k}; [tickets] takes {', '.join(plain)}, "
                              "[tickets.tiers.<id>] and [tickets.currencies.<code>]")
        setattr(t, k, v)
    if isinstance(t.max_sold_pct, bool) or not isinstance(t.max_sold_pct, (int, float)) or not 0 < t.max_sold_pct <= 1000:
        raise ConfigError(f"{toml_path}: [tickets].max_sold_pct must be above 0 and at most 1000")
    if isinstance(t.borrow_margin_pct, bool) or not isinstance(t.borrow_margin_pct, (int, float)) or not 0 <= t.borrow_margin_pct <= 100:
        raise ConfigError(f"{toml_path}: [tickets].borrow_margin_pct must be from 0 to 100")
    if isinstance(t.max_sold_5h_pct, bool) or not isinstance(t.max_sold_5h_pct, (int, float)) or not 0 < t.max_sold_5h_pct <= 1000:
        raise ConfigError(f"{toml_path}: [tickets].max_sold_5h_pct must be above 0 and at most 1000")
    if isinstance(t.sell_margin_pct, bool) or not isinstance(t.sell_margin_pct, (int, float)) or not 0 <= t.sell_margin_pct <= 100:
        raise ConfigError(f"{toml_path}: [tickets].sell_margin_pct must be from 0 to 100")
    if not isinstance(t.turnstile_site_key, str):
        raise ConfigError(f"{toml_path}: [tickets].turnstile_site_key must be a string")
    if not t.tiers:
        raise ConfigError(f"{toml_path}: [tickets] needs at least one tier")
    # A tier too big for a plan is simply never placed on such accounts; only one that fits no plan at all (not even
    # the largest, under the built-in factors) could never be sold, and nothing else would say why.
    f7, f5 = (max(f[b] for f in DEFAULT_FACTORS.values()) for b in ("7d", "5h"))
    for tid, tier in t.tiers.items():
        if tier.size * 100 / f7 > t.max_sold_pct:
            raise ConfigError(f"{toml_path}: [tickets.tiers.{tid}] size {tier.size:g} fits no plan: it is "
                              f"{tier.size * 100 / f7:g}% of the largest, above [tickets].max_sold_pct {t.max_sold_pct:g}")
        s5 = tier.size_5h if tier.size_5h is not None else tier.size
        if s5 * 100 / f5 > t.max_sold_5h_pct:
            raise ConfigError(f"{toml_path}: [tickets.tiers.{tid}] 5-hour size {s5:g} fits no plan: it is "
                              f"{s5 * 100 / f5:g}% of the largest, above [tickets].max_sold_5h_pct {t.max_sold_5h_pct:g}")
    return t


def _email_server(toml_path: str, section: str, data: dict, keys: dict, required: tuple) -> dict:
    """One SMTP server's keys, checked: unknown, missing and mistyped keys are refused."""
    for k in data:
        if k not in keys:
            raise ConfigError(f"{toml_path}: unknown key [{section}].{k}; [{section}] takes {', '.join(keys)}")
    for k in required:
        if not data.get(k):
            raise ConfigError(f"{toml_path}: [{section}].{k} is required")
    for k, kind in keys.items():
        v = data.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, kind)):
            raise ConfigError(f"{toml_path}: [{section}].{k} must be a {'whole number' if kind is int else 'string'}")
    if "smtp_port" in data and not 0 < data["smtp_port"] < 65536:
        raise ConfigError(f"{toml_path}: [{section}].smtp_port must be a port number")
    return {("from_" if k == "from" else k): v for k, v in data.items()}


def _load_email(toml_path: str, data: dict) -> EmailConfig:
    server = {"smtp_host": str, "smtp_port": int, "smtp_user": str, "label": str, "password_env": str}
    data = dict(data)
    alt = data.pop("alt", None)
    if alt is not None and not isinstance(alt, dict):
        raise ConfigError(f"{toml_path}: [email].alt must be a table, [email.alt]")
    e = EmailConfig(**_email_server(toml_path, "email", data, server | {"from": str, "admin_to": str, "from_fa": str},
                                    ("smtp_host", "from", "admin_to")))
    if alt is not None:   # the same senders and admin address, through another server
        a = _email_server(toml_path, "email.alt", alt, server, ("smtp_host",))
        e.alt = replace(e, **{"smtp_port": 587, "smtp_user": "", "label": "", "password_env": "SMTP_PASSWORD"} | a)
    for s in (e, e.alt):
        if s is not None and s.smtp_user and not s.password():
            logger.warning("[email] %s: smtp_user is set but %s is not in the environment; its emails will fail", s.name(), s.password_env)
    return e


@dataclass
class Config:
    listener: ListenerConfig = field(default_factory=ListenerConfig)
    upstream: UpstreamConfig = field(default_factory=UpstreamConfig)
    credential: CredentialConfig = field(default_factory=CredentialConfig)
    quota: QuotaConfig = field(default_factory=QuotaConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    db: DBConfig = field(default_factory=DBConfig)
    signup: SignupConfig = field(default_factory=SignupConfig)
    tickets: TicketsConfig = field(default_factory=TicketsConfig)
    email: EmailConfig | None = None      # None without an [email] section: no mail is sent
    zarinpal: ZarinpalConfig | None = None   # None without a [zarinpal] section: no online payment
    telegram: TelegramConfig | None = None   # None without a [telegram] section: no bot
    chatbots: ChatbotsConfig = field(default_factory=ChatbotsConfig)
    pricing: Pricing = field(default_factory=Pricing)
    routes: list[Route] = field(default_factory=_default_routes)
    retention_days: int = 180
    keep_usage: bool = False   # never delete requests, quota snapshots or session titles, whatever retention_days says
    config_file: str | None = None

    def route_for(self, model: str | None) -> Route | None:
        for r in self.routes:
            if r.matches(model):
                return r
        return None

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        cfg = cls()
        toml_path = path or os.environ.get("CLAUDE_PROXY_CONFIG")
        if not toml_path:
            return cfg
        if not os.path.exists(toml_path):
            raise ConfigError(f"config file not found: {toml_path}")
        try:
            with open(toml_path, "rb") as f:
                data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{toml_path}: {e}") from e

        sections = {"listener": cfg.listener, "upstream": cfg.upstream, "credential": cfg.credential,
                    "quota": cfg.quota, "limits": cfg.limits, "db": cfg.db, "signup": cfg.signup}
        for name, target in sections.items():
            for k, v in data.get(name, {}).items():
                if not hasattr(target, k):
                    raise ConfigError(f"{toml_path}: unknown key [{name}].{k}")
                setattr(target, k, v)
        proxy = cfg.signup.clerk_proxy_url.rstrip("/")
        if proxy and (not proxy.startswith("https://") or proxy != f"{cfg.listener.dashboard_url.rstrip('/')}/__clerk"):
            raise ConfigError(f"{toml_path}: [signup] clerk_proxy_url must be <[listener] dashboard_url>/__clerk over https, "
                              "where the dashboard serves Clerk's proxy")
        if "retention_days" in data:
            cfg.retention_days = int(data["retention_days"])
        if "keep_usage" in data:
            cfg.keep_usage = bool(data["keep_usage"])
        if "pricing" in data:
            p = data["pricing"]
            if "reference_model" in p:
                cfg.pricing.reference_model = p["reference_model"]
            for pattern, spec in p.get("models", {}).items():
                cfg.pricing.prices = {pattern: Price(**spec), **cfg.pricing.prices}
        if "routes" in data:
            try:
                cfg.routes = [Route(**r) for r in data["routes"]]
            except TypeError as e:
                raise ConfigError(f"{toml_path}: bad [[routes]] entry: {e}") from e
        if "tickets" in data:
            cfg.tickets = _load_tickets(toml_path, data["tickets"])
            if cfg.retention_days < ESTIMATE_DAYS:   # cleanup would delete what the 30-day usage estimates read
                raise ConfigError(f"{toml_path}: retention_days must be at least {ESTIMATE_DAYS} while [tickets] is on; "
                                  "the usage estimates read that many days")
            if cfg.tickets.turnstile_site_key and not cfg.tickets.turnstile_secret():
                logger.warning("[tickets] turnstile_site_key is set but TURNSTILE_SECRET is not in the environment; "
                               "visitors cannot order from the home page")
        if "api" in data:   # no longer used (2026-11-19): parsed so existing config files still load
            a = dict(data["api"])
            if "enabled" in a:
                raise ConfigError(f"{toml_path}: [api].enabled is not a setting: the API is on while the [api] section "
                                  "exists; remove the [api] section to switch it off")
            cfg.api = ApiConfig(enabled=True)
            for k, v in a.items():
                if k not in ("max_inflight", "rpm"):
                    raise ConfigError(f"{toml_path}: unknown key [api].{k}; [api] takes max_inflight, rpm")
                if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                    raise ConfigError(f"{toml_path}: [api].{k} must be a whole number of at least 1")
                setattr(cfg.api, k, v)

        if "email" in data:
            cfg.email = _load_email(toml_path, data["email"])
        if "zarinpal" in data:
            z = data["zarinpal"]
            if set(z) - {"sandbox", "vat_percent"} or not isinstance(z.get("sandbox", False), bool):
                raise ConfigError(f"{toml_path}: [zarinpal] takes only sandbox = true/false and vat_percent; the merchant ID is "
                                  "ZARINPAL_MERCHANT_ID in the environment")
            vat = z.get("vat_percent", 0)
            if isinstance(vat, bool) or not isinstance(vat, (int, float)) or not 0 <= vat < 100:
                raise ConfigError(f"{toml_path}: [zarinpal] vat_percent must be a number from 0 to under 100")
            cfg.zarinpal = ZarinpalConfig(sandbox=z.get("sandbox", False), vat_percent=float(vat))
        if "telegram" in data:
            tg = data["telegram"]
            if set(tg) - {"bot_username", "admin_chat_id", "webhook_url"}:
                raise ConfigError(f"{toml_path}: [telegram] takes only bot_username, admin_chat_id and webhook_url; the token and webhook "
                                  "secret are TELEGRAM_BOT_TOKEN and TELEGRAM_WEBHOOK_SECRET in the environment")
            name, chat = tg.get("bot_username"), tg.get("admin_chat_id")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]{3,64}", name):
                raise ConfigError(f"{toml_path}: [telegram] bot_username must be the bot's username, without the @")
            if isinstance(chat, bool) or not isinstance(chat, int) or chat == 0:
                raise ConfigError(f"{toml_path}: [telegram] admin_chat_id must be the admin group's chat id (a number)")
            hook = tg.get("webhook_url", "")
            if not isinstance(hook, str) or (hook and not hook.startswith("https://")):
                raise ConfigError(f"{toml_path}: [telegram] webhook_url must be an https URL (Telegram delivers only over https)")
            cfg.telegram = TelegramConfig(bot_username=name, admin_chat_id=chat, webhook_url=hook)
        if "chatbots" in data:
            cb = data["chatbots"]
            if set(cb) - {"enabled", "public_url", "port", "default_model", "turnstile_site_key"}:
                raise ConfigError(f"{toml_path}: [chatbots] takes only enabled, public_url, port, default_model and turnstile_site_key")
            on, url, port, model = cb.get("enabled", False), cb.get("public_url", ""), cb.get("port", 0), cb.get("default_model", "claude-haiku-5-5")
            ts_key = cb.get("turnstile_site_key", "")
            if not isinstance(on, bool):
                raise ConfigError(f"{toml_path}: [chatbots] enabled must be true or false")
            if not isinstance(url, str) or (on and not url.startswith("https://")):
                raise ConfigError(f"{toml_path}: [chatbots] public_url must be an https URL while chatbots are enabled")
            if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
                raise ConfigError(f"{toml_path}: [chatbots] port must be a whole number from 0 to 65535")
            if not isinstance(model, str) or not model:
                raise ConfigError(f"{toml_path}: [chatbots] default_model must be a model name")
            if not isinstance(ts_key, str):
                raise ConfigError(f"{toml_path}: [chatbots] turnstile_site_key must be a string")
            cfg.chatbots = ChatbotsConfig(enabled=on, public_url=url, port=port, default_model=model, turnstile_site_key=ts_key)
            if on and not (ts_key or cfg.tickets.turnstile_site_key):
                logger.warning("[chatbots] is enabled but neither [chatbots] nor [tickets] has a turnstile_site_key; "
                               "the chat panel cannot start conversations")
        cfg.config_file = toml_path
        return cfg
