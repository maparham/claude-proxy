"use strict";

// ---------- state & helpers ----------

const S = {
  user: null, csrf: null, tab: "overview", charts: [], sub: {},
  settings: { reference_model: "claude-sonnet-5", stale_after_s: 1800 },   // replaced by /api/session
  prefs: loadPrefs(),
  colorSlots: loadSlots(),   // dimension -> {key: slot}; colour follows the entity, kept across page loads
  tkSkew: 0,                 // server clock minus this browser's, from /api/me/tickets: discounts end on the server's clock
  discountsEnded: new Set(), // discount ends already re-rendered for, so a server still listing one can't loop renders
  paymentId: null,           // #payment/<id> from the ZarinPal callback redirect: shown once, then cleared
  payLink: null,             // #paylink/<code>: opened once over the overview
};
const $ = (sel, root = document) => root.querySelector(sel);
const tzOffset = () => -new Date().getTimezoneOffset() * 60;
// The page's own text in the chosen language (i18n.js), and the switch between Persian and English.
applyStatic();
document.title = t("app.title");
$("#lang-toggle").onclick = () => setLang(LANG === "fa" ? "en" : "fa");

function loadPrefs() {
  const d = { range: "7d", granularity: "day", split: "user", metric: "weighted", period: "24h", userPeriod: "7d", bucket: "5h", modelMetric: "cost_usd", orderStatus: "open", usageSource: "all" };
  // "source" was saved as "cli" (the old default) by any switch click before the All option: left unread, so All is the default.
  try { const { source, ...p } = JSON.parse(localStorage.getItem("cp-prefs") || "{}"); return { ...d, ...p }; } catch { return d; }
}
function loadSlots() { try { return JSON.parse(localStorage.getItem("cp-colors") || "{}"); } catch { return {}; } }
function savePrefs() { try { localStorage.setItem("cp-prefs", JSON.stringify(S.prefs)); } catch { /* private mode */ } }

function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
const SLOTS = 8;
const OTHER = "Other";
function colorFor(dim, key) {
  if (key === OTHER) return css("--other");
  if (key === "unattributed") return css("--unattributed");
  const m = (S.colorSlots[dim] ||= {});
  if (!(key in m)) {
    m[key] = Object.keys(m).length;
    try { localStorage.setItem("cp-colors", JSON.stringify(S.colorSlots)); } catch { /* private mode */ }
  }
  const slot = m[key];
  return slot < SLOTS ? css(`--s${slot + 1}`) : css("--other");
}
// Keep at most 7 named series; fold the tail into "Other" (never a 9th hue).
function topKeys(totals, max = 7) {
  const keys = Object.entries(totals).sort((a, b) => b[1] - a[1]).map(([k]) => k);
  return keys.length <= max + 1 ? keys : keys.slice(0, max);
}

// i18n-formatters:start
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const bdi = (v) => `<bdi>${esc(v)}</bdi>`;   // a name, id or address inside translated text keeps its own direction
// "Lite"/"Standard" are the tiers' default English names; only an exact, unrenamed match gets a Persian one, so
// an admin who renamed a tier keeps seeing their own label.
function tierName(id, label) {
  const defaults = { lite: "Lite", standard: "Standard" }, key = `tier.${id}`;
  return defaults[id] === label && (I18N.fa[key] || I18N.en[key]) ? t(key) : bdi(label);
}
// Same, but as plain text for an <option> or attribute, which can't hold bdi's markup.
function tierNameText(id, label) {
  const defaults = { lite: "Lite", standard: "Standard" }, key = `tier.${id}`;
  return defaults[id] === label && (I18N.fa[key] || I18N.en[key]) ? t(key) : label;
}
const iso = (v) => `\u2068${v}\u2069`;   // the same for plain text (textContent, confirm()): first-strong isolate
// Persian keyboards type Persian digits (U+06F0..9; Arabic ones U+0660..9, and U+066B as the decimal point);
// number fields read them as 0-9.
const asciiDigits = (s) => s.replace(/[\u06F0-\u06F9]/g, (d) => d.charCodeAt(0) - 0x6F0).replace(/[\u0660-\u0669]/g, (d) => d.charCodeAt(0) - 0x660).replace(/\u066B/g, ".");
const num = (v) => Number(asciiDigits(String(v ?? "").trim()).replace(/[\u066C\u060C,]/g, ""));   // grouping, as the page prints numbers, is dropped
const nf = new Intl.NumberFormat(LOC, { maximumFractionDigits: 1, notation: "compact" });   // 24.9M, never "24.9m" (minutes?)
const nfFull = new Intl.NumberFormat(LOC);
// An address's place (ip_geo): "City, Region, Country", the country named in the page's language from its ISO code.
const regionNames = (() => { try { return new Intl.DisplayNames([LOC], { type: "region" }); } catch { return null; } })();
const fmtPlace = (p) => {
  if (!p || !p.country) return "";
  let country = p.country;
  try { country = (regionNames && regionNames.of(p.country)) || p.country; } catch { /* not a known code */ }
  return [p.city, p.region !== p.city ? p.region : null, country].filter(Boolean).join(t("app.list_sep"));
};
const nfFix = (d) => new Intl.NumberFormat(LOC, { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false });
const nf0 = nfFix(0), nf2 = nfFix(2);
function fmtNum(v) { return v == null ? "—" : nf.format(v); }
function fmtUsd(v) { return v == null ? "—" : v === 0 ? `$${nf0.format(0)}` : v < 0.01 ? `<$${nf2.format(0.01)}` : "$" + (v >= 100 ? nf0 : nf2).format(v); }
const fmtPrice = (v) => `$${Number.isInteger(v) ? nf0.format(v) : nf2.format(v)}`;   // a USD price: whole dollars bare, otherwise cents
const PCT = LANG === "fa" ? "\u066A" : "%";   // the Persian percent sign in Persian
const fmtShare = (v) => `${new Intl.NumberFormat(LOC, { maximumFractionDigits: 2 }).format(+v)}${PCT}`;   // 6.1000000000000005 reads 6.1%
// A pass size in Claude Pro weeks: "0.25× Claude Pro".
const fmtSize = (v) => (v == null ? "—" : t("pr.size_x", { n: new Intl.NumberFormat(LOC, { maximumFractionDigits: 3 }).format(+v), plan: planName("Claude Pro") }));
function fmtPct(v, d = 0) { return v == null ? "—" : `${nfFix(d).format(v)}${PCT}`; }
function fmtDur(s) {
  if (s == null) return "—";
  s = Math.max(0, Math.round(s));
  const u = (n, unit) => t(`dur.${unit}`, { n: nf0.format(n) });
  if (s < 60) return u(s, "s");
  // Two largest units, e.g. "2h 30m"; the second is dropped when it is zero.
  const [big, bigU, small, smallU] = s < 3600 ? [Math.floor(s / 60), "m", s % 60, "s"]
    : s < 86400 ? [Math.floor(s / 3600), "h", Math.floor(s % 3600 / 60), "m"]
    : [Math.floor(s / 86400), "d", Math.floor(s % 86400 / 3600), "h"];
  return small ? t("dur.join", { a: u(big, bigU), b: u(small, smallU) }) : u(big, bigU);
}
// Spelled out, for a sentence: "2 days, 3 hours", "3 hours, 12 minutes", "5 minutes" (the two largest units).
function fmtDurLong(s) {
  s = Math.max(60, Math.round(s));
  const u = (n, unit) => plural(`dl.${unit}`, n, { n: nf0.format(n) });
  const [big, bigU, small, smallU] = s < 3600 ? [Math.floor(s / 60), "m", 0, "m"]
    : s < 86400 ? [Math.floor(s / 3600), "h", Math.floor(s % 3600 / 60), "m"]
    : [Math.floor(s / 86400), "d", Math.floor(s % 86400 / 3600), "h"];
  return small ? t("dl.join", { a: u(big, bigU), b: u(small, smallU) }) : u(big, bigU);
}
// A wait under a day as hours and minutes, no leading zeros and no zero part: "1h:43m", "59m", "2h". A day or
// more, as fmtDurLong.
function fmtHM(s) {
  s = Math.max(60, Math.round(s));
  if (s >= 86400) return fmtDurLong(s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
  if (!h) return t("dur.m_short", { m: nf0.format(m) });
  if (!m) return t("dur.h_short", { h: nf0.format(h) });
  return t("dur.hm", { h: nf0.format(h), m: nf0.format(m) });
}
function fmtAgo(t_) { return t_ ? t("app.ago", { d: fmtDur(Date.now() / 1000 - t_) }) : t("app.never"); }
function fmtTime(t_) { return t_ ? new Date(t_ * 1000).toLocaleString(LOC, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—"; }
const fmtDate = (t_) => (t_ ? new Date(t_ * 1000).toLocaleString(LOC, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");
// Toman isn't an ISO currency, so Intl would print "IRT 1,250,000.00": it's whole numbers and its own name.
const money = (amount, currency) => {
  if (currency === "IRT") return t("cur.toman", { v: new Intl.NumberFormat(LOC, { maximumFractionDigits: 0 }).format(Math.round(amount)) });
  try { return new Intl.NumberFormat(LOC, { style: "currency", currency }).format(amount); } catch { return `${nf2.format(amount)} ${currency}`; }
};
// i18n-formatters:end
const toLocal = (t) => { const d = new Date(t * 1000); d.setSeconds(0, 0); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };   // for <input type=datetime-local>
const fromLocal = (v) => (v ? Math.floor(new Date(v).getTime() / 1000) : null);
const METRICS = Object.fromEntries(["weighted", "raw", "cost_usd", "requests"].map((k) => [k, t(`metric.${k}`)]));
function fmtMetric(metric, v) { return metric === "cost_usd" ? fmtUsd(v) : fmtNum(v); }

// The usage views count all requests (what the limits count), Claude Code's only ("cli") or app keys' only ("apps"),
// by the switch on top of them. With app keys off there is only Claude Code, and no switch.
const BY_SOURCE = /^\/api\/(overview|series|models|heatmap|sessions|errors|requests|users)(\?|$)/;
const sourcesOn = () => (S.tickets?.enabled ? ["all", "cli", "apps"] : ["all"]);
const source = () => (sourcesOn().includes(S.prefs.usageSource) ? S.prefs.usageSource : "all");
const withSource = (path) => (sourcesOn().length > 1 && BY_SOURCE.test(path) && !/[?&]source=/.test(path)
  ? `${path}${path.includes("?") ? "&" : "?"}source=${source()}` : path);

// The usage views' reads go through usageApi; other views (tickets, orders, dialogs) read everything, whatever the switch.
const usageApi = (path) => api(withSource(path));

// The admin's views of one subscription account, the header picker's (S.acct): its quota, capacity and requests. The
// passes list spans every account, filtered on the page (S.ticketAcct, the header's pick until changed there).
// A user's page (#user/<id>) spans every account, as a user does; a non-admin's views never name one.
const PER_ACCOUNT = /^\/api\/(overview|series|models|heatmap|sessions|errors|requests|quota\/timeline|admin\/capacity|admin\/subscription|session)/;
const USER_SPANS = /^\/api\/(overview|series|models|heatmap|sessions|errors|requests)/;
const withAccount = (path) => (S.acct && isAdmin() && PER_ACCOUNT.test(path) && !(S.tab === "user" && USER_SPANS.test(path)) && !/[?&]account=/.test(path)
  ? `${path}${path.includes("?") ? "&" : "?"}account=${encodeURIComponent(S.acct)}` : path);
// An account's name for the admin: its label, else its slug.
// An account as the dashboard names it: its email, else its label, else its slug.
const acctName = (a) => a.email || a.label || a.account;
const acctLabel = (slug) => { const a = (S.accounts || []).find((x) => x.account === slug); return a ? acctName(a) : slug; };
const planLabel = (p) => (p ? t(`plan.${p}`) : t("plan.unknown"));
const manyAccounts = () => isAdmin() && (S.accounts || []).length > 1;

async function api(path, opts = {}) {
  path = withAccount(path);
  const headers = { ...(opts.headers || {}) };
  if (opts.body !== undefined) headers["content-type"] = "application/json";
  if (opts.method && opts.method !== "GET" && S.csrf) headers["x-csrf-token"] = S.csrf;
  const r = await fetch(path, { credentials: "same-origin", ...opts, headers, body: opts.body === undefined ? undefined : JSON.stringify(opts.body) });
  let data = null;
  try { data = await r.json(); } catch { /* empty */ }
  if (r.status === 401 && !path.startsWith("/api/login")) { showLogin(); throw new Error("signed out"); }
  // The server writes English; errMsg (i18n.js) gives the known messages in Persian. `raw` keeps the original.
  if (!r.ok) { const raw = (data && data.error) || `HTTP ${r.status}`; throw Object.assign(new Error(errMsg(raw)), { status: r.status, data, raw }); }
  if (opts.method && opts.method !== "GET") pageStale = true;
  return data;
}
// Set by a change the page has not redrawn since; a dialog's close button redraws only then, so Cancel leaves the page alone.
let pageStale = false;

// ---------- tooltips ----------

// Trusted markup, one or two sentences each. Keys are referenced by data-tip; dynamic tips use data-tip-html.
const TIPS = Object.fromEntries(["login_key", "requests", "weighted", "raw", "cost", "active_users", "burn_rate", "quota", "bucket:5h", "bucket:7d", "share", "unattributed", "stale", "exhaustion", "served", "share_col", "passes_col", "limits_col", "gclaude_version", "key_prefix", "act_limits", "act_passes", "act_grant", "act_rename", "act_upgrade", "act_rotate", "act_routes_key", "act_routes_key_remove", "act_disable", "act_enable", "act_revoke", "act_delete", "role", "scope", "kind", "unit", "value", "split:provider", "metric:weighted", "metric:raw", "metric:cost_usd", "metric:requests", "reported", "provider_sub", "provider_own", "cache_ratio", "recent_requests", "session", "sess_user", "sess_started", "sess_duration", "sess_requests", "sess_weighted", "sess_cost", "sess_models", "sess_prompts", "act_ungate", "act_ungate_paused", "act_ticket_cancel", "act_ticket_bonus", "capacity_sold", "capacity_util", "seg_used", "seg_reserved", "week_col", "seg_margin", "seg_free", "seg_headroom", "sold_out_vs_queued", "rate", "source:all", "source:cli", "source:apps", "pay_mode", "mail_server", "pr_tier", "pr_size", "pr_size_5h", "pr_recommended",
  "act_trial", "trial_enabled", "trial_duration", "trial_valid", "trial_tier", "trial_size", "trial_size_5h", "trial_cap", "trial_follow_pct", "trial_follow_days",
  "ref_enabled", "ref_friend_pct", "ref_unit_pct", "ref_max_held", "ref_max_per_month", "ref_unit_days", "ref_approval", "ref_account_cost_usd", "ref_fee_pct",
  "acct_plan", "acct_selling", "acct_passes", "acct_users", "plan_factors", "user_account", "grant_account", "act_ticket_move",
  "cb_pages_tokens", "cb_today", "cb_use", "cb_refusal", "cb_site_url", "cb_origins", "cb_instructions", "cb_model", "cb_cap_pct", "cb_daily_cap", "cb_ownership", "cb_content", "cb_privacy", "cb_try", "cb_transcripts"].map((k) => [k, t(`tip.${k}`)]));
const KIND_TIPS = Object.fromEntries(["requests_minute", "tokens_minute", "tokens_5h", "requests_daily", "tokens_daily", "tokens_weekly", "requests_monthly", "tokens_monthly", "cost_daily", "cost_monthly", "cost_total", "share_5h", "share_7d", "allowed_models"].map((k) => [k, t(`kind.${k}`)]));
const KIND_NOTE = { window: t("kindnote.window"), share: t("kindnote.share") };
const UNIT_TIPS = Object.fromEntries(["count", "weighted", "raw", "usd", "pct", "list"].map((k) => [k, t(`unit.${k}`)]));
// One plain sentence per kind, shown beside each item of the Kind dropdown.
const KIND_SHORT = Object.fromEntries(["requests_minute", "requests_daily", "requests_monthly", "tokens_minute", "tokens_5h", "tokens_daily", "tokens_weekly", "tokens_monthly", "cost_daily", "cost_monthly", "cost_total", "share_5h", "share_7d", "allowed_models"].map((k) => [k, t(`kshort.${k}`)]));
const LIMIT_PLACEHOLDER = { count: t("lim.eg", { v: "200" }), weighted: t("lim.eg", { v: "5000000" }), raw: t("lim.eg", { v: "20000000" }), usd: t("lim.eg", { v: "50" }), pct: t("lim.eg", { v: "25" }), list: "claude-sonnet-*,muse-spark" };
KIND_NOTE.total = t("kindnote.total");
const kindNote = (k) => (k.startsWith("share_") ? KIND_NOTE.share : k === "allowed_models" ? "" : k === "cost_total" ? KIND_NOTE.total : KIND_NOTE.window);
Object.entries(KIND_TIPS).forEach(([k, v]) => {
  TIPS[`kind:${k}`] = `<span class="th">${labelOf("kname.", k)}</span><p>${v}</p>${kindNote(k) ? `<p class="tm">${kindNote(k)}</p>` : ""}`;
});
const ERROR_TIPS = Object.fromEntries(["gateway_limit", "gateway_auth", "gateway_key_scope", "gateway_bad_request", "upstream_quota", "upstream_throttle", "upstream_request_scoped", "gateway_needs_login", "gateway_refresh_unavailable", "gateway_upstream_unreachable", "gateway_route_unconfigured", "overloaded_error", "api_error"].map((k) => [k, t(`etip.${k}`)]));
Object.entries(ERROR_TIPS).forEach(([k, v]) => (TIPS[`err:${k}`] = v));
const ERROR_LABELS = Object.fromEntries(["gateway_limit", "gateway_auth", "gateway_key_scope", "gateway_bad_request", "upstream_quota", "upstream_throttle", "upstream_request_scoped", "gateway_needs_login", "gateway_upstream_unreachable", "gateway_route_unconfigured", "overloaded_error", "gateway_refresh_unavailable", "api_error", "usage_limit", "gateway_unavailable"].map((k) => [k, t(`elabel.${k}`)]));

// A non-admin is never told about the subscription behind the gateway; the server sends them nothing about
// it (no account quota, no share limits, no credential state). These replace every tip that would mention it.
const USER_TIPS = Object.fromEntries(["weighted", "cost", "burn_rate", "split:provider", "metric:weighted", "metric:cost_usd", "provider_sub", "cache_ratio", "sess_weighted", "sess_cost", "kind:tokens_5h", "kind:cost_total", "kind:5h_limit", "kind:weekly_limit", "kind:ticket_limit", "err:usage_limit", "err:gateway_unavailable", "err:upstream_request_scoped", "err:overloaded_error"].map((k) => [k, t(`utip.${k}`, { note: KIND_NOTE.window })]));
const ADMIN_TIPS = { ...TIPS };
const USER_LIMIT_KINDS = ["5h_limit", "weekly_limit"];   // share limits, as a non-admin's own allowance

// The rejecting check (e.g. pass_key_no_pass) goes in the ? tooltip, not the cell, so the cell stays one short line.
// The same for a cell that shows only the status code (403): the error's name, its tip and the rejecting check in the tooltip.
const errorCode = (k, rejectedBy, status) => `<span tabindex="0"${tipAttr(`<span class="th">${esc(ERROR_LABELS[k] || k)}</span>${TIPS[`err:${k}`] ? `<p>${TIPS[`err:${k}`]}</p>` : ""}${rejectedBy && rejectedBy !== "auth" && rejectedBy !== "request" ? `<p class="tm"><code>${esc(rejectedBy)}</code></p>` : ""}`)}>${esc(status ?? ERROR_LABELS[k] ?? k)}</span>`;
const errorKind = (k, rejectedBy) => (rejectedBy && rejectedBy !== "auth" && rejectedBy !== "request"
  ? tipH(esc(ERROR_LABELS[k] || k), `${TIPS[`err:${k}`] || ""}<p class="tm"><code>${esc(rejectedBy)}</code></p>`)
  : tipT(esc(ERROR_LABELS[k] || k), `err:${k}`));

// "claude-sonnet-5" -> "Sonnet 5", "claude-haiku-4-5-20251001" -> "Haiku 4.5"; anything else as is.
function modelName(id) {
  const m = /^claude-([a-z]+)-(\d+(?:-\d{1,2})?)(?:-\d{8})?$/.exec(id || "");
  return m ? `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2].replace("-", ".")}` : id;
}
const refModel = () => modelName(S.settings.reference_model);
// Requests without a model, such as Claude Code listing models (GET /v1/models): counted, but no tokens.
const NO_MODEL = "no model";
// What a chart or table shows for a series key: the two internal ones read in the page's language.
const seriesLabel = (k) => (k === OTHER ? t("chart.other") : k === NO_MODEL ? t("chart.no_model") : k);
// Tip text quotes config through placeholders: {ref} the weighting reference model, {stale} the staleness cutoff.
const fillTip = (html) => html.replace(/\{ref\}/g, esc(refModel())).replace(/\{stale\}/g, fmtDur(S.settings.stale_after_s));

// Info dot after a label or term, or an attribute for any element. Unknown keys render nothing extra.
const tipI = (key, label = t("app.what_is_this")) => (TIPS[key]
  ? `<span class="tip-i" tabindex="0" role="button" aria-label="${esc(label)}" data-tip="${esc(key)}">?</span>` : "");
// Tooltips always sit on the ? icon: a term with a tip is the term followed by its icon.
const tipT = (html, key) => `${html}${tipI(key)}`;
const tipAttr = (html) => (html ? ` data-tip-html="${esc(html)}"` : "");
// Short text carrying a one-line tooltip (a country code with its place, points with their cost); focusable for keyboards.
const tipLine = (html, tip) => `<span tabindex="0"${tipAttr(`<span class="tip-line">${esc(tip)}</span>`)}>${html}</span>`;
const tipH = (html, tip) => (tip ? `${html}<span class="tip-i" tabindex="0" role="button" aria-label="${esc(t("app.what_is_this"))}"${tipAttr(tip)}>?</span>` : html);

// One shared #tip. It is a manual popover so it enters the top layer above the modal dialog.
const TIP = { for: null, pinned: false, timer: 0 };
function showTip(el, pinned = false) {
  const html = el.dataset.tipHtml || TIPS[el.dataset.tip];
  if (!html) return;
  clearTimeout(TIP.timer);
  if (TIP.for !== el) hideTip();
  const tip = $("#tip");
  tip.innerHTML = fillTip(html);
  if (tip.showPopover && !tip.matches(":popover-open")) tip.showPopover();
  tip.classList.add("open");
  TIP.for = el; TIP.pinned = pinned;
  el.classList.add("tip-on");
  el.setAttribute("aria-describedby", "tip");
  const r = el.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
  const gutter = 16, gap = 8, vw = document.documentElement.clientWidth, vh = window.innerHeight;
  const cx = r.left + r.width / 2;
  const left = Math.min(Math.max(gutter, cx - w / 2), vw - gutter - w);
  // data-tip-side="right" (dropdown items): beside the element, on the side the text reads away from (the right,
  // or the left in Persian), else on the other side when that one has no room.
  const rtl = document.documentElement.dir === "rtl";
  const fitsR = r.right + gap + w <= vw - gutter, fitsL = r.left - gap - w >= gutter;
  const side = el.dataset.tipSide !== "right" ? null
    : rtl ? (fitsL ? "left" : fitsR ? "right" : null) : (fitsR ? "right" : fitsL ? "left" : null);
  if (side) {
    const top = Math.min(Math.max(gutter, r.top + r.height / 2 - h / 2), vh - gutter - h);
    tip.dataset.side = side;
    tip.style.left = `${side === "right" ? r.right + gap : r.left - gap - w}px`;
    tip.style.top = `${top}px`;
    tip.style.setProperty("--ax", side === "right" ? "0px" : `${w}px`);
    tip.style.setProperty("--ay", `${Math.min(Math.max(12, r.top + r.height / 2 - top), h - 12)}px`);
    tip.style.setProperty("--dy", "0px");
    return;
  }
  const above = r.top - gap - h >= gutter || (r.bottom + gap + h > vh - gutter && r.top > vh - r.bottom);
  tip.dataset.side = above ? "top" : "bottom";
  tip.style.left = `${left}px`;
  tip.style.top = `${above ? r.top - gap - h : r.bottom + gap}px`;
  tip.style.setProperty("--ax", `${Math.min(Math.max(12, cx - left), w - 12)}px`);
  tip.style.setProperty("--dy", above ? "3px" : "-3px");
}
function hideTip() {
  clearTimeout(TIP.timer);
  const tip = $("#tip");
  if (!tip.classList.contains("open")) return;
  tip.classList.remove("open");
  if (tip.hidePopover && tip.matches(":popover-open")) tip.hidePopover();
  if (TIP.for) { TIP.for.classList.remove("tip-on"); TIP.for.removeAttribute("aria-describedby"); }
  TIP.for = null; TIP.pinned = false;
}
const tipTarget = (e) => (e.target instanceof Element ? e.target.closest("[data-tip],[data-tip-html]") : null);
document.addEventListener("pointerover", (e) => {
  if (e.pointerType === "touch") return;
  const el = tipTarget(e);
  if (!el) return;
  clearTimeout(TIP.timer);
  if (el !== TIP.for) TIP.timer = setTimeout(() => showTip(el), TIP.for ? 0 : 150);
});
document.addEventListener("pointerout", (e) => {
  if (e.pointerType === "touch") return;
  const el = tipTarget(e);
  if (!el || el.contains(e.relatedTarget)) return;
  clearTimeout(TIP.timer);
  if (el === TIP.for && !TIP.pinned) TIP.timer = setTimeout(hideTip, 80);
});
document.addEventListener("focusin", (e) => { const el = tipTarget(e); if (el && e.target === el) showTip(el); });
document.addEventListener("focusout", (e) => { if (e.target === TIP.for && !TIP.pinned) hideTip(); });
// Taps and clicks pin a tip open on info dots and terms; controls (seg buttons, row actions) keep their own click.
document.addEventListener("click", (e) => {
  const el = tipTarget(e);
  if (el && !el.matches("button, a, input, select, [role=option]")) {
    e.preventDefault();   // an info dot inside a <label> must not open the labelled control
    if (el === TIP.for && TIP.pinned) hideTip(); else showTip(el, true);
  } else hideTip();
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideTip(); });
// Scrolling a dropdown list keeps its item's tip, moved along with the item.
window.addEventListener("scroll", (e) => (e.target instanceof Element && e.target.matches(".tsel-list") && e.target.contains(TIP.for)
  ? showTip(TIP.for) : hideTip()), true);
window.addEventListener("resize", hideTip);

// ---------- charts ----------

function disposeCharts() { S.charts.forEach((c) => c.dispose()); S.charts = []; }
function chart(el) {
  const c = echarts.init(el, null, { renderer: "svg" });
  S.charts.push(c);
  return c;
}
window.addEventListener("resize", () => S.charts.forEach((c) => c.resize()));
// A "Reset zoom" button in the chart's card title, shown while an inside dataZoom is narrowed.
function zoomReset(c) {
  const h3 = c.getDom().closest(".card").querySelector("h3");
  h3.insertAdjacentHTML("beforeend", `<button type="button" class="btn small zoom-reset hidden">${t("chart.reset_zoom")}</button>`);
  const btn = h3.lastElementChild;
  c.on("datazoom", () => { const z = c.getOption().dataZoom[0]; btn.classList.toggle("hidden", z.start <= 0 && z.end >= 100); });
  btn.onclick = () => c.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
  return c;
}

const narrow = () => document.documentElement.clientWidth < 600;
function baseOption() {
  const ink2 = css("--ink-2"), muted = css("--muted"), grid = css("--grid"), axis = css("--axis"), surface = css("--surface"), ink = css("--ink");
  return {
    animationDuration: 300,
    textStyle: { fontFamily: getComputedStyle(document.body).fontFamily, color: ink2 },
    grid: { left: 16, right: 28, top: 36, bottom: 8, containLabel: true },
    tooltip: {
      trigger: "axis", backgroundColor: surface, borderColor: css("--border") || axis, textStyle: { color: ink, fontSize: 12 },
      axisPointer: { type: "line", lineStyle: { color: axis } }, confine: true,
      ...(LANG === "fa" && { extraCssText: "direction: rtl; text-align: right;" }),
    },
    legend: { type: "scroll", top: 0, left: 0, right: 0, icon: "roundRect", itemWidth: 10, itemHeight: 10, textStyle: { color: ink2, fontSize: 12 } },
    xAxis: { axisLine: { lineStyle: { color: axis } }, axisTick: { show: false }, axisLabel: { color: muted, fontSize: 11, hideOverlap: true }, splitLine: { show: false } },
    yAxis: { axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: muted, fontSize: 11, hideOverlap: true }, splitLine: { lineStyle: { color: grid } } },
  };
}
function timeLabel(gran) {
  return (v) => {
    const d = new Date(Number(v));   // category axes hand the formatter strings
    if (gran === "hour") return d.toLocaleString(LOC, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    return d.toLocaleDateString(LOC, { month: "short", day: "numeric" });
  };
}
// Time-axis labels in the page's language and calendar (ECharts would print English month names).
const timeAxis = (v) => new Date(v).toLocaleString(LOC, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
// Axis labels for bucket times (seconds): hourly buckets show the clock time, with the date
// only on the first label and where the day changes, so the date is not repeated on every tick.
function axisLabels(gran, times) {
  if (gran !== "hour") return times.map((t) => timeLabel(gran)(t * 1000));
  return times.map((t, i) => {
    const d = new Date(t * 1000);
    const time = d.toLocaleTimeString(LOC, { hour: "2-digit", minute: "2-digit" });
    const newDay = i === 0 || d.toDateString() !== new Date(times[i - 1] * 1000).toDateString();
    return newDay ? `${timeLabel("day")(t * 1000)} ${time}` : time;
  });
}

// Stacked bars over time from API points [{t, key, <metric>}].
function stackedTime(el, points, metric, dim, gran, opts = {}) {
  const none = dim === "model" ? NO_MODEL : "—";
  points = points.map((p) => (p.key == null ? { ...p, key: none } : p));
  const totals = {};
  points.forEach((p) => { totals[p.key] = (totals[p.key] || 0) + (p[metric] || 0); });
  if (Object.values(totals).some((v) => v > 0)) points = points.filter((p) => totals[p.key] > 0);
  const keep = new Set(topKeys(totals));
  const fold = (k) => (keep.has(k) ? k : OTHER);
  const seen = [...new Set(points.map((p) => p.t))].sort((a, b) => a - b);
  // Fill empty buckets so gaps in time stay visible (daily and weekly buckets can shift an hour at DST).
  const step = { hour: 3600, day: 86400, week: 604800 }[gran];
  const times = [];
  if (seen.length && step) {
    for (let t = seen[0], i = 0; t <= seen[seen.length - 1] + 1; t += step) {
      while (i < seen.length && seen[i] < t + step / 2) times.push(seen[i++]);
      if (!times.length || times[times.length - 1] < t - step / 2) times.push(t);
    }
  } else times.push(...seen);
  const series = {};
  points.forEach((p) => {
    const k = fold(p.key);
    (series[k] ||= new Map()).set(p.t, (series[k].get(p.t) || 0) + (p[metric] || 0));
  });
  const keys = Object.keys(series).sort((a, b) => (a === OTHER) - (b === OTHER) || totals[b] - totals[a]);
  const c = chart(el);
  const o = baseOption();
  c.setOption({
    ...o,
    tooltip: { ...o.tooltip, valueFormatter: (v) => fmtMetric(metric, v) },
    legend: { ...o.legend, show: keys.length > 1, data: keys.map(seriesLabel) },
    xAxis: { ...o.xAxis, type: "category", data: axisLabels(gran, times) },
    yAxis: { ...o.yAxis, type: "value", axisLabel: { ...o.yAxis.axisLabel, formatter: (v) => fmtMetric(metric, v) } },
    dataZoom: times.length > 30 ? [{ type: "inside" }] : [],
    series: keys.map((k) => ({
      name: seriesLabel(k), type: "bar", stack: "total", barMaxWidth: 28, emphasis: { focus: "series" },
      itemStyle: { color: colorFor(dim, k), borderColor: css("--surface"), borderWidth: 1, borderRadius: 0 },
      data: times.map((t) => series[k].get(t) || 0),
    })),
    ...(opts.extra || {}),
  });
  return { keys, times, series };
}

function tableView(title, head, rows) {
  return `<details class="tableview"><summary>${esc(title)}</summary><div class="table-wrap"><table class="data">
    <thead><tr>${head.map((h, i) => `<th class="${i ? "r" : ""}">${esc(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((r) => `<tr>${r.map((v, i) => `<td class="${i ? "r" : ""}">${esc(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div></details>`;
}

// options: [value, label, tip key?, disabled?]
function seg(name, options, value) {
  return `<span class="seg" data-pref="${name}">${options.map(([v, label, tip, off]) =>
    `<button type="button" data-v="${v}" aria-pressed="${v === value}"${off ? " disabled" : ""}${TIPS[tip] ? ` data-tip="${esc(tip)}"` : ""}>${esc(label)}</button>`).join("")}</span>`;
}
function wireSegs(root, rerender) {
  root.querySelectorAll(".seg[data-pref]").forEach((s) => s.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-v]"); if (!b || b.disabled) return;
    S.prefs[s.dataset.pref] = b.dataset.v; savePrefs(); rerender();
  }));
}

// Every meter is the same blue, whatever its level (the figure beside it says how full it is), until it's full: then red.
// `at`: the figure written under the fill's end, {fill, label}, filling to `fill` rather than `pct`.
function meter(pct, at) {
  const v = Math.min(100, Math.max(0, (at ? at.fill : pct) || 0));
  const full = v >= 100 || pct >= 100;   // at its limit (meterShown passes 100 while the user is stopped by it)
  const bar = `<div class="meter${full ? " full" : ""}"><span style="width:${v.toFixed(1)}%"></span></div>`;
  if (!at || !at.label) return bar;
  const pos = v > 70 ? `inset-inline-end:${(100 - v).toFixed(1)}%` : `inset-inline-start:${v.toFixed(1)}%`;
  return `<div class="meter-at">${bar}<small style="${pos}">${at.label}</small></div>`;
}
// A pass's use by part, for its split bar: each part's percent, and the part in use's written in it.
// `resets`: when each part after the first starts, marked under the split.
function partUse(w, resets) {
  const cur = w.weeks.findIndex((x) => x.state === "current");
  const rel = resets.map((r) => (r > Date.now() / 1000 ? t("ov.in_d", { d: fmtDur(r - Date.now() / 1000 - (S.tkSkew || 0)) }) : ""));
  // An ended part reads as ended, the part in use its percent, a future one nothing. An ended part is drawn unfilled:
  // its 100% (what it left is gone) drawn solid read as all of it used (2026-12-04).
  const labels = w.weeks.map((x) => (x.state === "past" ? t("lim.part_ended")
    : x.state === "current" ? t("lim.used_pct", { v: nf0.format(Math.floor(x.pct)) }) : ""));
  return { pcts: w.weeks.map((x) => (x.state === "past" ? 0 : x.pct)), cur, labels, resets, rel };
}
const passParts = (l) => (l.weeks && l.weeks.weeks.length > 1 ? l.weeks : null);   // a pass in several parts
// The figure a limit row writes on its meter instead of in its text: a pass in parts, its whole use (its meter colours
// by the part in use, which is what blocks); a 5-hour limit's use.
function meterFigure(l) {
  const w = passParts(l);
  if (w) return { fill: w.ticket_pct, label: t("lim.used_pct", { v: nf0.format(Math.floor(w.ticket_pct)) }) };
  if (l.kind === "5h_limit" && !l.weeks && l.current != null) return { fill: l.pct, label: t("lim.used_pct", { v: nf0.format(l.current) }) };
  return null;
}
// A label for a value the server names (a limit kind, unit, bucket, role): its translation, or the value itself, readable,
// when the dictionaries don't know it yet.
function labelOf(prefix, v) { return I18N.en[prefix + v] ? t(prefix + v) : String(v).replace(/_/g, " "); }
function limitLabel(l) {
  const scope = l.scope && l.scope !== "*" ? ` [${l.scope}]` : "";
  return `${labelOf("kname.", l.kind)}${scope}`;
}
// `onMeter`: the row writes its figure on the meter (meterFigure), so the text leaves it out.
function limitValue(l, onMeter) {
  if (l.kind === "allowed_models") return l.value;
  const reset = l.reset_in ? t("lim.resets_in", { d: fmtDur(l.reset_in) }) : "";
  if (USER_LIMIT_KINDS.includes(l.kind) || l.kind === "ticket_limit") {
    if (l.skipped || l.current == null) return t("lim.not_measured");
    if (l.weeks) return l.used_up ? t("pass.used_up") : l.exceeded && l.reset_in ? t("lim.back_in", { d: fmtHM(l.reset_in) }) : weeksValue(l.weeks);
    if (onMeter && meterFigure(l)) return l.reset_in ? t("lim.resets_in_only", { d: fmtDur(l.reset_in) }) : "";   // its use is on the meter
    return `${t("lim.used_pct", { v: nf0.format(l.current) })}${reset}`;
  }
  if (l.skipped) return t("lim.skipped", { why: iso(l.skipped) });
  const f = l.unit === "usd" ? fmtUsd : l.unit === "pct" ? (v) => t("lim.pts", { v: nfFix(1).format(v) }) : fmtNum;
  return `${l.no_live_data ? t("lim.est_nolive_prefix") : l.estimated ? t("lim.est_prefix") : ""}${f(l.current || 0)} / ${f(l.limit)}${reset}`;
}
// A ticket's weekly limit: the whole ticket's use and its time left; a pass in parts, only its time left, its figures
// being on the bars (the part in use's on the split bar, the whole pass's on its meter).
function weeksValue(w) {
  if (w.weeks.length === 1) return t("lim.ticket_used", { pct: t("lim.pct", { v: nf0.format(Math.floor(w.ticket_pct)) }), left: fmtDur(w.ends_in) });
  return t("lim.pass_left", { left: fmtDur(w.ends_in) });
}
function limitValueTip(l) {
  if (l.kind === "allowed_models") return "";
  if (USER_LIMIT_KINDS.includes(l.kind) || l.kind === "ticket_limit") return l.skipped ? t("lim.tip_user_skipped") : "";
  if (l.no_live_data) return t("lim.tip_no_live");
  if (l.skipped) return t("lim.tip_skipped");
  if (l.estimated) return t("lim.tip_est");
  if (!l.reset_in) return "";
  return t("lim.tip_resets");
}
// `oneWeek`: the user's ticket ends before the weekly reset (or is a day pass), so its weekly limit reads as the ticket's.
// `own` (the user's own card): each reading centred over its meter, a figure written on the meter (meterFigure).
function limitsBlock(ls, oneWeek, own) {
  if (!ls.length) return `<span class="muted">${t("lim.none")}</span>`;
  return ls.map((l) => oneWeek && l.kind === "weekly_limit" ? { ...l, kind: "ticket_limit" } : l).map((l) => `<div class="limit-row${own ? " mid" : ""}"><span>${tipT(esc(limitLabel(l)), `kind:${l.kind}`)}</span><span class="muted num">${tipH(esc(limitValue(l, own)), limitValueTip(l))}</span>
    <div style="grid-column:1/-1">${l.kind === "allowed_models" || l.skipped ? "" : meterShown(l, own ? meterFigure(l) : null)}</div></div>`).join("");
}

// A limit's meter, coloured by the figure it shows (a pass's whole use, not the part behind it), and red while the
// user is stopped by it, whatever that figure.
function meterShown(l, at) { return meter(l.exceeded ? 100 : at ? at.fill : l.pct, at); }

// The pass in use, as compact as the other cards: each limit's percent and bar, the full reading behind its "?".
function limitsCompact(ls, oneWeek) {
  if (!ls.length) return `<span class="muted">${t("lim.none")}</span>`;
  return ls.map((l) => oneWeek && l.kind === "weekly_limit" ? { ...l, kind: "ticket_limit" } : l).map((l) => {
    const tip = [esc(limitValue(l)), limitValueTip(l)].filter(Boolean).join("<br>");
    // A pass in parts: the whole pass's use, coloured by the part in use's (its own use is on the split bar).
    const w = passParts(l);
    const shown = w ? w.ticket_pct : l.pct;
    const back = l.used_up ? ` · ${esc(t("pass.used_up"))}` : l.exceeded && l.reset_in ? ` · ${esc(t("lim.back_in", { d: fmtHM(l.reset_in) }))}` : "";
    const v = l.kind === "allowed_models" || l.skipped || l.pct == null ? esc(limitValue(l)) : `${nf0.format(Math.round(Math.min(100, shown)))}${PCT}${back}`;
    const held = l.exceeded && !l.used_up && l.kind !== "allowed_models";   // what holds requests back now
    return `<div class="pass-use${held ? " held" : ""}"><span>${tipT(esc(limitLabel(l)), `kind:${l.kind}`)}${held ? limitHit(l.reset_in) : ""}</span><span class="muted num">${tipH(v, tip)}</span>${l.kind === "allowed_models" || l.skipped ? "" : meterShown(l, w ? { fill: shown } : null)}</div>`;
  }).join("");
}

// ---------- views ----------

const VIEWS = {
  overview: { render: renderOverview },
  users: { render: renderUsers, admin: true },
  tickets: { render: renderTickets, admin: true, feature: "tickets" },
  orders: { render: renderOrders, admin: true, feature: "tickets" },
  pricing: { render: renderPricing, admin: true, feature: "tickets" },
  referrals: { render: renderReferrals, admin: true, feature: "tickets" },
  api: { render: renderApi, feature: "tickets" },
  chatbots: { render: renderChatbots, feature: "chatbots" },   // #chatbots/<id> one bot, #chatbots/new a new one
  authorize: { render: renderAuthorize, hidden: true },   // #authorize/<code>, opened by gclaude or claude-gateway on
  quota: { render: renderQuota, admin: true },
  accounts: { render: renderAccounts, admin: true },
  usage: { render: renderUsage },   // its sub-tabs: history, models, activity (#usage/models)
  sessions: { render: renderLogs },   // "Logs"; its sub-tabs: requests, errors, events (#sessions/errors)
  user: { render: renderUser, admin: true, hidden: true, parent: "users" },   // #user/<id>, opened from Users & limits
};
const isAdmin = () => S.user && S.user.role === "admin";
// A view's feature is "tickets", on while the [tickets] section is, or "chatbots", while [chatbots] is.
const featureOn = (v) => !v.feature || (v.feature === "chatbots" ? S.chatbots?.enabled : S.tickets?.enabled);

function renderTabs() {
  const tabs = Object.entries(VIEWS).filter(([, v]) => !v.hidden && (!v.admin || isAdmin()) && featureOn(v));
  const current = VIEWS[S.tab]?.parent || S.tab;
  const badge = (k) => (k === "orders" && S.tickets?.orders_new > 0 ? ` <span class="badge tab-count" aria-label="${esc(t("tab.orders_new", { n: S.tickets.orders_new }))}">${nf0.format(S.tickets.orders_new)}</span>` : "");
  $("#tabs").innerHTML = tabs.map(([k]) => `<button role="tab" data-tab="${k}" aria-selected="${k === current}">${esc(t(`tab.${k}`))}${badge(k)}</button>`).join("");
}
$("#tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]"); if (!b) return;
  S.tab = b.dataset.tab; location.hash = S.tab; render();
});

// A view's independent sections as a side panel of sub-tabs: each [data-sub] element is one, named by its
// data-sub-label. The open one is kept per view in S.sub and in the address (#referrals/history), so a reload keeps it.
function subTabs(main, view) {
  const panes = [...main.querySelectorAll("[data-sub]")];
  if (panes.length < 2) return;
  const box = document.createElement("div");
  box.className = "subview";
  box.innerHTML = `<nav class="subnav" role="tablist" aria-orientation="vertical">${panes.map((p) =>
    `<button type="button" role="tab" data-subtab="${esc(p.dataset.sub)}">${esc(p.dataset.subLabel)}</button>`).join("")}</nav><div class="subpanes"></div>`;
  panes[0].before(box);
  box.lastChild.append(...panes);
  const show = (k) => {
    S.sub[view] = k;
    panes.forEach((p) => (p.hidden = p.dataset.sub !== k));
    box.querySelectorAll("[data-subtab]").forEach((b) => b.setAttribute("aria-selected", b.dataset.subtab === k));
  };
  box.firstChild.onclick = (e) => {
    const b = e.target.closest("[data-subtab]"); if (!b) return;
    show(b.dataset.subtab);
    history.replaceState(null, "", `#${view}/${b.dataset.subtab}`);
  };
  show(panes.some((p) => p.dataset.sub === S.sub[view]) ? S.sub[view] : panes[0].dataset.sub);
}
// All | Claude Code | Apps on the usage views, first in the view's controls row; the views' calls carry it (withSource).
const SOURCE_VIEWS = new Set(["overview", "usage", "users", "user", "sessions"]);
function sourceSwitch(main, view) {
  if (sourcesOn().length < 2 || !SOURCE_VIEWS.has(Object.keys(VIEWS).find((k) => VIEWS[k] === view))) return;
  if (view === VIEWS.sessions && S.sub.sessions === "events") return;   // the audit log has no source
  const box = document.createElement("span");
  box.innerHTML = seg("usageSource", sourcesOn().map((k) => [k, t(`source.${k}`), `source:${k}`]), source());
  // No controls row and no lede (a new buyer's overview, with nothing used yet): no switch.
  const row = main.querySelector(".controls"), lede = main.querySelector(".lede");
  if (!row && !lede) return;
  wireSegs(box, render);   // just this switch: the view has wired the row's others
  if (row) row.prepend(box.firstChild);
  else { const div = Object.assign(document.createElement("div"), { className: "controls" }); div.append(box.firstChild); lede.after(div); }
}
async function render() {
  pageStale = false;
  renderTabs();
  hideTip();
  disposeCharts();
  const view = VIEWS[S.tab] && (!VIEWS[S.tab].admin || isAdmin()) && featureOn(VIEWS[S.tab]) ? VIEWS[S.tab] : VIEWS.overview;
  const main = $("#main");
  main.innerHTML = `<p class="muted">${t("app.loading")}</p>`;
  try { await view.render(main); sourceSwitch(main, view); subTabs(main, view === VIEWS[S.tab] ? S.tab : "overview"); } catch (e) {
    if (e.message !== "signed out") main.innerHTML = `<div class="banner critical"><span class="icon">!</span><span>${esc(e.message)}</span></div>`;
  }
  if (S.toPrices) { S.toPrices = false; scrollToPrices(); }
}
// The user's own price list; when it didn't load (the tickets call failed), the public one.
function scrollToPrices() {
  const el = document.getElementById("prices");
  if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  else location.href = "/?home#pricing";
}

function credentialPill(c) {
  const pill = $("#cred-pill");
  pill.querySelector(".dot").style.background = c.healthy ? css("--good") : css("--critical");
  pill.querySelector("span:last-child").textContent = c.healthy ? t("cred.linked") : t("cred.needed");
  pill.dataset.tipHtml = (c.healthy ? t("cred.linked_tip") : t("cred.needed_tip")) + (c.detail ? `<p class="tm">${esc(c.detail)}</p>` : "");
}

// The account's utilization as Anthropic reports it, in the header on every tab (admin only).
function utilPill(account = S.account) {
  const pill = $("#util-pill");
  pill.hidden = !account;
  if (!account) return;
  S.account = account;
  const bs = ["5h", "7d", "7d_oi"].filter((b) => account[b]).map((b) => ({ b, ...account[b] }));
  // The dot follows the fullest fresh bucket: 7d Fable goes stale whenever nobody uses Fable, which is no alarm.
  const fresh = bs.filter((q) => q.utilization_pct != null && !q.stale);
  const top = Math.max(0, ...fresh.map((q) => q.utilization_pct));
  pill.querySelector(".dot").style.background = !fresh.length ? css("--border") : top >= 90 ? css("--critical") : top >= 70 ? css("--warning") : css("--good");
  pill.querySelector("span:last-child").textContent = bs.map((q) => `${t(`bucket.${q.b}`)} ${fmtPct(q.utilization_pct)}`).join(" · ");
  const line = (q) => `<p>${t(`tk.bucket_${q.b}`)}: <b>${fmtPct(q.utilization_pct)}</b>${q.utilization_pct != null && q.stale ? ` (${t("quota.stale")})` : ""}${q.resets_at > Date.now() / 1000 ? ` · ${t("quota.resets_in", { d: fmtDur(q.resets_at - Date.now() / 1000) })}` : ""}</p>`;
  pill.dataset.tipHtml = `<span class="th">${t("tk.util_title")}</span>${bs.map(line).join("")}<p class="tm">${t("tk.util_sub")}</p><p class="tm">${t("sub.open")}</p>`;
}
// The pill's dialog: utilization, then the subscription's profile from Anthropic as sent, field by field.
async function subscriptionDialog() {
  const r = await api("/api/admin/subscription");
  const rows = [];
  const walk = (v, path) => {
    if (v && typeof v === "object" && !Array.isArray(v)) { for (const [k, x] of Object.entries(v)) walk(x, path ? `${path}.${k}` : k); return; }
    const when = typeof v === "string" && /^\d{4}-\d{2}-\d{2}T/.test(v) ? Date.parse(v) / 1000 : typeof v === "number" && /_at$/.test(path) ? (v > 1e11 ? v / 1000 : v) : null;
    if (v == null || (Array.isArray(v) && !v.length)) return;   // empty fields say nothing
    rows.push(`<div><dt><code>${esc(path)}</code></dt><dd dir="auto">${esc(when ? fmtDate(when) : Array.isArray(v) ? JSON.stringify(v) : String(v))}</dd></div>`);
  };
  if (r.profile) walk(r.profile.profile, "");
  const util = ["5h", "7d", "7d_oi"].map((b) => `<div class="limit-row"><span>${t(`tk.bucket_${b}`)}</span><span class="num">${fmtPct(S.account?.[b]?.utilization_pct)}</span></div>`).join("");
  // datetime-local takes the browser's local time; ends_at is UTC seconds. Unset, it starts at the weekly reset: still saved by hand.
  const live = r.ends_at_set && r.ends_at_set > Date.now() / 1000;   // a date already past counts as unset
  const local = (ts) => { const d = new Date(ts * 1000); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
  const end = `<form id="sub-end" style="margin-top:12px">
      <label style="display:block">${t("sub.end")}
        <input type="datetime-local" name="ends_at" required value="${live ? local(r.ends_at_set) : r.weekly_reset ? local(r.weekly_reset) : ""}"></label>
      <button class="btn primary" type="submit" style="margin-top:8px">${t("sub.end_save")}</button>
      <p class="sub">${t("sub.end_help")}</p>
      ${live ? "" : `<p class="error">${t(r.ends_at_set ? "sub.end_expired" : "sub.end_unset", { date: r.weekly_reset ? fmtDate(r.weekly_reset) : "—" })}</p>`}
      <div class="error" id="sub-end-err"></div></form>`;
  const d = openDialog(`<h3>${t("sub.title")}</h3>${util}${end}
    <p class="sub" style="margin-top:12px">${r.profile ? t("sub.checked", { date: fmtDate(r.profile.observed_at) }) : ""}
      <button class="btn" id="sub-refresh" type="button">${t("sub.refresh")}</button></p><div class="error" id="sub-refresh-err"></div>
    ${r.profile ? `
      <dl class="kv" dir="ltr">${rows.join("")}</dl>` : `<p class="sub">${t("sub.none")}</p>`}
    <p><button class="btn primary" data-close>${t("app.done")}</button></p>`);
  $("#sub-refresh", d).onclick = async (e) => {
    e.target.disabled = true;
    try { await api(`/api/admin/accounts/${encodeURIComponent(r.account)}/refresh`, { method: "POST" }); } catch (x) { $("#sub-refresh-err", d).textContent = x.message; e.target.disabled = false; return; }
    subscriptionDialog().catch(() => {});
  };
  $("#sub-end", d).onsubmit = async (e) => {
    e.preventDefault();
    const ts = Math.floor(new Date(e.target.ends_at.value).getTime() / 1000);
    if (!(ts > Date.now() / 1000)) { $("#sub-end-err", d).textContent = t("sub.end_past"); return; }
    try { await api("/api/admin/subscription/end", { method: "POST", body: { ends_at: ts } }); } catch (x) { $("#sub-end-err", d).textContent = x.message; return; }
    subscriptionDialog().catch(() => {});
  };
}
$("#util-pill").onclick = () => subscriptionDialog().catch(() => {});

// The header's subscription picker (admin, two or more accounts): each account's email (else its label), plan and health. The choice is
// kept in this browser; one no longer linked falls back to the first account.
function setAccounts(list) {
  S.accounts = list || [];
  let kept = null;
  try { kept = localStorage.getItem("cp-account"); } catch { /* private mode */ }
  S.acct = S.accounts.some((a) => a.account === kept) ? kept : S.accounts[0]?.account ?? null;
  const wrap = $("#acct-wrap"), sel = $("#acct-pick");
  wrap.hidden = S.accounts.length < 2;
  const opts = S.accounts.map((a) => `<option value="${esc(a.account)}"${a.account === S.acct ? " selected" : ""}>${esc(t(a.healthy ? "acct.pick_opt" : "acct.pick_opt_down", { label: acctName(a), plan: planLabel(a.plan) }))}</option>`).join("");
  if (sel.dataset.opts !== opts) { sel.innerHTML = opts; sel.dataset.opts = opts; }   // the minute's refresh leaves an open list alone when nothing changed
  sel.value = S.acct ?? "";
  const cur = S.accounts.find((a) => a.account === S.acct);
  wrap.querySelector(".dot").style.background = cur && cur.healthy ? css("--good") : css("--critical");
}
// The header's pills and picker again, for the picked account. A picked account just removed answers 404: the first one then.
async function refreshSession() {
  let s;
  try { s = await api("/api/session"); }
  catch (e) { if (e.status !== 404) return; S.acct = null; try { s = await api("/api/session"); } catch { return; } }
  if (s.accounts) setAccounts(s.accounts);
  if (s.credential) credentialPill(s.credential);
  if (s.account) utilPill(s.account);
  return s;
}
$("#acct-pick").onchange = (e) => {
  try { localStorage.setItem("cp-account", e.target.value); } catch { /* private mode */ }
  setAccounts(S.accounts);
  S.ticketAcct = undefined;   // the passes list follows the new pick
  render();
  refreshSession();
};

async function renderOverview(main) {
  const buyer = !isAdmin() && S.tickets?.enabled;
  const [ov, me, keys, tk, mo, ref, trial] = await Promise.all([usageApi("/api/overview"), isAdmin() ? null : api("/api/me/status"), api("/api/keys"), buyer ? api("/api/me/tickets") : null,
    buyer ? api("/api/me/orders").catch((e) => { if (e.message === "signed out") throw e; return null; }) : null,
    isAdmin() ? null : api("/api/referrals/me").catch(() => null), buyer ? api("/api/me/trial").catch(() => null) : null]);
  const order = mo && mo.order;
  // A running pass not used up holds a waiting claim back, as trials._in_the_way does: the claim is then drawn among the
  // user's passes. Otherwise it starts with the next request, on its own card. The offer is for a user with no pass.
  const held = !!tk && !!tk.current && !tk.current.used_up;
  const offer = !!tk && (!tk.current || tk.replaces) && !tk.queued;
  if (ov.credential) credentialPill(ov.credential);
  if (tk && typeof tk.now === "number") S.tkSkew = tk.now - Date.now() / 1000;
  const tot = ov.totals[S.prefs.period] || ov.totals["24h"];
  const banners = [];
  if (ov.credential && !ov.credential.healthy) banners.push(`<div class="banner critical"><span class="icon">!</span><span>${t("ov.cred_fail")} ${isAdmin() ? `${t("ov.cred_fail_admin")}${ov.credential.detail ? ` <span class="muted">(${esc(ov.credential.detail)})</span>` : ""}` : t("ov.cred_fail_user")}</span></div>`);
  const stale = (ov.quota || []).filter((q) => q.utilization_pct != null && q.stale);
  if (stale.length) banners.push(`<div class="banner warning"><span class="icon">⚠</span><span>${t("ov.stale", { buckets: stale.map((q) => esc(labelOf("bucket.", q.bucket))).join(t("app.list_sep")) })}</span></div>`);
  // Which model a pass holder picks sets how fast it goes; the ratios come from the price table. Closed per browser.
  const fc = S.settings.family_cost || {};
  if (!isAdmin() && !S.prefs.fableNoteSeen && fc.fable && fc.opus && fc.sonnet) {
    const ratio = (x) => nfFix(x % 1 ? 1 : 0).format(x);
    banners.push(`<div class="banner warning important" id="fable-note" role="alert"><span class="icon">⚠</span><span>${t("ov.fable_note", { opus: ratio(fc.fable / fc.opus), sonnet: ratio(fc.fable / fc.sonnet) })}</span>
      <button class="close" id="fable-close" aria-label="${esc(t("ov.fable_close"))}"${tipAttr(esc(t("ov.fable_close")))}>✕</button></div>`);
  }
  const up = ov.upstream;
  if (up) {
    const sp = up.status_page;
    const incidents = sp && sp.incidents.length ? t("ov.up_incidents", { list: sp.incidents.map((i) => /^https:\/\//.test(i.url) ? `<a href="${esc(i.url)}" target="_blank" rel="noopener">${bdi(i.name)}</a>` : bdi(i.name)).join(t("app.list_sep")) }) : "";
    if (up.overloaded) banners.push(`<div class="banner warning"><span class="icon">⚠</span><span>${t("ov.up_overloaded", { failed: fmtNum(up.failed), total: fmtNum(up.total), since: esc(fmtTime(up.since)) })}${incidents ? ` ${incidents}` : ""}</span></div>`);
    else if (incidents) banners.push(`<div class="banner"><span class="icon">i</span><span>${incidents}</span></div>`);
  }
  // A pass paid through ZarinPal in the last 15 minutes and not used yet can be cancelled for the money back.
  for (const r of (tk && tk.refunds) || []) {
    const left = Math.max(1, Math.ceil((r.until - (Date.now() / 1000 + S.tkSkew)) / 60));
    const name = `${tierNameText(r.tier, r.label)} (${lengthName(r.length)})`;
    banners.push(`<div class="banner"><span class="icon">i</span><span>${t("refund.offer", { pass: esc(name), amount: esc(money(r.amount, r.currency)), n: fmtNum(left) })}</span>
      <button class="btn small" data-refund="${r.payment_id}" data-name="${esc(name)}" data-amount="${esc(money(r.amount, r.currency))}">${t("refund.btn")}</button></div>`);
  }
  // A buyer with no ticket and no use yet: no zero tiles or empty limit bars, just the order and the price list.
  const idle = !!tk && !tk.current && !tk.queued && !(ov.totals["30d"] || tot).requests;
  const open = !!order && (order.status === "new" || order.status === "contacted");
  const ex = ov.exhaustion;
  main.innerHTML = `
    <section class="view">
      <h2>${isAdmin() ? t("ov.title_admin") : t("ov.title_user", { name: bdi(S.user.name) })}</h2>
      ${isAdmin() ? `<p class="lede">${t("ov.lede_admin")}</p>` : ""}
      ${banners.join("")}
      ${tk ? myOrderCard(order, tk.pay) : ""}
      ${idle ? (open ? "" : `<div class="card"><h3>${t("ov.no_ticket")}</h3><p class="sub">${t("ov.no_ticket_sub")}</p></div>`) : `${isAdmin() ? usageTiles(ov) : ""}
      <div class="grid${isAdmin() ? " cols-2" : ""}">
        ${isAdmin() ? `<div class="card"><h3>${t("ov.quota_title")}${tipI("quota")}</h3>
          <p class="sub">${t("ov.quota_sub", { share: tipT(t("ov.est_share"), "share"), unattributed: tipT(t("ov.not_attributed"), "unattributed") })}</p>
          <div id="quota-bars"></div>
          ${ex && ex.pct_per_hour > 0 ? `<p class="sub" style="margin-top:12px">${t("ov.rising", { v: nfFix(1).format(ex.pct_per_hour) })}${ex.eta_s ? t("ov.fills_in", { d: fmtDur(ex.eta_s) }) + (ex.before_reset ? t("ov.before_reset") : t("ov.after_reset")) : ""}.${tipI("exhaustion")}</p>` : ""}
        </div>` : ""}
        ${isAdmin() ? usersCard() : userLimitsCard(me, tk, order, held ? trialPassCard(trial) : "")}
      </div>`}
      ${held ? "" : trialCard(trial, offer)}
      ${tk && !tk.current ? priceListCard(tk, order) : ""}
      ${tk ? pastCard(tk) : ""}
      ${isAdmin() ? "" : inviteCard(ref)}
      ${machinesCard(keys.keys, S.install)}
    </section>`;
  wireSegs(main, render);
  wireMachines(main);
  if (tk) wirePast(main, tk);
  const fableClose = $("#fable-close", main);
  if (fableClose) fableClose.onclick = () => { S.prefs.fableNoteSeen = true; savePrefs(); $("#fable-note", main).remove(); };
  if (tk) wireOrdering(main, tk, order);
  if (trial) wireTrial(main, trial); else if (!isAdmin()) takeTrialParam();
  if (isAdmin()) $("#quota-bars").innerHTML = ov.quota.map(quotaBar).join("") || `<p class="muted">${t("ov.no_figures")}</p>`;
  if (isAdmin()) {
    const s = await usageApi(`/api/series?range=7d&granularity=day&split=user&tz_offset=${tzOffset()}`);
    stackedTime($("#ov-users"), s.points, "weighted", "user", "day");
  }
  if (tk) startCountdowns(main);
  if (S.paymentId) {
    const id = S.paymentId; S.paymentId = null;
    api(`/api/me/payments/${id}`).then(showPaymentNotice).catch(() => {});
  }
  if (S.payLink) { const code = S.payLink; S.payLink = null; payLinkDialog(code, tk); }
}
// ---------- the free trial (2026-11-14) ----------

// Offered to a user with no pass who never had one: a claim button, then Start now while the claim waits.
function trialCard(tr, offer) {
  if (!tr || !(tr.claim || (tr.can_claim && offer))) return "";
  const vars = { len: trialLen(tr.duration_min), tier: tierName(tr.tier, tr.label || tr.tier) };
  return `<div class="card trial-card" id="trial-card"><h3>${t("trial.title")}</h3>
    ${tr.claim ? `<p class="sub">${t("trial.waiting", { ...vars, date: fmtDate(tr.claim.expires_at) })}</p>
      <p><button class="btn primary" id="trial-start">${t("trial.start_btn")}</button></p>`
    : `<p class="sub">${t("trial.offer", vars)}</p>${tr.turnstile_site_key ? `<div id="trial-ts"></div>` : ""}
      <p><button class="btn primary" id="trial-claim"${tr.turnstile_site_key ? " disabled" : ""}>${t("trial.claim_btn")}</button></p>`}
    <div class="error" id="trial-err"></div></div>`;
}
// A waiting claim beside a running or queued pass (an admin's grant): a card among the user's other passes, starting
// once those end or are used up, or on Start now. Its ids are the trial card's, so wireTrial wires it the same.
function trialPassCard(tr) {
  if (!tr || !tr.claim) return "";
  return `<div class="pass-card queued" id="trial-card"><div class="pass-card-head"><b>${t("trial.title")} · ${tierName(tr.tier, tr.label || tr.tier)} (${trialLen(tr.duration_min)})</b>
      <span class="badge state-queued">${t("state.waiting")}</span></div>
    <div class="muted">${t("trial.waiting_held", { date: fmtShort(tr.claim.expires_at) })}</div>
    <button class="btn small" id="trial-start" data-confirm="1">${t("pass.start_now")}</button><div class="error" id="trial-err"></div></div>`;
}
function wireTrial(root, tr) {
  const card = $("#trial-card", root);
  if (!card) { takeTrialParam(); return; }
  const err = $("#trial-err", root);
  let token = "";
  const claim = $("#trial-claim", root), start = $("#trial-start", root);
  if (claim && tr.turnstile_site_key) {
    // Not loadScript: its crossorigin attribute would need CORS headers Turnstile's script doesn't promise.
    const ready = window.turnstile ? Promise.resolve() : new Promise((resolve, reject) => {
      const el = document.createElement("script");
      el.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"; el.async = true;
      el.onload = resolve; el.onerror = reject;
      document.head.appendChild(el);
    });
    ready.then(() => {
      window.turnstile.render($("#trial-ts", root), { sitekey: tr.turnstile_site_key, callback: (tok) => { token = tok; claim.disabled = false; },
        "expired-callback": () => { token = ""; claim.disabled = true; } });
    }).catch(() => { err.textContent = t("app.could_not"); });
  }
  if (claim) claim.onclick = async () => { if (await apiPost("/api/me/trial/claim", { turnstile_token: token, lang: LANG }, err, claim)) render(); };
  if (start) start.onclick = async () => {
    // Beside a running pass, a one-time start that can't be undone: asked first, as a queued pass's Start now is.
    if (start.dataset.confirm && !confirmInline(t("trial.confirm_start"))) return;
    const r = await apiPost("/api/me/trial/start", {}, err, start);
    if (r) { infoInline(t("trial.title"), t("trial.started", { date: fmtShort(r.ends_at) })); render(); }
  };
  // From the home page's "Try free" button: /dashboard?trial=1 brings the card into view once.
  if (takeTrialParam()) { card.scrollIntoView({ block: "center" }); card.classList.add("flash"); }
}
// True once when the URL carries ?trial=1, which it then drops, whether or not a trial card is shown.
function takeTrialParam() {
  const q = new URLSearchParams(location.search);
  if (q.get("trial") !== "1") return false;
  q.delete("trial");
  history.replaceState(null, "", `${location.pathname}${q.toString() ? `?${q}` : ""}${location.hash}`);
  return true;
}
// The usage totals as tiles: on the admin's overview over 24 h / 7 d / 30 d, with their own switch; under everyone else's
// usage history, `tot` is the chart's range summed, so the chart's range switch drives both.
function usageTiles(ov, tot) {
  const own = !tot;
  if (own) tot = ov.totals[S.prefs.period] || ov.totals["24h"];
  const unpriced = tot.unpriced_models || [];
  return `${own ? `<div class="controls">${seg("period", [["24h", t("period.24h")], ["7d", t("period.7d")], ["30d", t("period.30d")]], S.prefs.period)}</div>` : ""}
    <div class="tiles">
      <div class="card tile"><div class="label">${t("metric.requests")}${tipI("requests")}</div><div class="value">${fmtNum(tot.requests)}</div><div class="foot">${tot.requests >= 1000 ? t("ov.n_forwarded", { n: esc(nfFull.format(tot.requests)) }) : t("ov.forwarded")}</div></div>
      <div class="card tile"><div class="label">${t("metric.weighted")}${tipI("weighted")}</div><div class="value">${fmtNum(tot.weighted)}</div><div class="foot">${t("ov.in_ref", { ref: esc(refModel()) })}</div></div>
      <div class="card tile"><div class="label">${t("metric.raw")}${tipI("raw")}</div><div class="value">${fmtNum(tot.raw)}</div><div class="foot">${t("ov.cache_reads", { n: fmtNum(tot.cache_read) })}</div></div>
      <div class="card tile"><div class="label">${t("ov.cost")}${tipI("cost")}</div><div class="value">${fmtUsd(tot.cost_usd)}</div><div class="foot">${unpriced.length ? t("ov.unpriced", { models: bdi(unpriced.join(", ")) }) : isAdmin() ? t("ov.not_billed") : t("ov.list_prices")}</div></div>
      ${isAdmin() ? `<div class="card tile"><div class="label">${t("ov.active_users")}${tipI("active_users")}</div><div class="value">${nfFull.format(ov.active_users_24h)}</div><div class="foot">${t("ov.last_24h")}</div></div>` : ""}
      <div class="card tile"><div class="label">${t("ov.burn_rate")}${tipI("burn_rate")}</div><div class="value">${fmtNum(ov.burn_rate_weighted_per_min)}</div><div class="foot">${t("ov.burn_foot")}</div></div>
    </div>`;
}
// Discount countdowns in `root` (the overview, or the Renew dialog), on the server's clock; one ticker at a time.
function startCountdowns(root) {
  const p2 = new Intl.NumberFormat(LOC, { minimumIntegerDigits: 2 });
  const tick = () => {
    let ended = false;
    root.querySelectorAll(".countdown").forEach((el) => {
      const s = Math.max(0, Math.floor(+el.dataset.ends - Date.now() / 1000 - S.tkSkew));
      if (!s && !S.discountsEnded.has(el.dataset.ends)) { S.discountsEnded.add(el.dataset.ends); ended = true; }
      el.textContent = s ? t(s >= 86400 ? "price.offer_ends" : "price.offer_ends_short", { d: nf0.format(Math.floor(s / 86400)), h: p2.format(Math.floor((s % 86400) / 3600)), m: p2.format(Math.floor((s % 3600) / 60)), s: p2.format(s % 60) }) : t("price.offer_ended");
    });
    if (ended) { clearInterval(S.countdown); if (root.open) root.close(); render(); }   // once per end: the regular price returns
  };
  tick();
  clearInterval(S.countdown); S.countdown = setInterval(() => (document.contains(root.querySelector(".countdown")) && (!root.showModal || root.open) ? tick() : clearInterval(S.countdown)), 1000);
}
function showPaymentNotice(p) {
  const msg = paymentNoticeMsg(p);
  if (msg) infoInline(t("pay.title"), msg);
}
// The #payment/<id> result notice. infoInline() escapes the message it's handed, so this passes every
// server value (ref_id, label, error_shown) in raw: escaping it here too would double-escape ' and & etc.
function paymentNoticeMsg(p) {
  const what = p.upgrade ? t("up.what", { label: tierNameText(p.tier, p.label) }) : t("ord.what", { label: tierNameText(p.tier, p.label), len: lengthName(p.length) });
  return { paid: t("pay.paid", { ref: p.ref_id, what }), paid_unfulfilled: t("pay.unfulfilled", { ref: p.ref_id }),
    cancelled: t("pay.cancelled"), failed: t("pay.failed", { msg: p.error_shown || "" }), expired: t("pay.expired"),
    started: t("pay.pending") }[p.status];
}

// The buyer's ended passes, newest first: a purchase history, folded away. Each column sorts from its header (again to
// reverse), and the columns with set values (tier, how it ended) filter from a list when they hold more than one.
function pastCard(tk) {
  if (!tk.past || !tk.past.length) return "";
  return `<details class="card table-wrap fold" style="margin-top:16px"><summary><h3>${t("past.title")} <span class="badge">${nfFull.format(tk.past.length)}</span></h3></summary>
    <div id="past-list"></div></details>`;
}
function wirePast(root, tk) {
  const list = $("#past-list", root);
  if (!list) return;
  const past = tk.past, f = { tier: "", how: "" };
  let by = "period", desc = true;
  const tierText = (p) => tierNameText(p.tier, p.label), howText = (p) => t(`past.how_${p.how}`);
  const keys = { tier: tierText, period: (p) => p.starts_at, how: howText, tokens: (p) => (p.tokens ? p.tokens.weighted : -1), paid: (p) => p.amount };
  const options = (col, text) => [...new Map(past.map((p) => [p[col], text(p)]))];
  const filter = (col, text, all) => {
    const opts = options(col, text);
    return opts.length < 2 ? "" : `<select class="small" data-pfilter="${col}" aria-label="${esc(all)}"><option value="">${esc(all)}</option>${opts
      .map(([v, txt]) => `<option value="${esc(v)}" ${f[col] === v ? "selected" : ""}>${esc(txt)}</option>`).join("")}</select>`;
  };
  const th = (key, label, cls = "", tip = "") => `<th class="${cls}" aria-sort="${by === key ? (desc ? "descending" : "ascending") : "none"}"><button class="th-sort" data-psort="${key}">${label}<span class="arrow">${by === key ? (desc ? "↓" : "↑") : ""}</span></button>${tip}</th>`;
  const fill = () => {
    const k = keys[by];
    const shown = past.filter((p) => (!f.tier || p.tier === f.tier) && (!f.how || p.how === f.how))
      .sort((a, b) => { const x = k(a), y = k(b); const c = typeof x === "string" ? x.localeCompare(y, LOC) : x - y; return desc ? -c : c; });
    const filters = filter("tier", tierText, t("past.all_tiers")) + filter("how", howText, t("past.all_how"));
    list.innerHTML = `${filters ? `<div class="past-filters">${filters}</div>` : ""}<table class="data"><thead><tr>${th("tier", t("price.tier"))}${th("period", t("tk.period"))}${th("how", t("past.how"))}${th("tokens", t("pass.tokens"), "r", tipI("weighted"))}${th("paid", t("tk.paid"), "r")}</tr></thead>
    <tbody>${foldRows(shown.map((p) => `<tr><td>${tierName(p.tier, p.label)}${p.trial ? ` <span class="muted">(${t("trial.short")})</span>` : ""}</td><td class="nowrap">${fmtDate(p.starts_at)} ${t("app.arrow")} ${fmtDate(p.ended_at)}</td>
      <td class="muted">${howText(p)}</td>${tokensCell(p)}<td class="r">${esc(money(p.amount, p.currency))}</td></tr>`)) || `<tr><td colspan="5" class="muted">${t("search.none")}</td></tr>`}</tbody></table>${moreButton(shown.length)}`;
    wireMore(list);
    list.querySelectorAll("[data-psort]").forEach((b) => (b.onclick = () => {
      const key = b.dataset.psort;
      desc = by === key ? !desc : key !== "tier" && key !== "how";   // a new column opens with text A→Z, numbers and dates largest first
      by = key; fill();
    }));
    list.querySelectorAll("[data-pfilter]").forEach((sel) => (sel.onchange = () => { f[sel.dataset.pfilter] = sel.value; fill(); }));
  };
  fill();
}
function usersCard() {
  return `<div class="card"><h3>${t("ov.by_user_title")}</h3><p class="sub">${t("ov.by_user_sub")}</p><div class="chart short" id="ov-users"></div></div>`;
}
// With more than one live pass, one row each: the running ones with their own use and the one in use, then the queued
// ones; "Use first" picks which running pass serves first.
const fmtShort = (t_) => new Date(t_ * 1000).toLocaleString(LOC, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
// The pass in use counts down to its end: days, hours and minutes left, leading zero units left out ("21h:17m left").
function passLeft(end) {
  const m = Math.max(0, Math.floor((end - Date.now() / 1000) / 60));
  const parts = [[Math.floor(m / 1440), "d"], [Math.floor(m % 1440 / 60), "h"], [m % 60, "m"]];
  const from = parts.findIndex(([n], k) => n > 0 || k === 2);
  return t("pass.left", { d: parts.slice(from).map(([n, u]) => t(`pass.left_${u}`, { n: nf0.format(n) })).join(t("pass.left_join")) });
}
// Every pass's bar on the timeline is the same light gray (the cards' blue meters are usage, these are spans of time):
// the number and name tell them apart, a queued one is hatched and a used-up one dimmed.
function passColors(tl) {
  return (tl ? tl.passes : []).map(() => "background:var(--grid);color:var(--ink-2)");
}
const passNo = (n) => `<span class="pass-no">${nf0.format(n)}.</span> `;
// Passes are numbered, and their cards and timeline rows ordered, by when they were bought. `no[i]` is the number of
// the i-th pass in the server's lists (the card list and the timeline share that order).
function passNumbers(c) {
  const by = (c && c.passes ? c.passes : []).map((p, i) => ({ i, at: p.bought_at || 0 })).sort((a, b) => a.at - b.at || a.i - b.i);
  const no = [];
  by.forEach((x, k) => { no[x.i] = k + 1; });
  return no;
}
// A running pass held back by a limit: amber, with when it is back. Which limit holds it is marked on that limit's row.
function pausedChip(p) {
  return `<span class="badge state-paused">${p.back_at ? t("pass.back_in", { d: fmtHM(p.back_at - Date.now() / 1000) }) : t("pass.paused")}</span>`;
}
// On the row of the limit holding a pass back: a red ! whose tip says requests wait for it, and for how long.
function limitHit(secs) {
  const tip = secs ? t("pass.limit_hit_tip", { d: fmtHM(secs) }) : t("pass.limit_hit");
  return `<span class="tip-i alert" tabindex="0" role="button" aria-label="${esc(t("pass.limit_hit"))}" data-tip-html="${esc(`<span class="tip-line">${esc(tip)}</span>`)}"></span>`;   // one line: it is short
}
// The tokens a pass served so far: weighted, with raw beside it, on its card.
function passTokens(x) {
  return x && x.tokens ? `<div class="pass-use pass-tokens"><span>${t("pass.tokens")}${tipI("weighted")}</span><span class="num">${fmtNum(x.tokens.weighted)} <span class="muted">${t("pass.tokens_raw", { v: fmtNum(x.tokens.raw) })}</span></span></div>` : "";
}
// Weighted over raw, in a table cell.
const tokensCell = (x) => (x && x.tokens ? `<td class="r"><div>${fmtNum(x.tokens.weighted)}</div><div class="muted">${t("pass.tokens_raw", { v: fmtNum(x.tokens.raw) })}</div></td>` : `<td class="r muted">—</td>`);
// The passes other than the one in use, as cards. `i` stays each pass's place in the server's list, which pinning names.
function passList(c, no, extra = "") {
  const pct = (v) => (v == null ? "–" : `${nf0.format(Math.round(Math.min(100, v)))}${PCT}`);   // the request past a limit is still served: never above 100
  // Every pass says where it stands: in use, usable in a while (queued), used up, back in a while (at a limit, requests go on to the next
  // meanwhile), or ready behind the one in use.
  const full = (p) => p.used_up != null;
  const wait = (at) => (at ? at - Date.now() / 1000 : null);
  const badge = (p) => p.serving ? `<span class="badge state-active">${t("pass.serving")}</span>`
    : p.queued ? `<span class="badge state-queued">${t("pass.usable_in", { d: fmtDurLong(p.starts_at - Date.now() / 1000) })}</span>`
    : p.used_up ? `<span class="badge state-cancelled">${t("pass.used_up")}</span>`
    : full(p) ? pausedChip(p)
    : `<span class="badge">${t("pass.ready")}</span>`;
  // the limit holding a paused pass back: a red meter and a ! beside its name
  const use = (label, v, over, held, wait) => `<div class="pass-use${held ? " held" : ""}"><span>${label}${held ? limitHit(wait) : ""}</span><span class="muted num">${pct(v)}</span>${meter(over ? 100 : v, { fill: v })}</div>`;
  // A pass over before the weekly reset (a day pass, say): its weekly limit is simply the whole pass's use.
  const oneWeek = (p) => c.week_known && p.effective_end <= c.week_end;
  const others = c.passes.map((p, i) => ({ ...p, i })).filter((p) => !p.serving && !p.held).sort((a, b) => no[a.i] - no[b.i]);
  const bought = (p) => (p.bought_at ? `<div class="pass-bought">${t("pass.bought", { date: fmtShort(p.bought_at) })}</div>` : "");
  return othersGrid(`${extra}${others.map((p) => `<div class="pass-card${p.queued ? " queued" : ""}${p.used_up ? " spent" : ""}" data-pass="${p.i}">
      <div class="pass-card-head"><b>${passNo(no[p.i])}${tierName(p.tier, p.label)} (${passLen(p)})</b>${badge(p)}</div>
      <div class="muted">${p.queued ? fmtShort(p.starts_at) : t("tl.now")} ${t("app.arrow")} ${fmtShort(p.effective_end)}</div>
      ${p.queued ? "" : `${use(t("pass.use_5h"), p.pct_5h, false, full(p) && !p.used_up && p.pct_5h >= 100, wait(p.reset_5h))}${use(t("kname.ticket_limit"), p.pct_pass ?? p.pct_7d, full(p) && p.pct_7d >= 100, full(p) && !p.used_up && p.pct_7d >= 100, wait(p.reset_7d))}${passTokens(p)}`}
      ${p.queued || p.used_up ? "" : `<button class="btn small" data-pin="${p.i}" data-at="${p.starts_at}"${full(p) ? " disabled" : ""} data-name="${esc(`${tierNameText(p.tier, p.label)} (${passLen(p)})`)}">${t("pass.pin")}</button>`}
      ${p.queued ? `<button class="btn small" data-start="${p.i}" data-at="${p.starts_at}" data-name="${esc(`${tierNameText(p.tier, p.label)} (${passLen(p)})`)}">${t("pass.start_now")}</button>` : ""}
      ${bought(p)}</div>`).join("")}`);
}
// "Your other passes" and their cards, or nothing without any: passList's, and a waiting free trial's under one pass.
function othersGrid(cards) { return cards ? `<h4 class="pass-others">${t("pass.others")}</h4><div class="pass-cards">${cards}</div>` : ""; }
// `trial`: a waiting free trial's card (trialPassCard), shown with the user's other passes.
function userLimitsCard(me, tk, order, trial = "") {
  if (me.paused) return `<div class="card"><h3>${t("ov.your_limits")}</h3><div class="ticket">${t("ov.paused")}</div>${othersGrid(trial)}</div>`;
  const c = tk && tk.current;
  // A ticket over before the weekly reset (a day ticket, say) has nothing weekly about it for its holder: no refill
  // date, no weekly wording, just the ticket's own use.
  const oneWeek = !!c && c.week_known && (c.serving_end || c.effective_end) <= c.week_end;
  // A pass across a reset is in parts: how it splits, as the order dialog drew it, each part's use filled in, so a
  // used-up part reads as such. Nothing about it is weekly for its holder (the account's week is not theirs): its limit
  // reads as the pass's use, and each split as the next part's start.
  const tw = ((me.limits || []).find((l) => l.kind === "weekly_limit" && l.weeks) || {}).weeks;
  // The pass the parts are of: the one serving requests (the one in use, with several), as tw measures it.
  const sp = (c && c.passes && c.passes.length > 1 && c.passes.find((p) => p.serving || p.held)) || c;
  // A day pass across a reset borrows its next part as it needs it (2026-10-30), so it reads as one allowance: no split.
  const dayAcross = !!sp && !!tw && tw.weeks.length > 1 && sp.length === "day";
  const inParts = !!sp && !!tw && tw.weeks.length > 1 && !dayAcross;
  const days = sp ? (sp.effective_end - sp.starts_at) / 86400 : 0;
  const cur = inParts ? tw.weeks.findIndex((x) => x.state === "current") : -1;
  // Each split's time: the current part ends at the week's end, the others a week apart from it.
  const resets = inParts ? tw.weeks.slice(0, -1).map((x, i) => c.week_end + (i - cur) * 7 * 86400) : [];
  const partName = (i) => t("ov.part_n", { n: t(`ord.nth.${i + 1}`).toLowerCase() });   // as splitTerms names them
  const nextPart = inParts && cur >= 0 && cur < tw.weeks.length - 1 ? { name: partName(cur + 1), prev: partName(cur), at: resets[cur] } : null;
  const split = inParts ? `<div class="muted">${splitTerms({ p: tw.weeks.map((x) => x.share), starts_at: sp.starts_at }, "p", days, partUse(tw, resets))}</div>` : "";
  const noWeek = oneWeek || inParts || dayAcross;
  // A day pass's end and second part read as time from now: its dates are hours away.
  const short = !!c && c.effective_end - c.starts_at <= 2 * 86400;
  const fromNow = (ts) => fmtDur(Math.max(0, ts - Date.now() / 1000 - (S.tkSkew || 0)));
  const open = !!order && (order.status === "new" || order.status === "contacted");
  // Another ticket: now, beside this one (limits add up), or queued after the last one; a used-up ticket's starts at once.
  // With an order open it is greyed out, and pointing at it says why; the wrapper takes the hover a disabled button won't.
  const renewBtn = `<button class="btn small primary" id="renew-btn"${open ? " disabled" : ""}>${t(tk.replaces ? "new.button" : "renew.button")}</button>`;
  const renew = !c ? "" : open ? `<span class="blocked"${tipAttr(esc(t("renew.blocked")))}>${renewBtn}</span>` : renewBtn;
  const multi = !!c && !!c.passes && c.passes.length > 1;
  const extras = !c ? "" : `${c.bonuses.map((b) => `<div class="badge bonus">${t("ov.bonus_share", { share: `${nf0.format(Math.round(b.pct))}${PCT}`, date: fmtDate(b.ends_at) })}${b.note ? ` · ${bdi(b.note)}` : ""}</div>`).join("")}
      ${(c.day_bonuses || []).filter((b) => b.note).map((b) => `<div class="badge bonus">${plural("ov.bonus_extra_days", b.extra_days, { n: nf0.format(b.extra_days) })} · ${bdi(b.note)}</div>`).join("")}
      ${tk.replaces ? `<p class="sub">${t("ov.used_up")}</p>` : ""}
      ${c.bonus_pct ? `<p class="sub">${t("ov.bonus_measured", { share: `${nf0.format(Math.round(c.bonus_pct))}${PCT}` })}</p>` : ""}`;
  // With several passes, the one in use stands on its own above the others, with its limits in full.
  // A pass held at a limit (the one the user chose, or the one back soonest) stands there too, paused.
  const inUse = multi && c.passes.find((p) => p.serving || p.held);
  const inUseAt = inUse ? c.passes.indexOf(inUse) : -1;
  const no = passNumbers(c);
  const hero = inUse ? `<div class="pass-hero${inUse.held ? " held" : ""}" data-pass="${inUseAt}"><div class="pass-card-head"><b>${passNo(no[inUseAt])}${tierName(inUse.tier, inUse.label)} (${passLen(inUse)})</b>
      ${inUse.held ? pausedChip(inUse) : `<span class="badge state-active">${t("pass.serving")}</span>`}<span class="muted pass-hero-left">${passLeft(inUse.effective_end)}</span></div>
      ${split}${limitsCompact(me.limits, noWeek)}${passTokens(inUse)}${inUse.bought_at ? `<div class="pass-bought">${t("pass.bought", { date: fmtShort(inUse.bought_at) })}</div>` : ""}</div>` : "";
  const ticket = !tk || !tk.gated ? othersGrid(trial) : multi ? `<div class="ticket">
      <div class="ticket-head"><div class="muted">${t("pass.list", { btn: `<span class="btn small btn-ref">${t("pass.pin")}</span>` })}</div><div class="row-actions">${renew}</div></div>
      ${hero}${passList(c, no, trial)}${extras}</div>`
    : c ? `<div class="ticket">
      <div class="ticket-head"><div>${c.trial ? `<b>${t("trial.title")}</b> <span class="muted">${tierName(c.tier, c.label)}</span>` : t("ov.ticket_line", { label: tierName(c.tier, c.label) })}${c.upgraded_from ? ` <span class="muted">${t("up.from", { label: tierName(c.upgraded_from.tier, c.upgraded_from.label) })}</span>` : ""}</div><div class="row-actions">${renew}</div></div>
      <div class="muted">${short ? t("ov.ends_in", { d: fromNow(c.effective_end) }) : t("ov.ends", { date: fmtDate(c.effective_end) })}${c.bonus_days ? ` <span class="badge">${plural("ov.bonus_days", c.bonus_days, { n: nf0.format(c.bonus_days) })}</span>` : ""}${nextPart ? ` · ${t("ov.part_starts_in", { part: nextPart.name, d: fromNow(nextPart.at) })}`
        : noWeek ? "" : ` · ${c.week_known ? t("ov.week_ends", { date: fmtDate(c.week_end) }) : t("ov.week_unknown")}`}</div>
      ${split}${passTokens(c)}${extras}
      ${tk.queued ? `<div class="muted">${t("ov.next", { label: tierName(tk.queued.tier, tk.queued.label), date: fmtDate(tk.queued.starts_at) })}</div>` : ""}${othersGrid(trial)}</div>`
    : tk.queued ? `<div class="ticket">${t("ov.next_starts", { label: tierName(tk.queued.tier, tk.queued.label), date: fmtDate(tk.queued.starts_at) })}${othersGrid(trial)}</div>`
    : `<div class="ticket">${t("ov.ticket_ended")} ${t("ov.buy_below")}</div>`;
  return `<div class="card"><h3>${multi ? t("ov.your_passes") : c ? t("ov.your_ticket") : t("ov.your_limits")}</h3>
    <p class="sub">${c ? (nextPart ? t("ov.ticket_sub_parts", { part: nextPart.name, prev: nextPart.prev, d: fromNow(nextPart.at) }) : t(noWeek ? "ov.ticket_sub_one" : "ov.ticket_sub")) : t("ov.limits_sub", { served: tipT(t("ov.served"), "served") })}</p>
    ${ticket}${passTimeline(tk, inUseAt, no)}${inUse ? "" : limitsBlock(me.limits, noWeek, true)}</div>`;
}
// The user's live passes over time, when there is more than one: a row per pass, numbered as its card is, with a bar
// from its start (or now) to its end; the one in use is named in bold. A queued pass's bar is hatched. Where passes overlap, their rows run side by side.
function passTimeline(tk, inUseAt = -1, no = []) {
  const tl = tk && tk.timeline;
  if (!tl || tl.passes.length < 2) return "";
  const span = tl.end - tl.start;
  const at = (ts) => (Math.max(0, ts - tl.start) / span) * 100;
  const colors = passColors(tl);
  const cps = (tk.current && tk.current.passes) || [];   // the cards' passes, in the timeline's order
  const order = tl.passes.map((_, i) => i).sort((a, b) => (no[a] || a + 1) - (no[b] || b + 1));
  const rows = order.map((i) => {
    const p = tl.passes[i];
    const from = Math.max(p.starts_at, tl.start);
    const name = `${nf0.format(no[i] || i + 1)}. ${tierNameText(p.tier, p.label)} (${passLen(p)})`;
    // A bar names the time it spans and, for a running pass, how much of it is used (where that fits, see
    // fitBarLabels); a used-up pass's bar is dimmed.
    const cp = cps[i] && !cps[i].queued ? cps[i] : null;
    const pct = cp ? cp.pct_pass ?? cp.pct_7d : null;
    const used = pct == null ? "" : t("tl.used", { pct: `${nf0.format(Math.round(Math.min(100, pct)))}${PCT}` });
    // A running pass's bar reads the time it has left; a queued one's, its length.
    const len = p.starts_at > tl.start ? fmtDur(p.ends_at - from) : t("tl.left", { d: fmtDur(p.ends_at - from) });
    const tip = `${name}: ${p.starts_at > tl.start ? fmtDate(p.starts_at) : t("tl.now")} – ${fmtDate(p.ends_at)} · ${len}${used && ` · ${used}`}`;
    const cls = [p.starts_at > tl.start ? "later" : "", cp && cp.used_up ? "spent" : ""].filter(Boolean).join(" ");
    return `<div class="gantt-name${i === inUseAt ? " in-use" : ""}" data-pass="${i}">${esc(name)}</div><div class="gantt-track" data-pass="${i}">
      <i class="${cls}" style="${colors[i]};inset-inline-start:${at(from).toFixed(2)}%;width:${(at(p.ends_at) - at(from)).toFixed(2)}%"
        title="${esc(tip)}" aria-label="${esc(tip)}" role="img"><span><em>${esc(len)}</em>${used && `<b>${esc(used)}</b>`}</span></i></div>`;
  }).join("");
  // A timestamp at now and at each start and end, all on one line. One close to the label before, on the same day,
  // adds its time under that label; on another day it is left out. A bar's hover names its own times.
  const day = (ts) => new Date(ts * 1000).toLocaleDateString(LOC, { month: "short", day: "numeric" });
  const hm = (ts) => new Date(ts * 1000).toLocaleTimeString(LOC, { hour: "2-digit", minute: "2-digit" });
  const points = [...new Set([tl.start, ...tl.passes.flatMap((p) => [p.starts_at, p.ends_at]).filter((ts) => ts > tl.start)])].sort((a, b) => a - b);
  const labels = [];
  points.forEach((ts, k) => {
    const x = at(ts) / 100, prev = labels[labels.length - 1];
    if (k === 0) return labels.push({ x, ts: null, lines: [t("tl.now")] });
    if (!prev || x - prev.x >= (prev.ts == null ? 0.07 : 0.12)) return labels.push({ x, ts, lines: [day(ts), hm(ts)] });
    if (prev.ts != null && day(prev.ts) === day(ts) && hm(ts) !== prev.lines[prev.lines.length - 1]) prev.lines.push(hm(ts));
  });
  const ticks = labels.map((l) => `<em class="${l.x < 0.08 ? "edge-start" : l.x > 0.92 ? "edge-end" : ""}" style="inset-inline-start:${(l.x * 100).toFixed(2)}%"><small>${l.lines.join("<br>")}</small></em>`).join("");
  const tall = Math.max(...labels.map((l) => l.lines.length));
  // A faint line down every row and the axis at each start and end, so the bars read as spans on a calendar, not as
  // meters; now is only a tick on the axis.
  const side = document.documentElement.dir === "rtl" ? "left" : "right";
  const lines = points.slice(1).map((ts) => { const x = Math.min(at(ts), 99.9).toFixed(2);
    return `linear-gradient(to ${side}, transparent ${x}%, var(--grid) ${x}%, var(--grid) calc(${x}% + 1px), transparent calc(${x}% + 1px))`; }).join(",");
  return `<div class="pass-tl-wrap"><p class="sub">${t("tl.sub")}</p><div class="gantt" style="--tl-grid:${lines || "none"}">${rows}
    <div></div><div class="pass-axis" style="height:${10 + tall * 14}px" aria-hidden="true">${ticks}</div></div></div>`;
}
// "You picked Lite for a week." for a tier and length the price list still offers; anything else says nothing.
function pickedLine(prices, pick) {
  const tier = pick && typeof pick === "object" ? prices.tiers.find((x) => x.tier === pick.tier) : null;
  const len = tier && ["day", "week", "month"].includes(pick.length) && tier.lengths[pick.length] && t(`price.a_${pick.length}`);
  return len ? t("price.picked", { tier: esc(tierNameText(tier.tier, tier.label)), len }) : "";
}
// "60% of Claude Pro's weekly usage": compare_pct, worked out by the server. The same for every
// length, since a ticket's weekly piece pro-rates by day just as the plan's week does.
function shareOfPlan(tier, len) {
  const what = bdi(planName(tier.compare)), n = tier.compare_pct / 100;
  // A whole number of plans reads as plans: "One week of Claude Pro", "Two times Claude Pro's weekly usage".
  if (n >= 1 && Number.isInteger(n)) {
    const period = t(`home.plan_len_${len}`);
    return n === 1 ? t("home.plan_one", { period, what }) : t("home.plan_n", { what, usage: t(`home.usage_${len}`), n: t("home.num_words").split(",")[n] || nf0.format(n) });
  }
  return t("home.share_of", { pct: nf0.format(tier.compare_pct), what, period: t(`home.usage_${len}`) });
}
// One price list cell: the price, and under a longer length what that is a day, so the longer lengths' discount
// shows. `q`: the buyer's referral quote for this pass in `cur` (/api/referrals/quotes), when one applies: the price
// before any discount struck through, then the final one, with a note naming the sale and the referral discount.
function priceCell(l, cur, q) {
  const now = Date.now() / 1000 + S.tkSkew;
  // A discount that ended since the server answered shows the regular price; the countdown re-renders at its end.
  const live = !!l.discount_ends_at && l.discount_ends_at > now;
  const sale = live || !l.discount_ends_at ? l.amount : l.list_amount;
  const ref = !!q && q.off_usd > 0 && q.currency === cur;
  const a = ref ? q.amount : sale;
  const struck = live ? l.list_amount : ref ? sale : null;
  const soldOut = l.sold_out && l.sold_out_later !== false;
  return `${struck != null ? `<s class="muted">${esc(money(struck, cur))}</s> ` : ""}<b>${esc(money(a, cur))}</b>${soldOut || l.unavailable ? ` <span class="badge">${t(l.unavailable ? "price.unavailable" : "price.sold_out")}</span>` : ""}${ref ? `<div class="muted">${refNote(q, live ? l : null)}</div>` : ""}${l.days > 1 ? `<div class="muted">${t("price.per_day", { amount: esc(money(a / l.days, cur)) })}</div>` : ""}${live ? `<div class="muted countdown" data-ends="${l.discount_ends_at}"></div>` : ""}`;
}
// "10% referral discount", or during a sale (`saleL`: the price list's length, its sale live) "20% sale + 10% referral discount".
function refNote(q, saleL) {
  const pct = fmtPct(Math.round(q.pct_applied));
  return saleL && saleL.list_usd > 0 ? t("ord.sale_ref_discount", { sale: fmtPct(Math.round((1 - saleL.usd / saleL.list_usd) * 100)), pct }) : t("ord.ref_discount", { pct });
}
// The buyer's referral discount on every row of the price list (final review #3), asked for once per render.
async function applyRefPrices(pl, p) {
  let r;
  try { r = await api(`/api/referrals/quotes?currency=${encodeURIComponent(p.currency)}`); } catch { return; }
  if (!r || !document.contains(pl)) return;
  for (const q of r.quotes || []) {
    const tier = p.tiers.find((x) => x.tier === q.tier), l = tier && tier.lengths[q.length];
    const cell = l && pl.querySelector(`.tier-row[data-order="${CSS.escape(`${q.tier}:${q.length}`)}"] .tier-row-price`);
    if (cell) cell.innerHTML = priceCell(l, p.currency, q);
  }
}
// The price list as the buyer chose to see it (S.priceCur): its own currency (IRT), or USD from each length's USD
// fields, the home page's switch. Ordering in USD works as on the home page; the Pay button stays in Toman.
function pricesIn(p, cur) {
  if (cur !== "USD" || p.currency === "USD") return p;
  const usd = (l) => l && { ...l, amount: l.usd_total, list_amount: l.list_usd_total };
  return { ...p, currency: "USD", tiers: p.tiers.map((x) => ({ ...x, lengths: Object.fromEntries(Object.entries(x.lengths).map(([k, l]) => [k, usd(l)])) })) };
}
function curSelect(p) {
  if (p.currency === "USD") return "";
  const name = (c) => (c === "IRT" ? t("cur.IRT") : c === "USD" ? t("home.cur_usd") : esc(c));
  return `<select class="price-cur" aria-label="${esc(t("home.currency_label"))}">${[p.currency, "USD"].map((c) => `<option value="${esc(c)}"${c === S.priceCur ? " selected" : ""}>${name(c)}</option>`).join("")}</select>`;
}
// `renew`: in the Renew dialog, the line saying when the next ticket starts; no card around it there, and Continue
// sits beside Cancel in the dialog's action row. A length toggle over one tier list per length; a row is a radio.
function priceListCard(tk, order, renew, len) {
  const p = pricesIn(tk.prices, S.priceCur);
  const pick = takePick();
  const picked = pickedLine(p, pick);
  const open = !!order && (order.status === "new" || order.status === "contacted");   // one open order at a time
  // Only the lengths some tier sells get a toggle; shown first is the home page's pick, else the first offered.
  const L = [["day", t("price.1_day")], ["week", t("price.1_week")], ["month", t("price.1_month")]].filter(([k]) => p.tiers.some((x) => x.lengths[k]));
  const len0 = pick && L.some(([k]) => k === pick.length) ? pick.length : L.some(([k]) => k === len) ? len : L.length ? L[0][0] : "";
  // Sold out now but on sale after the buyer's running pass (sold_out_later false): orderable, to start then.
  const soldOut = (l) => l.sold_out && l.sold_out_later !== false;
  const canOrder = (tier, k) => !!tier.lengths[k] && !soldOut(tier.lengths[k]) && !tier.lengths[k].unavailable;
  // What a ticket buys against its compare plan (shareOfPlan); hidden without a compare_pct.
  const planShare = (tier, k) => tier.compare_pct != null ? `<span class="muted">${shareOfPlan(tier, k)}</span>` : "";
  const price = (l) => priceCell(l, p.currency);
  // The tier of the running pass is tagged, and checked when there is no pick.
  const cur = tk.current ? tk.current.tier : null;
  // The checked row: the pick's tier while it can be ordered, else the running pass's, else the first tier on sale.
  const list = (k) => {
    const tiers = p.tiers.filter((x) => x.lengths[k]);
    const first = (pick && pick.length === k && tiers.find((x) => x.tier === pick.tier && canOrder(x, k))) || tiers.find((x) => x.tier === cur && canOrder(x, k)) || tiers.find((x) => canOrder(x, k));
    return `<div class="tier-list" data-len="${k}"${k === len0 ? "" : " hidden"}>${tiers.map((tier) => `<label class="tier-row" data-order="${esc(tier.tier)}:${k}">
      <input type="radio" name="tier-${k}" value="${esc(tier.tier)}"${tier === first ? " checked" : ""}${canOrder(tier, k) ? "" : " disabled"}>
      <span class="tier-row-name"><b>${tierName(tier.tier, tier.label)}${tier.tier === cur ? ` <span class="badge">${t("price.current")}</span>` : ""}</b>${planShare(tier, k)}</span><span class="tier-row-price">${price(tier.lengths[k])}</span></label>`).join("")}</div>`;
  };
  const goBtn = `<button class="btn primary" type="button" id="order-go"${open ? " disabled" : ""}>${t("price.continue")}</button>`;
  const go = open ? `<span class="blocked"${tipAttr(esc(t("price.open_order")))}>${goBtn}</span>` : goBtn;
  const actions = renew ? `<div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>${go}</div>` : `<p class="price-go">${go}</p>`;
  return `<div class="price-list${renew ? "" : " card"}"${renew ? "" : ` id="prices"`}><h3>${renew ? t(tk.replaces ? "new.title" : "renew.title") : t("tab.tickets")}</h3><p class="sub">${renew || `${t("price.sub", { lengths: lengthsList(p.tiers, "price.a_") })}${p.rate_set_at ? t("price.rate_at", { date: fmtDate(p.rate_set_at) }) : ""}`}</p>
    <div class="len-pick"><div class="seg" role="group" aria-label="${esc(t("tk.length"))}">${L.map(([k, n]) => `<button type="button" data-len="${k}" aria-pressed="${k === len0}">${n}</button>`).join("")}</div>${tipH("", t("price.terms_note"))}${curSelect(tk.prices)}</div>
    ${L.map(([k]) => list(k)).join("")}
    ${actions}${p.vat_percent ? `<p class="sub">${t("pay.vat", { pct: fmtNum(p.vat_percent) })}</p>` : ""}${picked ? `<p class="sub">${picked}</p>` : ""}</div>`;
}

// ---------- referrals (design 2026-11-07): the overview's "Invite friends" card ----------

// `ref`: referrals.my_status's own shape ({enabled:false} or {enabled, link, friend_pct, units, waiting}), or null
// while referrals are off or the call failed - either way, nothing shows (the same as every other buyer-only card).
function inviteCard(ref) {
  const units = (ref && ref.units) || [];
  // Off: no link, but saved units stay usable and waiting rewards can still be approved (final review #8).
  if (!ref || (!ref.enabled && !units.length && !ref.waiting)) return "";
  const unitRow = (u) => `<div class="row-actions" style="margin-top:8px"><span>${t("ref.unit_row", { pct: fmtPct(u.pct), date: fmtDate(u.expires_at) })}${u.state === "held" ? ` <span class="muted">(${t("inv.held")})</span>` : ""}</span></div>`;
  return `<div class="card" style="margin-top:16px"><h3>${t("inv.title")}</h3>
    ${ref.enabled ? `<p class="sub">${t("inv.lede", { pct: fmtPct(ref.friend_pct) })}</p>
    <div class="copy-row"><code class="key" dir="ltr">${esc(ref.link)}</code><button class="btn small" data-copy="${esc(ref.link)}">${t("key.copy")}</button></div>` : `<p class="sub">${t("inv.off")}</p>`}
    ${units.length ? units.map(unitRow).join("") : `<p class="muted" style="margin-top:8px">${t("inv.no_units")}</p>`}
    ${ref.waiting ? `<p class="sub">${t("inv.waiting", { n: fmtNum(ref.waiting) })}</p>` : ""}
  </div>`;
}

// ---------- order requests: the buyer's side (design 2026-10-04, section 8) ----------

// A pass's length for its name, or "free trial" for a trial pass (2026-11-14).
const passLen = (p) => (p && p.trial ? t("trial.short") : lengthName(p.length));
const lengthName = (len) => (["day", "week", "month"].includes(len) ? t(`price.1_${len}`) : esc(len));
// The open order with Withdraw, or the latest closed one with Dismiss until it is dismissed. The admin note never reaches here.
// `pay`: online payment is offered, so an open Toman order gets a Pay button (sent unpaid, or its payment never came back).
function myOrderCard(o, pay) {
  if (!o) return "";
  const what = o.upgrade ? t("up.what", { label: tierName(o.tier, o.label) }) : t("ord.what", { label: tierName(o.tier, o.label), len: lengthName(o.length) });
  if (o.status === "new" || o.status === "contacted") {
    // Submitted, the admin in touch about paying (or paid here), the ticket live: where the order stands, as steps.
    const at = o.status === "contacted" ? 2 : 1, payable = !!pay && o.currency === pay.currency;
    const steps = ["ord.step_sent", payable ? "ord.step_pay" : "ord.step_contact", "ord.step_live"].map((k, i) => `<li class="${i < at ? "done" : i === at ? "now" : ""}">${t(k)}</li>`).join("");
    return `<div class="card order-note" id="my-order"><div><b>${t(payable ? "ord.received_pay" : "ord.received", { what })}</b>
      <div class="muted">${t("ord.quoted", { amount: esc(money(o.quoted_amount, o.currency)) })} · ${o.status === "contacted" ? t("ord.in_touch") : t(payable ? "ord.waiting_pay" : "ord.waiting")}</div>
      <ol class="order-steps">${steps}</ol></div>
      <div class="row-actions">${payable ? `<button class="btn small primary" data-my-order="pay" data-id="${o.id}">${t("pay.button_short", { amount: esc(money(o.quoted_amount, o.currency)) })}</button>` : ""}
      <button class="btn small" data-my-order="withdraw" data-id="${o.id}">${t("ord.withdraw")}</button></div></div>`;
  }
  const text = o.status === "done" ? t("ord.done") : o.status === "declined" ? t("ord.declined") : "";
  return text ? `<div class="card order-note" id="my-order"><div>${text} <span class="muted">${what}</span></div>
    <button class="btn small" data-my-order="dismiss" data-id="${o.id}">${t("ord.dismiss")}</button></div>` : "";
}
// What a buyer can order in: the price list's currency and USD, which always has a rate.
// `start`: with a running ticket, the choice of starting now beside it (the default) or after the last one ({ date, splitNow }).
function orderFormHtml(p, tier, len, email, payL, pay, manual, start) {
  const l = tier.lengths[len];
  const price = (c) => (c === "USD" ? money(l.usd_total, "USD") : money(l.amount, c));
  const payBtn = pay ? `<button class="btn primary" type="button" id="order-pay">${payLabel(payL, pay)}</button>` : "";
  return `<h3>${t("ord.title", { what: t("ord.what", { label: tierName(tier.tier, tier.label), len: lengthName(len) }) })}</h3>
    <p class="order-price"><b id="order-price">${esc(price(p.currency))}</b></p>
    <form id="f-order" class="form-grid order-form">
      ${email ? "" : `<label class="wide">${t("ord.email")}<input type="email" name="email" dir="ltr" required maxlength="254" autocomplete="email" placeholder="you@example.com"></label>`}
      ${start ? `<fieldset class="wide start-choice"><legend>${t("ord.start")}</legend>
        <label><input type="radio" name="start" value="now"${l.sold_out ? " disabled" : " checked"}><b>${t("ord.start_now")}</b>${l.sold_out ? `<span>${l.available_at ? t("ord.start_now_back", { text: fmtDur(l.available_at - Date.now() / 1000 - (S.tkSkew || 0)) }) : t("price.sold_out")}</span>` : ""}</label>
        <label><input type="radio" name="start" value="after"${l.sold_out_later ? " disabled" : l.sold_out ? " checked" : ""}><b>${tipH(t("ord.start_after"), `${esc(t("ord.start_after_tip", { date: fmtDate(start.date) }))}<br>${esc(t("ord.start_after_tip2"))}`)}</b>${l.sold_out_later ? `<span>${t("ord.start_after_sold_out", { date: fmtDate(start.date) })}</span>` : ""}</label></fieldset>` : ""}
      <p class="terms muted wide" id="order-split">${orderTerms(p, tier, len, start, !!start && !!l.sold_out)}</p>
      <label class="wide">${t("ord.message")}<textarea name="message" maxlength="1000" rows="1" placeholder="${esc(t("ord.message_ph"))}"></textarea></label>
      <label class="check wide"><input type="checkbox" name="terms"> ${t("ord.terms_accept")}</label>
      <div class="error wide" id="order-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        ${orderButtons(manual, payBtn)}</div>
    </form>`;
}
// The order's terms as one paragraph: when it starts and how it splits, the 5-hour cap and VAT, then the split bar.
// `after`: queued behind the buyer's current passes, so the split is the account's plain weekly one.
function orderTerms(p, tier, len, start, after) {
  const tail = ` ${t("ord.terms_l3")}${p.vat_percent ? ` ${t("pay.vat", { pct: fmtNum(p.vat_percent) })}` : ""}`;
  return splitOrGeneral(start && !after ? start.splitNow : p.week_split, len, tier.lengths[len].days, after, tail);
}
// ZarinPal refuses a StartPay without a Referer from the registered domain, and every page here is no-referrer.
function goPay(url) {
  const a = Object.assign(document.createElement("a"), { href: url, referrerPolicy: "origin" });
  document.body.append(a); a.click();
}
// A payment link's notice for every state but open. HTML: the masked email is escaped here.
function payLinkMsg(r) {
  if (r.state === "paid") return t(r.unfulfilled ? "pl.paid_unfulfilled" : "pl.paid");
  if (r.state === "other_email") return t("pl.other_email", { email: esc(r.email) });
  if (r.state === "other_order") return t("pl.other_order");
  return t("pl.invalid");
}
// The link's pass at its price, with the order dialog's terms for this account: it starts after the current passes.
async function payLinkDialog(code, tk) {
  let r;
  try { r = await api(`/api/me/paylinks/${encodeURIComponent(code)}`); } catch (e) { return alertInline(e.message); }
  if (r.state === "other_email") rememberPayLink(code);   // kept through signing out and in with the right account
  if (r.state !== "open") return openDialog(`<h3>${t("pl.title")}</h3><p>${payLinkMsg(r)}</p><p><button class="btn primary" data-close>${t("app.ok")}</button></p>`);
  const tier = tk && tk.prices && tk.prices.tiers.find((x) => x.tier === r.tier);
  const after = !!(tk && tk.current && !tk.replaces);
  const terms = tier && tier.lengths[r.length] ? orderTerms(tk.prices, tier, r.length, after ? { date: tk.next_start, splitNow: tk.split_now } : null, after) : "";
  const price = esc(money(r.amount, r.currency));
  const d = openDialog(`<h3>${t("ord.title", { what: t("ord.what", { label: tierName(r.tier, r.label), len: lengthName(r.length) }) })}</h3>
    <p class="order-price"><b>${price}</b></p><p class="muted">${t("pl.pay_by", { date: esc(fmtDate(r.pay_by)) })}</p>
    <form id="f-paylink" class="form-grid order-form">${terms ? `<p class="terms muted wide">${terms}</p>` : ""}
      <label class="check wide"><input type="checkbox" name="terms"> ${t("ord.terms_accept")}</label>
      <div class="error wide" id="pl-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        <button class="btn primary" type="submit">${t("pay.button", { amount: price })}</button></div></form>`);
  const f = $("#f-paylink", d);
  f.onsubmit = async (e) => {
    e.preventDefault();
    if (!f.terms.checked) { $("#pl-err", d).textContent = t("ord.terms_needed"); return; }
    const b = f.querySelector('button[type="submit"]');
    b.disabled = true; b.textContent = t("pay.going");
    try { goPay((await api(`/api/me/paylinks/${encodeURIComponent(code)}/pay`, { method: "POST", body: { terms_version: r.terms_version } })).url); }
    catch (err) { b.disabled = false; b.textContent = t("pay.button", { amount: price }); $("#pl-err", d).textContent = err.message; }
  };
}
// Without a Toman price (no IRT rate yet) the button has no amount; the server says why paying fails.
function payLabel(payL, pay) {
  return payL ? t("pay.button", { amount: esc(money(payL.amount, pay.currency)) }) : t("pay.button_plain");
}
// An unpaid order (Submit) only while the admin's Payment selector allows one.
function orderButtons(manual, payBtn) {
  const send = manual ? `<button class="btn primary" type="submit">${t("ord.send")}</button>` : "";
  return `${send}${send && payBtn ? `<p class="pay-or muted">${t("pay.or")}</p>` : ""}${payBtn}`;
}
// The referral discount (referrals design, task 6): asked for after the dialog opens, so an order without a user
// (never reaches here) or without a discount never shows anything extra. Changes nothing server-side (quote-only).
// The price shows the regular price struck (the sale's too, while one runs), and the Pay button the Toman amount
// ZarinPal will charge, from a second quote in the pay currency when it differs (final review #1, #7).
async function applyRefQuote(d, p, tier, len, pay, payL) {
  const quote = (c) => api(`/api/referrals/quote?tier=${encodeURIComponent(tier.tier)}&length=${encodeURIComponent(len)}&currency=${encodeURIComponent(c)}`);
  const other = !!pay && !!payL && pay.currency !== p.currency;
  let q, pq;
  try { [q, pq] = await Promise.all([quote(p.currency), other ? quote(pay.currency) : null]); }
  catch { return; }   // a signed-out or failed call: the plain price already shown stands
  if (!q || !(q.off_usd > 0) || !document.contains(d)) return;
  const l = tier.lengths[len];
  const sale = !!l.discount_ends_at && l.discount_ends_at > Date.now() / 1000 + S.tkSkew && l.list_usd > l.usd;
  const regular = sale ? (q.currency === "USD" ? l.list_usd_total : l.list_amount) : q.list_amount;
  const box = $(".order-price", d);
  if (box) box.innerHTML = `<s class="muted">${esc(money(regular, q.currency))}</s> <b>${esc(money(q.amount, q.currency))}</b>
    <div class="muted">${refNote(q, sale ? l : null)}</div>`;
  const pb = $("#order-pay", d), payQ = other ? pq : q;
  if (pb && payQ && payQ.off_usd > 0 && payQ.currency === pay.currency) {
    pb.dataset.label = t("pay.button", { amount: esc(money(payQ.amount, payQ.currency)) });
    if (!pb.disabled) pb.innerHTML = pb.dataset.label;
  }
}
function orderDialog(p, tier, len, pay, termsVersion, manual, start) {
  const payL = pay && pay.prices?.tiers.find((x) => x.tier === tier.tier)?.lengths[len];
  const d = openDialog(orderFormHtml(p, tier, len, S.user.email, payL, pay, manual, start));
  applyRefQuote(d, p, tier, len, pay, payL);
  const f = $("#f-order", d);
  const now = () => !!start && f.start.value === "now";
  // The terms follow the choice: a ticket starting now splits across the weeks from now.
  if (start) f.querySelectorAll('input[name="start"]').forEach((r) => (r.onchange = () => {
    $("#order-split", d).innerHTML = orderTerms(p, tier, len, start, !now());
  }));
  // The optional message starts one line tall and grows with what is typed.
  f.message.oninput = () => { f.message.style.height = "auto"; f.message.style.height = `${f.message.scrollHeight}px`; };
  f.onsubmit = async (e) => {
    e.preventDefault();
    if (!f.querySelector('button[type="submit"]')) return $("#order-pay", d).click();   // Enter, with only Pay offered
    if (!f.terms.checked) { $("#order-err", d).textContent = t("ord.terms_needed"); return; }
    const go = f.querySelector('button[type="submit"]');
    go.disabled = true;
    try {
      await api("/api/me/orders", { method: "POST", body: { tier: tier.tier, length: len, currency: p.currency, message: f.message.value, terms_version: termsVersion, lang: LANG, start_now: now(), ...(f.email ? { email: f.email.value } : {}) } });
      d.close(); render();
    } catch (err) { go.disabled = false; $("#order-err", d).textContent = err.message; }
  };
  const pb = $("#order-pay", d);
  if (pb) pb.onclick = async () => {
    if (f.email && !f.email.reportValidity()) return;
    if (!f.terms.checked) { $("#order-err", d).textContent = t("ord.terms_needed"); return; }
    pb.disabled = true; pb.textContent = t("pay.going");
    try {
      const r = await api("/api/orders/pay", { method: "POST", body: { tier: tier.tier, length: len, terms_version: termsVersion, lang: LANG, start_now: now(), ...(f.email ? { email: f.email.value } : {}) } });
      goPay(r.url);
    } catch (err) { pb.disabled = false; pb.innerHTML = pb.dataset.label || payLabel(payL, pay); $("#order-err", d).textContent = err.message; }
  };
}
// A timeline bar's label shows only when it fits inside the bar, checked again as the timeline's width changes: the
// length and the usage share, or on a narrower bar the usage share alone, or nothing.
function fitBarLabels(root) {
  root.querySelectorAll(".gantt").forEach((g) => {
    const fit = () => g.querySelectorAll(".gantt-track i").forEach((bar) => {
      const label = bar.querySelector("span"), len = label && label.querySelector("em"), used = label && label.querySelector("b");
      if (!label) return;
      label.hidden = false;   // a hidden label measures nothing
      if (len) len.hidden = false;
      const fits = () => label.scrollWidth + 8 <= bar.clientWidth;
      if (fits()) return;
      if (len && used) { len.hidden = true; if (fits()) return; }
      label.hidden = true;
    });
    fit();
    if (window.ResizeObserver) new ResizeObserver(fit).observe(g);
  });
}
function wireOrdering(root, tk, order) {
  fitBarLabels(root);
  // Pointing at a pass's card or at one of its stretches on the timeline lights up the others of that pass.
  root.querySelectorAll(".card").forEach((card) => {
    if (!card.querySelector("[data-pass]")) return;
    const light = (i) => {
      card.classList.toggle("pass-hl", i != null);
      card.querySelectorAll("[data-pass]").forEach((el) => el.classList.toggle("hl", el.dataset.pass === i));
    };
    card.addEventListener("pointerover", (e) => { const el = e.target.closest("[data-pass]"); light(el ? el.dataset.pass : null); });
    card.addEventListener("pointerleave", () => light(null));
  });
  root.querySelectorAll("[data-pin]").forEach((b) => (b.onclick = () => {
    const d = openDialog(`<h3>${t("pass.pin_title", { pass: esc(b.dataset.name) })}</h3><p>${t("pass.confirm_pin")}</p>
      <div class="error" id="pin-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        <button class="btn primary" type="button" id="pin-go">${t("pass.pin")}</button></div>`);
    $("#pin-go", d).onclick = async (e) => {
      e.target.disabled = true;
      try { await api("/api/me/tickets/pin", { method: "POST", body: { pass: +b.dataset.pin, starts_at: +b.dataset.at } }); d.close(); render(); }
      catch (err) { e.target.disabled = false; $("#pin-err", d).textContent = err.message; }
    };
  }));
  // A queued pass can start now, beside the running ones, once: the server refuses when there is no room for it now.
  root.querySelectorAll("[data-start]").forEach((b) => (b.onclick = () => {
    const d = openDialog(`<h3>${t("pass.start_title", { pass: esc(b.dataset.name) })}</h3><p>${t("pass.confirm_start")}</p>
      <div class="error" id="start-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        <button class="btn primary" type="button" id="start-go">${t("pass.start_now")}</button></div>`);
    $("#start-go", d).onclick = async (e) => {
      e.target.disabled = true;
      try { await api("/api/me/tickets/start", { method: "POST", body: { pass: +b.dataset.start, starts_at: +b.dataset.at } }); d.close(); render(); }
      catch (err) { e.target.disabled = false; $("#start-err", d).textContent = err.message; }
    };
  }));
  // Cancel an unused pass bought minutes ago: ZarinPal sends the money back to the card it came from.
  root.querySelectorAll("[data-refund]").forEach((b) => (b.onclick = () => {
    const d = openDialog(`<h3>${t("refund.title", { pass: esc(b.dataset.name) })}</h3><p>${t("refund.confirm", { amount: esc(b.dataset.amount) })}</p>
      <div class="error" id="refund-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("refund.keep")}</button>
        <button class="btn danger" type="button" id="refund-go">${t("refund.btn")}</button></div>`);
    $("#refund-go", d).onclick = async (e) => {
      e.target.disabled = true;
      try {
        await api(`/api/me/payments/${+b.dataset.refund}/refund`, { method: "POST", body: {} });
        d.querySelector("p").textContent = t("refund.done");
        e.target.remove();
        d.querySelector("[data-close]").textContent = t("app.close");
      }
      catch (err) { e.target.disabled = false; $("#refund-err", d).textContent = err.message; }
    };
  }));
  const rb = root.querySelector("#renew-btn");
  if (rb) rb.onclick = () => {
    const d = openDialog(priceListCard(tk, order, t(tk.replaces ? "new.sub" : "renew.sub")));
    wireOrdering(d, tk, order);
    startCountdowns(d);
  };
  // The price list: the length toggle shows that length's tier list, and Continue orders its checked tier.
  let pl = root.querySelector(".price-list"), go = pl && pl.querySelector("#order-go");
  const showLen = (k) => pl.querySelectorAll("[data-len]").forEach((el) => (el.tagName === "BUTTON" ? el.setAttribute("aria-pressed", String(el.dataset.len === k)) : (el.hidden = el.dataset.len !== k)));
  const renewSub = root.tagName === "DIALOG" ? t(tk.replaces ? "new.sub" : "renew.sub") : undefined;
  const wirePl = () => {
    const prices = pricesIn(tk.prices, S.priceCur);
    applyRefPrices(pl, prices);
    pl.querySelectorAll(".seg [data-len]").forEach((b) => (b.onclick = () => showLen(b.dataset.len)));
    // The currency switch redraws the list in place, on the length shown.
    const sel = pl.querySelector(".price-cur");
    if (sel) sel.onchange = () => {
      S.priceCur = sel.value;
      const shown = pl.querySelector(".seg [aria-pressed=true]");
      const box = document.createElement("div");
      box.innerHTML = priceListCard(tk, order, renewSub, shown && shown.dataset.len);
      const fresh = box.firstElementChild;
      pl.replaceWith(fresh); pl = fresh; go = pl.querySelector("#order-go");
      pl.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => { root.close(); render(); }));   // the Renew dialog's Cancel
      wirePl(); startCountdowns(root);
    };
    go.onclick = () => {
      const list = pl.querySelector(".tier-list:not([hidden])"), r = list && list.querySelector("input:checked");
      const tier = r && prices.tiers.find((x) => x.tier === r.value);
      // A used-up ticket's replacement starts now either way: no choice to offer.
      const c = tk.current, start = c && !tk.replaces ? { date: tk.next_start, splitNow: tk.split_now } : null;
      if (tier) orderDialog(prices, tier, list.dataset.len, tk.pay, tk.terms_version, tk.manual, start);
    };
  };
  if (pl) wirePl();
  // The home page's pick, once: it opens straight away while it can be ordered (not sold out, no open order).
  const pick = takePick();
  // With a running ticket the price list is in the Renew dialog: open that, and its own wiring opens the pick.
  if (pick && pick.open) {
    const r = go && !go.disabled && pl.querySelector(`.tier-list[data-len="${CSS.escape(pick.length)}"] input[value="${CSS.escape(pick.tier)}"]:not(:disabled)`);
    if (r) { pick.open = false; r.checked = true; showLen(pick.length); go.click(); } else if (rb && !rb.disabled) rb.click(); else pick.open = false;
  }
  root.querySelectorAll("[data-my-order]").forEach((b) => (b.onclick = async () => {
    const act = b.dataset.myOrder;
    if (act === "withdraw" && !confirmInline(t("ord.confirm_withdraw"))) return;
    if (act === "pay") {
      b.disabled = true;
      try { goPay((await api(`/api/me/orders/${+b.dataset.id}/pay`, { method: "POST", body: {} })).url); }
      catch (e) { b.disabled = false; alertInline(e.message); }
      return;
    }
    try { await api(`/api/me/orders/${+b.dataset.id}/${act}`, { method: "POST", body: {} }); render(); } catch (e) { alertInline(e.message); }
  }));
}

function quotaBar(q) {
  const name = ["5h", "7d", "7d_oi"].includes(q.bucket) ? t(`quota.bucket_${q.bucket}`) : esc(q.bucket);
  if (q.utilization_pct == null) return `<div style="margin-bottom:14px"><b>${name}</b> <span class="muted">${t("quota.no_data")}</span></div>`;
  const resets = q.resets_at ? t("quota.resets_in", { d: fmtDur(q.resets_at - Date.now() / 1000) }) : "";
  const pts = (v) => nfFix(1).format(v);
  // The biggest shares get their own segment; the rest fold into one "Other" so a crowded account stays readable.
  const shares = Object.entries(q.shares).sort((a, b) => b[1] - a[1]);
  const named = topKeys(Object.fromEntries(shares), 5);
  const folded = shares.filter(([k]) => !named.includes(k));
  const segs = shares.filter(([k]) => named.includes(k))
    .concat(folded.length ? [[OTHER, folded.reduce((a, [, v]) => a + v, 0)]] : [], [["unattributed", q.unattributed || 0]])
    .filter(([, v]) => v > 0.05);
  const otherName = plural("quota.other_users", folded.length);
  const label = (k) => k === "unattributed" ? tipT(t("ov.not_attributed"), "unattributed") : k === OTHER ? otherName : bdi(k);
  const tip = (k, v) => k === "unattributed" ? t("quota.seg_unattributed", { v: pts(v) })
    : k === OTHER ? t("quota.seg_other", { name: otherName, v: pts(v), users: folded.map(([u, x]) => `${bdi(u)} ${pts(x)}`).join(" · ") })
    : t("quota.seg_user", { name: bdi(k), v: pts(v) });
  return `<div style="margin-bottom:16px">
    <div style="display:flex;justify-content:space-between;align-items:baseline"><span><b>${tipT(name, `bucket:${q.bucket}`)}</b>
      <span style="font-size:22px;font-weight:650;margin-inline-start:8px${q.utilization_pct >= 100 ? ";color:var(--critical-text)" : ""}">${fmtPct(q.utilization_pct)}</span></span>
      <span class="muted">${esc(resets)}${q.stale ? ` · ${tipT(t("quota.stale"), "stale")}` : ""}</span></div>
    <div class="stack" role="img" aria-label="${esc(t("quota.aria", { bucket: name, pct: fmtPct(q.utilization_pct) }))}">
      ${segs.map(([k, v]) => `<span${tipAttr(tip(k, v))} style="width:${v}%;background:${colorFor("user", k)}"></span>`).join("")}
    </div>
    <div class="legend">${segs.map(([k, v]) => `<span${k === OTHER ? tipAttr(tip(k, v)) : ""}><i style="background:${colorFor("user", k)}"></i>${label(k)} ${pts(v)}</span>`).join("")}</div>
  </div>`;
}

// A series' points added up: the totals over its whole range.
function sumPoints(points) {
  const tot = { requests: 0, weighted: 0, raw: 0, cache_read: 0, cost_usd: 0, unpriced_models: [] };
  for (const pt of points) {
    for (const k of ["requests", "weighted", "raw", "cache_read", "cost_usd"]) tot[k] += pt[k];
    tot.unpriced_models.push(...pt.unpriced_models.filter((m) => !tot.unpriced_models.includes(m)));
  }
  return tot;
}
// A tab whose sub-tabs are views of their own (Usage, Logs): unlike subTabs' panes, only the open one is fetched and
// drawn (a chart drawn hidden has no size); picking another re-renders the tab. `subs` is [[key, renderer]] with the
// label at `${view}.sub_${key}`; the sub-view's own heading gives way to the tab's.
async function subViews(main, view, subs) {
  const k = subs.some(([s]) => s === S.sub[view]) ? S.sub[view] : subs[0][0];
  S.sub[view] = k;
  main.innerHTML = `<section class="view"><h2>${t(`tab.${view}`)}</h2><div class="subview"><nav class="subnav" role="tablist" aria-orientation="vertical">${subs.map(([s]) =>
    `<button type="button" role="tab" data-vsub="${s}" aria-selected="${s === k}">${esc(t(`${view}.sub_${s}`))}</button>`).join("")}</nav><div class="subpanes"></div></div></section>`;
  main.querySelector(".subnav").onclick = (e) => {
    const b = e.target.closest("[data-vsub]"); if (!b || b.dataset.vsub === S.sub[view]) return;
    S.sub[view] = b.dataset.vsub; history.replaceState(null, "", `#${view}/${b.dataset.vsub}`); render();
  };
  const pane = main.querySelector(".subpanes");
  await subs.find(([s]) => s === k)[1](pane);
  pane.querySelector("section.view > h2:first-child")?.remove();
}
function renderUsage(main) { return subViews(main, "usage", [["history", renderUsageHistory], ["models", renderModels], ["activity", renderActivity]]); }
// Logs: the requests, the errors and (an admin's) the audit log's events.
function renderLogs(main) { return subViews(main, "sessions", [["requests", renderSessions], ["errors", renderErrors], ...(isAdmin() ? [["events", renderAudit]] : [])]); }
async function renderUsageHistory(main) {
  const p = S.prefs;
  const splits = isAdmin() ? [["user", t("usage.by_user")], ["model", t("usage.by_model")], ["provider", t("usage.by_provider"), "split:provider"]] : [["model", t("usage.by_model")], ["provider", t("usage.by_provider"), "split:provider"]];
  if (!isAdmin() && p.split === "user") p.split = "model";
  // A granularity giving under 4 buckets in the range (Daily over 24 h, Weekly over 7 days) is greyed out, and the chart
  // falls back to the finest one, without overwriting the saved choice for the longer ranges.
  const days = { "1d": 1, "7d": 7, "30d": 30, "90d": 90, "365d": 365 }[p.range] || 7;
  const tooCoarse = (g) => days / { hour: 1 / 24, day: 1, week: 7 }[g] < 4;
  const gran = tooCoarse(p.granularity) ? "hour" : p.granularity;
  const [d, ov] = await Promise.all([usageApi(`/api/series?range=${p.range}&granularity=${gran}&split=${p.split}&tz_offset=${tzOffset()}`), isAdmin() ? null : usageApi("/api/overview")]);
  main.innerHTML = `<p class="lede">${t(isAdmin() ? "usage.lede_admin" : "usage.lede_user", { weighted: tipT(t("metric.weighted"), "weighted"), raw: tipT(t("metric.raw"), "raw"), ref: esc(refModel()) })}</p>
    <div class="controls">
      ${seg("range", [["1d", t("range.1d")], ["7d", t("range.7d")], ["30d", t("range.30d")], ["90d", t("range.90d")], ["365d", t("range.365d")]], p.range)}
      ${seg("granularity", ["hour", "day", "week"].map((g) => [g, t(`gran.${g}`), null, tooCoarse(g)]), gran)}
      ${seg("split", splits, p.split)}
      ${seg("metric", Object.entries(METRICS).map(([k, v]) => [k, v, `metric:${k}`]), p.metric)}
    </div>
    <div class="card"><h3>${t(`usage.per_${gran}`, { metric: esc(METRICS[p.metric]) })}</h3><p class="sub" id="usage-hint">${t("usage.zoom")}</p>
      <div class="chart tall" id="usage-chart"></div><div id="usage-table"></div></div>
    ${ov ? `<div style="margin-top:16px">${usageTiles(ov, sumPoints(d.points))}</div>` : ""}`;
  wireSegs(main, render);
  if (!d.points.length) { $("#usage-chart").outerHTML = `<p class="muted">${t("usage.none")}</p>`; return; }
  const { keys, times, series } = stackedTime($("#usage-chart"), d.points, p.metric, p.split, gran);
  if (keys.length > 1) $("#usage-hint").textContent = t("usage.zoom_legend");
  $("#usage-table").innerHTML = tableView(t("app.show_table"), [t("usage.period"), ...keys.map(seriesLabel)], times.map((tm) =>
    [timeLabel(gran)(tm * 1000), ...keys.map((k) => fmtMetric(p.metric, series[k].get(tm) || 0))]));
}

async function renderUsers(main) {
  const [{ users }, lim] = await Promise.all([usageApi("/api/users"), api("/api/limits")]);
  S.kinds = lim.kinds;
  main.innerHTML = `<section class="view"><h2>${t("tab.users")}</h2>
    <p class="lede">${t("users.lede", { share: tipT(t("users.est_share"), "share") })}</p>
    <div class="controls"><button class="btn primary" id="add-user">${t("users.add")}</button></div>
    <div class="card table-wrap"><table class="data"><thead><tr>
      <th>${t("app.user")}${tipI("key_prefix", t("users.about_prefix"))}</th><th class="r">${t("range.1d")}</th><th class="r">${t("range.7d")}</th><th class="r">${t("range.30d")}</th><th class="r">${t("users.share_col")}${tipI("share_col")}</th><th class="r">${t("users.passes_col")}${tipI("passes_col")}</th>${manyAccounts() ? `<th>${t("users.account_col")}${tipI("user_account")}</th>` : ""}<th>${t("users.limits")}${tipI("limits_col")}</th><th>${t("users.last_request")}</th><th></th></tr></thead>
      <tbody>${users.map(userRow).join("")}</tbody></table></div>
    <p class="muted" style="font-size:12px;margin-top:8px">${t("users.foot")}</p>
  </section>`;
  $("#add-user").onclick = addUserDialog;
  wireUserActions(main, users);
  main.querySelectorAll("[data-uacct]").forEach((sel) => (sel.onchange = async () => {
    try { await api(`/api/admin/users/${sel.dataset.uacct}/account`, { method: "PUT", body: { account: sel.value } }); render(); }
    catch (e) { sel.value = sel.dataset.prev ?? ""; alertInline(e.message); }   // not reassigned: show the account it still has
  }));
  // A click anywhere on a row, except its buttons, links, selects and tips, opens that user's page.
  main.querySelectorAll("tr[data-user]").forEach((tr) => tr.addEventListener("click", (e) => {
    if (!e.target.closest("button, a, select, [data-tip], [data-tip-html], [popover]")) location.hash = `user/${tr.dataset.user}`;
  }));
}
function wireUserActions(root, users) {
  root.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", () => {
    const m = b.closest("[popover]");
    if (m) { if (TIP.for === b) hideTip(); m.hidePopover(); }
    userAction(b.dataset.act, +b.dataset.id, users.find((u) => u.id === +b.dataset.id));
  }));
  // Each menu opens under its button, flipped above it or to the other side when the page has no room.
  root.querySelectorAll(".row-menu").forEach((m) => m.addEventListener("toggle", (e) => {
    if (e.newState !== "open") { if (m.contains(TIP.for)) hideTip(); return; }
    const r = root.querySelector(`[popovertarget="${m.id}"]`).getBoundingClientRect();
    const vw = document.documentElement.clientWidth, vh = window.innerHeight, gap = 4, gutter = 8;
    const rtl = document.documentElement.dir === "rtl", w = m.offsetWidth, h = m.offsetHeight;
    const left = rtl ? r.left : r.right - w;
    m.style.left = `${Math.max(gutter, Math.min(left, vw - gutter - w))}px`;
    m.style.top = `${r.bottom + gap + h <= vh - gutter || r.top - gap - h < gutter ? r.bottom + gap : r.top - gap - h}px`;
  }));
}

function userRow(u) {
  const state = u.revoked ? `<span class="badge">${t("users.revoked")}</span>` : !u.enabled ? `<span class="badge">${t("users.disabled")}</span>` : "";
  const cell = (k) => `<td class="r">${tipLine(fmtNum(u.usage[k].weighted), `${t("models.m_cost")}: ${fmtUsd(u.usage[k].cost_usd)}`)}</td>`;
  // In Claude Pro weeks over every subscription: small numbers, so three decimals.
  const share = (b) => (u.share[b] == null ? "—" : new Intl.NumberFormat(LOC, { maximumFractionDigits: 3 }).format(u.share[b]));
  // The subscription the user's requests go to off a pass; one not linked any more reads as none picked.
  const acct = manyAccounts() ? `<td><select class="small" data-uacct="${u.id}" data-prev="${esc(S.accounts.some((a) => a.account === u.account) ? u.account : "")}" aria-label="${esc(t("users.account_col"))}">${S.accounts.some((a) => a.account === u.account) ? "" : `<option value="" selected>—</option>`}${S.accounts.map((a) => `<option value="${esc(a.account)}"${a.account === u.account ? " selected" : ""}>${esc(acctName(a))}</option>`).join("")}</select></td>` : "";
  return `<tr class="clickable" data-user="${u.id}">
    <td><span class="dot" style="background:${colorFor("user", u.name)};margin-inline-end:6px"></span><a class="user-link" href="#user/${u.id}"><b>${bdi(u.name)}</b></a> ${u.role === "admin" ? `<span class="badge">${t("users.admin")}</span>` : ""} ${state}${u.ticket && u.ticket.paused && u.ticket.gated ? `<span class="badge">${t("users.tickets_paused")}</span>` : u.ticket && u.ticket.live ? `<span class="badge">${u.ticket.current ? t("users.ticket") : t("users.ticket_queued")}</span>` : u.ticket && u.ticket.gated ? `<span class="badge">${t("users.ticket_ended")}</span>` : ""}${tipH("", `<span class="tip-line">${t("sess.key")}: <code>${esc(u.prefix)}…</code></span>${u.routes_prefix ? `<span class="tip-line">OpenCode: <code>${esc(u.routes_prefix)}…</code></span>` : ""}`)}</td>
    ${cell("24h")}${cell("7d")}${cell("30d")}
    <td class="r">${share("5h")} / ${share("7d")}</td>
    <td class="r nowrap">${u.passes.active + u.passes.used_up + u.passes.expired ? `${fmtNum(u.passes.active)} / ${fmtNum(u.passes.used_up)} / ${fmtNum(u.passes.expired)}` : "—"}</td>${acct}
    <td class="nowrap">${limitsSummary(u.limits)}</td>
    <td class="muted nowrap">${fmtAgo(u.last_seen)}${u.last_ip ? ` · <bdi title="${esc(u.last_ip)}">${esc(shortIp(u.last_ip))}</bdi>${u.last_place && u.last_place.country ? ` ${tipLine(esc(u.last_place.country), fmtPlace(u.last_place))}` : ""}` : ""}</td>
    <td>${userActions(u)}</td></tr>`;
}
// The Limits column in one line: the limit nearest its cap (red when it holds requests back), "+N" for the others; every
// limit in full behind its "?". The user's passes are in the row menu's Passes view.
function limitsSummary(ls) {
  if (!ls.length) return `<span class="muted">${t("lim.none")}</span>`;
  const metered = ls.filter((l) => l.kind !== "allowed_models" && !l.skipped && l.pct != null);
  const top = metered.length ? metered.reduce((a, b) => ((b.exceeded ? 1e9 : b.pct) > (a.exceeded ? 1e9 : a.pct) ? b : a)) : ls[0];
  const v = top.kind === "allowed_models" || top.skipped || top.pct == null ? "—" : `${nf0.format(Math.round(Math.min(100, top.pct)))}${PCT}`;
  const more = ls.length > 1 ? ` <span class="muted">+${nf0.format(ls.length - 1)}</span>` : "";
  return tipH(`<span${top.exceeded ? ' class="lim-hit"' : ""}>${esc(I18N.en[`ksum.${top.kind}`] && !(top.scope && top.scope !== "*") ? t(`ksum.${top.kind}`) : limitLabel(top))} <span class="num">${v}</span></span>${more}`,
    ls.map((l) => `<span class="tip-line">${esc(limitLabel(l))}: ${esc(limitValue(l))}</span>`).join(""));
}
// The user's passes and limits as their dashboard shows them, read-only: its buttons act on the signed-in user's own.
async function userPassesDialog(u) {
  const d = openDialog(`<h3>${t("users.passes_of", { name: bdi(u.name) })}</h3><div id="up-body" class="muted">${t("app.loading")}</div>
    <p><button class="btn primary" data-close>${t("app.done")}</button></p>`);
  try {
    const r = await api(`/api/admin/users/${u.id}/passes`);
    const tk = r.tickets && r.tickets.enabled !== false ? r.tickets : null;
    d.querySelector("#up-body").outerHTML = `<div class="user-passes">${userLimitsCard({ limits: r.limits, paused: r.paused }, tk, null)}</div>`;
    d.querySelectorAll(".user-passes #renew-btn, .user-passes [data-pin], .user-passes [data-start], .user-passes [data-refund]").forEach((b) => (b.closest(".blocked") || b).remove());
    // The card's own heading ("Your passes") and the hint about the buttons just removed.
    d.querySelectorAll(".user-passes .card > h3, .user-passes .ticket-head > .muted").forEach((el) => el.remove());
  } catch (e) { const b = d.querySelector("#up-body"); if (b) b.textContent = e.message; }
}
// One "⋯" button per user opening a menu of every action (an auto popover: outside clicks and Escape close it).
// 24-px stroke icons for the user menu, one per action.
const MENU_IC = {
  passes: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 10h18M7 15h4"/>',
  limits: '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
  trial: '<path d="M20 12v10H4V12M2 7h20v5H2zM12 22V7"/><path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/>',
  grant: '<path d="M2 9a3 3 0 0 0 0 6v2a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-2a3 3 0 0 0 0-6V7a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2z"/><path d="M13 5v2M13 17v2M13 11v2"/>',
  rename: '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
  rotate: '<path d="M21 12a9 9 0 1 1-2.6-6.4L21 8"/><path d="M21 3v5h-5"/>',
  routes_key: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6M15.5 7.5l3 3L22 7l-3-3"/>',
  routes_key_remove: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m11.4 11.6 4.1-4.1M16 3l5 5M21 3l-5 5"/>',
  upgrade: '<path d="m18 15-6-6-6 6"/><path d="M12 9v12M5 3h14"/>',
  ungate: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 9.9-1"/>',
  disable: '<circle cx="12" cy="12" r="10"/><path d="M10 15V9M14 15V9"/>',
  enable: '<circle cx="12" cy="12" r="10"/><path d="m10 8 6 4-6 4z"/>',
  revoke: '<circle cx="12" cy="12" r="10"/><path d="m4.9 4.9 14.2 14.2"/>',
  delete: '<path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6M10 11v6M14 11v6"/>',
};
function userActions(u) {
  const item = (act, label, tip, cls = "") => `<button type="button" class="row-menu-item${cls}" role="menuitem" data-act="${act}" data-id="${u.id}" data-tip-side="right" data-tip="${tip}"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true">${MENU_IC[act]}</svg><span>${label}</span></button>`;
  const opencode = item("routes_key", u.routes_prefix ? t("users.new_opencode") : t("users.opencode"), "act_routes_key") +
    (u.routes_prefix ? item("routes_key_remove", t("users.remove_opencode"), "act_routes_key_remove") : "");
  const upgrade = u.limits.some((l) => l.kind === "cost_total") && !u.revoked ? item("upgrade", t("users.upgrade"), "act_upgrade") : "";
  const paused = u.ticket && u.ticket.paused;
  const ungate = u.ticket && u.ticket.gated && (!u.ticket.live || paused) && (!u.revoked || paused)   // revoked: ends a paused ticket
    ? item("ungate", t("users.ungate"), paused ? "act_ungate_paused" : "act_ungate") : "";
  const passes = item("passes", t("users.passes"), "act_passes");
  const grant = S.tickets && S.tickets.enabled && !u.revoked && u.enabled ? item("grant", t("users.grant"), "act_grant") + item("trial", t("users.trial"), "act_trial") : "";
  const items = upgrade + ungate + (u.revoked ? item("delete", t("users.delete"), "act_delete", " danger")
    : u.id === S.user.id ? item("limits", t("users.limits"), "act_limits") + passes + grant + opencode
    : item("limits", t("users.limits"), "act_limits") + passes + grant + item("rename", t("users.rename"), "act_rename") +
      item("rotate", t("users.rotate"), "act_rotate") + opencode +
      item(u.enabled ? "disable" : "enable", u.enabled ? t("users.disable") : t("users.enable"), `act_${u.enabled ? "disable" : "enable"}`) +
      item("revoke", t("users.revoke"), "act_revoke", " danger") + item("delete", t("users.delete"), "act_delete", " danger"));
  return `<button type="button" class="btn small row-menu-btn" popovertarget="umenu-${u.id}" aria-haspopup="menu" aria-label="${esc(t("users.actions"))}">⋯</button>
    <div class="row-menu" id="umenu-${u.id}" popover role="menu">${items}</div>`;
}

// ---------- paid tickets (design 2026-10-03) ----------

// A ticket's, order's or discount's state, in the page's language; the class keeps the raw state for its colour.
const stateBadge = (s) => `<span class="badge state-${s}">${esc(I18N.en[`state.${s}`] ? t(`state.${s}`) : s)}</span>`;

async function renderTickets(main) {
  const [cap, { tickets, deleted_users, trial_claims: claims = [] }, { users }] = await Promise.all([api("/api/admin/capacity"), api(`/api/admin/tickets${S.ticketUser == null ? "" : typeof S.ticketUser === "number" ? `?user_id=${S.ticketUser}` : `?deleted=${encodeURIComponent(S.ticketUser.slice(2))}`}`), api("/api/users")]);
  const pct = (v, max) => meter((100 * v) / max);
  const pts = (v) => new Intl.NumberFormat(LOC, { maximumFractionDigits: 1 }).format(+v);
  // A state no row has any more (its last row cancelled) has no option in the select: show every state instead of none.
  if (S.ticketState && !(S.ticketState === "waiting" ? claims.length : tickets.some((tk) => tk.state === S.ticketState))) S.ticketState = "";
  const w = cap.week, f = cap.five_hour;
  // Every account's passes come back; the Subscription filter starts on the header's pick (S.acct).
  const many = manyAccounts();
  const accts = [...new Set([...(S.accounts || []).map((a) => a.account), ...tickets.map((tk) => tk.account).filter(Boolean)])];
  let acctF = many ? (S.ticketAcct ?? S.acct ?? "") : "";
  // The week's 100 points, piece by piece; each piece and its legend chip carry the same tip, on hover or tap.
  // Over 100 (an oversold week) the bar spans max_sold_pct points, so free beyond Anthropic's week still fits.
  const pieces = [["used", w.used], ["reserved", w.reserved], ["margin", w.margin], ["free", w.free], ["headroom", Math.max(0, 100 - w.max_sold_pct)]];
  const sc = 100 / Math.max(100, w.max_sold_pct);
  const seg = ([k, v]) => `<span class="seg-${k}" style="width:${Math.max(0, Math.min(100, v * sc))}%" data-tip="seg_${k}" tabindex="0" role="button" aria-label="${esc(t(`tk.seg_${k}`, { v: pts(v) }))}"></span>`;
  // The reserved piece, split pass by pass (scaled so the slices fill exactly its width); one piece without a split.
  const rby = cap.reserved_by || [], rsum = rby.reduce((a, r) => a + r.pts, 0);
  const rname = (r) => `${bdi(r.user)} · ${tierName(r.tier, r.tier_label)} ${passLen(r)}`;
  const rseg = (r, i) => `<span class="seg-reserved${i % 2 ? " alt" : ""}" style="width:${Math.max(0, Math.min(100, (sc * r.pts * w.reserved) / rsum))}%" data-tip="seg_reserved" data-rpass="${i}" tabindex="0" role="button" aria-label="${esc(`${r.user} ${pts(r.pts)}`)}"></span>`;
  const segs = (p) => (p[0] === "reserved" && rby.length && rsum > 0 ? rby.map(rseg).join("") : seg(p));
  const chip = ([k, v]) => `<span><i class="seg-${k}"></i>${t(`tk.seg_${k}`, { v: pts(v) })}${tipI(`seg_${k}`)}</span>`;
  const weekMeter = w.fresh
    ? `<div class="meter stack week">${pieces.filter(([, v]) => v > 0).map(segs).join("")}</div>
       <div class="legend week-legend">${pieces.map(chip).join("")}</div>`
    : `<div class="meter"></div><p class="sub">${t("tk.no_report")}</p>`;
  // Anthropic's current 5-hour window as the sale check sees it (capacity.five_hour_room): used, reserved, margin and
  // free, out of max_sold_5h_pct. Without a fresh 5-hour report, the shares sold now instead.
  const win = f.window, sc5 = 100 / Math.max(1, f.max_sold_5h_pct);
  const p5 = win ? [["used", win.used], ["reserved", win.reserved], ["margin", win.margin], ["free", Math.max(0, win.free)]] : [];
  const fiveMeter = win
    ? `<div class="limit-row" style="margin-top:8px"><span>${t("tk.five_window", { time: fmtDate(win.resets_at) })}${tipI("five_window")}</span><span class="num">${t("tk.free_to_sell", { v: pts(Math.max(0, win.free)) })}</span></div>
       <div class="meter stack week">${p5.filter(([, v]) => v > 0).map(([k, v]) => `<span class="seg-${k}" style="width:${Math.max(0, Math.min(100, v * sc5))}%"></span>`).join("")}</div>
       <div class="legend week-legend">${p5.map(([k, v]) => `<span><i class="seg-${k}"></i>${t(`tk.seg_${k}`, { v: pts(v) })}</span>`).join("")}</div>`
    : `<div class="limit-row" style="margin-top:8px"><span>${t("tk.five_now")}</span><span class="num">${t("tk.of", { v: fmtPct(f.now, 1), max: fmtShare(f.max_sold_5h_pct) })}</span></div>${pct(f.now, f.max_sold_5h_pct)}`;
  // The 5-hour shares sold over the next 30 days (capacity.summary's steps_30d): one bar per stretch the sum holds,
  // as tall as its share of max_sold_5h_pct, red where it's full; the line says when room opens or runs out.
  const st = f.steps_30d || [], cap5 = f.max_sold_5h_pct, s0 = st.length ? st[0][0] : 0, span = 30 * 86400;
  const full = (v) => v >= cap5 - 1e-9, freeOf = (v) => fmtShare(Math.max(0, cap5 - v));
  const ends = st.map((p, i) => (i + 1 < st.length ? st[i + 1][0] : s0 + span));
  const sDate = (x) => new Date(x * 1000).toLocaleDateString(LOC, { month: "short", day: "numeric" });
  let fiveLine = "";
  if (st.length) {
    if (full(st[0][1])) {
      const open = st.find((p) => !full(p[1]));
      fiveLine = open ? t("tk.five_full_until", { date: fmtDate(open[0]), v: freeOf(open[1]) }) : t("tk.five_full_30");
    } else {
      const shut = st.find((p) => full(p[1]));
      fiveLine = shut ? t("tk.five_full_from", { v: freeOf(st[0][1]), date: fmtDate(shut[0]) })
        : t("tk.five_min_free", { v: freeOf(Math.max(...st.map((p) => p[1]))) });
    }
  }
  const fiveStrip = st.length ? `<div class="limit-row" style="margin-top:8px"><span>${t("tk.five_strip")}</span><span class="num">${esc(fiveLine)}</span></div>
        <div class="strip5">${st.map(([a, v], i) => `<span class="${full(v) ? "full" : ""}" style="width:${((ends[i] - a) / span) * 100}%" title="${esc(`${fmtDate(a)} – ${fmtDate(ends[i])}: ${t("tk.of", { v: fmtShare(v), max: fmtShare(cap5) })}`)}"><i style="height:${Math.max(v > 0 ? 4 : 0, Math.min(100, (v / Math.max(1, cap5)) * 100))}%"></i></span>`).join("")}</div>
        <div class="strip5-axis"><span>${sDate(s0)}</span><span>${sDate(s0 + span / 2)}</span><span>${sDate(s0 + span)}</span></div>` : "";
  main.innerHTML = `<section class="view"><h2>${t("tab.tickets")}</h2>
    <p class="lede">${t("tk.lede")}</p>
    <div class="grid">
      <div class="card"><h3>${t("tk.capacity")}${tipI("capacity_sold")}</h3>
        <div class="limit-row"><span>${t("tk.week")}${w.end ? ` · ${t("tk.week_resets", { date: fmtDate(w.end) })}` : ""}</span><span class="num">${w.fresh ? t("tk.free_to_sell", { v: pts(w.free) }) : "—"}</span></div>${weekMeter}
        <p class="sub">${t("tk.sold_week", { sold: pts(w.sold), returned: pts(w.returned) })}</p>
        ${cap.peak_week ? `<div class="limit-row" style="margin-top:8px"><span>${t("tk.peak_week", { date: fmtDate(cap.peak_week.start) })}</span><span class="num">${t("tk.of", { v: pts(cap.peak_week.sold), max: fmtShare(w.max_sold_pct) })}</span></div>${pct(cap.peak_week.sold, w.max_sold_pct)}` : ""}
        ${fiveMeter}
        ${fiveStrip}
        <div class="limit-row" style="margin-top:8px"><span>${t("sub.end")}</span><span class="num">${cap.subscription_end ? fmtDate(cap.subscription_end) : "—"} <a href="#" id="sub-end-edit">${t("sub.end_edit")}</a></span></div>
        ${cap.subscription_end ? "" : `<p class="error">${t("sub.end_unset", { date: w.end ? fmtDate(w.end) : "—" })}</p>`}
        ${cap.hand_set_7d_pct ? `<p class="sub" style="margin-top:12px">${t("tk.hand_set", { v: fmtShare(cap.hand_set_7d_pct) })}</p>` : ""}</div>
    </div>
    <div class="controls"><button class="btn primary" id="grant">${t("tk.grant")}</button>
      <select id="ticket-user"><option value="">${t("tk.all_users")}</option>${users.filter((u) => u.ticket && u.ticket.has_tickets).map((u) => `<option value="${u.id}" ${S.ticketUser === u.id ? "selected" : ""}>${esc(u.name)}</option>`).join("")}${(deleted_users || []).map((n) => `<option value="d:${esc(n)}" ${S.ticketUser === `d:${n}` ? "selected" : ""}>${esc(t("tk.deleted_name", { name: n }))}</option>`).join("")}</select>
      ${many ? `<select id="ticket-acct"><option value="">${t("tk.all_accounts")}</option>${accts.map((a) => `<option value="${esc(a)}" ${acctF === a ? "selected" : ""}>${esc(acctLabel(a))}</option>`).join("")}</select>` : ""}
      <select id="ticket-state"><option value="">${t("tk.all_states")}</option>${[...new Set([...(claims.length ? ["waiting"] : []), ...tickets.map((tk) => tk.state)])].map((st) => `<option value="${esc(st)}" ${S.ticketState === st ? "selected" : ""}>${esc(I18N.en[`state.${st}`] ? t(`state.${st}`) : st)}</option>`).join("")}</select>
      ${searchBox("ticket-q", S.ticketQ, t("tk.search"))}</div>
    <div class="card table-wrap" id="tk-list"></div>
  </section>`;
  // Who used the week's points, in the "Used" tip: passes, each user off a pass, and use outside the gateway.
  const by = cap.used_by;
  if (by) {
    const line = (name, v) => `<div class="limit-row"><span>${name}</span><span class="num">${pts(v)}</span></div>`;
    const who = `<p class="tm">${t("tk.used_by")}</p>${line(t("tk.used_by_passes"), by.passes)}${by.users.map((u) => line(bdi(u.name), u.pts)).join("")}${line(t("tk.used_by_outside"), by.outside)}`;
    main.querySelectorAll('[data-tip="seg_used"]').forEach((el) => { el.dataset.tipHtml = `${TIPS.seg_used}${who}`; });
  }
  // Which passes hold the reserved points: a slice's tip names its own pass, the legend chip's lists them all.
  if (rby.length) {
    const line = (r) => `<div class="limit-row"><span>${rname(r)}</span><span class="num">${pts(r.pts)}</span></div>`;
    const all = `<p class="tm">${t("tk.reserved_by")}</p>${rby.map(line).join("")}`;
    main.querySelectorAll('[data-tip="seg_reserved"]').forEach((el) => {
      const r = rby[el.dataset.rpass];
      el.dataset.tipHtml = r ? `<p class="tm">${t("tk.reserved_pass")}</p>${line(r)}` : `${TIPS.seg_reserved}${all}`;
    });
  }
  const fill = () => {
    const q = (S.ticketQ || "").trim().toLowerCase();
    const hit = (x) => !q || [x.user_name, x.note, x.tier].some((v) => (v || "").toLowerCase().includes(q));
    const shown = tickets.filter((tk) => (!acctF || tk.account === acctF) && (!S.ticketState || tk.state === S.ticketState) && hit(tk));
    const waiting = claims.filter((c) => (!S.ticketState || S.ticketState === "waiting") && hit(c));
    const list = $("#tk-list");
    list.innerHTML = `<table class="data"><thead><tr><th>${t("app.user")}</th><th>${t("price.tier")}</th>${many ? `<th>${t("tk.account")}</th>` : ""}<th>${t("tk.start")}</th><th>${t("tk.end")}</th><th>${t("tk.duration")}</th><th class="r">${t("tk.paid")}</th><th>${t("tk.state")}</th><th class="r">${t("tk.this_week")}${tipI("week_col")}</th><th class="r">${t("pass.tokens")}${tipI("weighted")}</th><th>${t("tk.bonuses")}</th><th>${t("tk.note")}</th><th></th></tr></thead>
      <tbody>${foldRows([...waiting.map(claimRow), ...shown.map(ticketRow)]) || `<tr><td colspan="${many ? 13 : 12}" class="muted">${t(tickets.length || claims.length ? "search.none" : "tk.none")}</td></tr>`}</tbody></table>${moreButton(waiting.length + shown.length)}`;
    wireMore(list);
    list.querySelectorAll("[data-tact]").forEach((b) => b.addEventListener("click", () => ticketAction(b.dataset.tact, tickets.find((x) => x.id === +b.dataset.id), tickets)));
    list.querySelectorAll("[data-cact]").forEach((b) => b.addEventListener("click", () => cancelClaim(claims.find((x) => x.id === +b.dataset.cact))));
  };
  fill();
  $("#grant").onclick = () => grantDialog(users);
  $("#sub-end-edit").onclick = (e) => { e.preventDefault(); subscriptionDialog().catch(() => {}); };
  $("#ticket-user").onchange = (e) => { const v = e.target.value; S.ticketUser = !v ? null : v.startsWith("d:") ? v : +v; render(); };
  $("#ticket-state").onchange = (e) => { S.ticketState = e.target.value; fill(); };
  if (many) $("#ticket-acct").onchange = (e) => { S.ticketAcct = acctF = e.target.value; fill(); };
  wireSearch($("#ticket-q"), (v) => { S.ticketQ = v; fill(); });
}
// A pass's points of this week: used of its part, over it in red (borrowing, or Anthropic's whole-point rounding), and
// what it may still draw. Nothing for a pass outside the week.
function weekCell(w) {
  if (!w) return `<span class="muted">—</span>`;
  const n = (v) => new Intl.NumberFormat(LOC, { maximumFractionDigits: 1 }).format(+v);
  const over = w.used > w.sold + 0.05;
  return `<span class="num${over ? " over" : ""}">${t("tk.week_use", { used: n(w.used), sold: n(w.sold) })}</span>${w.reserved > 0.05 ? ` <span class="muted">${t("tk.week_reserved", { v: n(w.reserved) })}</span>` : ""}`;
}
// A pass's bonus days, from its bonuses: not effective_end - ends_at, which is negative for a pass used up early.
const bonusDays = (tk) => tk.bonuses.filter((b) => !b.cancelled_at).reduce((n, b) => n + (b.extra_days || 0), 0);
// An IPv6 address cut to its first four groups (the network part) for narrow cells; the full one is on hover and on the user's page.
const shortIp = (ip) => { const g = ip.split(":"); return g.length > 4 ? `${g.slice(0, 4).join(":")}:…` : ip; };
// A pass's bought length, bonus days aside: its length's name when it ran the full length ("1 week"), else spelled
// out ("1 hour" for a free trial, or a pass ended early).
// tokensCell on one line, for the pass list: weighted, then raw in grey.
function tokensInline(x) {
  return x && x.tokens ? `<td class="r nowrap">${fmtNum(x.tokens.weighted)} <span class="muted">${t("pass.tokens_raw", { v: fmtNum(x.tokens.raw) })}</span></td>` : `<td class="r muted">—</td>`;
}
function passDuration(len, secs) {
  return S.tickets && S.tickets.lengths && S.tickets.lengths[len] * 86400 === secs ? lengthName(len) : fmtDurLong(secs);
}
function ticketRow(tk) {
  const live = tk.state === "active" || tk.state === "used_up" || tk.state === "queued";
  const bonus = tk.bonuses.filter((b) => !b.cancelled_at).map((b) => `${b.share_pct ? `+${fmtShare(b.share_pct)}` : ""}${b.share_pct && b.extra_days ? " " : ""}${b.extra_days ? t("tk.plus_days", { n: nf0.format(b.extra_days) }) : ""}`).join(t("app.list_sep"));
  return `<tr><td><b>${bdi(tk.user_name)}</b>${tk.user_id == null ? ` <span class="badge">${t("tk.deleted")}</span>` : ""}</td>
    <td class="nowrap">${tierName(tk.tier, tk.tier)} <span class="muted">${fmtShare(tk.share_pct)}</span></td>${manyAccounts() ? `<td class="nowrap">${tk.account ? bdi(acctLabel(tk.account)) : `<span class="muted">—</span>`}</td>` : ""}
    <td class="nowrap">${fmtDate(tk.starts_at)}</td>
    <td class="nowrap">${fmtDate(tk.effective_end)}${bonusDays(tk) ? ` <span class="muted">${t("tk.bonus_days", { n: nf0.format(bonusDays(tk)) })}</span>` : ""}</td>
    <td class="nowrap">${passDuration(tk.length, tk.ends_at - tk.starts_at)}</td>
    <td class="r nowrap">${esc(money(tk.amount, tk.currency))}${tk.currency === "USD" && !tk.discount_id ? "" : ` <span class="muted">${tk.discount_id ? `<s>${fmtPrice(tk.list_usd)}</s> ` : ""}${fmtPrice(tk.usd)}</span>`}</td>
    <td class="nowrap">${stateBadge(tk.state)}</td><td class="r nowrap">${weekCell(tk.week)}</td>${tokensInline(tk)}<td class="muted nowrap">${esc(bonus) || "—"}</td><td class="muted nowrap">${bdi(tk.note || "")}</td>
    <td class="nowrap"><div class="row-actions" style="flex-wrap:nowrap">${live || tk.state === "ended" ? `<button class="btn small" data-tact="bonus" data-id="${tk.id}" data-tip="act_ticket_bonus">${t("tk.bonus")}</button>` : ""}
      ${(tk.state === "active" || tk.state === "used_up" || tk.state === "queued") && (S.accounts || []).length > 1 ? `<button class="btn small" data-tact="move" data-id="${tk.id}" data-tip="act_ticket_move">${t("tk.move")}</button>` : ""}
      ${live ? `<button class="btn small danger" data-tact="cancel" data-id="${tk.id}" data-tip="act_ticket_cancel">${t("app.cancel_ticket")}</button>` : ""}</div></td></tr>`;
}
// A free trial claimed or granted but not started: no pass yet, so no period, price or use; Cancel takes the claim back.
function claimRow(c) {
  const none = `<td class="r muted">—</td>`;
  return `<tr><td><b>${bdi(c.user_name)}</b></td>
    <td class="nowrap">${tierName(c.tier, c.label || c.tier)} <span class="muted">${c.share_pct == null ? "—" : fmtShare(c.share_pct)}</span></td>${manyAccounts() ? `<td class="muted">—</td>` : ""}
    <td class="nowrap muted">${t("tk.trial_start_by", { date: fmtDate(c.expires_at) })}</td><td class="muted">—</td><td class="nowrap">${fmtDurLong(c.duration_min * 60)}</td>${none}
    <td class="nowrap">${stateBadge("waiting")}</td>${none}${none}<td class="muted">—</td><td class="muted nowrap">${c.granted_by_name ? t("tk.trial_granted_by", { name: bdi(c.granted_by_name) }) : t("tk.trial_self")}</td>
    <td class="nowrap"><div class="row-actions" style="flex-wrap:nowrap"><button class="btn small danger" data-cact="${c.id}">${t("app.cancel_ticket")}</button></div></td></tr>`;
}
async function cancelClaim(c) {
  if (!c || !confirmInline(t("tk.confirm_cancel_trial", { name: iso(c.user_name) }))) return;
  try {
    await api(`/api/admin/trial-claims/${c.id}/cancel`, { method: "POST", body: {} });
    render();
  } catch (e) { alertInline(e.message); }
}
async function ticketAction(act, tk, list) {
  if (act === "bonus") return bonusDialog(tk, list);
  if (act === "move") return moveDialog(tk);
  if (!confirmInline(t("tk.confirm_cancel", { name: iso(tk.user_name), tier: iso(tierNameText(tk.tier, tk.tier)) }))) return;
  try {
    const r = await api(`/api/admin/tickets/${tk.id}/cancel`, { method: "POST", body: {} });
    render();   // the ticket is cancelled either way, and any queued tickets moved
    if (r.dates_kept) infoInline(t("tk.cancelled"), t("tk.dates_kept", { reason: iso(r.reason) }));
  } catch (e) { alertInline(e.message); }
}
// Why a pass misses a subscription, in a few words for the grant dialog's picker; the full reason is its hover title
// and, for the one picked, the preview's red line. A reason not recognised stays whole.
const MISFIT_SHORT = [[/^5-hour shares would reach/, "tk.why_5h_sold"], [/^The current 5-hour window has/, "tk.why_5h_now"],
  [/^(This week has|The week of .* would hold)/, "tk.why_week"], [/^The subscription ends/, "tk.why_sub_end"], [/^No fresh usage report/, "tk.why_no_report"]];
function misfitShort(reason) {
  for (const [re, k] of MISFIT_SHORT) if (re.test(reason)) return t(k);
  return errMsg(reason);
}
// `pre`, from an order: {order_id, user, tier, length, currency}. The user is fixed to the order's account, and the
// grant carries order_id, so the server closes the order with it or refuses both (spec section 7).
function grantDialog(users, pre = null) {
  const T = S.tickets;
  const pickable = pre ? users.filter((u) => u.id === pre.user) : users.filter((u) => !u.revoked && u.enabled);
  const d = openDialog(`<h3>${pre ? t("tk.grant_for_order", { id: esc(pre.order_id) }) : t("tk.grant")}</h3>
    <form id="f-grant" class="form-grid">
      <label>${t("app.user")}<select name="user" required${pre ? " disabled" : ""}>${pickable.map((u) => `<option value="${u.id}">${esc(u.name)}</option>`).join("")}</select></label>
      <label>${t("price.tier")}<select name="tier">${Object.entries(T.tiers).map(([k, x]) => `<option value="${esc(k)}">${esc(tierNameText(k, x.label))} · ${esc(fmtSize(x.size))}</option>`).join("")}</select></label>
      <label>${t("tk.length")}<select name="length">${Object.entries(T.lengths).map(([k, n]) => `<option value="${esc(k)}">${esc(k)} (${plural("tk.n_days", n, { n: nf0.format(n) })})</option>`).join("")}</select></label>
      <label>${t("ord.currency")}<select name="currency">${T.currencies.map((c) => `<option ${c !== "USD" ? "selected" : ""}>${esc(c)}</option>`).join("")}</select></label>
      <label class="wide">${t("tk.note_you")}<input type="text" name="note" maxlength="200" placeholder="${esc(t("tk.note_ph"))}"></label>
      ${manyAccounts() ? `<label class="wide"><span>${t("tk.account")}${tipI("grant_account")}</span><select name="account"></select></label>` : ""}
      <label class="check grant-now wide"><input type="checkbox" name="start_now"${!pre || pre.start_now ? " checked" : ""}${pre ? " disabled" : ""}> ${t("tk.start_now")}</label>
      <div id="grant-preview" class="grant-sum wide" aria-live="polite">…</div>
      <label class="check wide" id="grant-over5h" hidden><input type="checkbox" name="over_5h"> ${t("tk.over_5h")}</label>
      <label class="check wide" id="grant-overend" hidden><input type="checkbox" name="over_end"> ${t("tk.over_end")}</label>
      <label class="check wide" id="grant-overweek" hidden><input type="checkbox" name="over_week"> ${t("tk.over_week")}</label>
      <div id="grant-limits" class="wide"></div>
      ${pre ? "" : `<div class="terms wide"><ul class="muted"><li id="grant-terms-l1"></li><li>${t("ord.terms_l3")}</li></ul></div>`}
      <div class="error wide" id="grant-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        <button class="btn primary" type="submit" id="grant-go">${t("tk.grant_go")}</button></div>
    </form>`);
  const f = $("#f-grant", d);
  if (pre) {
    ["tier", "length", "currency"].forEach((k) => { if ([...f[k].options].some((o) => o.value === pre[k])) f[k].value = pre[k]; });
    f.note.value = `Order #${pre.order_id}`;
  }
  let preview = null;
  // The subscription the admin picked; until then the preview's (placement's) pick, re-chosen on every preview.
  let chosen = null;
  if (f.account) f.account.onchange = () => { chosen = f.account.value || null; refresh(); };
  const fillAccounts = (p) => {
    if (!f.account) return;
    const pick = chosen || p.account;
    const name = (r) => esc(t(r.fits ? "tk.account_free" : "tk.account_misfit", { label: acctLabel(r.account), v: new Intl.NumberFormat(LOC, { maximumFractionDigits: 2 }).format(r.free_pro_weeks), reason: misfitShort(r.reason || "") }));
    f.account.innerHTML = (pick ? "" : `<option value="" selected>${t("tk.account_none")}</option>`) +
      (p.accounts || []).map((r) => `<option value="${esc(r.account)}"${r.account === pick ? " selected" : ""}${r.fits ? "" : ` title="${esc(errMsg(r.reason || ""))}"`}>${name(r)}</option>`).join("");
  };
  const refresh = async () => {
    $("#grant-err", d).textContent = "";
    // A day pass is one allowance whatever reset it crosses (2026-10-30): no parts to mention, as in the order dialog.
    if (!pre) $("#grant-terms-l1", d).innerHTML = t(f.length.value === "day" ? "ord.split_open" : "ord.terms_l1");
    try {
      preview = await api("/api/admin/tickets/preview", { method: "POST", body: { user: +f.user.value, tier: f.tier.value, length: f.length.value, currency: f.currency.value, start_now: f.start_now.checked, over_5h: f.over_5h.checked, over_end: f.over_end.checked, over_week: f.over_week.checked, ...(chosen ? { account: chosen } : {}), ...(pre ? { order_id: pre.order_id } : {}) } });
    } catch (e) { preview = null; $("#grant-preview", d).innerHTML = `<p class="muted">${esc(e.message)}</p>`; $("#grant-limits", d).innerHTML = ""; return; }
    const p = preview;
    fillAccounts(p);
    // From an order with a referral discount: the regular price struck, the final one, and the referral's share of it.
    const refOff = p.ref_off_usd > 0 ? t("tk.ref_off", { amount: fmtPrice(p.ref_off_usd), pct: fmtPct(Math.round(p.ref_pct_applied)) }) : "";
    const notes = [p.discount_id ? t("tk.discount") : "", refOff].filter(Boolean).join(t("app.list_sep"));
    const price = notes ? `<s>${fmtPrice(p.list_usd)}</s> <b>${fmtPrice(p.usd)}</b> (${notes})` : `<b>${fmtPrice(p.usd)}</b>`;
    const when = p.queued ? t("tk.queued_starts", { date: fmtDate(p.starts_at) }) : p.start_now ? t("tk.starts_beside") : t("tk.starts_now");
    // Short only of the current 5-hour window: the admin may grant anyway (off by default, cleared when no longer short).
    $("#grant-over5h", d).hidden = !p.short_5h;
    if (!p.short_5h) f.over_5h.checked = false;
    // Outlasting the subscription's end: the admin may grant anyway too (the other checks still apply).
    $("#grant-overend", d).hidden = !p.short_end;
    if (!p.short_end) f.over_end.checked = false;
    // Short of this week's room: the admin may oversell anyway (later weeks' ceiling and the other checks still apply).
    $("#grant-overweek", d).hidden = !p.short_week;
    if (!p.short_week) f.over_week.checked = false;
    const endLi = p.short_end ? `<li class="${p.over_end ? "warning" : "critical"}">${bdi(p.end_warning)}</li>` : "";
    const weekLi = p.short_week ? `<li class="${p.over_week ? "warning" : "critical"}">${bdi(p.week_warning)}</li>` : "";
    const other = p.reason && p.reason !== p.end_warning && p.reason !== p.week_warning;
    const fit = endLi + weekLi + (other ? (p.over_5h ? `<li class="warning">${bdi(p.reason)}</li>` : `<li class="critical">${bdi(p.reason)}</li>`)
      : p.short_end || p.short_week ? "" : `<li class="good">${t("tk.available")}</li>`);
    const soldOut = p.sold_out_now && p.available ? `<li class="muted">${t("tk.sold_out_note", { tip: tipT(t("tk.sold_out_tip"), "sold_out_vs_queued") })}</li>` : "";
    const weeks = !p.week_split ? `<li class="muted">${t("tk.week_split_none")}</li>`
      : `<li class="muted">${plural("tk.week_split", p.week_split.length, { n: nf0.format(p.week_split.length), pieces: p.week_split.map(fmtShare).join(" + ") })}</li>`;
    $("#grant-preview", d).innerHTML = `<div class="grant-amount"><b>${esc(money(p.amount, p.currency))}</b>
        <span class="muted">${price} ${t("tk.at_rate", { rate: nfFull.format(p.rate) })}${p.vat_percent ? ` ${t("tk.plus_vat", { pct: fmtNum(p.vat_percent) })}` : ""}${p.rate_set_at ? ` · ${t("tk.rate_of", { date: fmtDate(p.rate_set_at) })}` : ""}</span>
        ${p.stale_rate ? `<span class="badge stale">${t("quota.stale")}</span>` : ""}</div>
      <ul><li>${plural("tk.n_days", p.days, { n: nf0.format(p.days) })}${t("app.list_sep")}${when}: ${fmtDate(p.starts_at)} ${t("app.arrow")} ${fmtDate(p.ends_at)}</li>${fit}${soldOut}${weeks}
      ${p.credit ? `<li class="muted">${t("tk.credit_removed")}</li>` : ""}</ul>`;
    $("#grant-limits", d).innerHTML = p.limit_rows.length ? `<p class="sub">${t("tk.remove_limits")}</p>` +
      p.limit_rows.map((r, i) => `<label class="check"><input type="checkbox" name="rm" value="${i}" checked> ${esc(limitLabel(r))} = <bdi>${esc(r.value)}</bdi> ${esc(labelOf("unitname.", r.unit))}</label>`).join("") : "";
    $("#grant-go", d).disabled = !p.available;
  };
  ["user", "tier", "length", "currency", "start_now", "over_5h", "over_end", "over_week"].forEach((k) => (f[k].onchange = refresh));
  refresh();
  f.onsubmit = async (e) => {
    e.preventDefault();
    if (!preview) return;
    const rm = [...f.querySelectorAll('input[name="rm"]:checked')].map((c) => ({ kind: preview.limit_rows[+c.value].kind, scope: preview.limit_rows[+c.value].scope }));
    try {
      // The price and rate shown: if either changed since, the grant is refused (409) and the preview refreshed.
      await api("/api/admin/tickets", { method: "POST", body: { user: +f.user.value, tier: f.tier.value, length: f.length.value, currency: f.currency.value,
        note: f.note.value, remove_limits: rm, start_now: f.start_now.checked, over_5h: f.over_5h.checked, over_end: f.over_end.checked, over_week: f.over_week.checked, confirm_stale_rate: true, usd: preview.usd, rate: preview.rate, ...(chosen || preview.account ? { account: chosen || preview.account } : {}),
        ...(pre ? { order_id: pre.order_id } : { terms_version: preview.terms_version }) } });
      d.close(); render();
    } catch (err) {
      if (err.status === 409) await refresh();
      $("#grant-err", d).textContent = err.message;
    }
  };
}
// A running or queued pass to another subscription: each target is tried first (a dry run), and only a pass that fits
// there can be moved.
function moveDialog(tk) {
  const others = S.accounts.filter((a) => a.account !== tk.account);
  const pts = (v) => new Intl.NumberFormat(LOC, { maximumFractionDigits: 1 }).format(+v || 0);
  const d = openDialog(`<h3>${t("tk.move_title", { name: bdi(tk.user_name), tier: tierName(tk.tier, tk.tier) })}</h3>
    <p class="sub">${t("tk.move_sub")}</p>
    <p class="muted">${t("tk.move_from", { label: bdi(acctLabel(tk.account)), share: fmtShare(tk.share_pct), share5h: fmtShare(tk.share_5h_pct ?? tk.share_pct) })}</p>
    <form id="f-move" class="form-grid">
      <label>${t("tk.move_to")}<select name="account">${others.map((a) => `<option value="${esc(a.account)}">${esc(t("acct.pick_opt", { label: acctName(a), plan: planLabel(a.plan) }))}</option>`).join("")}</select></label>
      <div id="move-preview" class="grant-sum wide" aria-live="polite">…</div>
      <div class="error wide" id="move-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        <button class="btn primary" type="submit" id="move-go" disabled>${t("tk.move_go")}</button></div>
    </form>`);
  const f = $("#f-move", d), go = $("#move-go", d);
  const preview = async () => {
    $("#move-err", d).textContent = "";
    go.disabled = true;
    const stale = pageStale;   // a dry run changes nothing: Cancel still leaves the page alone
    try {
      const r = await api(`/api/admin/tickets/${tk.id}/move`, { method: "POST", body: { account: f.account.value, dry_run: true } });
      pageStale = stale;
      $("#move-preview", d).innerHTML = `<ul><li class="good">${t("tk.move_preview", { label: bdi(acctLabel(r.to)), share: fmtShare(r.share_pct), share5h: fmtShare(r.share_5h_pct ?? r.share_pct), w: pts(r.carry_7d_pts), f: pts(r.carry_5h_pts) })}</li></ul>`;
      go.disabled = false;
    } catch (e) { pageStale = stale; $("#move-preview", d).innerHTML = `<ul><li class="critical">${esc(e.message)}</li></ul>`; }
  };
  f.account.onchange = preview;
  preview();
  f.onsubmit = async (e) => {
    e.preventDefault();
    go.disabled = true;
    try { await api(`/api/admin/tickets/${tk.id}/move`, { method: "POST", body: { account: f.account.value } }); d.close(); render(); }
    catch (err) { $("#move-err", d).textContent = err.message; preview(); }
  };
}
function bonusDialog(tk, list) {
  // The user's queued tickets after this one: extra days that reach the first of them move it and the rest forward (spec section 8).
  const queued = tk.user_id == null ? [] : list.filter((x) => x.user_id === tk.user_id && x.id !== tk.id && x.state === "queued" && x.starts_at >= tk.effective_end)
    .sort((a, b) => a.starts_at - b.starts_at);
  const moves = (days) => (queued.length && queued[0].starts_at < tk.effective_end + days * 86400 ? queued.length : 0);
  const d = openDialog(`<h3>${t("tk.bonus_title", { name: bdi(tk.user_name), tier: tierName(tk.tier, tk.tier) })}</h3>
    <p class="sub">${t("tk.bonus_sub")}</p>
    <form id="f-bonus" class="form-grid">
      <label>${t("tk.extra_share")}<input type="text" inputmode="decimal" dir="ltr" name="share_pct" min="0" step="0.1" value="0"></label>
      <label>${t("tk.from")}<input type="datetime-local" name="starts_at" value="${toLocal(Math.max(tk.starts_at, Date.now() / 1000))}"></label>
      <label>${t("tk.until")}<input type="datetime-local" name="ends_at" value="${tk.effective_end > Date.now() / 1000 ? toLocal(tk.effective_end) : ""}" placeholder="${esc(t("tk.until_ph"))}"></label>
      <label>${t("tk.extra_days")}<input type="text" inputmode="decimal" dir="ltr" name="extra_days" min="0" step="1" value="0"></label>
      <label>${t("tk.note_user")}<input type="text" name="note" maxlength="200" placeholder="${esc(t("tk.note_user_ph"))}"></label>
      <div id="bonus-moves" class="hint" aria-live="polite"></div>
      <button class="btn primary" type="submit">${t("tk.add_bonus")}</button>
    </form><div class="error" id="bonus-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  const f = $("#f-bonus", d);
  const movesText = () => { const n = moves(num(f.extra_days.value) || 0); return n ? plural("tk.moves", n, { n: nf0.format(n), name: iso(tk.user_name) }) : ""; };
  f.extra_days.oninput = () => { $("#bonus-moves", d).textContent = movesText(); };
  f.onsubmit = async (e) => {
    e.preventDefault();
    if (movesText() && !confirmInline(t("tk.confirm_bonus", { moves: movesText() }))) return;
    try {
      const r = await api(`/api/admin/tickets/${tk.id}/bonus`, { method: "POST", body: { share_pct: num(f.share_pct.value), extra_days: num(f.extra_days.value),
        starts_at: fromLocal(f.starts_at.value), ends_at: fromLocal(f.ends_at.value), note: f.note.value } });
      d.close();
      render();
      if (r.moved) infoInline(t("tk.bonus_added"), plural("tk.moved", r.moved, { n: nf0.format(r.moved) }));
    } catch (err) { $("#bonus-err", d).textContent = err.message; }
  };
}

// ---------- order requests: the admin's Orders tab (design 2026-10-04, section 7) ----------

const ORDER_STATUSES = ["open", "new", "contacted", "done", "declined", "withdrawn", "all"];
const isOpenOrder = (o) => o.status === "new" || o.status === "contacted";

const PAY_MODES = ["zarinpal", "manual", "both"];
async function renderOrders(main) {
  const status = ORDER_STATUSES.includes(S.prefs.orderStatus) ? S.prefs.orderStatus : "open";
  const [{ orders, new: fresh, pay_mode: mode, zarinpal_down: down, mail_servers: servers }, { users }] = await Promise.all([api(`/api/admin/orders?status=${status}`), api("/api/users")]);
  if (S.tickets && S.tickets.orders_new !== fresh) { S.tickets.orders_new = fresh; renderTabs(); }
  main.innerHTML = `<section class="view"><h2>${t("tab.orders")}</h2>
    <p class="lede">${t("ord.lede")}</p>
    <div class="controls"><label for="order-status">${t("ord.show")}</label><select id="order-status">${ORDER_STATUSES.map((k) => `<option value="${k}"${k === status ? " selected" : ""}>${t(`ord.filter_${k}`)}</option>`).join("")}</select>
      ${mode && mode !== "manual" && !down ? `<button class="btn small" id="paylink-new">${t("pl.new")}</button>` : ""}
      <span class="spacer"></span>${mode ? `<label for="pay-mode">${t("ord.pay_mode")}</label><select id="pay-mode">${PAY_MODES.map((k) => `<option value="${k}"${k === mode ? " selected" : ""}>${t(`ord.pay_mode_${k}`)}</option>`).join("")}</select>${tipI("pay_mode")}` : ""}
      ${servers ? `<label for="mail-server">${t("ord.mail_via")}</label><select id="mail-server">${servers.map((m) => `<option value="${m.id}"${m.first ? " selected" : ""}>${esc(m.label)}</option>`).join("")}</select>${tipI("mail_server")}` : ""}</div>
    ${mode && down && mode !== "manual" ? `<p class="sub">${t("ord.zarinpal_down")}</p>` : ""}
    <div class="card table-wrap"><table class="data orders"><thead><tr><th>${t("ord.age")}</th><th>${t("ord.buyer")}</th><th>${t("ord.ticket")}</th><th class="r">${t("ord.quoted_col")}</th><th>${t("ord.message_col")}</th><th>${t("errs.status")}</th><th>${t("pay.col")}</th><th>${t("ord.email_col")}</th><th>${t("tk.note")}</th><th></th></tr></thead>
      <tbody>${orders.map(orderRow).join("") || `<tr><td colspan="10" class="muted">${t(`ord.none_${status}`)}</td></tr>`}</tbody></table></div>
  </section>`;
  $("#order-status").onchange = (e) => { S.prefs.orderStatus = e.target.value; savePrefs(); render(); };
  if (mode) $("#pay-mode").onchange = async (e) => {
    try { await api("/api/admin/orders/pay_mode", { method: "POST", body: { mode: e.target.value } }); render(); }
    catch (err) { e.target.value = mode; alertInline(err.message); }
  };
  if (servers) $("#mail-server").onchange = async (e) => {
    try { await api("/api/admin/orders/mail_server", { method: "POST", body: { server: e.target.value } }); }
    catch (err) { e.target.value = servers.find((m) => m.first).id; alertInline(err.message); }
  };
  if ($("#paylink-new")) $("#paylink-new").onclick = () => payLinkNewDialog();
  main.querySelectorAll("[data-oact]").forEach((b) => b.addEventListener("click", () => orderAction(b.dataset.oact, orders.find((o) => o.id === +b.dataset.id), users)));
}
// Every field a buyer typed (name, email, message) and the admin note go through esc().
function orderRow(o) {
  const owner = o.user_id != null ? `<div class="muted">${t("ord.account")} <a class="user-link" href="#user/${o.user_id}">${bdi(o.user_name || `#${o.user_id}`)}</a></div>` : "";
  const account = o.pay_code ? `<div class="muted">${t("pl.row", { date: esc(fmtDate(o.pay_by)) })}${o.user_id == null ? ` · ${t("pl.unclaimed")}` : ""}</div>${owner}`
    : owner || `<div class="muted">${t("ord.visitor")}</div>`;
  return `<tr><td class="nowrap"><span title="${esc(fmtDate(o.created_at))}">${esc(fmtAgo(o.created_at))}</span></td>
    <td><b>${bdi(o.name)}</b><div><a href="mailto:${encodeURIComponent(o.email)}">${bdi(o.email)}</a></div>${account}</td>
    <td class="nowrap">${o.upgrade_of ? `${t("up.what", { label: tierName(o.tier, o.label) })}<div class="muted">${t("ord.ticket_n", { id: esc(o.upgrade_of) })}</div>` : `${tierName(o.tier, o.label)} · ${lengthName(o.length)}${o.start_now ? `<div class="muted">${t("ord.starts_now")}</div>` : ""}`}</td>
    <td class="r nowrap">${esc(money(o.quoted_amount, o.currency))}</td>
    <td class="order-msg">${o.message ? bdi(o.message) : `<span class="muted">—</span>`}</td>
    <td>${stateBadge(o.status)}${o.ticket_id ? `<div class="muted">${t("ord.ticket_n", { id: esc(o.ticket_id) })}</div>` : ""}</td>
    <td class="nowrap">${o.payment ? `${stateBadge2(o.payment.status)}${o.payment.refund ? ` <span class="badge state-cancelled">${t(`pay.refund_${o.payment.refund}`)}</span>` : ""}${o.payment.ref_id ? `<div class="muted" dir="ltr">${esc(o.payment.ref_id)} · ${esc(o.payment.card_pan || "")}</div>` : ""}` : `<span class="muted">—</span>`}</td>
    <td>${mailState(o)}</td>
    <td class="muted order-msg">${o.admin_note ? bdi(o.admin_note) : "—"}</td>
    <td>${orderActions(o)}</td></tr>`;
}
function mailState(o) {
  if (o.admin_mail === "off" && o.buyer_mail === "off") return `<span class="muted">${t("ord.mail_off_all")}</span>`;
  const cls = { failed: " state-cancelled", pending: " state-queued", sent: " state-active" };
  const st = (s) => esc(I18N.en[`ord.mail_${s}`] ? t(`ord.mail_${s}`) : s);
  return [["admin", o.admin_mail], ["buyer", o.buyer_mail]].map(([who, s]) => `<span class="badge mail${cls[s] || ""}">${t("ord.mail_state", { who: t(`ord.who_${who}`), st: st(s) })}</span>`).join(" ");
}
function stateBadge2(s) {
  const cls = { paid: " state-active", paid_unfulfilled: " state-cancelled", started: " state-queued" };
  return `<span class="badge${cls[s] || ""}">${t(`pay.st_${s}`)}</span>`;
}
// Exactly the status table: Contacted from new; Decline and Grant while open; Note always. A payment link: Copy link
// while open instead of Contacted and Grant, since its buyer pays it.
function orderActions(o) {
  const b = (act, label, cls = "") => `<button class="btn small${cls}" data-oact="${act}" data-id="${o.id}">${label}</button>`;
  const open = o.status === "new" || o.status === "contacted";
  if (o.pay_code) return `<div class="row-actions">${open ? b("copylink", t("pl.copy")) + b("decline", t("ord.act_decline"), " danger") : ""}${b("note", t("tk.note"))}</div>`;
  return `<div class="row-actions">${o.status === "new" ? b("contacted", t("ord.act_contacted")) : ""}${open ? b("decline", t("ord.act_decline"), " danger") : ""}${b("note", t("tk.note"))}${open ? (o.upgrade_of ? b("upgrade", t("up.act"), " primary") : b("grant", t("ord.act_grant"), " primary")) : ""}</div>`;
}
async function orderAction(act, o, users) {
  if (!o) return;
  if (act === "copylink") return linkShownDialog(o.pay_url);
  const post = (body) => api(`/api/admin/orders/${o.id}`, { method: "POST", body });
  if (act === "contacted") { try { await post({ action: "contacted" }); render(); } catch (e) { alertInline(e.message); } return; }
  if (act === "decline" || act === "note") return orderNoteDialog(o, act, post);
  if (act === "upgrade") {   // the price was quoted with the order; re-checked and sold in one step
    if (!confirmInline(t("up.confirm", { name: o.user_name || o.name, label: tierNameText(o.tier, o.label), amount: money(o.quoted_amount, o.currency) }))) return;
    try { await post({ action: "upgrade" }); render(); } catch (e) { alertInline(e.message); }
    return;
  }
  if (act !== "grant") return;
  if (o.user_id == null) return linkDialog(o, users);
  grantDialog(users, { order_id: o.id, user: o.user_id, tier: o.tier, length: o.length, currency: o.currency, start_now: !!o.start_now });
}
// A payment link (spec 2026-11-04): email, pass, the list price (editable), a deadline 3 days ahead by default, a note.
async function payLinkNewDialog() {
  let tiers, lengths;
  try { ({ tiers, lengths } = await api("/api/admin/prices")); } catch (e) { return alertInline(e.message); }
  const d = openDialog(`<h3>${t("pl.new")}</h3>
    <form id="f-pl" class="form-grid">
      <label class="wide">${t("ord.email")}<input type="email" name="email" dir="ltr" required maxlength="254"></label>
      <label>${t("pl.tier")}<select name="tier">${Object.entries(tiers).map(([id, x]) => `<option value="${esc(id)}">${esc(tierNameText(id, x.label))}</option>`).join("")}</select></label>
      <label>${t("pl.length")}<select name="length">${Object.keys(lengths).map((k) => `<option value="${esc(k)}">${lengthName(k)}</option>`).join("")}</select></label>
      <label>${t("pl.price")}<input type="number" name="amount" min="1000" step="1" dir="ltr" required></label>
      <label>${t("pl.pay_by_label")}<input type="datetime-local" name="pay_by" required value="${toLocal(Date.now() / 1000 + 3 * 86400)}"></label>
      <label class="wide">${t("tk.note")}<input type="text" name="note" maxlength="200"></label>
      <div class="error wide" id="pl-err"></div>
      <div class="dialog-actions wide"><button class="btn" type="button" data-close>${t("app.cancel")}</button>
        <button class="btn primary" type="submit">${t("pl.create")}</button></div>
    </form>`);
  const f = $("#f-pl", d);
  let listed = null;
  const create = f.querySelector('button[type="submit"]');
  // Create waits for this pass's list price: a reply for a pass no longer chosen is dropped.
  const quote = async () => {
    const tier = f.tier.value, len = f.length.value;
    listed = null; f.amount.value = ""; create.disabled = true;
    let r, err = null;
    try { r = await api(`/api/admin/orders/link_quote?tier=${encodeURIComponent(tier)}&length=${encodeURIComponent(len)}`); } catch (e) { err = e; }
    if (f.tier.value !== tier || f.length.value !== len) return;
    create.disabled = false;
    if (err) { $("#pl-err", d).textContent = err.message; return; }
    listed = r.amount; f.amount.value = listed; $("#pl-err", d).textContent = "";
  };
  f.tier.onchange = f.length.onchange = quote;
  quote();
  f.onsubmit = async (e) => {
    e.preventDefault();
    const go = f.querySelector('button[type="submit"]'), amount = +f.amount.value;
    go.disabled = true;
    try {
      const r = await api("/api/admin/orders/link", { method: "POST", body: { email: f.email.value, tier: f.tier.value, length: f.length.value,
        pay_by: Math.floor(new Date(f.pay_by.value).getTime() / 1000), note: f.note.value, ...(amount !== listed ? { amount } : {}) } });
      linkShownDialog(r.url);
    } catch (err) { go.disabled = false; $("#pl-err", d).textContent = err.message; }
  };
}
function linkShownDialog(url) {
  openDialog(`<h3>${t("pl.made")}</h3><p>${t("pl.send_it")}</p><code class="key" dir="ltr">${esc(url)}</code>
    <p><button class="btn" id="pl-copy">${t("pl.copy")}</button> <button class="btn primary" data-close>${t("app.done")}</button></p>`);
  $("#pl-copy").onclick = async () => { try { await navigator.clipboard.writeText(url); $("#pl-copy").textContent = t("key.copied"); } catch { /* clipboard blocked */ } };
}
function orderNoteDialog(o, act, post) {
  const decline = act === "decline";
  const d = openDialog(`<h3>${t(decline ? "ord.decline_title" : "ord.note_title", { name: bdi(o.name) })}</h3>
    <p class="sub">${decline ? t("ord.decline_sub") : t("ord.note_sub")}</p>
    <form id="f-onote" class="form-grid"><label class="wide">${decline ? t("ord.note_optional") : t("tk.note")}<input type="text" name="note" maxlength="200" value="${esc(decline ? "" : o.admin_note)}"></label>
    <button class="btn ${decline ? "danger" : "primary"}" type="submit">${decline ? t("ord.act_decline") : t("app.save")}</button></form>
    <div class="error" id="onote-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  $("#f-onote input", d).focus();
  $("#f-onote", d).onsubmit = async (e) => {
    e.preventDefault();
    try { await post({ action: decline ? "decline" : "note", note: e.target.note.value }); d.close(); render(); }
    catch (err) { $("#onote-err", d).textContent = err.message; }
  };
}
// A visitor order has no account: link one first. The suggested match is preselected but only the admin's click links it.
function linkDialog(o, users) {
  const live = users.filter((u) => !u.revoked);
  const sug = o.suggested_user;
  const d = openDialog(`<h3>${t("ord.link_title", { name: bdi(o.name) })}</h3>
    <p class="sub">${t("ord.link_sub")} ${sug ? t("ord.link_match", { name: bdi(sug.name), email: bdi(o.email) }) : t("ord.link_nomatch", { email: bdi(o.email) })}</p>
    <form id="f-link" class="form-grid"><label class="wide">${t("ord.existing")}<select name="user">${sug ? "" : `<option value="">${t("ord.choose")}</option>`}${live.map((u) => `<option value="${u.id}"${sug && sug.id === u.id ? " selected" : ""}>${esc(u.name)}${u.email && u.email !== u.name ? ` (${esc(u.email)})` : ""}</option>`).join("")}</select></label>
      <button class="btn primary" type="submit">${t("ord.link_grant")}</button></form>
    <p class="sub">${t("ord.or")} <button class="btn small" id="link-create">${t("ord.create_user", { email: bdi(o.email) })}</button> <span class="muted">${t("ord.owner_only")}</span></p>
    <div class="error" id="link-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  const f = $("#f-link", d);
  const link = async (body) => {
    $("#link-err", d).textContent = "";
    try {
      const r = await api(`/api/admin/orders/${o.id}`, { method: "POST", body: { action: "link", ...body } });
      const { users: fresh } = await api("/api/users");   // a created account is new
      grantDialog(fresh, { order_id: o.id, user: r.order.user_id, tier: o.tier, length: o.length, currency: o.currency, start_now: !!o.start_now });
    } catch (err) {
      const existing = err.status === 409 && err.data && err.data.existing_user_id;
      if (existing && [...f.user.options].some((x) => +x.value === existing)) {
        f.user.value = String(existing);
        $("#link-err", d).textContent = `${err.message} ${t("ord.selected_above")}`;
      } else $("#link-err", d).textContent = err.message;
    }
  };
  f.onsubmit = (e) => { e.preventDefault(); if (f.user.value) link({ user_id: +f.user.value }); else $("#link-err", d).textContent = t("ord.choose_or_create"); };
  $("#link-create", d).onclick = () => link({ create: true });
}

async function renderPricing(main) {
  const [{ rates }, p, trial, { factors = {}, sizes_pending }] = await Promise.all([api("/api/admin/rates"), api("/api/admin/prices"), api("/api/admin/trial"), api("/api/admin/accounts")]);
  // What a size is on each plan: "= 25% of Pro · 5% of Max 5x · 1.25% of Max 20x", by the plan factors (weekly or 5-hour).
  const sizeHint = (v, b) => (Number.isFinite(num(v)) && String(v).trim() !== "" ? `= ${Object.keys(factors).map((k) => t("pr.size_hint_item", { pct: fmtShare((num(v) * 100) / factors[k][b]), plan: planLabel(k) })).join(" · ")}` : "");
  const hinted = (name, k, v, b) => `<input type="text" inputmode="decimal" dir="ltr" name="${name}" data-tier="${esc(k)}" data-init="${v ?? ""}" value="${v ?? ""}" required style="width:80px"> <span class="muted">× ${esc(planName("Claude Pro"))}</span>
          <div class="muted size-hint" style="font-size:12px" data-b="${b}">${sizeHint(v ?? "", b)}</div>`;
  const price = (tier, length) => p.prices.find((x) => x.tier === tier && x.length === length)?.usd ?? "";
  const now = Date.now() / 1000;
  const recKey = p.recommended ? `${p.recommended.tier}:${p.recommended.length}` : "";
  const dstate = (x) => (x.cancelled_at ? "cancelled" : x.ends_at <= now ? "ended" : x.starts_at > now ? "upcoming" : "active");
  main.innerHTML = `<section class="view"><h2>${t("tab.pricing")}</h2>
    ${sizesPendingBanner(sizes_pending)}
    <p class="lede">${t("pr.lede")}</p>
    <div class="grid cols-2">
      <div class="card"><h3>${t("pr.rates")}</h3><p class="sub">${t("pr.rates_sub")}</p>
        <form id="f-rates">
        ${rates.map((r) => `<div class="limit-row"><span><b>${esc(r.currency)}</b> <span class="muted">${t("pr.rounds_to", { n: nfFull.format(r.round_to) })}</span>${r.stale ? ` <span class="badge">${t("quota.stale")}</span>` : ""}
          <div class="muted" style="font-size:12px">${r.rate == null ? t("pr.no_rate") : t("pr.rate_set", { date: fmtDate(r.set_at), by: bdi(r.set_by || "?") })}</div></span>
          <span class="nowrap">${t("pr.one_usd")} <input type="text" inputmode="decimal" dir="ltr" name="rate" data-cur="${esc(r.currency)}" data-init="${r.rate ?? ""}" value="${r.rate ?? ""}" placeholder="${esc(t("pr.todays_rate"))}" aria-label="${esc(`${t("pr.one_usd")} ${r.currency}`)}" required style="width:110px"> <b>${esc(r.currency)}</b></span></div>`).join("") || `<p class="muted">${t("pr.no_currencies")}</p>`}
        <div style="margin-top:8px"><button class="btn small" type="submit">${t("app.save")}</button></div>
        <div class="error" id="rates-err"></div>
        </form>
      </div>
      <div class="card"><h3>${t("pr.regular")}</h3><p class="sub">${t("pr.regular_sub")}${p.vat_percent ? ` ${t("pr.vat", { pct: fmtNum(p.vat_percent) })}` : ""}</p>
        <form id="f-prices">
        <div class="table-wrap"><table class="data"><thead><tr><th>${t("price.tier")}</th>${Object.keys(p.lengths).map((l) => `<th class="r">${lengthName(l)}</th>`).join("")}</tr></thead><tbody>
        ${Object.entries(p.tiers).map(([k, x]) => `<tr><td><b>${tierName(k, x.label)}</b> <span class="muted">${esc(fmtSize(x.size))}</span></td>${Object.keys(p.lengths).map((l) =>
          `<td class="r"><input type="text" inputmode="decimal" dir="ltr" name="usd" data-tier="${esc(k)}" data-length="${esc(l)}" data-init="${price(k, l)}" step="0.01" min="0.01" value="${price(k, l)}" placeholder="${esc(t("pr.off_sale"))}" style="width:80px"></td>`).join("")}</tr>`).join("")}
        </tbody></table></div>
        <label style="display:block;margin-top:8px">${t("pr.recommended")}${tipI("pr_recommended")}
          <select name="recommended" data-init="${esc(recKey)}">${[["", t("pr.recommended_none")], ...Object.entries(p.tiers).flatMap(([k, x]) => Object.keys(p.lengths).map((l) => [`${k}:${l}`, `${tierNameText(k, x.label)} · ${lengthName(l)}`]))]
            .map(([v, n]) => `<option value="${esc(v)}"${v === recKey ? " selected" : ""}>${esc(n)}</option>`).join("")}</select></label>
        <div style="margin-top:8px"><button class="btn small" type="submit">${t("app.save")}</button></div>
        <div class="error" id="prices-err"></div>
        </form></div>
    </div>
    <div class="card" style="margin-top:16px"><h3>${t("pr.sizes")}</h3><p class="sub">${t("pr.sizes_sub")}</p>
      <form id="f-sizes">
      <div class="table-wrap"><table class="data"><thead><tr><th>${t("price.tier")}${tipI("pr_tier")}</th><th class="r">${t("pr.size")}${tipI("pr_size")}</th><th class="r">${t("pr.size_5h")}${tipI("pr_size_5h")}</th></tr></thead><tbody>
      ${Object.entries(p.tiers).map(([k, x]) => `<tr><td><b>${tierName(k, x.label)}</b></td>
        <td class="r">${hinted("size", k, x.size, "7d")}</td>
        <td class="r">${hinted("size_5h", k, x.size_5h, "5h")}</td></tr>`).join("")}
      </tbody></table></div>
      <div style="margin-top:8px"><button class="btn small" type="submit">${t("app.save")}</button></div>
      <div class="error" id="sizes-err"></div>
      </form></div>
    <div class="card" style="margin-top:16px"><h3>${t("pr.discounts")}</h3><p class="sub">${t("pr.discounts_sub")}</p>
      <form id="f-disc" class="form-grid">
        <label>${t("price.tier")}<select name="tier">${Object.entries(p.tiers).map(([k, x]) => `<option value="${esc(k)}">${esc(tierNameText(k, x.label))}</option>`).join("")}</select></label>
        <label>${t("tk.length")}<select name="length">${Object.keys(p.lengths).map((l) => `<option value="${esc(l)}">${lengthName(l)}</option>`).join("")}</select></label>
        <label>${t("pr.price_usd")}<input type="text" inputmode="decimal" dir="ltr" name="usd"></label>
        <label>${t("pr.pct_off")}<input type="text" inputmode="decimal" dir="ltr" name="pct"></label>
        <label>${t("tk.from")}<input type="datetime-local" name="starts_at" value="${toLocal(now)}" required></label>
        <label>${t("tk.until")}<input type="datetime-local" name="ends_at" value="${toLocal(now + 7 * 86400)}" required></label>
        <button class="btn primary" type="submit">${t("pr.create_discount")}</button></form>
      <div class="error" id="disc-err"></div>
      <div class="table-wrap" style="margin-top:12px"><table class="data"><thead><tr><th>${t("price.tier")}</th><th>${t("tk.length")}</th><th class="r">USD</th><th>${t("tk.period")}</th><th>${t("tk.state")}</th><th></th></tr></thead><tbody>
      ${p.discounts.filter((x) => ["active", "upcoming"].includes(dstate(x))).map((x) => `<tr><td>${p.tiers[x.tier] ? tierName(x.tier, p.tiers[x.tier].label) : esc(x.tier)}</td><td>${lengthName(x.length)}</td><td class="r">${x.pct != null ? `−${fmtPct(x.pct, Number.isInteger(x.pct) ? 0 : 2)}` : fmtPrice(x.usd)}</td><td class="nowrap">${fmtDate(x.starts_at)} ${t("app.arrow")} ${fmtDate(x.ends_at)}</td>
        <td>${stateBadge(dstate(x))}</td><td>${dstate(x) === "active" || dstate(x) === "upcoming" ? `<button class="btn small danger" data-dcancel="${x.id}">${t("app.cancel_ticket")}</button>` : ""}</td></tr>`).join("") || `<tr><td colspan="6" class="muted">${t("pr.no_discounts")}</td></tr>`}
      </tbody></table></div></div>
    ${trialSettingsCard(trial, p.tiers)}
  </section>`;
  wireTrialSettings();
  const post = async (path, body, errEl) => { try { await api(path, { method: "POST", body }); render(); } catch (e) { errEl ? (errEl.textContent = e.message) : alertInline(e.message); } };
  const inputChanged = (input) => {
    const v = input.value.trim();
    const n = num(v);
    if (!Number.isFinite(n)) return true; // let the server explain, inline
    if (input.dataset.init === "" || input.dataset.init == null) return v !== "";
    return n !== Number(input.dataset.init);
  };
  const saveChanged = async (form, name, bodyOf, path, errEl, changed = inputChanged) => {
    errEl.textContent = "";
    const bodies = [];
    form.querySelectorAll(`input[name="${name}"]`).forEach((input) => { if (changed(input)) bodies.push(bodyOf(input)); });
    if (!bodies.length) return;
    for (const body of bodies) { try { await api(path, { method: "POST", body }); } catch (e) { errEl.textContent = e.message; return; } }
    render();
  };
  // Every filled-in rate is saved, unchanged ones too: saving confirms a rate is still right and clears "stale".
  $("#f-rates").onsubmit = (e) => { e.preventDefault(); saveChanged(e.target, "rate", (input) => ({ currency: input.dataset.cur, rate: num(input.value) }), "/api/admin/rates", $("#rates-err"), (input) => input.value.trim() !== ""); };
  // The recommended plan first, then the changed prices; a recommendation alone re-renders here.
  $("#f-prices").onsubmit = async (e) => {
    e.preventDefault();
    const rec = e.target.recommended, recChanged = rec.value !== rec.dataset.init;
    if (recChanged) {
      const [tier, length] = rec.value.split(":");
      try { await api("/api/admin/recommended", { method: "POST", body: { tier: tier || "", length: length || "" } }); } catch (x) { $("#prices-err").textContent = x.message; return; }
      rec.dataset.init = rec.value;
    }
    // An emptied price takes that plan off sale; num("") would read it as 0.
    const changedPrice = (input) => (input.value.trim() === "" ? input.dataset.init !== "" : inputChanged(input));
    const pricesChanged = [...e.target.querySelectorAll('input[name="usd"]')].some(changedPrice);
    const usdOf = (input) => (input.value.trim() === "" ? null : num(input.value));
    await saveChanged(e.target, "usd", (input) => ({ tier: input.dataset.tier, length: input.dataset.length, usd: usdOf(input) }), "/api/admin/prices", $("#prices-err"), changedPrice);
    if (recChanged && !pricesChanged) render();
  };
  const sizesForm = $("#f-sizes");
  if (sizesForm) {
    sizesForm.querySelectorAll("input").forEach((i) => (i.oninput = () => { const h = i.parentElement.querySelector(".size-hint"); h.textContent = sizeHint(i.value, h.dataset.b); }));
    // Weekly sizes first, then 5-hour ones, one per call like a price; re-render only once nothing failed.
    sizesForm.onsubmit = async (e) => {
      e.preventDefault();
      const err = $("#sizes-err");
      const changed = [...e.target.querySelectorAll('input[name="size"], input[name="size_5h"]')].filter(inputChanged);
      err.textContent = "";
      for (const input of changed) {
        const body = { tier: input.dataset.tier, [input.name]: num(input.value) };
        try { await api("/api/admin/sizes", { method: "POST", body }); } catch (x) { err.textContent = x.message; return; }
      }
      if (changed.length) render();
    };
  }
  $("#f-disc").onsubmit = (e) => { e.preventDefault(); const f = e.target; const pct = f.pct.value.trim(); post("/api/admin/discounts", { tier: f.tier.value, length: f.length.value, ...(pct ? { pct: num(pct) } : { usd: num(f.usd.value) }), starts_at: fromLocal(f.starts_at.value), ends_at: fromLocal(f.ends_at.value) }, $("#disc-err")); };
  main.querySelectorAll("[data-dcancel]").forEach((b) => (b.onclick = () => post(`/api/admin/discounts/${b.dataset.dcancel}/cancel`, {})));
}

// ---------- Free trial settings (2026-11-14) ----------

function trialSettingsCard(v, tiers) {
  const s = v.settings, d = v.tier_default;
  const tierLabel = (k) => (tiers[k] ? tierNameText(k, tiers[k].label) : k);
  // A field with its label above it, and the unit after the box: the Discounts form's layout.
  const field = (label, tip, input, unit = "") => `<label><span>${t(label)}${tipI(tip)}</span><span class="unit-in">${input}${unit ? `<span class="muted">${t(unit)}</span>` : ""}</span></label>`;
  const box = (name, val, mode = "numeric") => `<input type="text" inputmode="${mode}" dir="ltr" name="${name}" data-init="${val}" value="${val}">`;
  // Empty: the tier's own size, which the placeholder shows.
  const size = (name, val, dflt) => `<input type="text" inputmode="decimal" dir="ltr" name="${name}" data-init="${dflt ? "" : val}" value="${dflt ? "" : val}" placeholder="${esc(t("trial.tier_value", { tier: tierLabel(s.tier), v: fmtSize(val) }))}">`;
  return `<div class="card trial-settings" style="margin-top:16px"><h3>${t("trial.title")}</h3>
    <p class="sub">${t("trial.admin_sub", { today: nfFull.format(v.today), cap: nfFull.format(s.daily_cap), claimed: nfFull.format(v.claimed), started: nfFull.format(v.started), lapsed: nfFull.format(v.lapsed), bought: nfFull.format(v.bought) })}</p>
    <form id="f-trial">
      <label class="check"><input type="checkbox" name="enabled" data-init="${s.enabled ? 1 : 0}"${s.enabled ? " checked" : ""}> ${t("trial.s_enabled")}${tipI("trial_enabled")}</label>
      <div class="form-grid">
        ${field("trial.s_duration", "trial_duration", box("duration_min", s.duration_min), "trial.u_min")}
        ${field("trial.s_valid", "trial_valid", box("valid_hours", s.valid_hours), "trial.u_hours")}
        ${field("trial.s_cap", "trial_cap", box("daily_cap", s.daily_cap))}
        ${field("trial.s_tier", "trial_tier", `<select name="tier" data-init="${d.tier ? "" : esc(s.tier)}"><option value=""${d.tier ? " selected" : ""}>${esc(t("trial.tier_auto", { tier: d.tier ? tierLabel(s.tier) : "" }).trim())}</option>
          ${Object.entries(tiers).map(([k, x]) => `<option value="${esc(k)}"${!d.tier && s.tier === k ? " selected" : ""}>${esc(tierNameText(k, x.label))}</option>`).join("")}</select>`)}
        ${field("trial.s_size", "trial_size", size("size", s.size, d.size), "trial.u_pro")}
        ${field("trial.s_size_5h", "trial_size_5h", size("size_5h", s.size_5h, d.size_5h), "trial.u_pro")}
        ${field("trial.s_follow_pct", "trial_follow_pct", box("follow_pct", s.follow_pct, "decimal"), "trial.u_pct")}
        ${field("trial.s_follow_days", "trial_follow_days", box("follow_days", s.follow_days), "trial.u_days")}
      </div>
      <div style="margin-top:12px"><button class="btn small primary" type="submit">${t("app.save")}</button></div>
      <div class="error" id="trial-settings-err"></div>
    </form></div>`;
}
function wireTrialSettings() {
  $("#f-trial").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target, err = $("#trial-settings-err");
    err.textContent = "";
    const body = {};
    if (f.enabled.checked !== (f.enabled.dataset.init === "1")) body.enabled = f.enabled.checked;
    for (const name of ["duration_min", "valid_hours", "daily_cap", "follow_days"]) {
      const n = num(f[name].value);
      if (badNum([n], err)) return;
      if (n !== Number(f[name].dataset.init)) body[name] = n;
    }
    const pct = num(f.follow_pct.value);
    if (badNum([pct], err)) return;
    if (pct !== Number(f.follow_pct.dataset.init)) body.follow_pct = pct;
    for (const name of ["size", "size_5h"]) {   // empty: back to the tier's own
      const v = f[name].value.trim();
      if (v === f[name].dataset.init) continue;
      if (v === "") { body[name] = null; continue; }
      const n = num(v);
      if (badNum([n], err)) return;
      body[name] = n;
    }
    if (f.tier.value !== f.tier.dataset.init) body.tier = f.tier.value || null;
    if (!Object.keys(body).length) return;
    try { await api("/api/admin/trial", { method: "PUT", body }); render(); }
    catch (x) { err.textContent = x.message; }
  };
}

// ---------- Referrals (design 2026-11-07) ----------

function refSettingsRow(label, tipKey, inputHtml) {
  return `<div class="limit-row"><span>${label}${tipI(tipKey)}</span><span class="nowrap">${inputHtml}</span></div>`;
}
function refPctInput(name, val) {
  return `<input type="text" inputmode="decimal" dir="ltr" name="${name}" data-init="${val}" value="${val}" style="width:70px"> ${PCT}`;
}
function refWholeInput(name, val) {
  return `<input type="text" inputmode="numeric" dir="ltr" name="${name}" data-init="${val}" value="${val}" style="width:70px">`;
}
function refSettingsForm(s) {
  return `<form id="f-ref-settings">
    ${refSettingsRow(t("ref.enabled"), "ref_enabled", `<input type="checkbox" name="enabled" data-init="${s.enabled ? 1 : 0}"${s.enabled ? " checked" : ""}>`)}
    ${refSettingsRow(t("ref.friend_pct"), "ref_friend_pct", refPctInput("friend_pct", s.friend_pct))}
    ${refSettingsRow(t("ref.unit_pct"), "ref_unit_pct", refPctInput("unit_pct", s.unit_pct))}
    ${refSettingsRow(t("ref.max_held"), "ref_max_held", refWholeInput("max_held", s.max_held))}
    ${refSettingsRow(t("ref.max_per_month"), "ref_max_per_month", refWholeInput("max_per_month", s.max_per_month))}
    ${refSettingsRow(t("ref.unit_days"), "ref_unit_days", refWholeInput("unit_days", s.unit_days))}
    ${refSettingsRow(t("ref.approval"), "ref_approval", `<select name="approval" data-init="${esc(s.approval)}">
      <option value="auto"${s.approval === "auto" ? " selected" : ""}>${t("ref.approval_auto")}</option>
      <option value="manual"${s.approval === "manual" ? " selected" : ""}>${t("ref.approval_manual")}</option></select>`)}
    ${refSettingsRow(t("ref.account_cost_usd"), "ref_account_cost_usd", `$ <input type="text" inputmode="decimal" dir="ltr" name="account_cost_usd" data-init="${s.account_cost_usd}" value="${s.account_cost_usd}" style="width:80px">`)}
    ${refSettingsRow(t("ref.fee_pct"), "ref_fee_pct", refPctInput("fee_pct", s.fee_pct))}
    <div style="margin-top:8px"><button class="btn small" type="submit">${t("app.save")}</button></div>
    <div class="error" id="ref-settings-err"></div>
  </form>`;
}
function wireRefSettingsForm() {
  $("#f-ref-settings").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target, err = $("#ref-settings-err");
    err.textContent = "";
    const body = {};
    if (f.enabled.checked !== (f.enabled.dataset.init === "1")) body.enabled = f.enabled.checked;
    for (const name of ["friend_pct", "unit_pct", "account_cost_usd", "fee_pct"]) {
      const n = num(f[name].value);
      if (badNum([n], err)) return;
      if (n !== Number(f[name].dataset.init)) body[name] = n;
    }
    for (const name of ["max_held", "max_per_month", "unit_days"]) {
      const n = Math.round(num(f[name].value));
      if (badNum([n], err)) return;
      if (n !== Number(f[name].dataset.init)) body[name] = n;
    }
    if (f.approval.value !== f.approval.dataset.init) body.approval = f.approval.value;
    if (!Object.keys(body).length) return;
    try { await api("/api/admin/referrals/settings", { method: "PUT", body }); render(); }
    catch (x) { err.textContent = x.message; }
  };
}
function refWaitingRow(r) {
  return `<tr><td>${bdi(r.referrer_name || `#${r.referrer_id}`)}</td><td>${bdi(r.friend_name || `#${r.friend_id}`)}</td>
    <td class="nowrap">${tierName(r.tier, r.label)} · ${lengthName(r.length)}</td>
    <td class="r nowrap">${fmtPrice(r.quoted_usd)}</td>
    <td><div class="row-actions"><button class="btn small primary" data-rwact="approve" data-id="${r.reward_id}">${t("ref.act_approve")}</button>
      <button class="btn small danger" data-rwact="refuse" data-id="${r.reward_id}">${t("ref.act_refuse")}</button></div></td></tr>`;
}
function refSavedUnit(u) {
  return `<div class="row-actions" style="margin-bottom:4px"><span>${t("ref.unit_row", { pct: fmtPct(u.pct), date: fmtDate(u.expires_at) })}</span>
    <button class="btn small danger" type="button" data-runitcancel="${u.id}">${t("app.cancel_ticket")}</button></div>`;
}
function refReferrerRow(r) {
  return `<tr><td>${bdi(r.name)}</td><td dir="ltr"><code>${esc(r.ref_code)}</code></td>
    <td class="r num">${nfFull.format(r.signed_up)}</td><td class="r num">${nfFull.format(r.bought)}</td>
    <td>${r.saved.length ? r.saved.map(refSavedUnit).join("") : `<span class="muted">—</span>`}</td>
    <td class="r num">${nfFull.format(r.held)}</td><td class="r num">${nfFull.format(r.used)}</td><td class="r num">${nfFull.format(r.expired)}</td></tr>`;
}
async function refWaitingAction(act, rid) {
  if (act === "refuse" && !confirmInline(t("ref.refuse_confirm"))) return;
  try { await api(`/api/admin/referrals/rewards/${rid}/${act}`, { method: "POST" }); render(); }
  catch (e) { alertInline(e.message); }
}
async function refCancelUnit(uid) {
  if (!confirmInline(t("ref.cancel_unit_confirm"))) return;
  try { await api(`/api/admin/referrals/units/${uid}/cancel`, { method: "POST" }); render(); }
  catch (e) { alertInline(e.message); }
}
async function renderReferrals(main) {
  const v = await api("/api/admin/referrals");
  // Waiting for approval (design: Admin: the Referrals tab) shows only while approval is manual, or something is
  // actually waiting (e.g. left over from when it was manual): never an always-empty pane under automatic approval.
  const showWaiting = v.settings.approval === "manual" || v.waiting.length > 0;
  main.innerHTML = `<section class="view"><h2>${t("tab.referrals")}</h2>
    <p class="lede">${t("ref.lede")}</p>
    <div class="card" data-sub="settings" data-sub-label="${esc(t("sub.settings"))}"><h3>${t("sub.settings")}</h3>
      ${refSettingsForm(v.settings)}
    </div>
    ${showWaiting ? `<div class="card table-wrap" data-sub="waiting" data-sub-label="${esc(t("sub.waiting"))}"><h3>${t("sub.waiting")}</h3><p class="sub">${t("ref.waiting_lede")}</p>
      <table class="data"><thead><tr><th>${t("ref.referrer_col")}</th><th>${t("ref.friend_col")}</th><th>${t("ref.pass_col")}</th><th class="r">${t("ref.price_col")}</th><th></th></tr></thead>
      <tbody>${v.waiting.map(refWaitingRow).join("") || `<tr><td colspan="5" class="muted">${t("ref.none_waiting")}</td></tr>`}</tbody></table>
    </div>` : ""}
    <div class="card table-wrap" data-sub="referrers" data-sub-label="${esc(t("sub.referrers"))}"><h3>${t("sub.referrers")}</h3>
      <table class="data"><thead><tr><th>${t("app.user")}</th><th>${t("ref.code_col")}</th><th class="r">${t("ref.signed_up_col")}</th><th class="r">${t("ref.bought_col")}</th><th>${t("ref.saved_col")}</th><th class="r">${t("ref.held_col")}</th><th class="r">${t("ref.used_col")}</th><th class="r">${t("ref.expired_col")}</th></tr></thead>
      <tbody>${v.referrers.map(refReferrerRow).join("") || `<tr><td colspan="8" class="muted">${t("ref.none_referrers")}</td></tr>`}</tbody></table>
    </div>
    <div class="card table-wrap" data-sub="history" data-sub-label="${esc(t("sub.history"))}"><h3>${t("sub.history")}</h3>
      ${v.history.length ? auditTable(v.history) : `<p class="muted">${t("ref.none_history")}</p>`}
    </div>
  </section>`;
  wireRefSettingsForm();
  main.querySelectorAll("[data-rwact]").forEach((b) => (b.onclick = () => refWaitingAction(b.dataset.rwact, +b.dataset.id)));
  main.querySelectorAll("[data-runitcancel]").forEach((b) => (b.onclick = () => refCancelUnit(+b.dataset.runitcancel)));
  wireMore(main);
}

// The button stays disabled while the request runs: a double click must not make a key twice.
async function apiPost(path, body, errEl, btn) {
  if (btn) btn.disabled = true;
  try { return await api(path, { method: "POST", body }); } catch (e) { errEl ? (errEl.textContent = e.message) : alertInline(e.message); return null; } finally { if (btn) btn.disabled = false; }
}

// A typo must be refused here: JSON sends NaN as null, which the server reads as "use the default".
const badNum = (vals, errEl) => (vals.some(Number.isNaN) ? (errEl ? (errEl.textContent = t("api.bad_number")) : alertInline(t("api.bad_number")), true) : false);

// The "API & apps" tab: the pass app keys card, the only kind of API key (2026-11-19).
async function renderApi(main) {
  // The zone name lets usage days follow clock changes; the offset is the fallback for a zone the server doesn't know.
  const tz = new URLSearchParams({ tz_offset_s: -new Date().getTimezoneOffset() * 60, tz: Intl.DateTimeFormat().resolvedOptions().timeZone || "" });
  const pk = await api(`/api/me/passkeys?${tz}`);
  main.innerHTML = `<section class="view"><h2>${t("tab.api")}</h2>${passKeysCard(pk)}</section>`;
  wirePassKeys(main);
  wireMore(main);
}

// ---------- pass app keys (design 2026-11-18): any Anthropic-format app (Claude Desktop) on the running pass ----------

// The keys table, the user's own (Task 4's /api/me/passkeys) or, on a user's page, the admin's view of theirs.
const passKeysTable = (keys) => `<div class="table-wrap"><table class="data"><thead><tr><th>${t("api.key_label")}</th><th>${t("pc.key")}</th><th>${t("api.created")}</th><th>${t("pc.last_used")}</th><th></th></tr></thead><tbody>
  ${keys.map((k) => `<tr><td>${bdi(k.label)}</td><td dir="ltr"><code>${esc(k.key_prefix)}…</code></td><td>${fmtDate(k.created_at)}</td><td>${fmtAgo(k.last_used_at)}</td>
    <td><button class="btn small danger" data-pkrevoke="${k.id}">${t("api.revoke")}</button></td></tr>`).join("") || `<tr><td colspan="5" class="muted">${t("pk.no_keys")}</td></tr>`}
  </tbody></table></div>`;
const passKeyForm = () => `<form id="f-pkey" class="form-grid"><label>${t("api.key_label")}<input name="label" maxlength="64" required placeholder="${esc(t("pk.label_eg"))}"></label>
  <button class="btn primary" type="submit">${t("api.create")}</button></form><div class="error" id="pkey-err"></div>`;
function passKeysCard(pk) {
  const keyName = Object.fromEntries(pk.keys.map((k) => [k.id, k.label]));
  const base = pk.base_url ? `<code dir="ltr" class="key">${esc(pk.base_url)}</code>` : `<p class="muted">${t("api.no_base_url")}</p>`;
  return `<div class="card" data-sub="apps" data-sub-label="${esc(t("pk.title"))}" style="margin-top:16px"><h3>${t("pk.title")}</h3>
    <p class="sub">${t("pk.lede")}</p><p class="sub">${t("pk.note")}</p>${pk.has_pass === false ? `<p class="foot critical">${t("pk.no_pass")}</p>` : ""}
    ${passKeyForm()}
    ${passKeysTable(pk.keys)}
    <h3 style="margin-top:16px">${t("pk.setup")}</h3>
    <div class="grid cols-2">
      <div><h4>${t("pk.desktop")}</h4>${t("pk.desktop_steps")}<p>${t("pk.base_url")}</p>${base}</div>
      <div><h4>${t("pk.other")}</h4><p>${t("pk.other_steps")}</p><p>${t("pk.base_url")}</p>${base}<p>${t("pk.api_key")}</p><p>${t("pk.your_key")} <code dir="ltr">sk-proxy-p-…</code></p></div>
    </div>
    <h3 style="margin-top:16px">${t("pk.usage")}</h3>
    <div class="table-wrap"><table class="data"><thead><tr><th>${t("api.day")}</th><th>${t("api.key_label")}</th><th class="r">${t("metric.requests")}</th><th class="r">${t("api.in")}</th><th class="r">${t("api.out")}</th><th class="r">${t("pk.cache_w")}</th><th class="r">${t("api.cr")}</th></tr></thead><tbody>
    ${foldRows(pk.usage.map((u) => `<tr><td>${new Date(u.day * 1000).toLocaleDateString(LOC)}</td><td>${keyName[u.pass_key_id] != null ? bdi(keyName[u.pass_key_id]) : `<span class="muted">${t("api.revoked_key")}</span>`}</td>
      <td class="r num">${nfFull.format(u.requests)}</td><td class="r num">${fmtNum(u.input_tokens)}</td><td class="r num">${fmtNum(u.output_tokens)}</td><td class="r num">${fmtNum(u.cache_write_tokens)}</td><td class="r num">${fmtNum(u.cache_read_tokens)}</td></tr>`)) || `<tr><td colspan="7" class="muted">${t("api.no_usage")}</td></tr>`}
    </tbody></table>${moreButton(pk.usage.length)}</div></div>`;
}
// `user`: an admin making and revoking another user's keys on their page; without it, the user's own.
function wirePassKeys(main, user) {
  $("#f-pkey", main).onsubmit = async (e) => {
    e.preventDefault();
    const label = e.target.label.value;
    const r = await apiPost(user ? "/api/admin/passkeys" : "/api/me/passkeys", user ? { user: user.id, label } : { label }, $("#pkey-err", main), e.submitter);
    if (r) { await render(); user ? keyDialog(t("pk.new_key_for", { name: bdi(r.name) }), r.key, t("pk.key_how_admin")) : keyDialog(t("pk.new_key"), r.key, t("pk.key_how")); }
  };
  main.querySelectorAll("[data-pkrevoke]").forEach((b) => (b.onclick = async () => {
    if (!confirm(t("pk.revoke_confirm"))) return;
    if (await apiPost(user ? `/api/admin/passkeys/${b.dataset.pkrevoke}/revoke` : `/api/me/passkeys/${b.dataset.pkrevoke}/revoke`, {}, null, b)) render();
  }));
}

// ---------- site chatbots (design 2026-11-29, 4.1, 4.7, 4.8): a chat box for the user's own site, on their pass ----------

// A bot's refusals as the owner reads them (4.4); a code not listed here shows as it is.
const CB_REFUSALS = {
  off: t("cb.r_off"), unverified: t("cb.r_unverified"), daily: t("cb.r_daily"), cap_5h: t("cb.r_cap_5h"), cap_7d: t("cb.r_cap_7d"),
  chatbot_inflight: t("cb.r_inflight"), chatbot_rpm: t("cb.r_rpm"), pass_key_no_pass: t("cb.r_no_pass"), no_pass: t("cb.r_no_pass"),
  no_key: t("cb.r_no_key"), conversation_full: t("cb.r_conversation_full"), minute: t("cb.r_minute"), day: t("cb.r_day"), upstream_error: t("cb.r_upstream"),
};
const CB_CRAWL = { running: t("cb.c_running"), ok: t("cb.c_ok"), over_cap: t("cb.c_over_cap"), too_many_failed: t("cb.c_too_many_failed"), unverified: t("cb.c_unverified"), failed: t("cb.c_failed") };
// Why one page could not be read (chatbots.fetch's reasons).
const CB_FETCH = {
  not_https: t("cb.f_not_https"), blocked_address: t("cb.f_blocked_address"), dns: t("cb.f_dns"), connect: t("cb.f_connect"), too_large: t("cb.f_too_large"),
  timeout: t("cb.f_timeout"), bad_type: t("cb.f_bad_type"), status: t("cb.f_status"), too_many_redirects: t("cb.f_too_many_redirects"), off_origin: t("cb.f_off_origin"),
  parse: t("cb.f_parse"), error: t("cb.f_error"),
};
const cbRefusal = (code) => (code ? esc(CB_REFUSALS[code] || code) : "—");
const cbRefusalAt = (b) => (b.last_refusal ? `${cbRefusal(b.last_refusal)} <span class="muted nowrap">${fmtAgo(b.last_refusal_at)}</span>` : "—");
// A crawl's reason (chatbots.crawl writes English), in the page's language.
function cbReason(r) {
  if (!r) return "";
  let m;
  if ((m = /^(\d+) tokens, cap (\d+)$/.exec(r))) return t("cb.reason_over_cap", { n: nfFull.format(+m[1]), cap: nfFull.format(+m[2]) });
  if ((m = /^(\d+) of (\d+) pages failed$/.exec(r))) return t("cb.reason_failed_pages", { n: nfFull.format(+m[1]), of: nfFull.format(+m[2]) });
  if ((m = /^not verified: (.+)$/.exec(r))) return t("cb.reason_unverified", { origins: bdi(m[1]) });
  if ((m = /^crawl error: (.+)$/.exec(r))) return t("cb.reason_error", { what: bdi(m[1]) });
  return { "no origins": t("cb.reason_no_origins"), "no sitemap found": t("cb.reason_no_sitemap"), interrupted: t("cb.reason_interrupted") }[r] || esc(r);
}
const cbState = (b) => (b.enabled ? `<span class="badge state-active">${t("cb.on")}</span>` : `<span class="badge">${t("cb.off")}</span>`);
const cbSite = (b) => `<bdi class="nowrap">${esc(b.site_url.replace(/^https:\/\//, "").replace(/\/$/, ""))}</bdi>`;
const cbUse = (pct, cap) => `${pct == null ? "—" : fmtPct(pct, 1)} <span class="muted">/ ${fmtPct(cap)}</span>`;
const cbActive = (b) => (b.active_crawl ? `${nfFull.format(b.active_crawl.pages_ok)} / ${fmtNum(b.active_crawl.tokens)}` : "—");
const cbCopy = (text) => `<div class="copy-row inset"><button class="btn small copy" type="button" data-copy="${esc(text)}">${copyLabel(false)}</button><code class="key" dir="ltr">${esc(text)}</code></div>`;
// checks: bot id -> this page's last Check, per origin; privacy: the paragraphs fetched; hasPass: from /api/me/chatbots.
const CB = { checks: {}, poll: 0, privacy: {}, privacyLang: null, hasPass: false };

// #chatbots: the user's bots; #chatbots/<id> one bot; #chatbots/new the form for a new one.
async function renderChatbots(main) {
  clearTimeout(CB.poll);
  const m = /^chatbots\/(\d+|new)$/.exec(location.hash.slice(1));
  const r = await api("/api/me/chatbots");
  if (!m) return cbList(main, r);
  if (m[1] === "new") return cbNew(main, r);
  const bot = r.bots.find((b) => b.id === +m[1]);
  if (!bot) { main.innerHTML = `<section class="view"><p class="crumb"><a href="#chatbots">${t("cb.back")}</a></p><p class="muted">${t("cb.gone")}</p></section>`; return; }
  return cbPage(main, r, bot);
}
// No pass account: what a bot needs, and where passes are.
const cbNoPass = (r) => (r.has_pass ? "" : `<div class="banner important"><span class="icon">!</span><span>${t("cb.no_pass")} <a href="#pricing">${t("cb.see_passes")}</a></span></div>`);

function cbList(main, r) {
  const full = r.bots.length >= r.max;
  const rows = r.bots.map((b) => `<tr><td><a class="user-link" href="#chatbots/${b.id}">${bdi(b.name)}</a></td><td>${cbSite(b)}</td><td>${cbState(b)}</td>
    <td class="r num">${cbActive(b)}</td><td class="r num">${nfFull.format(b.messages_today)} <span class="muted">/ ${nfFull.format(b.daily_cap)}</span></td>
    <td class="r num nowrap">${cbUse(b.pass_use.pct_5h, b.cap_pct)}</td><td class="r num nowrap">${cbUse(b.pass_use.pct_7d, b.cap_pct)}</td><td>${cbRefusalAt(b)}</td></tr>`).join("");
  main.innerHTML = `<section class="view"><h2>${t("tab.chatbots")}</h2><p class="lede">${t("cb.lede")}</p>${cbNoPass(r)}
    <div class="card table-wrap"><h3>${t("cb.your_bots")} <span class="badge">${nfFull.format(r.bots.length)} / ${nfFull.format(r.max)}</span></h3>
    ${r.bots.length ? `<table class="data"><thead><tr><th>${t("cb.name")}</th><th>${t("cb.site")}</th><th>${t("cb.state")}</th><th class="r">${t("cb.pages_tokens")}${tipI("cb_pages_tokens")}</th>
      <th class="r">${t("cb.today")}${tipI("cb_today")}</th><th class="r">${t("cb.use_5h")}${tipI("cb_use")}</th><th class="r">${t("cb.use_7d")}${tipI("cb_use")}</th><th>${t("cb.last_refusal")}${tipI("cb_refusal")}</th></tr></thead>
      <tbody>${rows}</tbody></table>` : `<p class="muted">${t("cb.none")}</p>`}
    <p><button class="btn primary" type="button" id="cb-new"${full || !r.has_pass ? " disabled" : ""}>${t("cb.new")}</button>
    ${full ? `<span class="muted">${t("cb.max", { n: nfFull.format(r.max) })}</span>` : ""}</p></div></section>`;
  $("#cb-new", main).onclick = () => (location.hash = "chatbots/new");
}

// The bot's settings (4.1); with no bot, the form for a new one. The time zone is this browser's, sent on every save.
function cbForm(bot, r) {
  const v = bot || { name: "", site_url: "", origins: [], greeting: "", instructions: "", color: "", model: "", cap_pct: 30, daily_cap: 300 };
  return `<form id="f-cb" class="form-grid">
    <label>${t("cb.name")}<input name="name" dir="auto" required maxlength="64" value="${esc(v.name)}" placeholder="${esc(t("cb.name_eg"))}"></label>
    <label><span>${tipT(t("cb.site_url"), "cb_site_url")}</span><input name="site_url" type="url" required dir="ltr" value="${esc(v.site_url)}" placeholder="https://example.com/"></label>
    <label class="wide"><span>${tipT(t("cb.origins"), "cb_origins")}</span><textarea name="origins" rows="2" dir="ltr" placeholder="${esc(t("cb.origins_ph"))}">${esc(v.origins.join("\n"))}</textarea></label>
    <label class="wide">${t("cb.greeting")}<input name="greeting" dir="auto" maxlength="300" value="${esc(v.greeting)}" placeholder="${esc(t("cb.greeting_eg"))}"></label>
    <label class="wide"><span>${tipT(t("cb.instructions"), "cb_instructions")}</span><textarea name="instructions" dir="auto" rows="3" maxlength="2000">${esc(v.instructions)}</textarea></label>
    <label>${t("cb.color")}<input name="color" type="color" value="${esc(v.color || "#1f2937")}"></label>
    <label><span>${tipT(t("cb.model"), "cb_model")}</span><input name="model" dir="ltr" value="${esc(v.model)}" placeholder="${esc(r.default_model)}"></label>
    <label><span>${tipT(t("cb.cap_pct"), "cb_cap_pct")}</span><input name="cap_pct" type="number" min="5" max="100" step="1" required value="${esc(v.cap_pct)}"></label>
    <label><span>${tipT(t("cb.daily_cap"), "cb_daily_cap")}</span><input name="daily_cap" type="number" min="1" max="10000" step="1" required value="${esc(v.daily_cap)}"></label>
    <button class="btn primary" type="submit"${r.has_pass ? "" : " disabled"}>${bot ? t("app.save") : t("cb.create")}</button></form><div class="error" id="cb-err"></div>`;
}
function cbFields(f) {
  const origins = f.origins.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
  return { name: f.name.value, site_url: f.site_url.value.trim(), origins, greeting: f.greeting.value, instructions: f.instructions.value,
    color: f.color.value, model: f.model.value.trim(), cap_pct: +f.cap_pct.value, daily_cap: +f.daily_cap.value,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" };
}

function cbNew(main, r) {
  main.innerHTML = `<section class="view"><p class="crumb"><a href="#chatbots">${t("cb.back")}</a></p><h2>${t("cb.new")}</h2>
    <p class="lede">${t("cb.new_lede")}</p>${cbNoPass(r)}
    ${r.bots.length >= r.max ? `<p class="muted">${t("cb.max", { n: nfFull.format(r.max) })}</p>` : `<div class="card">${cbForm(null, r)}</div>`}</section>`;
  const f = $("#f-cb", main);
  if (!f) return;
  f.onsubmit = async (e) => {
    e.preventDefault();
    const res = await apiPost("/api/me/chatbots", cbFields(f), $("#cb-err", main), e.submitter);
    if (res) location.hash = `chatbots/${res.bot.id}`;
  };
}

const cbHead = (bot) => `<div id="cb-head"><div class="controls"><h2 style="margin:0">${bdi(bot.name)} ${cbState(bot)}</h2><span class="spacer"></span>
  <button class="btn${bot.enabled ? "" : " primary"}" type="button" id="cb-toggle"${bot.enabled || CB.hasPass ? "" : " disabled"}>${bot.enabled ? t("cb.turn_off") : t("cb.turn_on")}</button>
  <button class="btn danger" type="button" id="cb-delete">${t("cb.delete")}</button></div>
  <p class="lede">${cbSite(bot)} · ${t("cb.today")}: ${nfFull.format(bot.messages_today)} / ${nfFull.format(bot.daily_cap)} · ${t("cb.last_refusal")}: ${cbRefusalAt(bot)}</p></div>`;

// Ownership (4.1): the token on the site's page or in its well-known file, then Check; every allowed origin must pass.
function cbOwnCard(bot) {
  const last = CB.checks[bot.id];
  const rows = bot.origins.map((o) => {
    const ok = bot.verified.includes(o), checked = last && last.find((x) => x.origin === o);
    const state = ok ? `<span class="good">${t("cb.verified")}</span>` : checked ? `<span class="critical">${t("cb.not_found")}</span>` : `<span class="muted">${t("cb.not_checked")}</span>`;
    return `<tr><td><bdi>${esc(o)}</bdi></td><td>${state}</td><td><span dir="ltr"><code>${esc(o)}/.well-known/rahkar-chatbot.txt</code></span></td></tr>`;
  }).join("");
  return `<div class="card" id="cb-own" style="margin-top:16px"><h3>${t("cb.ownership")}${tipI("cb_ownership")}</h3><p class="sub">${t("cb.own_lede")}</p>
    <h4>${t("cb.own_meta")}</h4>${cbCopy(`<meta name="rahkar-chatbot" content="${bot.owner_token}">`)}
    <h4>${t("cb.own_file")}</h4><p class="sub">${t("cb.own_file_how", { path: `<code dir="ltr">/.well-known/rahkar-chatbot.txt</code>` })}</p>${cbCopy(bot.owner_token)}
    <div class="table-wrap"><table class="data"><thead><tr><th>${t("cb.origin")}</th><th>${t("cb.state")}</th><th>${t("cb.own_file")}</th></tr></thead><tbody>${rows}</tbody></table></div>
    <p><button class="btn primary" type="button" id="cb-check">${t("cb.check")}</button> <span class="error" id="cb-check-err"></span></p></div>`;
}

// Content (4.2): the latest crawl and the active set the bot answers from, then the latest crawl's pages.
function cbContentCard(bot, pg) {
  // The pages shown: the latest crawl's once it has some (a set not used lists why its pages failed), else the active set's.
  const a = bot.active_crawl, l = bot.latest_crawl, set = pg.latest && pg.latest.pages.length ? pg.latest : pg.active;
  const crawlLine = (c) => `${fmtDate(c.ended_at || c.started_at)} · ${plural("cb.n_pages", c.pages_ok, { n: nfFull.format(c.pages_ok) })} · ${t("cb.n_tokens", { n: nfFull.format(c.tokens) })}`;
  const latest = l && (!a || l.id !== a.id) ? `<p><b>${t("cb.latest")}</b> ${l.status === "running" || bot.crawling ? t("cb.c_running") : `<span class="${l.status === "ok" ? "good" : "critical"}">${esc(CB_CRAWL[l.status] || l.status)}</span>`}
    ${l.reason ? `<span class="muted">— ${cbReason(l.reason)}</span>` : ""}${l.status !== "running" ? ` <span class="muted nowrap">${fmtDate(l.ended_at || l.started_at)}</span>` : ""}
    ${a && l.status !== "running" && l.status !== "ok" ? `<br><span class="muted">${t("cb.kept_last_good")}</span>` : ""}</p>` : "";
  const rows = (set ? set.pages : []).map((p) => `<tr><td><a href="${esc(p.url)}" target="_blank" rel="noopener noreferrer"><bdi>${esc(p.url)}</bdi></a></td><td>${p.error ? "" : bdi(p.title || "")}</td>
    <td>${p.error ? "" : esc(p.lang || "")}</td><td class="r num">${p.error ? "" : nfFull.format(p.tokens)}</td><td>${p.error ? `<span class="critical">${esc(CB_FETCH[p.error] || p.error)}</span>` : ""}</td></tr>`);
  return `<div class="card table-wrap" id="cb-content" style="margin-top:16px"><h3>${t("cb.content")}${tipI("cb_content")}</h3><p class="sub">${t("cb.content_lede")}</p>
    <p><b>${t("cb.active")}</b> ${a ? crawlLine(a) : `<span class="muted">${t("cb.no_active")}</span>`}</p>
    ${a ? `<div style="max-width:420px">${meter(100 * a.tokens / pg.cap)}</div><p class="sub">${t("cb.of_cap", { n: nfFull.format(a.tokens), cap: nfFull.format(pg.cap) })}</p>` : ""}
    ${latest}
    <p><button class="btn primary" type="button" id="cb-refresh"${bot.crawling ? " disabled" : ""}>${bot.crawling ? t("cb.reading") : t("cb.refresh")}</button> <span class="error" id="cb-refresh-err"></span></p>
    ${rows.length ? `<h4>${set && pg.active && set.crawl.id !== pg.active.crawl.id ? t("cb.pages_latest") : t("cb.pages")}</h4><table class="data"><thead><tr><th>${t("cb.url")}</th><th>${t("cb.title")}</th><th>${t("cb.lang")}</th><th class="r">${t("cb.tokens")}</th><th>${t("cb.error")}</th></tr></thead>
      <tbody>${foldRows(rows)}</tbody></table>${moreButton(rows.length)}` : ""}</div>`;
}

// Install (4.6, 4.7): the snippet, and a paragraph for the site's privacy page in English, German or Persian.
function cbInstallCard(bot) {
  const lang = CB.privacyLang || (LANG === "fa" ? "fa" : "en");
  return `<div class="card" id="cb-install" style="margin-top:16px"><h3>${t("cb.install")}</h3><p class="sub">${t("cb.install_lede")}</p>${cbCopy(bot.snippet)}
    <h4>${t("cb.privacy")}${tipI("cb_privacy")}</h4><p class="sub">${t("cb.privacy_lede")}</p>
    <span class="seg" role="group" style="margin-bottom:8px">${[["en", t("cb.lang_en")], ["de", t("cb.lang_de")], ["fa", t("cb.lang_fa")]].map(([k, label]) =>
      `<button type="button" data-cb-plang="${k}" aria-pressed="${k === lang}">${label}</button>`).join("")}</span>
    <div id="cb-privacy"><p class="muted">${t("app.loading")}</p></div></div>`;
}

// Try it (4.8): the bot's real panel, framed by this dashboard (counted like any visitor).
const cbTryCard = (bot, r) => `<div class="card" id="cb-try" style="margin-top:16px"><h3>${t("cb.try")}${tipI("cb_try")}</h3><p class="sub">${t(bot.enabled ? "cb.try_lede" : "cb.try_off")}</p>
  ${r.public_url ? `<iframe class="cb-try" title="${esc(t("cb.try"))}" src="${esc(`${r.public_url}/w/${encodeURIComponent(bot.public_id)}/panel?lang=${LANG === "fa" ? "fa" : "en"}`)}"></iframe>` : `<p class="muted">${t("cb.no_public_url")}</p>`}</div>`;

// Transcripts (4.7): conversations of the last 30 days, by day; one opens in a dialog. `base` is the owner's or the admin's path.
function cbConvoList(list) {
  if (!list.length) return `<p class="muted">${t("cb.no_convos")}</p>`;
  const day = (s) => new Date(s * 1000).toLocaleDateString(LOC, { weekday: "short", year: "numeric", month: "short", day: "numeric" });
  const days = [];
  list.forEach((c) => { const d = day(c.last_at); if (!days.length || days[days.length - 1][0] !== d) days.push([d, []]); days[days.length - 1][1].push(c); });
  return days.map(([d, cs]) => `<h4>${esc(d)} <span class="badge">${nfFull.format(cs.length)}</span></h4><table class="data"><tbody>
    ${cs.map((c) => `<tr class="clickable" data-cbconv="${esc(c.id)}" tabindex="0"><td class="nowrap">${new Date(c.last_at * 1000).toLocaleTimeString(LOC, { hour: "2-digit", minute: "2-digit" })}</td>
      <td>${c.page_url ? `<bdi>${esc(c.page_url)}</bdi>` : "—"}</td><td class="r nowrap">${plural("cb.n_messages", c.messages, { n: nfFull.format(c.messages) })}</td></tr>`).join("")}</tbody></table>`).join("");
}
async function cbOpenConvo(base, cid, back) {
  let r;
  try { r = await api(`${base}/transcripts/${encodeURIComponent(cid)}`); } catch (e) { alertInline(e.message); return; }
  const d = openDialog(`<h3>${t("cb.convo")}</h3><p class="sub">${fmtDate(r.conversation.started_at)}${r.conversation.page_url ? ` · <bdi>${esc(r.conversation.page_url)}</bdi>` : ""}</p>
    <div class="convo">${r.messages.map((m) => `<div class="turn"><div class="turn-role">${m.role === "user" ? t("cb.visitor") : t("cb.bot")} · ${fmtTime(m.at)}</div><pre dir="auto">${esc(m.text)}</pre>${m.cut ? `<p class="muted">${t("cb.cut")}</p>` : ""}</div>`).join("") || `<p class="muted">${t("cb.no_messages")}</p>`}</div>
    <p>${back ? `<button class="btn" type="button" id="cb-convo-back">${t("cb.back_list")}</button> ` : ""}<button class="btn primary" data-close>${t("app.done")}</button></p>`);
  d.classList.add("wide");
  d.addEventListener("close", () => d.classList.remove("wide"), { once: true });
  if (back) $("#cb-convo-back", d).onclick = back;
}
function wireConvos(root, base, back) {
  root.querySelectorAll("[data-cbconv]").forEach((tr) => {
    tr.onclick = () => cbOpenConvo(base, tr.dataset.cbconv, back);
    tr.onkeydown = (e) => { if (e.key === "Enter") tr.onclick(); };
  });
}
const cbTranscriptsCard = (tr) => `<div class="card table-wrap" id="cb-transcripts" style="margin-top:16px"><h3>${t("cb.transcripts")}${tipI("cb_transcripts")}</h3>
  <p class="sub">${t("cb.transcripts_lede", { n: nfFull.format(tr.days) })}</p>${cbConvoList(tr.conversations)}</div>`;

async function cbPage(main, r, bot) {
  const base = `/api/me/chatbots/${bot.id}`;
  CB.hasPass = r.has_pass;
  const [pg, tr] = await Promise.all([api(`${base}/pages`), api(`${base}/transcripts`)]);
  main.innerHTML = `<section class="view"><p class="crumb"><a href="#chatbots">${t("cb.back")}</a></p>${cbHead(bot)}${cbNoPass(r)}
    <div class="card"><h3>${t("cb.settings")}</h3>${cbForm(bot, r)}</div>
    ${cbOwnCard(bot)}${cbContentCard(bot, pg)}${cbInstallCard(bot)}${cbTryCard(bot, r)}${cbTranscriptsCard(tr)}</section>`;
  wireCbPage(main, bot);
  cbPrivacy(main, bot, CB.privacyLang || (LANG === "fa" ? "fa" : "en"));
  if (bot.crawling) cbWatch(main, bot.id);
}
// Wired again after a part is redrawn: every handler is assigned, never added, so twice is the same as once.
function wireCbPage(main, bot) {
  const base = `/api/me/chatbots/${bot.id}`;
  $("#f-cb", main).onsubmit = async (e) => {
    e.preventDefault();
    if (await apiPost(base, cbFields(e.target), $("#cb-err", main), e.submitter)) render();
  };
  $("#cb-toggle", main).onclick = async (e) => {
    if (await apiPost(`${base}/enabled`, { on: !bot.enabled }, null, e.currentTarget)) render();
  };
  $("#cb-delete", main).onclick = async (e) => {
    if (!confirmInline(t("cb.delete_confirm", { name: iso(bot.name) }))) return;
    if (await apiPost(`${base}/delete`, {}, null, e.currentTarget)) location.hash = "chatbots";
  };
  $("#cb-check", main).onclick = async (e) => {
    const err = $("#cb-check-err", main);
    err.textContent = "";
    const res = await apiPost(`${base}/verify`, {}, err, e.currentTarget);
    if (!res) return;
    CB.checks[bot.id] = res.origins;
    cbRedraw(main, res.bot);
  };
  $("#cb-refresh", main).onclick = async (e) => {
    const b = e.currentTarget;
    if (!(await apiPost(`${base}/refresh`, {}, $("#cb-refresh-err", main), b))) return;
    b.disabled = true; b.textContent = t("cb.reading");
    cbWatch(main, bot.id);
  };
  main.querySelectorAll("[data-cb-plang]").forEach((b) => (b.onclick = () => {
    CB.privacyLang = b.dataset.cbPlang;
    main.querySelectorAll("[data-cb-plang]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    cbPrivacy(main, bot, b.dataset.cbPlang);
  }));
  wireCopy(main);
  wireMore(main);
  wireConvos(main, base);
}
async function cbPrivacy(main, bot, lang) {
  const key = `${bot.id}:${lang}`, box = $("#cb-privacy", main);
  try { CB.privacy[key] ??= (await api(`/api/me/chatbots/${bot.id}/privacy?lang=${lang}`)).text; } catch (e) { box.innerHTML = `<p class="error">${esc(e.message)}</p>`; return; }
  if (CB.privacyLang && CB.privacyLang !== lang) return;   // another language was picked meanwhile
  box.innerHTML = `<div class="copy-row inset"><button class="btn small copy" type="button" data-copy="${esc(CB.privacy[key])}">${copyLabel(false)}</button><pre class="key" dir="${lang === "fa" ? "rtl" : "ltr"}">${esc(CB.privacy[key])}</pre></div>`;
  wireCopy(box);
}
// The parts a check or a crawl changes, redrawn in place: the settings form keeps what is being typed.
async function cbRedraw(main, bot) {
  const pg = await api(`/api/me/chatbots/${bot.id}/pages`);
  $("#cb-head", main).outerHTML = cbHead(bot);
  $("#cb-own", main).outerHTML = cbOwnCard(bot);
  $("#cb-content", main).outerHTML = cbContentCard(bot, pg);
  wireCbPage(main, bot);
}
// While a crawl runs, look every few seconds; redraw once it is done. Leaving the bot's page stops it; a failed look
// is tried again, up to 5 times in a row.
function cbWatch(main, id, misses = 0) {
  clearTimeout(CB.poll);
  CB.poll = setTimeout(async () => {
    if (S.tab !== "chatbots" || location.hash !== `#chatbots/${id}`) return;
    let bot;
    try { bot = (await api("/api/me/chatbots")).bots.find((b) => b.id === id); } catch { if (misses < 5) cbWatch(main, id, misses + 1); return; }
    if (!bot) return;
    if (bot.crawling) { cbWatch(main, id); return; }
    try { await cbRedraw(main, bot); } catch { /* the next render shows it */ }
  }, 4000);
}

// An admin's view of a user's bots, on the user page (4.8): turn off, delete, read transcripts.
function adminBotsCard(bots) {
  const rows = bots.map((b) => `<tr><td>${bdi(b.name)}</td><td>${cbSite(b)}</td><td>${cbState(b)}</td><td class="r num">${nfFull.format(b.messages_today)}</td><td>${cbRefusalAt(b)}</td>
    <td><span class="row-actions">${b.enabled ? `<button class="btn small" data-cboff="${b.id}">${t("cb.turn_off")}</button>` : ""}<button class="btn small" data-cbtr="${b.id}">${t("cb.transcripts")}</button>
    <button class="btn small danger" data-cbdel="${b.id}" data-name="${esc(b.name)}">${t("cb.delete")}</button></span></td></tr>`).join("");
  return `<details class="card table-wrap fold" style="margin-top:16px"><summary><h3>${t("tab.chatbots")} <span class="badge">${nfFull.format(bots.length)}</span></h3></summary><p class="sub">${t("cb.admin_sub")}</p>
    ${bots.length ? `<table class="data"><thead><tr><th>${t("cb.name")}</th><th>${t("cb.site")}</th><th>${t("cb.state")}</th><th class="r">${t("cb.today")}</th><th>${t("cb.last_refusal")}</th><th></th></tr></thead><tbody>${rows}</tbody></table>`
      : `<p class="muted">${t("cb.admin_none")}</p>`}</details>`;
}
function wireAdminBots(root) {
  root.querySelectorAll("[data-cboff]").forEach((b) => (b.onclick = async () => {
    if (await apiPost(`/api/admin/chatbots/${b.dataset.cboff}/enabled`, { on: false }, null, b)) render();
  }));
  root.querySelectorAll("[data-cbdel]").forEach((b) => (b.onclick = async () => {
    if (!confirmInline(t("cb.delete_confirm_admin", { name: iso(b.dataset.name) }))) return;
    if (await apiPost(`/api/admin/chatbots/${b.dataset.cbdel}/delete`, {}, null, b)) render();
  }));
  root.querySelectorAll("[data-cbtr]").forEach((b) => (b.onclick = async function list() {
    const base = `/api/admin/chatbots/${b.dataset.cbtr}`;
    let r;
    try { r = await api(`${base}/transcripts`); } catch (e) { alertInline(e.message); return; }
    const d = openDialog(`<h3>${t("cb.transcripts")}</h3><p class="sub">${t("cb.transcripts_lede", { n: nfFull.format(r.days) })}</p><div class="convo">${cbConvoList(r.conversations)}</div>
      <p><button class="btn primary" data-close>${t("app.done")}</button></p>`);
    wireConvos(d, base, list);
  }));
}

function openDialog(html) {
  const d = $("#dialog");
  d.innerHTML = html;
  d.showModal();
  d.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => { d.close(); if (pageStale) render(); }));
  return d;
}
function keyDialog(title, key, how = t("key.how_default")) {
  openDialog(`<h3>${title}</h3><p>${t("key.copy_now")} ${how}</p>
    <code class="key" id="new-key">${esc(key)}</code><p><button class="btn" id="copy-key">${t("key.copy")}</button> <button class="btn primary" data-close>${t("app.done")}</button></p>`);
  $("#copy-key").onclick = async () => { try { await navigator.clipboard.writeText(key); $("#copy-key").textContent = t("key.copied"); } catch { /* clipboard blocked */ } };
}
function showWho() { $("#who").textContent = `${iso(S.user.name)} · ${labelOf("role.", S.user.role)}`; }
// Without `u`: the signed-in user renames themselves; with it, an admin renames that user.
function nameDialog(u) {
  const self = !u, name = self ? S.user.name : u.name;
  const admin = self ? isAdmin() : u.role === "admin";
  const d = openDialog(`<h3>${self ? t("name.your") : t("name.rename", { name: bdi(name) })}</h3><p>${self ? t("name.shown_self") : t("name.shown_other")}${admin ? ` ${self ? t("name.admin_self") : t("name.admin_other")}` : ""}</p>
    <form id="f-name" class="form-grid"><label>${t("name.name")}<input type="text" name="name" required maxlength="64" value="${esc(name)}"></label>
    <button class="btn primary" type="submit">${t("app.save")}</button></form><div class="error" id="name-err"></div>
    ${self ? `<div id="tg-row"></div>` : ""}
    <p><button class="btn" data-close>${t("app.cancel")}</button>${self && !admin ? ` <button class="btn danger" type="button" id="delete-me">${t("me.delete")}</button>` : ""}</p>`);
  $("#f-name input", d).select();
  if (self) telegramRow($("#tg-row", d));
  if ($("#delete-me", d)) $("#delete-me", d).onclick = () => { d.close(); deleteMeDialog(); };
  $("#f-name", d).onsubmit = async (e) => {
    e.preventDefault();
    try {
      const body = { name: new FormData(e.target).get("name") };
      if (self) { S.user.name = (await api("/api/me/name", { method: "POST", body })).name; showWho(); }
      else await api(`/api/admin/users/${u.id}/rename`, { method: "POST", body });
      d.close(); render();
    } catch (err) { $("#name-err").textContent = err.message; }
  };
}
// Telegram bot design, section 4: connect this account to the bot (a 10-minute link), or disconnect it.
async function telegramRow(el) {
  let s;
  try { s = await api("/api/telegram"); } catch { return; }
  if (!s.on) return;
  el.innerHTML = s.connected
    ? `<p>${t("tg.connected", { who: bdi(s.connected) })} <button class="btn small" type="button" id="tg-unlink">${t("tg.disconnect")}</button></p>`
    : `<p>${t("tg.lede")}</p><p id="tg-go"><button class="btn small primary" type="button" id="tg-link">${t("tg.connect")}</button></p><p class="sub">${t("tg.warn")}</p>`;
  const link = $("#tg-link", el), unlink = $("#tg-unlink", el);
  if (link) link.onclick = async () => {
    const r = await apiPost("/api/telegram/link", {}, null, link);
    if (r) $("#tg-go", el).innerHTML = `<a class="btn small primary" href="${esc(r.url)}" target="_blank" rel="noopener">${t("tg.open")}</a>`;
  };
  if (unlink) unlink.onclick = async () => { if (await apiPost("/api/telegram/unlink", {}, null, unlink)) telegramRow(el); };
}
function addUserDialog() {
  const d = openDialog(`<h3>${t("users.add")}</h3><form id="f-add" class="form-grid">
    <label>${t("name.name")}<input type="text" name="name" required maxlength="64"></label>
    <label><span>${t("users.role")}${tipI("role")}</span><select name="role"><option value="user">${t("role.user")}</option><option value="admin">${t("role.admin")}</option></select></label>
    <button class="btn primary" type="submit">${t("users.create")}</button></form><div class="error" id="add-err"></div>
    <p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  $("#f-add", d).onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    try { const r = await api("/api/admin/users", { method: "POST", body: { name: f.get("name"), role: f.get("role") } }); keyDialog(t("key.for", { name: bdi(r.name) }), r.key); }
    catch (err) { $("#add-err").textContent = err.message; }
  };
}
async function userAction(act, id, u) {
  if (act === "limits") return limitsDialog(u);
  if (act === "passes") return userPassesDialog(u);
  if (act === "upgrade") return upgradeDialog(u);
  if (act === "rename") return nameDialog(u);
  if (act === "grant") return grantDialog([u]);
  if (act === "trial") return grantTrial(u);
  if (act === "rotate" && !confirmInline(t("users.confirm_rotate", { name: iso(u.name) }))) return;
  if (act === "revoke" && !confirmInline(t("users.confirm_revoke", { name: iso(u.name) }))) return;
  if (act === "delete") return deleteDialog(u);
  if (act === "ungate") {
    if (u.ticket && u.ticket.paused && u.ticket.live && !confirmInline(t("users.confirm_ungate", { name: iso(u.name) }))) return;
    try {
      await api(`/api/admin/users/${id}/ungate`, { method: "POST", body: {} });
      const { users } = await api("/api/users");
      return limitsDialog(users.find((x) => x.id === id));   // the spec: Ungate opens the Limits dialog so hand limits get set
    } catch (e) { return alertInline(e.message); }
  }
  try {
    const r = await api(`/api/admin/users/${id}/${act}`, { method: "POST", body: {} });
    if (act === "rotate") return keyDialog(t("key.new_for", { name: bdi(u.name) }), r.key);
    if (act === "routes_key") return keyDialog(t("key.opencode_for", { name: bdi(u.name) }), r.key, t("key.how_opencode"));
    render();
  } catch (e) { alertInline(e.message); }
}
// The admin's free trial grant (2026-11-14): asked again with confirm when the user already had a trial or a pass.
async function grantTrial(u, confirm = false) {
  try {
    const r = await api(`/api/admin/users/${u.id}/trial`, { method: "POST", body: { confirm } });
    infoInline(t("trial.title"), t("trial.granted", { name: iso(u.name), date: fmtDate(r.expires_at) }));
  } catch (e) {
    if (!confirm && e.status === 409 && /confirm to grant anyway/.test(e.raw || "")) {
      if (confirmInline(t("trial.confirm", { name: iso(u.name) }))) return grantTrial(u, true);
      return;
    }
    alertInline(e.message);
  }
}
function deleteDialog(u) {
  const d = openDialog(`<h3>${t("users.delete_title", { name: bdi(u.name) })}</h3>
    <p>${t("users.delete_body")}</p>
    <form id="f-del" class="form-grid"><label>${t("users.delete_type", { name: `<b>${bdi(u.name)}</b>` })}<input type="text" name="confirm" autocomplete="off" required></label>
    <button class="btn danger" type="submit">${t("users.delete")}</button></form><div class="error" id="del-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  $("#f-del", d).onsubmit = async (e) => {
    e.preventDefault();
    try { await api(`/api/admin/users/${u.id}/delete`, { method: "POST", body: { confirm: new FormData(e.target).get("confirm") } }); d.close(); render(); }
    catch (err) { $("#del-err", d).textContent = err.message; }
  };
}
function deleteMeDialog() {
  const d = openDialog(`<h3>${t("me.delete_title")}</h3>
    <p>${t("me.delete_body")}</p>
    <form id="f-delme" class="form-grid"><label>${t("users.delete_type", { name: `<b>${bdi(S.user.name)}</b>` })}<input type="text" name="confirm" autocomplete="off" required></label>
    <button class="btn danger" type="submit">${t("me.delete")}</button></form><div class="error" id="delme-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  $("#f-delme", d).onsubmit = async (e) => {
    e.preventDefault();
    try { await api("/api/me/delete", { method: "POST", body: { confirm: new FormData(e.target).get("confirm") } }); }
    catch (err) { $("#delme-err", d).textContent = err.message; return; }
    const clerk = await setupClerk();   // not loaded yet on a visit that came in on a cookie
    if (clerk?.session) await clerk.signOut().catch(() => {});   // or the sign-in page would sign them up again
    location.href = "/";
  };
}
function upgradeDialog(u) {
  const d = openDialog(`<h3>${t("users.upgrade_title", { name: bdi(u.name) })}</h3><p>${t("users.upgrade_body")}</p>
    <form id="f-up" class="form-grid"><label>${t("users.dollars_day")}<input type="text" inputmode="decimal" dir="ltr" name="daily" min="1" step="any" value="100" required></label>
    <button class="btn primary" type="submit">${t("users.upgrade")}</button></form><div class="error" id="up-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  $("#f-up", d).onsubmit = async (e) => {
    e.preventDefault();
    try { await api(`/api/admin/users/${u.id}/upgrade`, { method: "POST", body: { cost_daily: num(new FormData(e.target).get("daily")) } }); d.close(); render(); }
    catch (err) { $("#up-err").textContent = err.message; }
  };
}

// ---------- computers: keys authorized in the browser by claude-gateway on ----------

function machinesCard(keys, install, owner) {
  const rows = keys.map((k) => `<tr><td><b>${bdi(k.label)}</b></td><td class="muted"><code>${esc(k.key_prefix)}…</code></td>
    <td class="nowrap">${fmtTime(k.created_at)}</td><td class="muted nowrap">${k.last_used_at ? fmtAgo(k.last_used_at) : t("pc.not_yet")}</td>
    <td class="muted nowrap">${k.client_version ? bdi(k.client_version) : "—"}</td>
    <td><button class="btn small danger" data-key-remove="${k.id}" data-label="${esc(k.label)}">${t("lim.remove")}</button></td></tr>`).join("");
  return `<div class="card table-wrap" style="margin-top:16px"><h3>${owner ? t("pc.computers") : t("pc.your_computers")}</h3>
    ${keys.length ? `<table class="data"><thead><tr><th>${t("pc.computer")}</th><th>${t("pc.key")}</th><th>${t("pc.authorized")}</th><th>${t("pc.last_used")}</th><th>gclaude${tipI("gclaude_version", t("pc.about_version"))}</th><th></th></tr></thead><tbody>${rows}</tbody></table>`
      : `<p class="muted">${owner ? t("pc.none_owner") : t("pc.none_yet")}</p>`}
    ${install ? installSetup(install) : ""}</div>`;
}
// A copy icon (two sheets) beside the word, a check once copied; the home page's install commands use the same.
const COPY_IC = '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>', CHECK_IC = '<path d="M5 12l5 5 9-10"/>';
const copyLabel = (copied) => `<svg class="ic" viewBox="0 0 24 24" aria-hidden="true">${copied ? CHECK_IC : COPY_IC}</svg><span>${t(copied ? "key.copied" : "key.copy")}</span>`;
// The install steps in two tabs, the one for this browser's OS selected (wireMachines switches them).
function installSetup(install) {
  const copy = (cmd) => `<div class="copy-row inset"><button class="btn small copy" data-copy="${esc(cmd)}">${copyLabel(false)}</button><code class="key" dir="ltr">${esc(cmd)}</code></div>`;
  const win = install.windows || install.windowsFile;
  // The tab picked stays picked through the overview's minute refresh; until then, this browser's OS.
  const os = !win ? "unix" : S.osTab || (/Windows NT/.test(navigator.userAgent) ? "win" : "unix");
  return `<p class="sub">${t("pc.setup")}</p>
    ${win ? `<div class="seg" role="group" style="margin-bottom:8px">${[["unix", t("login.os_unix")], ["win", "Windows"]].map(([k, label]) =>
      `<button type="button" data-os-tab="${k}" aria-pressed="${k === os}">${label}</button>`).join("")}</div>` : ""}
    <div data-os="unix"${os === "unix" ? "" : " hidden"}>${copy(install.unix)}</div>
    ${win ? `<div data-os="win"${os === "win" ? "" : " hidden"}>
      ${install.windowsFile ? `<p><a class="btn small" href="${esc(install.windowsFile)}" download>${t("pc.windows_download")}</a></p>
      <p class="muted">${t("pc.windows_file_how")}</p>` : ""}
      ${install.windows ? `<p class="muted install-os">${t("pc.windows_ps_or")}</p>${copy(install.windows)}` : ""}</div>` : ""}`;
}
function wireCopy(root) {
  root.querySelectorAll("[data-copy]").forEach((b) => (b.onclick = async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); b.innerHTML = b.classList.contains("copy") ? copyLabel(true) : t("key.copied"); } catch { /* clipboard blocked */ }
  }));
}
function wireMachines(root) {
  root.querySelectorAll("[data-os-tab]").forEach((b) => (b.onclick = () => {
    S.osTab = b.dataset.osTab;
    root.querySelectorAll("[data-os-tab]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    root.querySelectorAll("[data-os]").forEach((d) => (d.hidden = d.dataset.os !== b.dataset.osTab));
  }));
  wireCopy(root);
  root.querySelectorAll("[data-key-remove]").forEach((b) => (b.onclick = async () => {
    if (!confirmInline(t("pc.confirm_remove", { label: iso(b.dataset.label) }))) return;
    try { await api(`/api/keys/${b.dataset.keyRemove}/remove`, { method: "POST", body: {} }); render(); } catch (e) { alertInline(e.message); }
  }));
}

async function renderAuthorize(main) {
  const code = S.authCode;
  forgetAuthorize();
  let req;
  try { req = await api(`/api/device/${encodeURIComponent(code)}`); }
  catch (e) {
    if (e.message === "signed out") throw e;
    main.innerHTML = `<section class="view"><div class="card authorize"><h2>${t("auth.nothing")}</h2><p>${esc(e.message)}</p><p><a href="#overview">${t("auth.go_dashboard")}</a></p></div></section>`;
    return;
  }
  main.innerHTML = `<section class="view"><div class="card authorize">
    <h2>${t("tab.authorize")}</h2>
    <p>${t("auth.asks", { label: `<b>${bdi(req.label)}</b>`, name: `<b>${bdi(S.user.name)}</b>` })}
      ${t("auth.asked", { ago: fmtAgo(req.created_at), ip: req.ip ? bdi(req.ip) : t("auth.unknown_ip") })}${req.ip && req.ip !== req.your_ip ? ` <b>(${t("auth.not_this", { ip: bdi(req.your_ip) })})</b>` : ""}.</p>
    <p>${t("auth.check_code")}</p><div class="user-code">${bdi(req.user_code)}</div>
    <p class="muted">${t("auth.only_if")}</p>
    <p><button class="btn primary" id="az-yes">${t("auth.authorize")}</button> <button class="btn" id="az-no">${t("app.cancel")}</button></p></div></section>`;
  const decide = async (decision, title, text) => {
    main.querySelectorAll(".authorize button").forEach((b) => (b.disabled = true));
    try { await api(`/api/device/${encodeURIComponent(req.user_code)}/${decision}`, { method: "POST", body: {} }); }
    catch (e) { main.querySelectorAll(".authorize button").forEach((b) => (b.disabled = false)); return alertInline(e.message); }
    $(".authorize", main).innerHTML = `<h2 id="az-done">${title}</h2><p>${text}</p><p><a href="#overview">${t("auth.go_dashboard")}</a></p>`;
  };
  $("#az-yes").onclick = () => decide("approve", t("auth.done"), t("auth.done_text"));
  $("#az-no").onclick = () => decide("deny", t("auth.cancelled"), t("auth.cancelled_text"));
}
// The code survives signing in, including a Google or GitHub round trip that loses the address's #part.
// Kept for the 10 minutes a code lives, so an abandoned one doesn't take over a later sign-in.
function rememberAuthorize(code) { try { sessionStorage.setItem("cp-authorize", JSON.stringify({ code, at: Date.now() })); } catch { /* private mode */ } }
function forgetAuthorize() { try { sessionStorage.removeItem("cp-authorize"); } catch { /* private mode */ } }
function rememberedAuthorize() {
  try { const v = JSON.parse(sessionStorage.getItem("cp-authorize")); return v && Date.now() - v.at < 600000 ? v.code : null; } catch { return null; }
}
// #paylink/<code> survives Clerk's sign-in (which may drop the hash) in this tab for 30 minutes, as #authorize does.
function rememberPayLink(code) { try { sessionStorage.setItem("cp-paylink", JSON.stringify({ code, at: Date.now() })); } catch { /* private mode */ } }
function forgetPayLink() { try { sessionStorage.removeItem("cp-paylink"); } catch { /* private mode */ } }
function rememberedPayLink() {
  try { const v = JSON.parse(sessionStorage.getItem("cp-paylink")); return v && Date.now() - v.at < 1800000 ? v.code : null; } catch { return null; }
}

// ---------- sign-in with Clerk (Google, GitHub, email code), when the gateway has it ----------

let clerkReady = null;
function loadScript(src, attrs = {}) {
  return new Promise((resolve, reject) => {
    const el = document.createElement("script");
    el.src = src; el.crossOrigin = "anonymous"; el.async = true;
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
    el.onload = resolve; el.onerror = () => reject(new Error(`Could not load ${src}`));
    document.head.appendChild(el);
  });
}
function setupClerk() {
  clerkReady ??= (async () => {
    const cfg = await api("/api/auth-config");
    if (!cfg.clerk) return null;
    // Proxied (design 2026-11-14-iran-hosting), Clerk's scripts and API come through this dashboard: from Iran Clerk's own host freezes.
    const proxy = cfg.clerk.proxy_url;
    const npm = `${proxy || `https://${cfg.clerk.frontend_api}`}/npm`;
    await loadScript(`${npm}/@clerk/ui@1/dist/ui.browser.js`);
    await loadScript(`${npm}/@clerk/clerk-js@6/dist/clerk.browser.js`,
      { "data-clerk-publishable-key": cfg.clerk.publishable_key, ...(proxy ? { "data-clerk-proxy-url": proxy } : {}) });
    // Clerk's own Persian text (vendored: its Frontend API does not serve localizations); English if it fails to load.
    const base = LANG === "fa" ? await import(document.querySelector("meta[name=clerk-fa-ir]").content).then((m) => m.faIR, () => undefined) : undefined;
    // The code and link steps' subtitles otherwise read "to continue to <Clerk app name>".
    const step = { emailCode: { subtitle: t("login.clerk_email_code") }, phoneCode: { subtitle: t("login.clerk_phone_code") }, emailLink: { subtitle: t("login.clerk_email_link") } };
    const merge = (a, b) => Object.fromEntries(Object.keys(b).map((k) => [k, { ...a?.[k], ...b[k] }]));
    const localization = { ...base, signIn: { ...base?.signIn, ...merge(base?.signIn, step) }, signUp: { ...base?.signUp, ...merge(base?.signUp, step) } };
    // Clerk's Persian leaves the new password's placeholder in English and words the length rule "15 or more characters" badly.
    if (base) Object.assign(localization, { formFieldInputPlaceholder__signUpPassword: t("login.clerk_signup_password"),
      unstable__errors: { ...base.unstable__errors, passwordComplexity: { ...base.unstable__errors?.passwordComplexity, minimumLength: t("login.clerk_min_length") } } });
    await window.Clerk.load({ ui: { ClerkUI: window.__internal_ClerkUICtor }, localization });
    window.Clerk.addListener(({ session }) => { if (session && !S.user && !$("#login").classList.contains("hidden")) clerkExchange(); });
    return window.Clerk;
  })().catch((e) => { console.warn(e); return null; });
  return clerkReady;
}
async function clerkExchange() {
  if (S.exchanging) return;
  S.exchanging = true;
  try {
    const ok = await login("/api/login/clerk", { token: await window.Clerk.session.getToken(), lang: LANG });
    if (!ok) { const msg = $("#login-error").textContent; await window.Clerk.signOut(); $("#login-error").textContent = msg; mountClerk(); }   // refused: let them try another account
  } finally { S.exchanging = false; }
}
// Clerk's colours from the page's own tokens, read when it mounts: the theme can be the system's or one the viewer picked.
function clerkAppearance() {
  const css = getComputedStyle(document.documentElement), v = (n) => css.getPropertyValue(n).trim();
  return {
    variables: { colorPrimary: v("--ink"), colorPrimaryForeground: v("--surface"), colorForeground: v("--ink"), colorMutedForeground: v("--ink-2"),
                 colorBackground: v("--surface"), colorInput: v("--surface"), colorInputForeground: v("--ink"), colorNeutral: v("--ink"),
                 colorDanger: v("--critical-text"), colorRing: v("--s1"), borderRadius: "8px", fontFamily: "inherit", fontSize: "14px" },
    // Inside our own panel: full width, no second card around it.
    elements: { rootBox: { width: "100%" }, cardBox: { width: "100%", boxShadow: "none", border: "none", borderRadius: 0, background: "transparent" },
                card: { boxShadow: "none", border: "none", padding: 0, background: "transparent", gap: "24px" },
                footer: { background: "transparent" } },
  };
}
// Mounted afresh each time the sign-in shows, so its colours follow a theme picked since. signUp mounts Clerk's sign-up instead.
function mountClerk(signUp = false) {
  if (S.clerkMounted) window.Clerk[S.clerkMounted === "signUp" ? "unmountSignUp" : "unmountSignIn"]($("#clerk-signin"));
  S.clerkMounted = signUp ? "signUp" : "signIn";
  const opts = { routing: "virtual", forceRedirectUrl: location.href, signUpForceRedirectUrl: location.href, signInForceRedirectUrl: location.href,
                 appearance: clerkAppearance() };
  if (signUp) window.Clerk.mountSignUp($("#clerk-signin"), opts);
  else window.Clerk.mountSignIn($("#clerk-signin"), { ...opts, withSignUp: true });
  // Our heading stands in for Clerk's on the first step, so it follows Clerk into sign-up ("Create your account"), as does the link under it.
  S.clerkTitle ??= new MutationObserver(() => {
    const up = !!$("#clerk-signin [class*=cl-signUp-]");
    $(".signin-box > h2").textContent = t(up ? "login.signup_title" : "login.title");
    $("#clerk-switch-q").textContent = t(up ? "login.have_account" : "login.no_account");
    $("#clerk-switch").textContent = t(up ? "login.submit" : "login.signup");
  });
  S.clerkTitle.observe($("#clerk-signin"), { childList: true, subtree: true });
}
$("#clerk-switch").onclick = () => mountClerk(!$("#clerk-signin [class*=cl-signUp-]"));
const ADMIN_PAGE = location.pathname === "/admin";
async function showClerk() {
  // The other forms wait until the page knows whether Clerk is on, so they don't flash before its sign-in.
  const clerk = !ADMIN_PAGE && await setupClerk();
  if (!clerk) { $("#classic").classList.remove("hidden"); return; }
  if (S.user) return;
  $("#clerk-area").classList.remove("hidden");
  if (!S.otherWays) $("#classic").classList.add("hidden");
  if (clerk.session) clerkExchange();   // signed in to Clerk already, e.g. back from Google: just trade it in
  else mountClerk();
}
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { if (S.clerkMounted && !$("#login").classList.contains("hidden")) mountClerk(S.clerkMounted === "signUp"); });
$("#other-ways").onclick = (e) => {
  e.preventDefault();
  S.otherWays = !S.otherWays;
  $("#classic").classList.toggle("hidden", !S.otherWays);
  e.target.setAttribute("aria-expanded", S.otherWays);
  e.target.textContent = S.otherWays ? t("login.hide_other_ways") : t("login.other_ways");
};

// Native confirm/alert block the page; use the dialog instead for anything but the irreversible revoke.
function confirmInline(msg) { return window.confirm(msg); }
function alertInline(msg) { openDialog(`<h3>${t("app.could_not")}</h3><p>${esc(msg)}</p><button class="btn" data-close>${t("app.ok")}</button>`); }
function infoInline(title, msg) { openDialog(`<h3>${esc(title)}</h3><p>${esc(msg)}</p><button class="btn" data-close>${t("app.ok")}</button>`); }

// A <select> whose options each carry a tip. A native option popup can't show tips, so this draws its own
// listbox; the <select> stays in the form, hidden, and remains the source of truth (changes fire "change" on it).
function tipSelect(sel, tipFor) {
  const btn = document.createElement("button"), list = document.createElement("ul");
  btn.type = "button"; btn.className = "tsel";
  list.className = "tsel-list"; list.id = `tsel-${sel.name}`; list.popover = "manual"; list.setAttribute("role", "listbox");
  Object.entries({ role: "combobox", "aria-haspopup": "listbox", "aria-expanded": "false", "aria-controls": list.id })
    .forEach(([k, v]) => btn.setAttribute(k, v));
  list.innerHTML = [...sel.options].map((o, i) =>
    `<li role="option" id="${list.id}-${i}" data-tip-side="right"${tipAttr(tipFor(o.value))}>${esc(o.text)}</li>`).join("");
  sel.hidden = true;
  sel.before(btn);
  // Outside the <label>: a click inside a label would re-click the button it labels.
  (sel.closest("dialog") || document.body).append(list);
  const items = [...list.children];
  let active = -1, pointer = "mouse";
  const isOpen = () => list.matches(":popover-open");
  const label = () => {
    btn.textContent = sel.selectedOptions[0]?.text || "";
    items.forEach((li, i) => li.setAttribute("aria-selected", String(i === sel.selectedIndex)));
  };
  const setActive = (i, tip = true) => {
    active = i;
    items.forEach((li, j) => li.classList.toggle("active", j === i));
    if (i < 0) { btn.removeAttribute("aria-activedescendant"); return; }
    btn.setAttribute("aria-activedescendant", items[i].id);
    items[i].scrollIntoView({ block: "nearest" });
    if (tip) showTip(items[i]);
  };
  const outside = (e) => {
    if (!list.isConnected) document.removeEventListener("pointerdown", outside, true);
    else if (!btn.contains(e.target) && !list.contains(e.target)) close(false);
  };
  const open = () => {
    if (isOpen()) return;
    list.showPopover();
    btn.setAttribute("aria-expanded", "true");
    const r = btn.getBoundingClientRect(), vw = document.documentElement.clientWidth, vh = window.innerHeight, gap = 4, gutter = 8;
    const below = vh - r.bottom - gap - gutter, above = r.top - gap - gutter;
    const down = below >= Math.min(list.scrollHeight, 240) || below >= above;
    Object.assign(list.style, { minWidth: `${r.width}px`, maxHeight: `${down ? below : above}px`,
      top: down ? `${r.bottom + gap}px` : "auto", bottom: down ? "auto" : `${vh - r.top + gap}px` });
    list.style.left = `${Math.max(gutter, Math.min(r.left, vw - gutter - list.offsetWidth))}px`;
    setActive(sel.selectedIndex, pointer !== "touch");
    document.addEventListener("pointerdown", outside, true);
  };
  function close(focus) {
    if (!isOpen()) return;
    if (items.includes(TIP.for)) hideTip();
    list.hidePopover();
    btn.setAttribute("aria-expanded", "false");
    setActive(-1);
    document.removeEventListener("pointerdown", outside, true);
    if (focus) btn.focus();
  }
  const pick = (i) => {
    if (i >= 0 && i !== sel.selectedIndex) { sel.selectedIndex = i; sel.dispatchEvent(new Event("change")); }
    label(); close(true);
  };
  btn.onpointerdown = (e) => { pointer = e.pointerType; };
  btn.onclick = () => (isOpen() ? close(false) : open());
  btn.onkeydown = (e) => {
    const last = items.length - 1, step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (step || e.key === "Home" || e.key === "End") {
      e.preventDefault();
      pointer = "keyboard";
      if (!isOpen()) open();
      else setActive(step ? Math.min(last, Math.max(0, active + step)) : e.key === "Home" ? 0 : last);
    } else if ((e.key === "Enter" || e.key === " ") && isOpen()) { e.preventDefault(); pick(active); }
    else if (e.key === "Escape" && isOpen()) { e.preventDefault(); e.stopPropagation(); close(true); }
    else if (e.key === "Tab") close(false);
  };
  list.addEventListener("pointerdown", (e) => e.preventDefault());   // keep focus on the button
  list.addEventListener("pointermove", (e) => {
    const i = items.indexOf(e.target.closest("[role=option]"));
    if (i >= 0 && i !== active) setActive(i, e.pointerType !== "touch");
  });
  list.addEventListener("click", (e) => pick(items.indexOf(e.target.closest("[role=option]"))));
  window.addEventListener("resize", () => close(false), { once: true });
  sel.addEventListener("change", label);
  label();
}

function limitsDialog(u) {
  const kinds = S.kinds || {};
  const d = openDialog(`<h3>${t("lim.title", { name: bdi(u.name) })}</h3>
    <div id="lim-list">${u.limits.length ? u.limits.map((l) => `<div class="limit-row"><span>${tipT(esc(limitLabel(l)), `kind:${l.kind}`)} = <b><bdi>${esc(l.value)}</bdi></b> <span class="muted">${esc(labelOf("unitname.", l.unit))}</span></span>
      <button class="btn small danger" data-del="${esc(l.kind)}" data-scope="${esc(l.scope)}">${t("lim.remove")}</button></div>`).join("") : `<p class="muted">${t("lim.none_yet")}</p>`}</div>
    <h3 style="margin-top:16px">${t("lim.set")}</h3>
    <form id="f-lim" class="form-grid">
      <label><span>${t("lim.kind")}${tipI("kind", t("lim.about_kind"))}</span><select name="kind">${Object.keys(kinds).map((k) => `<option value="${esc(k)}">${esc(labelOf("kname.", k))}</option>`).join("")}</select></label>
      <label><span>${t("lim.value")}${tipI("value")}</span><input type="text" name="value" dir="ltr" required placeholder="${esc(t("lim.eg", { v: "500000" }))}"></label>
      <label><span>${t("lim.unit")}${tipI("unit", t("lim.about_unit"))}</span><select name="unit"></select></label>
      <label><span>${t("lim.models_glob")}${tipI("scope")}</span><input type="text" name="scope" dir="ltr" value="*"></label>
      <button class="btn primary" type="submit">${t("app.save")}</button>
    </form>
    <div class="hint" id="lim-hint" aria-live="polite"></div>
    <div class="error" id="lim-err"></div><p><button class="btn" data-close>${t("app.close")}</button></p>`);
  const f = $("#f-lim", d);
  tipSelect(f.kind, (k) => `<span class="th">${esc(labelOf("kname.", k))}</span><p>${KIND_SHORT[k] || KIND_TIPS[k] || ""}</p>`);
  // The Kind and Unit dots and the hint line describe whatever is selected; each Kind item also has its own short tip.
  const syncHint = () => {
    const k = f.kind.value, unit = f.unit.value;
    d.querySelector('[data-tip="kind"]').dataset.tipHtml = TIPS[`kind:${k}`] || `<b>${esc(k)}</b>`;
    d.querySelector('[data-tip="unit"]').dataset.tipHtml = `<span class="th">${esc(labelOf("unitname.", unit))}</span><p>${UNIT_TIPS[unit] || ""}</p>`;
    f.value.placeholder = LIMIT_PLACEHOLDER[unit] || "";
    $("#lim-hint", d).innerHTML = fillTip(`<b>${esc(labelOf("kname.", k))}</b>: ${KIND_TIPS[k] || ""} ${kindNote(k)}`
      + (UNIT_TIPS[unit] && unit !== "list" ? `<br><b>${esc(labelOf("unitname.", unit))}</b>: ${UNIT_TIPS[unit]}${f.unit.disabled ? t("lim.only_unit") : ""}` : ""));
  };
  const syncUnits = () => {
    const k = f.kind.value;
    f.unit.innerHTML = (kinds[k] || []).map((x) => `<option value="${esc(x)}">${esc(labelOf("unitname.", x))}</option>`).join("");
    f.unit.disabled = f.unit.options.length < 2;   // requests_* only take count, share_* only pct: nothing to pick
    f.scope.disabled = k === "allowed_models";
    syncHint();
  };
  f.kind.onchange = syncUnits; f.unit.onchange = syncHint; syncUnits();
  f.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await api("/api/admin/limits", { method: "POST", body: { user: u.id, kind: f.kind.value, value: asciiDigits(f.value.value), unit: f.unit.value, scope: f.scope.value || "*" } });
      d.close(); render();
    } catch (err) { $("#lim-err").textContent = err.message; }
  };
  d.querySelectorAll("[data-del]").forEach((b) => (b.onclick = async () => {
    try { await api("/api/admin/limits/delete", { method: "POST", body: { user: u.id, kind: b.dataset.del, scope: b.dataset.scope } }); d.close(); render(); }
    catch (err) { $("#lim-err").textContent = err.message; }
  }));
}

async function renderUser(main) {
  const id = S.userId, p = S.prefs;
  const period = ["24h", "7d", "30d", "90d", "365d"].includes(p.userPeriod) ? p.userPeriod : "7d";
  const range = period === "24h" ? "1d" : period, gran = range === "1d" ? "hour" : "day";
  const q = `user_id=${id}&tz_offset=${tzOffset()}`;
  const [{ users }, lim] = await Promise.all([usageApi("/api/users"), api("/api/limits")]);
  S.kinds = lim.kinds;
  const u = users.find((x) => x.id === id);
  if (!u) {
    main.innerHTML = `<section class="view"><p><a href="#users">${t("user.back")}</a></p><p class="muted">${t("user.gone")}</p></section>`;
    return;
  }
  const [ov, series, models, heat, sess, errs, reqs, keys, ips, pk, bots] = await Promise.all([
    usageApi(`/api/overview?user_id=${id}`), usageApi(`/api/series?range=${range}&granularity=${gran}&split=model&${q}`),
    usageApi(`/api/models?range=${range}&${q}`), usageApi(`/api/heatmap?range=${range}&${q}`), usageApi(`/api/sessions?range=${range}&${q}`),
    usageApi(`/api/errors?range=${range}&${q}`), usageApi(`/api/requests?user_id=${id}&limit=100`), api(`/api/keys?user_id=${id}`), api(`/api/admin/users/${id}/ips`),
    S.tickets?.enabled ? api(`/api/admin/users/${id}/passkeys`) : null, S.chatbots?.enabled ? api(`/api/admin/users/${id}/chatbots`) : null]);
  const tot = ov.totals[period];
  const state = u.revoked ? `<span class="badge">${t("users.revoked")}</span>` : !u.enabled ? `<span class="badge">${t("users.disabled")}</span>` : "";
  const share = (b) => `<div class="card tile"><div class="label">${t("user.est_share", { bucket: t(`quota.bucket_${b}`) })}${tipI("share")}</div>
    <div class="value">${u.share[b] == null ? "—" : nfFix(2).format(u.share[b])}</div><div class="foot">${u.share[b] == null ? t("user.no_report") : t("user.points_of", { bucket: t(`quota.bucket_${b}`) })}</div></div>`;
  const span = t(`user.span_${period}`);
  const none = `<p class="muted">${t("models.none")}</p>`;
  main.innerHTML = `
    <section class="view">
      <p class="crumb"><a href="#users">${t("user.back")}</a></p>
      <h2><span class="dot" style="background:${colorFor("user", u.name)};margin-inline-end:8px"></span>${bdi(u.name)} ${u.role === "admin" ? `<span class="badge">${t("users.admin")}</span>` : ""} ${state}</h2>
      <p class="lede">${t("user.lede", { key: `<code>${esc(u.prefix)}…</code>`, added: fmtTime(u.created_at), last: fmtAgo(u.last_seen) })}</p>
      <div class="controls">${seg("userPeriod", [["24h", t("period.24h")], ["7d", t("period.7d")], ["30d", t("period.30d")], ["90d", t("period.90d")], ["365d", t("period.365d")]], period)}<span class="spacer"></span>${userActions(u)}</div>
      <div class="tiles">
        <div class="card tile"><div class="label">${t("metric.requests")}${tipI("requests")}</div><div class="value">${fmtNum(tot.requests)}</div><div class="foot">${tot.requests >= 1000 ? t("ov.n_forwarded", { n: esc(nfFull.format(tot.requests)) }) : t("ov.forwarded")}</div></div>
        <div class="card tile"><div class="label">${t("metric.weighted")}${tipI("weighted")}</div><div class="value">${fmtNum(tot.weighted)}</div><div class="foot">${t("ov.in_ref", { ref: esc(refModel()) })}</div></div>
        <div class="card tile"><div class="label">${t("metric.raw")}${tipI("raw")}</div><div class="value">${fmtNum(tot.raw)}</div><div class="foot">${t("ov.cache_reads", { n: fmtNum(tot.cache_read) })}</div></div>
        <div class="card tile"><div class="label">${t("ov.cost")}${tipI("cost")}</div><div class="value">${fmtUsd(tot.cost_usd)}</div><div class="foot">${t("ov.not_billed")}</div></div>
        ${share("5h")}${share("7d")}
      </div>
      <div class="grid cols-2">
        <div class="card"><h3>${t("users.limits")}${tipI("limits_col")}</h3><p class="sub">${t("ov.limits_sub", { served: tipT(t("ov.served"), "served") })}</p>${limitsBlock(u.limits)}</div>
        <div class="card table-wrap"><h3>${t("sess.models")}</h3><p class="sub">${t("user.span_largest", { span })}</p>${models.models.length ? `<table class="data"><thead><tr><th>${t("errs.model")}</th><th class="r">${t("metric.requests")}</th><th class="r">${t("models.m_weighted")}</th><th class="r">${t("models.m_cost")}</th><th class="r">${t("user.cache_hits")}${tipI("cache_ratio")}</th></tr></thead><tbody>
          ${models.models.map((m) => `<tr><td>${bdi(m.model ? modelName(m.model) : seriesLabel(NO_MODEL))}</td><td class="r">${fmtNum(m.requests)}</td><td class="r">${fmtNum(m.weighted)}</td><td class="r">${fmtUsd(m.cost_usd)}</td><td class="r">${m.cache_hit_ratio == null ? "—" : fmtPct(m.cache_hit_ratio * 100)}</td></tr>`).join("")}
          </tbody></table>` : none}</div>
      </div>
      <div class="card" style="margin-top:16px"><h3>${t(`user.weighted_per_${gran}`)}${tipI("weighted")}</h3><p class="sub">${t("user.span_dot", { span })}</p><div class="chart" id="u-usage"></div></div>
      <div class="grid cols-2" style="margin-top:16px">
        <div class="card"><h3>${t("tab.activity")}</h3><p class="sub">${t("user.activity_sub", { span })}</p><div class="heat-wrap"><div class="chart" id="u-heat"></div></div></div>
        <div class="card table-wrap"><h3>${t("user.recent_errors")}</h3><p class="sub">${t("user.span_dot", { span })}</p>${errs.recent.length ? `<table class="data"><thead><tr><th>${t("errs.when")}</th><th>${t("errs.kind")}</th><th>${t("errs.model")}</th><th class="r">${t("errs.status")}</th></tr></thead><tbody>
          ${errs.recent.slice(0, 10).map((r) => `<tr><td class="nowrap">${fmtTime(r.started_at)}</td><td>${errorKind(r.k, r.rejected_by)}</td><td class="muted">${r.model ? bdi(modelName(r.model)) : "—"}</td><td class="r">${esc(r.status ?? "")}</td></tr>`).join("")}
          </tbody></table>` : `<p class="muted">${t("errs.none")}</p>`}</div>
      </div>
      <details class="card table-wrap fold" style="margin-top:16px"><summary><h3>${t("sess.sessions")} <span class="badge">${nfFull.format(sess.sessions.length)}${sess.more ? "+" : ""}</span></h3></summary><p class="sub">${t("user.span_recent", { span })}</p>${sess.sessions.length ? sessionsTable(sess.sessions, false, true) : `<p class="muted">${t("user.no_sessions")}</p>`}</details>
      <details class="card table-wrap fold" style="margin-top:16px"><summary><h3>${t("user.recent_requests")}${tipI("recent_requests")} <span class="badge">${nfFull.format(reqs.requests.length)}</span></h3></summary><p class="sub">${plural("user.last_n", reqs.requests.length, { n: nfFull.format(reqs.requests.length) })}</p>${reqs.requests.length ? requestsTable(reqs.requests, false) : `<p class="muted">${t("user.no_requests")}</p>`}</details>
      ${machinesCard(keys.keys, null, u.name)}
      ${pk ? `<details class="card table-wrap fold" style="margin-top:16px"><summary><h3>${t("pk.title")} <span class="badge">${nfFull.format(pk.keys.length)}</span></h3></summary><p class="sub">${t("pk.admin_sub")}</p>
        ${passKeyForm()}${passKeysTable(pk.keys)}</details>` : ""}
      ${bots ? adminBotsCard(bots.bots) : ""}
      <details class="card table-wrap fold" style="margin-top:16px"><summary><h3>${t("user.ips")}${tipI("user_ips")} <span class="badge">${nfFull.format(ips.ips.length)}${ips.more ? "+" : ""}</span></h3></summary><p class="sub">${t("user.ips_sub")}</p>${ips.ips.length ? `<table class="data"><thead><tr><th>${t("user.ip")}</th><th>${t("user.ip_place")}</th><th>${t("user.ip_source")}</th><th>${t("user.ip_first")}</th><th>${t("user.ip_last")}</th><th class="r">${t("user.ip_count")}</th></tr></thead><tbody>
        ${ips.ips.map((r) => `<tr><td><bdi class="nowrap">${esc(r.ip)}</bdi></td><td>${r.country ? esc(fmtPlace(r)) : "—"}</td><td>${t(`user.ip_src_${r.source}`)}</td><td class="nowrap">${fmtDate(r.first_seen)}</td><td class="nowrap">${fmtAgo(r.last_seen)}</td><td class="r">${nfFull.format(r.count)}</td></tr>`).join("")}
        </tbody></table>` : `<p class="muted">${t("user.no_ips")}</p>`}</details>
    </section>`;
  wireSegs(main, render);
  wireUserActions(main, users);
  wireMachines(main);
  if (pk) wirePassKeys(main, u);
  if (bots) wireAdminBots(main);
  wireMore(main);
  wireContent(main);
  if (series.points.length) stackedTime($("#u-usage"), series.points, "weighted", "model", gran);
  else $("#u-usage").outerHTML = none;
  if (heat.cells.length) heatmap($("#u-heat"), heat.cells);
  else $("#u-heat").outerHTML = none;
}

// Subscription accounts: the same paste-the-code sign-in as `claude-proxy login --account <slug>`. Each row has its plan
// (Anthropic's, or the admin's pick), whether it sells, and its passes and users; the plan factors sit under the table.
// The pass sizes still wait for the default account's plan (db.SIZES_PENDING_KEY): the tiers from before sizes sell
// nothing until it is set. On the Subscriptions and Pricing tabs.
const sizesPendingBanner = (pending) => (pending ? `<div class="banner critical"><span class="icon">!</span><span>${t("acct.sizes_pending")}</span></div>` : "");

async function renderAccounts(main) {
  const { accounts, factors = {}, plans = {}, sizes_pending } = await api("/api/admin/accounts");
  const planKeys = Object.keys(plans);
  const planSel = (a) => `<select class="small" data-aplan="${esc(a.account)}" aria-label="${esc(t("acct.plan"))}">
    <option value=""${a.plan_override ? "" : " selected"}>${esc(a.plan_detected ? t("acct.plan_detected", { plan: planLabel(a.plan_detected) }) : t("acct.plan_detect"))}</option>
    ${planKeys.map((k) => `<option value="${esc(k)}"${a.plan_override === k ? " selected" : ""}>${esc(planLabel(k))}</option>`).join("")}</select>`;
  // Detected and not overridden: the plan as text, a select only on asking; unknown or overridden: the select.
  const planCell = (a) => `<span class="nowrap">${!a.plan_override && a.plan_detected
    ? `${esc(planLabel(a.plan))} <button class="btn small" data-aplanedit="${esc(a.account)}">${t("acct.plan_change")}</button>` : planSel(a)}</span>
    ${a.rate_limit_tier ? `<div class="muted" style="font-size:12px" dir="ltr">${esc(a.rate_limit_tier)}</div>` : ""}`;
  // A plan change names the plans ("Max 20x → Max 5x"); a tier no plan matches shows as Anthropic sent it.
  const changeLabel = (plan, tier) => (plan ? planLabel(plan) : tier);
  const sellCell = (a) => (a.sells == null ? `<span class="badge state-active">${t("acct.sells_yes")}</span>`
    : a.sells === "plan_unknown" ? `<span class="badge state-cancelled">${t("acct.sells_unknown")}</span>`
    : a.sells === "plan_changed" ? `<span class="nowrap"><button class="btn small" data-aack="${esc(a.account)}">${t("acct.sells_changed")}</button>${a.pending_change ? tipH("", esc(t("acct.changed_tip", { from: changeLabel(a.pending_change.from_plan, a.pending_change.from), to: changeLabel(a.pending_change.to_plan, a.pending_change.to) }))) : ""}</span>`
    : `<span class="badge">${esc(a.sells)}</span>`);
  const row = (a) => `<tr>
    <td><b>${bdi(a.label)}</b>${a.label !== a.account ? `<div class="muted" style="font-size:12px">${bdi(a.account)}</div>` : ""}</td>
    <td>${a.email ? bdi(a.email) : "—"}</td>
    <td><span data-tip-html="${esc(esc(a.detail))}"><span class="dot" style="background:${css(a.healthy ? "--good" : "--critical")};margin-inline-end:6px"></span>${a.healthy ? t("acct.ok") : a.state === "needs_login" ? t("acct.needs_login") : t("acct.not_ok")}</span></td>
    <td>${planCell(a)}</td><td class="nowrap">${sellCell(a)}</td>
    <td class="nowrap">${t("acct.passes_n", { running: fmtNum(a.running_passes), queued: fmtNum(a.queued_passes) })}</td><td class="r">${fmtNum(a.assigned_users)}</td>
    <td>${fmtTime(a.expires_at)}</td><td>${fmtTime(a.updated_at)}</td>
    <td><div class="row-actions"><button class="btn small" data-arefresh="${esc(a.account)}">${t("acct.check_plan")}</button><button class="btn small" data-relink="${esc(a.account)}">${t("acct.relink")}</button><button class="btn small danger" data-aremove="${esc(a.account)}">${t("acct.remove")}</button></div></td></tr>`;
  // A plan gone down holds fewer Pro weeks than its passes were sold at: the admin moves some off it.
  const downs = accounts.filter((a) => a.pending_change && a.pending_change.downgrade)
    .map((a) => `<div class="banner critical"><span class="icon">!</span><span>${t("acct.downgrade", { label: bdi(a.label) })}</span></div>`).join("");
  const fbox = (k, b) => `<input type="text" inputmode="decimal" dir="ltr" name="f_${b}" data-plan="${esc(k)}" data-init="${factors[k]?.[b] ?? ""}" value="${factors[k]?.[b] ?? ""}" required style="width:80px" aria-label="${esc(`${planLabel(k)} ${t(`acct.f_${b}`)}`)}">`;
  main.innerHTML = `<section class="view"><h2>${t("tab.accounts")}</h2>
    ${sizesPendingBanner(sizes_pending)}${downs}
    <p class="lede">${t("acct.lede")}</p>
    <div class="controls"><button class="btn primary" id="acct-add">${t("acct.add")}</button></div>
    ${accounts.length ? `<div class="card table-wrap"><table class="data"><thead><tr><th>${t("acct.account")}</th><th>${t("acct.email")}</th><th>${t("acct.state")}</th><th>${t("acct.plan")}${tipI("acct_plan")}</th><th>${t("acct.selling")}${tipI("acct_selling")}</th><th>${t("acct.passes")}${tipI("acct_passes")}</th><th class="r">${t("acct.users")}${tipI("acct_users")}</th><th>${t("acct.expires")}</th><th>${t("acct.updated")}</th><th></th></tr></thead>
      <tbody>${accounts.map(row).join("")}</tbody></table></div>` : `<p class="muted">${t("acct.none")}</p>`}
    ${planKeys.length ? `<div class="card" style="margin-top:16px;max-width:480px"><h3>${t("acct.factors")}${tipI("plan_factors")}</h3><p class="sub">${t("acct.factors_sub")}</p>
      <form id="f-factors"><div class="table-wrap"><table class="data"><thead><tr><th>${t("acct.plan")}</th><th class="r">${t("acct.f_7d")}</th><th class="r">${t("acct.f_5h")}</th></tr></thead><tbody>
      ${planKeys.map((k) => `<tr><td><b>${esc(planLabel(k))}</b></td><td class="r">${fbox(k, "7d")}</td><td class="r">${fbox(k, "5h")}</td></tr>`).join("")}
      </tbody></table></div>
      <div style="margin-top:8px"><button class="btn small" type="submit">${t("app.save")}</button></div><div class="error" id="factors-err"></div></form></div>` : ""}
  </section>`;
  const call = async (path, opts) => { try { await api(path, opts); render(); } catch (e) { alertInline(e.message); } };
  const at = (slug) => `/api/admin/accounts/${encodeURIComponent(slug)}`;
  $("#acct-add").onclick = () => linkAccountDialog(null, false);
  main.querySelectorAll("[data-relink]").forEach((b) => (b.onclick = () => linkAccountDialog(b.dataset.relink, true)));
  main.querySelectorAll("[data-aplanedit]").forEach((b) => (b.onclick = () => {
    b.parentElement.innerHTML = planSel(accounts.find((a) => a.account === b.dataset.aplanedit));
    wirePlans();
  }));
  const wirePlans = () => main.querySelectorAll("[data-aplan]").forEach((sel) => (sel.onchange = async () => {
    await call(`${at(sel.dataset.aplan)}/plan`, { method: "PUT", body: { plan: sel.value || null } });
    refreshSession();   // the picker names each account's plan
  }));
  wirePlans();
  main.querySelectorAll("[data-aack]").forEach((b) => (b.onclick = () => call(`${at(b.dataset.aack)}/plan/ack`, { method: "POST", body: {} })));
  main.querySelectorAll("[data-arefresh]").forEach((b) => (b.onclick = async () => {
    b.disabled = true;
    await call(`${at(b.dataset.arefresh)}/refresh`, { method: "POST", body: {} });
    b.disabled = false;
    refreshSession();
  }));
  main.querySelectorAll("[data-aremove]").forEach((b) => (b.onclick = async () => {
    const slug = b.dataset.aremove;
    if (!confirmInline(t("acct.confirm_remove", { slug: iso(slug) }))) return;
    try { await api(`${at(slug)}/remove`, { method: "POST", body: {} }); await refreshSession(); render(); }
    catch (e) { alertInline(e.message); }
  }));
  const ff = $("#f-factors");
  if (ff) ff.onsubmit = async (e) => {
    e.preventDefault();
    const err = $("#factors-err");
    err.textContent = "";
    const changed = planKeys.filter((k) => ["7d", "5h"].some((b) => { const i = ff.querySelector(`input[name="f_${b}"][data-plan="${k}"]`); return num(i.value) !== Number(i.dataset.init); }));
    for (const k of changed) {
      const v = (b) => num(ff.querySelector(`input[name="f_${b}"][data-plan="${k}"]`).value);
      try { await api("/api/admin/plan_factors", { method: "PUT", body: { plan: k, f_7d: v("7d"), f_5h: v("5h") } }); } catch (x) { err.textContent = x.message; return; }
    }
    if (changed.length) render();
  };
}
// `slug` null: the admin names a new account first. `relink`: an existing row, so the sign-in starts at once.
function linkAccountDialog(slug, relink) {
  const d = openDialog(`<h3>${relink ? t("acct.relink_title", { slug: bdi(slug) }) : t("acct.link_title")}</h3>
    ${relink ? `<p class="muted">${t("acct.relink_note")}</p>` : ""}
    <form id="f-acct-slug" class="form-grid${relink ? " hidden" : ""}"><label><span>${t("acct.slug")}</span><input type="text" name="slug" required maxlength="32"
      pattern="[a-z0-9][a-z0-9_\-]{0,31}" value="${esc(slug || "")}" autocomplete="off" title="${esc(t("acct.slug_hint"))}"></label>
      <button class="btn primary" type="submit">${t("acct.start")}</button></form>
    <div id="acct-step" class="hidden"><p>${t("acct.step_open")}</p><p><a class="btn" id="acct-url" target="_blank" rel="noopener noreferrer">${t("acct.open_signin")}</a></p>
      <p>${t("acct.step_paste")}</p><form id="f-acct-code" class="form-grid"><label><span>${t("acct.code")}</span><input type="text" name="code" required autocomplete="off" spellcheck="false"></label>
      <button class="btn primary" type="submit">${t("acct.finish")}</button></form></div>
    <div class="error" id="acct-err"></div><p><button class="btn" data-close>${t("app.cancel")}</button></p>`);
  const err = $("#acct-err", d);
  const start = async (s) => {
    err.textContent = "";
    try {
      const r = await api(`/api/admin/accounts/${encodeURIComponent(s)}/login/start`, { method: "POST", body: {} });
      slug = s;
      $("#acct-url", d).href = r.url;
      $("#f-acct-slug", d).classList.add("hidden"); $("#acct-step", d).classList.remove("hidden");
      $("#f-acct-code input", d).focus();
    } catch (e) { err.textContent = e.message; }
  };
  $("#f-acct-slug", d).onsubmit = (e) => { e.preventDefault(); start(new FormData(e.target).get("slug").trim()); };
  $("#f-acct-code", d).onsubmit = async (e) => {
    e.preventDefault();
    err.textContent = "";
    try {
      await api(`/api/admin/accounts/${encodeURIComponent(slug)}/login/finish`, { method: "POST", body: { code: new FormData(e.target).get("code") } });
      d.close(); await refreshSession(); render();
    } catch (e2) { err.textContent = e2.message; }
  };
  if (relink) start(slug);
}

async function renderQuota(main) {
  const p = S.prefs;
  const qr = ["1d", "7d", "30d", "90d", "365d"].includes(p.range) ? p.range : "30d";
  const d = await api(`/api/quota/timeline?bucket=${encodeURIComponent(p.bucket)}&range=${qr}`);
  const bname = (b) => (["5h", "7d", "7d_oi"].includes(b) ? t(`quota.bucket_${b}`) : b);
  main.innerHTML = `<section class="view"><h2>${t("tab.quota")}</h2>
    <p class="lede">${t("quota.lede", { estimated: tipT(t("quota.estimated"), "share") })}</p>
    <div class="controls">${seg("bucket", d.buckets.map((b) => [b, bname(b), `bucket:${b}`]), p.bucket)} ${seg("range", [["1d", t("range.1d")], ["7d", t("range.7d")], ["30d", t("range.30d")], ["90d", t("range.90d")], ["365d", t("range.365d")]], qr)}</div>
    <div class="grid cols-2">
      <div class="card"><h3>${t("quota.reported")}${tipI("reported")}</h3><p class="sub">${t("quota.reported_sub")}</p><div class="chart" id="q-line"></div></div>
      <div class="card"><h3>${t("quota.share_title")}${tipI("share")}</h3><p class="sub">${t("quota.share_sub", { unattributed: tipT(t("ov.not_attributed"), "unattributed") })}</p><div class="chart" id="q-share"></div><div id="q-table"></div></div>
    </div>
    <div class="card" style="margin-top:16px"><h3>${t("quota.rate_title", { bucket: bname(p.bucket) })}${tipI("rate")}</h3><p class="sub">${t("quota.rate_sub")}${d.rate_now == null ? "" : ` ${t("quota.rate_now", { v: esc(fmtNum(d.rate_now)) })}`}${d.plan ? ` ${t("quota.plan_now", { plan: esc(d.plan) })}` : ""}</p><div class="chart" id="q-rate"></div></div></section>`;
  wireSegs(main, render);
  const o = baseOption();
  const pctAxis = (v) => fmtPct(v);
  if (!d.snapshots.length) { $("#q-line").outerHTML = `<p class="muted">${t("quota.no_reports")}</p>`; }
  else {
    zoomReset(chart($("#q-line"))).setOption({
      ...o, legend: { show: false },
      tooltip: { ...o.tooltip, valueFormatter: (v) => fmtPct(v, 1) },
      xAxis: { ...o.xAxis, type: "time", axisLabel: { ...o.xAxis.axisLabel, formatter: timeAxis } }, yAxis: { ...o.yAxis, type: "value", max: 100, axisLabel: { ...o.yAxis.axisLabel, formatter: pctAxis } },
      dataZoom: [{ type: "inside" }],
      series: [{ name: t("quota.utilization", { bucket: bname(p.bucket) }), type: "line", step: "end", showSymbol: false, sampling: "lttb", lineStyle: { width: 2, color: css("--s1") }, itemStyle: { color: css("--s1") },
                 data: d.snapshots.map((s) => [s.observed_at * 1000, s.utilization_pct]) }],
    });
  }
  if (!d.rate.length && d.rate_now == null) { $("#q-rate").outerHTML = `<p class="muted">${t("quota.no_rate")}</p>`; }
  else {
    // A rise of a sliver of a point divides by almost zero; cap the axis at 2x the 95th percentile so outliers don't flatten the rest.
    const ratios = d.rate.map((r) => r.ratio).sort((a, b) => a - b);
    const p95 = ratios.length ? ratios[Math.floor((ratios.length - 1) * 0.95)] : 0;
    const yMax = Math.max(2 * p95, d.rate_now || 0, ...d.rate.map((r) => r.median)) || undefined;
    zoomReset(chart($("#q-rate"))).setOption({
      ...o, tooltip: { ...o.tooltip, valueFormatter: (v) => fmtNum(v) },
      xAxis: { ...o.xAxis, type: "time", axisLabel: { ...o.xAxis.axisLabel, formatter: timeAxis } }, yAxis: { ...o.yAxis, type: "value", scale: true, max: yMax, axisLabel: { ...o.yAxis.axisLabel, formatter: (v) => fmtNum(v) } },
      dataZoom: [{ type: "inside" }],
      series: [
        { name: t("quota.rate_rise"), type: "scatter", clip: true, symbolSize: 5, itemStyle: { color: css("--s1"), opacity: 0.45 }, data: d.rate.map((r) => [r.t * 1000, r.ratio]) },
        { name: t("quota.rate_median"), type: "line", step: "end", showSymbol: false, lineStyle: { width: 2, color: css("--s2") }, itemStyle: { color: css("--s2") }, data: d.rate.map((r) => [r.t * 1000, r.median]).concat(d.rate_now == null ? [] : [[d.now * 1000, d.rate_now]]),
          markLine: { silent: true, symbol: "none", lineStyle: { type: "dashed", color: css("--muted") }, label: { formatter: (m) => m.name, color: css("--muted") },
                      data: d.plan_changes.map((c) => ({ name: t("quota.plan_changed", { to: c.to }), xAxis: c.t * 1000 })) } },
      ],
    });
  }
  const h = d.window_history;
  if (!h.length) { $("#q-share").outerHTML = `<p class="muted">${t("quota.no_window")}</p>`; return; }
  const totals = {};
  h.forEach((pt) => Object.entries(pt.shares).forEach(([k, v]) => (totals[k] = Math.max(totals[k] || 0, v))));
  const users = topKeys(totals);
  let peak = 0;
  const rows = h.map((pt) => {
    peak = Math.max(peak, pt.utilization_pct);
    const named = users.map((k) => pt.shares[k] || 0);
    const other = Object.entries(pt.shares).filter(([k]) => !users.includes(k)).reduce((a, [, v]) => a + v, 0);
    const un = Math.max(0, peak - named.reduce((a, b) => a + b, 0) - other);   // a report that dips within the window is noise
    return { t: pt.t * 1000, named, other, un };
  });
  const hasOther = rows.some((r) => r.other > 0);
  const series = users.map((k, i) => ({ name: k, data: rows.map((r) => [r.t, r.named[i]]), color: colorFor("user", k) }));
  if (hasOther) series.push({ name: seriesLabel(OTHER), data: rows.map((r) => [r.t, r.other]), color: colorFor("user", OTHER) });
  series.push({ name: t("ov.not_attributed"), data: rows.map((r) => [r.t, r.un]), color: colorFor("user", "unattributed") });
  chart($("#q-share")).setOption({
    ...o, tooltip: { ...o.tooltip, valueFormatter: (v) => t("lim.pts", { v: nfFix(1).format(v) }) },
    xAxis: { ...o.xAxis, type: "time", axisLabel: { ...o.xAxis.axisLabel, formatter: timeAxis } }, yAxis: { ...o.yAxis, type: "value", axisLabel: { ...o.yAxis.axisLabel, formatter: pctAxis } },
    series: series.map((s) => ({ name: s.name, type: "line", stack: "share", step: "end", showSymbol: false, areaStyle: { color: s.color, opacity: 0.85 },
                                 lineStyle: { width: 0 }, itemStyle: { color: s.color }, data: s.data })),
  });
  const last = h[h.length - 1];
  $("#q-table").innerHTML = tableView(t("quota.table_title"), [t("app.user"), t("quota.table_share")],
    Object.entries(last.shares).sort((a, b) => b[1] - a[1]).map(([k, v]) => [k, nf2.format(v)])
      .concat([[t("ov.not_attributed"), nf2.format(Math.max(0, last.utilization_pct - Object.values(last.shares).reduce((a, b) => a + b, 0)))]]));
}

async function renderModels(main) {
  const p = S.prefs;
  const d = await usageApi(`/api/models?range=${p.range === "1d" ? "7d" : p.range}&tz_offset=${tzOffset()}`);
  const mm = p.modelMetric;
  const provLabel = (k) => (!isAdmin() ? `${t("models.api_equiv", { p: k === "anthropic" ? "Claude" : bdi(k) })}${tipI("provider_sub")}`
    : k === "anthropic" ? `${t("models.claude_sub")}${tipI("provider_sub")}` : `${t("models.own_key", { p: bdi(k) })}${tipI("provider_own")}`);
  main.innerHTML = `<p class="lede">${isAdmin() ? t("models.lede_admin") : t("models.lede_user")}</p>
    <div class="controls">${seg("range", [["7d", t("range.7d")], ["30d", t("range.30d")], ["90d", t("range.90d")], ["365d", t("range.365d")]], p.range === "1d" ? "7d" : p.range)} ${seg("modelMetric", [["cost_usd", t("models.m_cost"), "metric:cost_usd"], ["weighted", t("models.m_weighted"), "metric:weighted"], ["raw", t("metric.raw"), "metric:raw"], ["requests", t("metric.requests"), "metric:requests"]], mm)}</div>
    <div class="tiles">${Object.entries(d.providers).map(([k, v]) => `<div class="card tile"><div class="label">${provLabel(k)}</div><div class="value">${fmtUsd(v.cost_usd)}</div><div class="foot">${t("models.tile_foot", { r: fmtNum(v.requests), n: fmtNum(v.raw) })}</div></div>`).join("")}</div>
    <div class="grid cols-2">
      <div class="card"><h3>${t("models.by_model", { metric: esc(METRICS[mm]) })}</h3><p class="sub">${t("models.largest")}</p><div class="chart" id="m-bars"></div></div>
      <div class="card"><h3>${t("models.cache_title")}${tipI("cache_ratio")}</h3><p class="sub">${t("models.daily")} <code>${esc(d.formula)}</code></p><div class="chart" id="m-cache"></div></div>
    </div>`;
  wireSegs(main, render);
  const o = baseOption();
  const models = d.models.slice(0, 12).reverse();
  if (models.length) {
    chart($("#m-bars")).setOption({
      ...o, legend: { show: false }, tooltip: { ...o.tooltip, trigger: "item", valueFormatter: (v) => fmtMetric(mm, v) },
      grid: { ...o.grid, top: 8 },
      xAxis: { ...o.yAxis, type: "value", splitNumber: narrow() ? 2 : 5, axisLabel: { ...o.yAxis.axisLabel, formatter: (v) => fmtMetric(mm, v) } },
      yAxis: { ...o.xAxis, type: "category", data: models.map((m) => m.model || seriesLabel(NO_MODEL)) },
      series: [{ type: "bar", barMaxWidth: 18, itemStyle: { color: css("--s1"), borderRadius: [0, 4, 4, 0] }, data: models.map((m) => m[mm]) }],
    });
  } else $("#m-bars").outerHTML = `<p class="muted">${t("models.none")}</p>`;
  const pts = d.cache_ratio.filter((p) => p.ratio != null);
  if (pts.length) {
    chart($("#m-cache")).setOption({
      ...o, legend: { show: false }, tooltip: { ...o.tooltip, valueFormatter: (v) => fmtPct(v * 100, 1) },
      xAxis: { ...o.xAxis, type: "time", minInterval: 86400000, axisLabel: { ...o.xAxis.axisLabel, formatter: (v) => timeLabel("day")(v) } },
      yAxis: { ...o.yAxis, type: "value", min: 0, max: 1, axisLabel: { ...o.yAxis.axisLabel, formatter: (v) => fmtPct(Math.round(v * 100)) } },
      series: [{ name: t("models.cache_series"), type: "line", showSymbol: pts.length < 40, symbolSize: 8, lineStyle: { width: 2, color: css("--s1") }, itemStyle: { color: css("--s1") },
                 data: pts.map((p) => [p.t * 1000, p.ratio]) }],
    });
  } else $("#m-cache").outerHTML = `<p class="muted">${t("models.no_tokens")}</p>`;
}

async function renderActivity(main) {
  const p = S.prefs;
  const d = await usageApi(`/api/heatmap?range=${p.range === "1d" ? "7d" : p.range}&tz_offset=${tzOffset()}`);
  main.innerHTML = `<p class="lede">${t("act.lede")}</p>
    <div class="controls">${seg("range", [["7d", t("range.7d")], ["30d", t("range.30d")], ["90d", t("range.90d")], ["365d", t("range.365d")]], p.range === "1d" ? "7d" : p.range)}</div>
    <div class="card heat-wrap"><div class="chart" id="heat"></div></div>`;
  wireSegs(main, render);
  heatmap($("#heat"), d.cells);
}
function heatmap(el, cells) {
  // Sunday first, as the API counts them; 2023-01-01 was a Sunday.
  const wd = new Intl.DateTimeFormat(LOC, { weekday: "short", timeZone: "UTC" });
  const days = [...Array(7).keys()].map((i) => wd.format(Date.UTC(2023, 0, 1 + i)));
  const p2 = new Intl.NumberFormat(LOC, { minimumIntegerDigits: 2 });
  const max = Math.max(1, ...cells.map((c) => c[2]));
  const o = baseOption();
  chart(el).setOption({
    ...o, legend: { show: false }, grid: { ...o.grid, top: 8, bottom: 48 },
    tooltip: { ...o.tooltip, trigger: "item", formatter: (x) => `${days[x.value[1]]} ${p2.format(x.value[0])}:${p2.format(0)} — ${plural("act.n_requests", x.value[2], { n: `<b>${nfFull.format(x.value[2])}</b>` })}` },
    xAxis: { ...o.xAxis, type: "category", data: [...Array(24).keys()].map((h) => p2.format(h)), splitArea: { show: false } },
    yAxis: { ...o.yAxis, type: "category", data: days, inverse: true, splitLine: { show: false } },
    visualMap: { min: 1, max: Math.max(2, max), calculable: false, orient: "horizontal", left: "center", bottom: 0, itemWidth: 12, itemHeight: 140, text: [plural("act.n_requests", max, { n: nfFull.format(max) }), nf0.format(1)],
                 textStyle: { color: css("--muted"), fontSize: 11 },
                 inRange: { color: [css("--seq-1"), css("--seq-2"), css("--seq-3"), css("--seq-4"), css("--seq-5")] } },
    series: [{ type: "heatmap", data: cells, itemStyle: { borderColor: css("--surface"), borderWidth: 2, borderRadius: 3 } }],
  });
}

const SESS_PAGE = 50;
const API_REQ_PAGE = 200;
async function renderSessions(main) {
  if (source() === "apps") return renderApiRequests(main);
  const page = (offset) => usageApi(`/api/sessions?range=${S.prefs.range === "1d" ? "1d" : "7d"}&limit=${SESS_PAGE}&offset=${offset}&q=${encodeURIComponent(S.sessQ || "")}`);
  main.innerHTML = `<section class="view"><h2>${t("tab.sessions")}</h2><p class="lede">${t(S.prefs.range === "1d" ? "sess.lede_1d" : "sess.lede_7d")}</p>
    <div class="controls">${searchBox("sess-q", S.sessQ, t(isAdmin() ? "sess.search_admin" : "sess.search"))}</div>
    <div class="card table-wrap" id="sess-list"></div><div class="card table-wrap" id="apps-list" style="margin-top:16px" hidden></div></section>`;
  const fill = latest(async (fresh) => {
    // App keys' requests (Claude Desktop and the like send no session id) are listed one by one below the sessions.
    const q = encodeURIComponent(S.sessQ || "");
    const [d, apps] = await Promise.all([page(0), S.tickets?.enabled && source() === "all" ? api(`/api/requests?source=apps&limit=${API_REQ_PAGE}&q=${q}`) : null]);
    if (!fresh()) return;
    const box = $("#apps-list");
    box.hidden = !apps?.requests.length;
    box.innerHTML = box.hidden ? "" : `<h3>${t("sess.apps_title")}</h3><p class="sub">${plural("sess.apps_last_n", apps.requests.length, { n: nfFull.format(apps.requests.length) })} ${t("req.lede_content")}</p>${requestsTable(apps.requests, isAdmin())}`;
    if (!box.hidden) { wireMore(box); wireContent(box); }
    const list = $("#sess-list");
    list.innerHTML = `${d.sessions.length ? sessionsTable(d.sessions, isAdmin()) : `<p class="muted">${t(S.sessQ ? "search.none" : "sess.none")}</p>`}
      ${d.more ? `<button class="btn small more-rows" id="sess-more">${t("tbl.show_more_page")}</button>` : ""}`;
    wireSessMore(list, page, d.sessions.length);
  });
  wireSearch($("#sess-q"), (v) => { S.sessQ = v; fill(); });
  await fill();
}
// Apps send no session id, so the Apps view lists the requests themselves, with the key each used;
// Claude Code run on an app key does send one, and its sessions come first.
async function renderApiRequests(main) {
  const range = S.prefs.range === "1d" ? "1d" : "7d";
  const page = (offset) => usageApi(`/api/sessions?range=${range}&limit=${SESS_PAGE}&offset=${offset}&q=${encodeURIComponent(S.apiQ || "")}`);
  main.innerHTML = `<section class="view"><h2>${t("tab.sessions")}</h2><p class="lede">${t("sess.lede_apps")} ${t("req.lede_content")}</p>
    <div class="controls">${searchBox("api-q", S.apiQ, t(isAdmin() ? "sess.search_api_admin" : "sess.search_api"))}</div>
    <div id="api-sess"></div><div class="card table-wrap" id="api-list"></div></section>`;
  const fill = latest(async (fresh) => {
    const q = encodeURIComponent(S.apiQ || "");
    const [sess, d] = await Promise.all([page(0), usageApi(`/api/requests?limit=${API_REQ_PAGE}&q=${q}`)]);
    if (!fresh()) return;
    const box = $("#api-sess");
    box.innerHTML = sess.sessions.length ? `<div class="card table-wrap" style="margin-bottom:16px">${sessionsTable(sess.sessions, isAdmin())}
      ${sess.more ? `<button class="btn small more-rows" id="sess-more">${t("tbl.show_more_page")}</button>` : ""}</div>` : "";
    wireSessMore(box, page, sess.sessions.length);
    const list = $("#api-list");
    list.innerHTML = d.requests.length ? `<p class="sub">${plural("sess.apps_last_n", d.requests.length, { n: nfFull.format(d.requests.length) })}</p>${requestsTable(d.requests, isAdmin())}`
      : `<p class="muted">${t(S.apiQ ? "search.none" : "sess.apps_none")}</p>`;
    wireMore(main);
    wireContent(list);
  });
  wireSearch($("#api-q"), (v) => { S.apiQ = v; fill(); });
  await fill();
}
// An API client's request and reply in full (contents.py): the conversation as read, then the raw JSON.
function wireContent(root) {
  root.querySelectorAll("[data-content]").forEach((b) => (b.onclick = async () => {
    b.disabled = true;
    try { contentDialog(await api(`/api/requests/${b.dataset.content}/content`)); } finally { b.disabled = false; }
  }));
}
const blockText = (b) => (typeof b === "string" ? b : !b || typeof b !== "object" ? String(b ?? "")
  : b.type === "text" ? b.text : b.type === "thinking" ? `[${t("req.thinking")}] ${b.thinking ?? ""}` : b.type === "redacted_thinking" ? `[${t("req.thinking")}]`
  : b.type === "tool_use" || b.type === "server_tool_use" ? `→ ${b.name}(${JSON.stringify(b.input ?? {}, null, 2)})`
  : b.type === "tool_result" || b.type?.endsWith("_tool_result") ? `← ${Array.isArray(b.content) ? b.content.map(blockText).join("\n") : typeof b.content === "string" ? b.content : JSON.stringify(b.content ?? "", null, 2)}`
  : `[${b.type}]`);
const contentText = (c) => (Array.isArray(c) ? c.map(blockText).join("\n\n") : blockText(c));
const turn = (role, c) => `<div class="turn turn-${esc(role)}"><div class="turn-role">${esc(role)}</div><pre>${esc(contentText(c))}</pre></div>`;
function contentDialog(d) {
  const req = d.request && typeof d.request === "object" ? d.request : null, reply = d.reply && typeof d.reply === "object" ? d.reply : null;
  const convo = req ? [req.system ? turn("system", req.system) : "", ...(Array.isArray(req.messages) ? req.messages : []).map((m) => turn(m?.role ?? "?", m?.content)),
    reply?.content ? turn("assistant", reply.content) : reply?.error ? turn("error", reply.error.message ?? JSON.stringify(reply.error)) : ""].join("") : "";
  const raw = (v) => esc(typeof v === "string" ? v : JSON.stringify(v, null, 2));
  const dlg = openDialog(`<h3>${t("req.content_title")}${req?.model ? ` · ${bdi(req.model)}` : ""}</h3>${d.truncated ? `<p class="muted">${t("req.truncated")}</p>` : ""}
    <div class="convo">${convo || `<p class="muted">${t("req.unreadable")}</p>`}</div>
    <details class="raw"><summary>${t("req.raw_request")}</summary><pre>${raw(d.request)}</pre></details>
    <details class="raw"><summary>${t(d.stream ? "req.raw_reply_stream" : "req.raw_reply")}</summary><pre>${raw(d.reply)}</pre></details>
    <div class="dialog-actions"><button class="btn primary" id="content-close">${t("app.close")}</button></div>`);
  dlg.classList.add("wide");
  dlg.addEventListener("close", () => dlg.classList.remove("wide"), { once: true });
  $("#content-close", dlg).onclick = () => dlg.close();   // no re-render: the table keeps its unfolded rows
}
function wireSessMore(list, page, offset) {
  const more = $("#sess-more");
  if (more) more.onclick = async () => {
    more.disabled = true;
    const next = await page(offset);
    offset += next.sessions.length;
    list.querySelector("tbody").insertAdjacentHTML("beforeend", next.sessions.map((s) => sessionRow(s, isAdmin())).join(""));
    if (next.more) more.disabled = false;
    else more.remove();
  };
}
const sessionCell = (title, id) => (title ? `<span class="sess-title" title="${esc(title)}">${bdi(title)}</span><span class="sess-id">${esc(id.slice(0, 8))}</span>`
  : id ? `<span class="muted">${esc(id.slice(0, 8))}</span>` : `<span class="muted">—</span>`);
// Long tables open on their first FOLD rows; each "Show more" click reveals FOLD_STEP more.
const FOLD = 10, FOLD_STEP = 25;
const foldRows = (rows) => rows.map((r, i) => (i < FOLD ? r : r.replace("<tr", "<tr hidden"))).join("");
const moreButton = (n) => (n > FOLD ? `<button class="btn small more-rows" data-more>${t("tbl.show_more", { n: nfFull.format(n - FOLD) })}</button>` : "");
function wireMore(root) {
  root.querySelectorAll("[data-more]").forEach((b) => (b.onclick = () => {
    const hidden = [...b.previousElementSibling.querySelectorAll("tr[hidden]")];
    hidden.slice(0, FOLD_STEP).forEach((r) => (r.hidden = false));
    const left = hidden.length - FOLD_STEP;
    if (left > 0) b.textContent = t("tbl.show_more", { n: nfFull.format(left) });
    else b.remove();
  }));
}
const searchBox = (id, value, label) => `<input type="search" class="search" id="${id}" value="${esc(value || "")}" placeholder="${esc(label)}" aria-label="${esc(label)}">`;
// Runs fn once typing pauses, so each keystroke doesn't refetch.
function wireSearch(input, fn) {
  let timer;
  input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => fn(input.value.trim()), 250); });
}
// Wraps an async fill so a slow, older response can't overwrite a newer one: fn gets a fresh() check to call after awaiting.
function latest(fn) {
  let n = 0;
  return (...args) => { const mine = ++n; return fn(() => mine === n, ...args); };
}
const requestsTable = (requests, showUser, showKey = requests.some((r) => r.key), showContent = requests.some((r) => r.has_content), showIp = isAdmin()) => `<table class="data one-line"><thead><tr><th>${t("errs.when")}</th>${showUser ? `<th>${t("app.user")}</th>` : ""}${showKey ? `<th>${t("sess.key")}</th>` : ""}<th>${t("errs.model")}</th><th>${t("sess.session")}</th>${showIp ? `<th>${t("user.ip")}</th>` : ""}<th class="r">${t("user.input")}</th><th class="r">${t("user.output")}</th><th class="r">${t("user.cache_read")}</th><th class="r">${t("user.cache_write")}</th><th class="r">${t("models.m_weighted")}</th><th class="r">${t("models.m_cost")}</th><th class="r">${t("user.took")}</th><th>${t("user.result")}</th>${showContent ? `<th>${t("req.content")}${tipI("req_content")}</th>` : ""}</tr></thead><tbody>
        ${foldRows(requests.map((r) => `<tr><td class="nowrap">${fmtTime(r.started_at)}</td>${showUser ? `<td>${bdi(r.user ?? "—")}</td>` : ""}${showKey ? `<td>${r.key ? bdi(r.key) : `<span class="muted">—</span>`}</td>` : ""}<td>${r.model ? bdi(modelName(r.model)) : "—"}</td><td>${sessionCell(r.title, r.session_id)}</td>${showIp ? `<td>${r.ip ? `<bdi title="${esc(r.ip)}">${esc(shortIp(r.ip))}</bdi>${r.country ? ` <span class="muted">${tipLine(esc(r.country), fmtPlace(r))}</span>` : ""}` : `<span class="muted">—</span>`}</td>` : ""}
          <td class="r">${fmtNum(r.input)}</td><td class="r">${fmtNum(r.output)}</td><td class="r">${fmtNum(r.cache_read)}</td><td class="r">${fmtNum(r.cache_write)}</td>
          <td class="r">${fmtNum(r.weighted)}</td><td class="r">${fmtUsd(r.cost_usd)}</td><td class="r">${fmtDur(r.duration_s)}</td>
          <td>${r.kind ? errorCode(r.kind, r.rejected_by, r.status) : `<span class="muted">${esc(r.status ?? "—")}</span>`}</td>${showContent ? `<td>${r.has_content ? `<button class="btn small" data-content="${r.id}">${t("req.view")}</button>` : ""}</td>` : ""}</tr>`))}
        </tbody></table>${moreButton(requests.length)}`;
// The admin's rows carry how many prompts the session holds (prompts.py); the button opens them.
const sessionRow = (s, showUser) => `<tr><td>${sessionCell(s.title, s.session_id)}</td>${showUser ? `<td>${bdi(s.user)}</td>` : ""}<td class="nowrap">${fmtTime(s.first)}</td><td class="r">${fmtDur(s.duration_s)}</td>
        <td class="r">${nfFull.format(s.requests)}</td><td class="r">${fmtNum(s.weighted)}</td><td class="r">${fmtUsd(s.cost_usd)}</td><td class="muted">${bdi([...new Set(s.models.map(modelName))].join(", "))}</td>${isAdmin() ? `<td>${s.prompts ? `<button class="btn small" data-prompts="${esc(s.session_id)}" data-user="${esc(s.user_id)}" data-title="${esc(s.title || s.session_id.slice(0, 8))}">${nfFull.format(s.prompts)}</button>` : ""}</td>` : ""}</tr>`;
document.addEventListener("click", async (e) => {
  const b = e.target.closest?.("[data-prompts]");
  if (!b) return;
  b.disabled = true;
  try {
    const d = await api(`/api/sessions/${encodeURIComponent(b.dataset.prompts)}/prompts?user_id=${encodeURIComponent(b.dataset.user)}`);
    const dlg = openDialog(`<h3>${t("sess.prompts_title")} · ${bdi(b.dataset.title)}</h3>
      <div class="convo">${d.prompts.map((p) => `<div class="turn"><div class="turn-role">${fmtTime(p.at)}</div><pre dir="auto">${esc(p.text)}</pre></div>`).join("")}</div>
      <div class="dialog-actions"><button class="btn primary" id="prompts-close">${t("app.close")}</button></div>`);
    dlg.classList.add("wide");
    dlg.addEventListener("close", () => dlg.classList.remove("wide"), { once: true });
    $("#prompts-close", dlg).onclick = () => dlg.close();
  } finally { b.disabled = false; }
});
function sessionsTable(sessions, showUser, fold = false) {
  const rows = sessions.map((s) => sessionRow(s, showUser));
  return `<table class="data one-line"><thead><tr><th>${t("sess.session")}${tipI("session")}</th>${showUser ? `<th>${t("app.user")}${tipI("sess_user")}</th>` : ""}<th>${t("sess.started")}${tipI("sess_started")}</th><th class="r">${t("sess.duration")}${tipI("sess_duration")}</th><th class="r">${t("metric.requests")}${tipI("sess_requests")}</th><th class="r">${t("models.m_weighted")}${tipI("sess_weighted")}</th><th class="r">${t("models.m_cost")}${tipI("sess_cost")}</th><th>${t("sess.models")}${tipI("sess_models")}</th>${isAdmin() ? `<th>${t("sess.prompts")}${tipI("sess_prompts")}</th>` : ""}</tr></thead><tbody>
      ${fold ? foldRows(rows) : rows.join("")}
    </tbody></table>${fold ? moreButton(rows.length) : ""}`;
}

async function renderErrors(main) {
  const p = S.prefs;
  const range = ["90d", "365d"].includes(p.range) ? "30d" : p.range;
  const d = await usageApi(`/api/errors?range=${range}&tz_offset=${tzOffset()}`);
  main.innerHTML = `<section class="view"><h2>${t("tab.errors")}</h2><p class="lede">${!isAdmin() ? t("errs.lede_user") : t("errs.lede_admin", { quota: tipT(t("errs.quota"), "err:upstream_quota"), throttle: tipT(t("errs.throttle"), "err:upstream_throttle"), one: tipT(t("errs.one"), "err:upstream_request_scoped") })}</p>
    <div class="controls">${seg("range", [["1d", t("range.1d")], ["7d", t("range.7d")], ["30d", t("range.30d")]], range)}</div>
    <div class="card"><div class="chart" id="err-chart"></div></div>
    <div class="card table-wrap" style="margin-top:16px"><h3>${t("errs.recent")}</h3>${d.recent.length ? `<table class="data"><thead><tr><th>${t("errs.when")}</th>${isAdmin() ? `<th>${t("app.user")}</th>` : ""}<th>${t("errs.kind")}</th><th>${t("errs.model")}</th><th class="r">${t("errs.status")}</th></tr></thead><tbody>
      ${foldRows(d.recent.map((r) => `<tr><td class="nowrap">${fmtTime(r.started_at)}</td>${isAdmin() ? `<td>${bdi(r.user ?? "—")}</td>` : ""}<td>${errorKind(r.k, r.rejected_by)}</td><td class="muted">${r.model ? bdi(modelName(r.model)) : "—"}</td><td class="r">${esc(r.status ?? "")}</td></tr>`))}
    </tbody></table>${moreButton(d.recent.length)}` : `<p class="muted">${t("errs.none")}</p>`}</div></section>`;
  wireSegs(main, render);
  wireMore(main);
  if (!d.points.length) { $("#err-chart").outerHTML = `<p class="muted">${t("errs.nothing")}</p>`; return; }
  const pts = d.points.map((x) => ({ t: x.t, key: ERROR_LABELS[x.k] || x.k, n: x.n }));
  stackedTime($("#err-chart"), pts, "n", "error", d.bucket_s === 3600 ? "hour" : "day");
}

function auditDetail(json) {
  if (!json) return "";
  try { return Object.entries(JSON.parse(json)).map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`).join(" · "); } catch { return json; }
}
async function renderAudit(main) {
  const get = () => api(`/api/audit?q=${encodeURIComponent(S.auditQ || "")}&action=${encodeURIComponent(S.auditAction || "")}`);
  const first = await get();
  main.innerHTML = `<section class="view"><h2>${t("tab.audit")}</h2><p class="lede">${t("audit.lede")}</p>
    <div class="controls"><select id="audit-action"><option value="">${t("audit.all_actions")}</option>${first.actions.map((a) => `<option value="${esc(a)}" ${S.auditAction === a ? "selected" : ""}>${esc(a)}</option>`).join("")}</select>
      ${searchBox("audit-q", S.auditQ, t("audit.search"))}</div>
    <div class="card table-wrap" id="audit-list"></div></section>`;
  const fill = latest(async (fresh, d) => {
    d = d || await get();
    if (!fresh()) return;
    const list = $("#audit-list");
    list.innerHTML = d.entries.length ? auditTable(d.entries) : `<p class="muted">${t("search.none")}</p>`;
    wireMore(list);
  });
  fill(first);
  $("#audit-action").onchange = (e) => { S.auditAction = e.target.value; fill(); };
  wireSearch($("#audit-q"), (v) => { S.auditQ = v; fill(); });
}
function auditTable(entries) {
  return `<table class="data"><thead><tr><th>${t("errs.when")}</th><th>${t("audit.actor")}</th><th>${t("audit.action")}</th><th>${t("audit.target")}</th><th>${t("audit.detail")}</th></tr></thead><tbody>
      ${foldRows(entries.map((e) => `<tr><td class="nowrap">${fmtTime(e.at)}</td><td>${bdi(e.actor ?? "—")}</td><td><code>${esc(e.action)}</code></td><td>${bdi(e.target ?? "")}</td><td class="muted" dir="ltr">${esc(auditDetail(e.detail_json))}</td></tr>`))}
    </tbody></table>${moreButton(entries.length)}`;
}

$("#dialog").addEventListener("close", hideTip);

// ---------- session ----------

// The tier and length a visitor picked on the home page ("Get it"), kept through sign-in in this tab; the price
// list names it once the user is in. Taken out of the address so a reload or a shared link doesn't repeat it.
const PICK_KEY = "cp-picked";
function rememberPick() {
  const q = new URLSearchParams(location.search);
  if (!q.has("tier")) return;
  // open: the buyer went on from the home page's order dialog, so the order dialog opens here once they are in.
  try { sessionStorage.setItem(PICK_KEY, JSON.stringify({ tier: q.get("tier"), length: q.get("length"), open: q.get("order") === "1" })); } catch { /* no storage: the pick is lost */ }
  q.delete("tier"); q.delete("length"); q.delete("order");
  const rest = q.toString();   // not q.size: older Safari and Chrome lack it
  history.replaceState(null, "", location.pathname + (rest ? `?${rest}` : "") + location.hash);
}
rememberPick();
function takePick() {
  if (S.pick === undefined) {
    try { S.pick = JSON.parse(sessionStorage.getItem(PICK_KEY) || "null"); sessionStorage.removeItem(PICK_KEY); } catch { S.pick = null; }
  }
  return S.pick;
}
// Opened by the home page's "Continue: sign in" as a small window (?popup=<nonce>): once signed in, tell the home page
// with a cookie it can read (the site's parent domain; one host locally) and close. A window the browser won't let
// close shows the dashboard instead.
const POPUP = /^[a-z0-9]{6,20}$/.exec(new URLSearchParams(location.search).get("popup") || "")?.[0];
function popupSignedIn() {
  const parent = location.hostname.split(".").slice(1).join(".");
  document.cookie = `cp-signin=${POPUP}; Path=/; Max-Age=300; SameSite=Lax${parent.includes(".") && !/^[\d.]+$/.test(location.hostname) ? `; Domain=${parent}` : ""}${location.protocol === "https:" ? "; Secure" : ""}`;
  window.close();
  setTimeout(() => location.replace("/dashboard"), 300);
}
function showLogin() {
  $("#app").classList.add("hidden");
  $("#login").classList.remove("hidden");
  disposeCharts();
  const m = /^#authorize\/([A-Za-z-]+)$/.exec(location.hash);
  if (m) rememberAuthorize(m[1]);
  const pm = /^#paylink\/([A-Za-z0-9_-]{1,64})$/.exec(location.hash);
  if (pm) rememberPayLink(pm[1]);
  const code = rememberedAuthorize();
  $("#authorize-hint").classList.toggle("hidden", !code);
  $("#login").classList.toggle("for-authorize", !!code);
  $("#authorize-code").textContent = code || "";
  if (POPUP) document.title = t("login.title");   // the popup's title bar names the step, not the product
  showClerk();
}
async function boot() {
  S.acct = null; S.accounts = [];   // the first call names no account: one kept from before may be gone, or not this admin's
  try {
    const s = await api("/api/session");
    S.user = s.user; S.csrf = s.csrf; S.install = s.install && { unix: s.install, windows: s.install_windows, windowsFile: s.install_windows_file };
    S.tickets = s.tickets || { enabled: false };
    S.chatbots = s.chatbots || { enabled: false };
    if (s.settings) S.settings = { ...S.settings, ...s.settings };
    Object.assign(TIPS, isAdmin() ? ADMIN_TIPS : USER_TIPS);
    $("#cred-pill").hidden = !s.credential;
    if (s.credential) credentialPill(s.credential);
    utilPill(s.account || null);
    setAccounts(isAdmin() ? s.accounts : []);
    // The pill read the first account; the picker may have kept another.
    if (S.acct && S.acct !== s.accounts[0].account) refreshSession();
  } catch { showLogin(); return; }
  if (POPUP && S.user) { popupSignedIn(); return; }
  const pending = rememberedAuthorize();
  if (pending && !location.hash.startsWith("#authorize/")) history.replaceState(null, "", `#authorize/${pending}`);
  const link = rememberedPayLink();
  if (link && !pending && !location.hash.startsWith("#paylink/")) history.replaceState(null, "", `#paylink/${link}`);
  $("#login").classList.add("hidden");
  $("#app").classList.remove("hidden");
  showWho();
  if (isAdmin()) takePick();   // an admin previewing the home page has no price list to name it in
  route();
  render();
}
// "#models" opens a tab, "#user/3" a user's page. Returns whether the address named a page.
function route() {
  const h = location.hash.slice(1), m = /^user\/(\d+)$/.exec(h), a = /^authorize\/([A-Za-z-]+)$/.exec(h);
  if (m) { S.tab = "user"; S.userId = +m[1]; return true; }
  if (a) { S.tab = "authorize"; S.authCode = a[1]; return true; }
  if (/^chatbots\/(\d+|new)$/.test(h)) { S.tab = "chatbots"; return true; }   // renderChatbots reads the rest
  // An old /pricing link lands here as #pricing: a user's prices are on the overview; an admin's tab has the name.
  if (h === "pricing" && !isAdmin()) { S.tab = "overview"; S.toPrices = true; history.replaceState(null, "", "#overview"); return true; }
  const pm = /^payment\/(\d+)$/.exec(h);
  if (pm) { S.tab = "overview"; S.paymentId = +pm[1]; history.replaceState(null, "", "#overview"); return true; }
  const pl = /^paylink\/([A-Za-z0-9_-]{1,64})$/.exec(h);
  if (pl) { S.tab = "overview"; S.payLink = pl[1]; forgetPayLink(); history.replaceState(null, "", "#overview"); return true; }
  // #models, #activity, #errors and #audit were tabs of their own before they became Usage's and Logs' sub-tabs.
  const old = { models: ["usage", "models"], activity: ["usage", "activity"], errors: ["sessions", "errors"], audit: ["sessions", "events"] }[h];
  if (old) { [S.tab, S.sub[old[0]]] = old; history.replaceState(null, "", `#${old[0]}/${old[1]}`); return true; }
  const sm = /^([a-z]+)\/([a-z]+)$/.exec(h);   // a sub-tab: #referrals/history
  if (sm && VIEWS[sm[1]] && !VIEWS[sm[1]].hidden) { S.tab = sm[1]; S.sub[sm[1]] = sm[2]; return true; }
  if (VIEWS[h] && !VIEWS[h].hidden) { S.tab = h; return true; }
  return false;
}
async function login(path, body) {
  $("#login-error").textContent = "";
  try { const r = await api(path, { method: "POST", body }); S.csrf = r.csrf; await boot(); return true; }
  catch (e) { $("#login-error").textContent = e.message; return false; }
}
$("#form-admin").onsubmit = (e) => { e.preventDefault(); const f = new FormData(e.target); login("/api/login", { username: f.get("username"), password: f.get("password") }); };
$("#form-key").onsubmit = (e) => { e.preventDefault(); login("/api/login/key", { key: new FormData(e.target).get("key") }); };
// The admin's password form lives only at /admin, which nothing links to; everyone else signs in with Clerk or a key.
if (ADMIN_PAGE) {
  $("#form-admin").classList.remove("hidden");
  $("#form-key").classList.add("hidden");
  $("#login-hint span[data-i18n]").textContent = t("login.admin_hint");
  $("#login-hint .tip-i").remove();   // gateway keys are not how the admin signs in
}
$("#logout").onclick = async () => {
  await api("/api/logout", { method: "POST", body: {} }).catch(() => {});
  S.user = null;
  // Clerk loads only with the sign-in page, so a visit that came in on a cookie has to load it here to end its session,
  // or the sign-in page would trade that session in again.
  const clerk = await setupClerk();
  if (clerk?.session) await clerk.signOut().catch(() => {});
  showLogin();
};
$("#who").onclick = () => nameDialog();
// Signed in, "/" sends a user straight back here, so the button opens their own price list on the overview; an admin,
// who has none, previews the public page (the link's own href).
$("#pricing-btn").onclick = async (e) => {
  if (isAdmin()) return;
  e.preventDefault();
  S.tab = "overview"; S.toPrices = true;
  history.replaceState(null, "", "#overview");
  render();
};
$("#theme-toggle").onclick = () => {
  const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "light" : "dark";
  try { localStorage.setItem("cp-theme", document.documentElement.dataset.theme); } catch { /* ignore */ }
  render();
};
try { const t = localStorage.getItem("cp-theme"); if (t) document.documentElement.dataset.theme = t; } catch { /* ignore */ }
window.addEventListener("hashchange", () => { if (S.user && route()) render(); });
setInterval(() => { if (S.user && !document.hidden && !$("#dialog").open && ["overview", "users", "user", "orders"].includes(S.tab)) render(); }, 60000);
// The header's utilization pill and the Orders tab's count of new orders follow along on every tab.
setInterval(async () => {
  if (!S.user || document.hidden || !isAdmin()) return;
  try {
    const s = await refreshSession();
    if (!s) return;
    if (S.tickets?.enabled && s.tickets && s.tickets.orders_new !== S.tickets.orders_new) { S.tickets.orders_new = s.tickets.orders_new; renderTabs(); }
  }
  catch { /* the next tick tries again */ }
}, 60000);

boot();
