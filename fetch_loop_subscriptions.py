#!/usr/bin/env python3
"""
Cattasaurus - Loop Subscriptions (Shopify subscription app) -> data/loop_subscriptions.json

Pulls real numbers via the Loop Admin API (https://developer.loopwork.co) AND the Shopify Admin API,
confirmed live against the real store (see claude/loop-subscriptions-integration.md in the Finance
project for the full research trail). NEVER simulated numbers - every field below traces to a real
API call.

What this computes, per calendar day (America/Los_Angeles, same standard as every other source -
see claude/pnl-timezone-standard.md):
  - new_subscriptions : count of subscription contracts whose createdAt falls on that day
                         (GET /subscription?createdAtStartEpoch=...&createdAtEndEpoch=... - Loop API)
  - new_subscribers   : of those, how many belong to a customer whose allSubscriptionsCount == 1
                         (GET /customer?email=...&pageSize=1 - Loop API - this is their first
                         subscription ever)
  - checkout_revenue  : sum of totalPriceUsd of each new subscription's CHECKOUT order
                         (GET /subscription/{id}/order/history, orderType == "CHECKOUT" - Loop API)
  - recurring_revenue_actual : REAL $ billed from renewal orders that day, across ALL active
                         subscriptions (not just new ones). v1.2+: Loop's Admin API has no global
                         "list all orders" endpoint (confirmed: GET /order -> 404), but every renewal
                         charge Loop processes creates a REAL Shopify order, always tagged
                         "Subscription Recurring Order" and created by the "Loop Subscriptions" app.
                         So this is computed from Shopify's own order feed (Shopify Admin GraphQL,
                         same client-credentials app already used for the main Shopify P&L sync),
                         filtered to that tag + app, summed by day. Confirmed matching Loop's own
                         Home dashboard "Recurring revenue" figure to the cent (2026-10-01: $508.20
                         both sides). If the Shopify fetch fails for any reason (missing creds,
                         network, etc.) this field is left untouched for that run rather than written
                         as a fabricated 0 - see `meta.shopify_recurring_revenue.status`.
  - mrr_estimate (separate top-level field, NOT per-day): a RUN-RATE estimate from each ACTIVE
                         subscription's own billing schedule (price / billing-cycle-length). Kept
                         alongside recurring_revenue_actual (not replaced by it) because it answers a
                         different question - "what's the current steady-state weekly/monthly rate"
                         vs. "what actually got billed in the selected period."

Env: LOOP_API_TOKEN (required, secret), REPORT_TIMEZONE (default America/Los_Angeles),
     OUTPUT_PATH (default data/loop_subscriptions.json), LOOKBACK_DAYS (default 63 - covers the
     dashboard's 7-period trailing history with buffer).

loop-1.4 - per-subscription cache (CACHE_PATH, default data/loop_subscriptions_cache.json)
  Up to 1.3 every run re-fetched the customer and the order history of EVERY subscription created in
  the window (2 API calls, about 1.4 s per subscription). The run time grew with the number of
  subscriptions until it passed the workflow's time limit (2026-11-25) and every run was cancelled
  with nothing saved. Now a subscription is fetched once and remembered as
    d = the day it was created
    n = 1 when it was the customer's first subscription (allSubscriptionsCount == 1), else 0. Frozen
        once the subscription is SETTLE_HOURS old: a second subscription bought later no longer takes
        the customer out of that day's new_subscribers (1.3 re-asked every run, so it did)
    p = 1 while n is still provisional and asked again next run: the subscription is younger than
        SETTLE_HOURS, or Loop gave no usable count (0 / customer not listed) and it is younger than
        PROVISIONAL_DAYS
    o = [day, amount] of its CHECKOUT order, null when the history has none
    v = the day the order history was last read
  A run only fetches: subscriptions that are not in the cache yet; the customer of entries marked p;
  the history of subscriptions younger than PROVISIONAL_DAYS that has no CHECKOUT order yet; and up to
  REVERIFY_PER_RUN stored histories older than REVERIFY_DAYS (a stored order is never replaced by
  "none found"; a different day or amount is, and is counted in meta.cache.changed).
  The cache file is in a PUBLIC repo: its keys are a hash of the subscription id and it holds no
  email, no name and no Loop or Shopify id - only the fields above.
  Time budget (LOOP_TIME_BUDGET_MIN, default 33): if it runs out before every subscription is
  resolved, the progress is saved to the cache, the data file is left as it was and the next run
  continues - a run can no longer lose its work to the workflow's time limit.
  Never published: a subscription list that came back cut short, or a run in which too many
  subscriptions could not be fetched. The run fails and the previous file stays.

loop-1.4.1 - the day the window starts in is no longer overwritten
  The window starts LOOKBACK_DAYS back from "now", in the middle of a day, so that day is only partly
  inside it. Up to 1.4 its partial figures replaced the full ones on every run, and each day was worn
  down to about zero while it left the window (found 2026-11-29: 56 of the 59 days older than the
  window held 0-2 subscriptions against ~15 a day inside it). That day now keeps what the file
  already has. Running once with a larger LOOKBACK_DAYS repairs the older days.
     SHOPIFY_SHOP / SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET (same secrets as the main Shopify P&L
     sync, read_orders/read_all_orders scope - reused here read-only for the recurring-revenue tag
     query; optional SHOPIFY_API_VERSION, default 2026-07). If absent, recurring_revenue_actual is
     simply left as-is (not fabricated).
"""
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE = "https://api.loopsubscriptions.com/admin/2026-04"
TOKEN = os.environ.get("LOOP_API_TOKEN", "").strip()
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "data/loop_subscriptions.json")
TZ_NAME = os.environ.get("REPORT_TIMEZONE", "America/Los_Angeles")
TZ = ZoneInfo(TZ_NAME)
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "63"))
SCRIPT_VERSION = "loop-1.4.1"
CACHE_PATH = os.environ.get("CACHE_PATH", "data/loop_subscriptions_cache.json")
CACHE_SCHEMA = 1
TIME_BUDGET_SEC = float(os.environ.get("LOOP_TIME_BUDGET_MIN", "33")) * 60.0
PROVISIONAL_DAYS = int(os.environ.get("PROVISIONAL_DAYS", "3"))
SETTLE_HOURS = float(os.environ.get("SETTLE_HOURS", "2"))
REVERIFY_DAYS = int(os.environ.get("REVERIFY_DAYS", "7"))
REVERIFY_PER_RUN = int(os.environ.get("REVERIFY_PER_RUN", "25"))
LAST_HTTP = {"status": None}   # status of the most recent Loop API answer (None = no HTTP answer at all)

INTERVAL_DAYS = {"DAY": 1, "WEEK": 7, "MONTH": 30.4368, "YEAR": 365.2422}

SHOPIFY_SHOP = os.environ.get("SHOPIFY_SHOP", "").strip().lower().replace("https://", "").rstrip("/")
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "").strip()
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "").strip()
SHOPIFY_API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-07").strip()
RECURRING_TAG = "Subscription Recurring Order"
RECURRING_APP = "Loop Subscriptions"


def log(msg):
    print(f"[loop_subscriptions] {msg}", flush=True)


def api_get(path, params=None, retries=4):
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    url = f"{BASE}{path}{qs}"
    req = urllib.request.Request(url, headers={"X-Loop-Token": TOKEN, "Accept": "application/json"})
    LAST_HTTP["status"] = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                LAST_HTTP["status"] = r.status
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            LAST_HTTP["status"] = e.code
            body = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and attempt < retries:
                wait = 2 ** attempt
                log(f"429 rate limited on {path}, retry {attempt}/{retries} after {wait}s")
                time.sleep(wait)
                continue
            log(f"HTTP {e.code} on {path}: {body[:300]}")
            return None
        except Exception as e:  # noqa: BLE001
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            log(f"request failed on {path}: {e}")
            return None
    return None


def list_all(path, params, item_key_candidates=("data",), page_size=100, rate_sleep=1.6, max_pages=200):
    """Cursor-paginate a Loop list endpoint. Returns (items, complete). complete is False when a page
    failed or the page cap was reached, so a cut-short list is never mistaken for the whole list."""
    out = []
    cursor = None
    for page in range(max_pages):
        p = dict(params)
        p["pageSize"] = page_size
        if cursor:
            p["afterCursor"] = cursor
        resp = api_get(path, p)
        if not resp or not resp.get("success", True):
            return out, False
        items = None
        for k in item_key_candidates:
            if isinstance(resp.get(k), list):
                items = resp[k]
                break
        if items is None:
            return out, False
        out.extend(items)
        page_info = resp.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("nextCursor"):
            return out, True
        cursor = page_info["nextCursor"]
        time.sleep(rate_sleep)
    return out, False


def day_key(iso_or_epoch, is_epoch=False):
    if is_epoch:
        dt = datetime.fromtimestamp(int(iso_or_epoch), tz=timezone.utc)
    else:
        s = (iso_or_epoch or "").replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ).date().isoformat()


def shopify_get_token():
    """Client-credentials grant - same Dev Dashboard app + secrets as fetch_shopify_pnl.py.
    Returns None (not an exception) on any failure so the caller can skip recurring_revenue_actual
    for this run rather than crash the whole Loop sync over an unrelated Shopify hiccup."""
    if not (SHOPIFY_SHOP and SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET):
        log("Shopify creds missing (SHOPIFY_SHOP/SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET) - "
            "recurring_revenue_actual will be left untouched this run")
        return None
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": SHOPIFY_CLIENT_ID,
        "client_secret": SHOPIFY_CLIENT_SECRET,
    }).encode()
    for attempt in range(1, 5):
        try:
            req = urllib.request.Request(
                f"https://{SHOPIFY_SHOP}/admin/oauth/access_token", data=body, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                tok = json.loads(r.read().decode()).get("access_token")
            if tok:
                return tok
            log("Shopify token endpoint returned no access_token")
            return None
        except Exception as e:  # noqa: BLE001
            log(f"Shopify token attempt {attempt}/4 failed: {e}")
            time.sleep(2 ** attempt)
    return None


SHOPIFY_RECURRING_QUERY = """
query($first: Int!, $after: String, $q: String!) {
  orders(first: $first, after: $after, sortKey: CREATED_AT, query: $q) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      createdAt
      tags
      app { name }
      totalPriceSet { shopMoney { amount } }
      subtotalPriceSet { shopMoney { amount } }
      totalDiscountsSet { shopMoney { amount } }
    }
  }
}
"""


def _shop_amount(node, key):
    try:
        return float(((node.get(key) or {}).get("shopMoney") or {}).get("amount"))
    except (TypeError, ValueError):
        return 0.0


def fetch_shopify_recurring_revenue(window_start_utc):
    """Sum real Shopify order totals per day for renewal charges Loop billed, by filtering the
    store's own order feed to tag:'Subscription Recurring Order' + app == 'Loop Subscriptions'.
    Returns {day_iso: amount} on success (possibly empty - a legitimate zero), or None if the fetch
    could not be completed at all (missing creds, auth failure, or a page that kept failing after
    retries) - callers must NOT treat None as zero."""
    token = shopify_get_token()
    if not token:
        return None
    url = f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    headers = {"Content-Type": "application/json", "Accept": "application/json", "X-Shopify-Access-Token": token}
    q_start = window_start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    q = f"tag:'{RECURRING_TAG}' AND created_at:>={q_start}"

    per_day = {}
    per_day_detail = {}   # loop-1.3: day -> {orders, net_sales, discounts} for the recurring vs one-time split
    after = None
    pages = 0
    orders_seen = 0
    orders_matched = 0
    orders_app_mismatch = 0
    while True:
        body = json.dumps({"query": SHOPIFY_RECURRING_QUERY,
                            "variables": {"first": 100, "after": after, "q": q}}).encode()
        data = None
        for attempt in range(1, 6):
            try:
                req = urllib.request.Request(url, data=body, method="POST", headers=headers)
                with urllib.request.urlopen(req, timeout=60) as r:
                    resp = json.loads(r.read().decode())
                errors = resp.get("errors") or []
                if errors:
                    codes = {(e.get("extensions") or {}).get("code") for e in errors}
                    if ("THROTTLED" in codes or "MAX_COST_EXCEEDED" in codes) and attempt < 5:
                        wait = min(20, 2 ** attempt)
                        log(f"Shopify throttled/cost-too-high on recurring-revenue page {pages + 1} - "
                            f"retry {attempt}/5 in {wait}s")
                        time.sleep(wait)
                        continue
                    log(f"Shopify GraphQL errors on recurring-revenue fetch: {errors}")
                    return None
                data = resp.get("data") or {}
                break
            except urllib.error.HTTPError as e:
                body_txt = e.read().decode("utf-8", errors="replace")
                log(f"Shopify HTTP {e.code} on recurring-revenue fetch: {body_txt[:300]}")
                if e.code in (401, 402, 403):
                    return None
                time.sleep(2 ** attempt)
            except Exception as e:  # noqa: BLE001
                log(f"Shopify request error on recurring-revenue fetch: {e}")
                time.sleep(2 ** attempt)
        if data is None:
            log(f"Shopify recurring-revenue fetch failed after retries on page {pages + 1} - "
                f"aborting (recurring_revenue_actual left untouched this run)")
            return None
        conn = data.get("orders") or {}
        nodes = conn.get("nodes") or []
        orders_seen += len(nodes)
        for o in nodes:
            app_name = (o.get("app") or {}).get("name")
            amt = ((o.get("totalPriceSet") or {}).get("shopMoney") or {}).get("amount")
            try:
                amt = float(amt)
            except (TypeError, ValueError):
                amt = None
            if amt is None:
                continue
            if app_name != RECURRING_APP:
                # tag present but not from Loop's own app - don't count it as Loop recurring revenue
                orders_app_mismatch += 1
                continue
            d = day_key(o.get("createdAt"))
            per_day[d] = round(per_day.get(d, 0.0) + amt, 2)
            det = per_day_detail.setdefault(d, {"orders": 0, "net_sales": 0.0, "discounts": 0.0})
            det["orders"] += 1
            det["net_sales"] += _shop_amount(o, "subtotalPriceSet")    # after discounts, before shipping / tax = the P&L's net sales basis
            det["discounts"] += _shop_amount(o, "totalDiscountsSet")
            orders_matched += 1
        pages += 1
        info = conn.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        after = info.get("endCursor")
        time.sleep(0.5)
    log(f"Shopify recurring revenue: {orders_seen} orders tagged '{RECURRING_TAG}', "
        f"{orders_matched} matched app='{RECURRING_APP}' ({orders_app_mismatch} tag-only mismatches "
        f"excluded), {pages} page(s), {len(per_day)} day(s) with activity")
    return {"per_day": per_day, "per_day_detail": per_day_detail, "orders_seen": orders_seen, "orders_matched": orders_matched,
            "orders_app_mismatch": orders_app_mismatch, "pages": pages}


def annotate(level, msg):
    """A GitHub Actions annotation (shown on the run page); the '::level::' must start the line."""
    print(f"::{level}::[loop_subscriptions] {msg}", flush=True)


def write_json_atomic(path, obj):
    """Write through a temp file, so a run that is killed never leaves a half-written file."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def sub_key(sub_id):
    """Cache key: a hash, so the public repo never lists Loop's own subscription ids."""
    return hashlib.sha256(f"loop-sub:{sub_id}".encode("utf-8")).hexdigest()[:16]


def parse_dt(iso):
    try:
        dt = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def clean_entry(v):
    """Keep only well-formed fields of a stored entry; anything else is fetched again."""
    e = {"d": v["d"]}
    if v.get("n") in (0, 1) and not isinstance(v.get("n"), bool):
        e["n"] = v["n"]
        if v.get("p") == 1:
            e["p"] = 1
    if "o" in v:
        o = v["o"]
        if o is None:
            e["o"] = None
        elif (isinstance(o, list) and len(o) == 2 and isinstance(o[0], str)
              and isinstance(o[1], (int, float)) and not isinstance(o[1], bool)):
            e["o"] = [o[0], float(o[1])]
    if isinstance(v.get("v"), str):
        e["v"] = v["v"]
    return e


def load_cache():
    """{key: {d, n, p, o, v}} from the earlier runs, or {} (cold start) when there is no usable cache."""
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            c = json.load(f)
    except FileNotFoundError:
        log(f"No cache at {CACHE_PATH} - cold start: every subscription in the window is fetched once")
        return {}
    except Exception as e:  # noqa: BLE001
        log(f"Cache unreadable ({e}) - cold start")
        return {}
    if (not isinstance(c, dict) or c.get("schema") != CACHE_SCHEMA or c.get("timezone") != TZ_NAME
            or not isinstance(c.get("subs"), dict)):
        log("Cache has another schema or timezone - cold start")
        return {}
    return {k: clean_entry(v) for k, v in c["subs"].items() if isinstance(v, dict) and isinstance(v.get("d"), str)}


def save_cache(subs):
    """Store the resolved fields only; rewrite the file only when something changed."""
    out = {"source": "loop_subscriptions_cache", "schema": CACHE_SCHEMA, "timezone": TZ_NAME,
           "note": ("Working memory of fetch_loop_subscriptions.py, one entry per subscription created in the "
                    "window: d = created day, n = 1 if it was the customer's first subscription (p = 1 while that is "
                    "still provisional), o = [day, amount] of its CHECKOUT order (null = none), v = day last read. Keys are hashes; "
                    "no email, name or id is stored. Safe to delete: the next run rebuilds it."),
           "subs": {k: subs[k] for k in sorted(subs) if "n" in subs[k] or "o" in subs[k]}}
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            if json.load(f) == out:
                return
    except Exception:  # noqa: BLE001
        pass
    write_json_atomic(CACHE_PATH, out)


def checkout_from_history(hist, created):
    """[day, amount] of the subscription's CHECKOUT order, or None when the history has none."""
    for o in (hist.get("data") or []):
        if isinstance(o, dict) and o.get("orderType") == "CHECKOUT":   # one checkout order per subscription
            try:
                amt = float(o.get("totalPriceUsd"))
            except (TypeError, ValueError):
                return None
            if not math.isfinite(amt):
                return None
            odate = o.get("shopifyProcessedAt") or o.get("shopifyCreatedAt") or o.get("billingDate") or created
            try:
                return [day_key(odate), amt]
            except Exception:  # noqa: BLE001
                return [day_key(created), amt]
    return None


def main():
    if not TOKEN:
        log("LOOP_API_TOKEN missing")
        sys.exit(2)

    t0 = time.monotonic()
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(days=LOOKBACK_DAYS)
    log(f"Window: created {window_start.isoformat()} -> {now.isoformat()} ({LOOKBACK_DAYS}d), timezone {TZ_NAME}")

    # 1) New subscriptions in the lookback window (any current status - still "was new" that day).
    new_subs, subs_complete = list_all(
        "/subscription",
        {"createdAtStartEpoch": int(window_start.timestamp()), "createdAtEndEpoch": int(now.timestamp())},
    )
    log(f"New subscriptions in window: {len(new_subs)}")
    if not subs_complete:
        annotate("error", "The subscription list came back cut short (a page failed) - nothing is written, "
                          "the previous file stays and the next run tries again")
        sys.exit(1)

    cache = load_cache()
    cold_start = not cache
    today = now.strftime("%Y-%m-%d")
    stats = {"hits": 0, "new_fetched": 0, "provisional_rechecked": 0, "reverified": 0, "changed": 0,
             "reverify_missing": 0, "history_call_failures": 0}

    def out_of_time():
        return time.monotonic() - t0 > TIME_BUDGET_SEC

    customer_cache = {}  # email -> count, for THIS RUN and in memory only (an email is never written or logged)
    customer_lookup_failures = 0

    def customer_count(email):
        """allSubscriptionsCount of the customer. None = the call failed (try again next run);
        -1 = Loop answered but has no such customer or no count."""
        nonlocal customer_lookup_failures
        if email in customer_cache:
            return customer_cache[email]
        # Use the confirmed-working LIST endpoint with the email filter, not a guessed
        # single-customer detail path (GET /order taught us Loop's Admin API doesn't always
        # have the detail endpoint you'd expect by analogy - verify, don't assume).
        resp = api_get("/customer", {"email": email, "pageSize": 1})
        answered = isinstance(resp, dict) or LAST_HTTP["status"] in (404, 410)
        time.sleep(0.4)
        count = None
        items = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), list) else None
        if items:
            count = items[0].get("allSubscriptionsCount")
        if count is None:
            customer_lookup_failures += 1
            log(f"customer lookup failed/empty (Loop answered: {answered}, resp keys: {list((resp or {}).keys())})")
            count = -1 if answered else None
        customer_cache[email] = count
        return count

    def fetch_checkout(sub):
        """(True, [day, amount] or None) when Loop answered, (False, None) when the call failed."""
        hist = api_get(f"/subscription/{sub.get('id')}/order/history")
        gone = LAST_HTTP["status"] in (404, 410)
        time.sleep(0.4)
        if isinstance(hist, dict) and hist.get("success", True):
            return True, checkout_from_history(hist, sub.get("createdAt"))
        if gone:
            return True, None
        stats["history_call_failures"] += 1
        return False, None

    window = []   # (subscription, cache key or None, created day)
    for sub in new_subs:
        created = sub.get("createdAt")
        if not created:
            continue
        sub_id = sub.get("id")
        window.append((sub, sub_key(sub_id) if sub_id is not None else None, day_key(created)))

    # 1a) Fetch only what the cache does not hold yet.
    budget_hit = False
    fetched = 0
    for sub, key, dkey in window:
        if key is None:
            continue
        e = cache.get(key)
        if e is None or e.get("d") != dkey:
            e = cache[key] = {"d": dkey}
        created_dt = parse_dt(sub.get("createdAt"))
        young = created_dt is not None and now - created_dt <= timedelta(days=PROVISIONAL_DAYS)
        settled = created_dt is None or now - created_dt >= timedelta(hours=SETTLE_HOURS)
        need_cust = "n" not in e or e.get("p") == 1
        need_hist = "o" not in e
        recheck = (not need_hist) and e["o"] is None and young   # the checkout order may not be listed yet
        first_time = "n" not in e or need_hist
        if not (need_cust or need_hist or recheck):
            stats["hits"] += 1
            continue
        if out_of_time():
            budget_hit = True
            break
        if need_cust:
            email = (sub.get("customer") or {}).get("email")
            cnt = customer_count(email) if email else -1
            if cnt is not None:   # None = the call failed: nothing is stored, it is asked again next run
                usable = isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 1
                e["n"] = 1 if cnt == 1 else 0
                if not email or (usable and settled) or (not usable and not young):
                    e.pop("p", None)   # final from here on
                else:
                    e["p"] = 1         # Loop's count may still be catching up - ask again next run
        if need_hist or recheck:
            ok, o = fetch_checkout(sub)
            if ok:
                e["o"] = o
                e["v"] = today
        stats["new_fetched" if first_time else "provisional_rechecked"] += 1
        fetched += 1
        if fetched % 20 == 0:
            log(f"...fetched {fetched} subscriptions ({stats['hits']} taken from the cache so far)")
        if fetched % 100 == 0:
            save_cache(cache)   # the progress survives even if the run is killed

    # 1b) With time left, read again a few of the oldest stored order histories (self-correction).
    if not budget_hit:
        due = {}
        for sub, key, dkey in window:
            e = cache.get(key) if key else None
            if e and "o" in e and e.get("v") != today:
                vdt = parse_dt(e.get("v"))
                if vdt is None or (now - vdt).days >= REVERIFY_DAYS:
                    due[key] = (e.get("v") or "", key, sub)
        for _, key, sub in sorted(due.values(), key=lambda t: t[:2])[:REVERIFY_PER_RUN]:
            if out_of_time():
                break
            ok, o = fetch_checkout(sub)
            if not ok:
                continue
            e = cache[key]
            if o is None and e["o"] is not None:
                stats["reverify_missing"] += 1   # keep the stored order: a found order is never replaced by "none"
            elif o != e["o"]:
                e["o"] = o
                stats["changed"] += 1
            e["v"] = today
            stats["reverified"] += 1

    # Forget subscriptions that left the window for good, then save the progress - in every case.
    keep_from = (window_start.astimezone(TZ).date() - timedelta(days=7)).isoformat()
    for k in [k for k, v in cache.items() if v.get("d", "") < keep_from]:
        del cache[k]
    save_cache(cache)

    unresolved = sum(1 for _, key, _ in window
                     if key and ("n" not in (cache.get(key) or {}) or "o" not in (cache.get(key) or {})))
    if budget_hit and unresolved:
        annotate("warning", f"Time budget ({TIME_BUDGET_SEC / 60:.0f} min) used up with {unresolved} of {len(window)} "
                            f"subscriptions still to fetch - the progress is saved in {CACHE_PATH}, {OUTPUT_PATH} "
                            f"is left as it was, and the next run continues from here")
        return
    unresolved_limit = max(5, len(window) // 50)
    if unresolved > unresolved_limit:
        annotate("error", f"{unresolved} of {len(window)} subscriptions could not be fetched (limit {unresolved_limit}) - "
                          f"the Loop API is failing. What was fetched is saved in {CACHE_PATH}; {OUTPUT_PATH} is left as it was")
        sys.exit(1)

    daily = {}

    def bucket(d):
        return daily.setdefault(d, {
            "new_subscriptions": 0, "new_subscribers": 0,
            "checkout_revenue": 0.0, "checkout_orders_found": 0,
            "recurring_revenue_actual": None,  # filled below from Shopify when available
            "recurring_orders": None, "recurring_net_sales": None, "recurring_discounts": None,   # loop-1.3, same source
        })

    for sub, key, dkey in window:
        b = bucket(dkey)
        b["new_subscriptions"] += 1
        if key is None:   # no id to cache under (not seen in practice): ask live, as before 1.4
            email = (sub.get("customer") or {}).get("email")
            if email and customer_count(email) == 1:
                b["new_subscribers"] += 1
            continue
        e = cache.get(key) or {}
        if e.get("n") == 1:
            b["new_subscribers"] += 1
        if e.get("o"):
            ob = bucket(e["o"][0])
            ob["checkout_revenue"] += e["o"][1]
            ob["checkout_orders_found"] += 1

    for d in daily:
        daily[d]["checkout_revenue"] = round(daily[d]["checkout_revenue"], 2)

    # 1b) Recurring revenue - REAL, from Shopify's own order feed (see module docstring).
    # loop-1.3: also the renewal ORDER COUNT and net sales per day (recurring_orders / recurring_net_sales /
    # recurring_discounts) so the dashboard can split Shopify orders into recurring vs one-time. Older days
    # kept from previous runs that lack the count are backfilled once (query window widened, max 400 days).
    prev_daily = {}
    if os.path.exists(OUTPUT_PATH):
        try:
            prev_daily = (json.load(open(OUTPUT_PATH, encoding="utf-8")) or {}).get("daily") or {}
        except Exception as e:  # noqa: BLE001
            log(f"previous file unreadable for the recurring backfill ({e})")
    win_first_day = window_start.astimezone(TZ).date()
    missing = sorted(d for d, r in prev_daily.items()
                     if isinstance(r, dict) and r.get("recurring_orders") is None and d < win_first_day.isoformat())
    recurring_start = window_start
    backfill_first_day = None
    if missing:
        try:
            first = max(datetime.strptime(missing[0], "%Y-%m-%d").date(), now.astimezone(TZ).date() - timedelta(days=400))
            backfill_first_day = first
            recurring_start = datetime(first.year, first.month, first.day, tzinfo=TZ).astimezone(timezone.utc)
            log(f"Recurring order counts missing on {len(missing)} older day(s) - backfilling from {first.isoformat()}")
        except ValueError:
            backfill_first_day = None
    recurring_backfill = {}   # older days (outside the window): only the recurring fields are refreshed
    shopify_result = fetch_shopify_recurring_revenue(recurring_start)
    if shopify_result is not None:
        per_day = shopify_result["per_day"]
        detail = shopify_result["per_day_detail"]

        def recurring_fields(dkey):
            det = detail.get(dkey) or {}
            return {"recurring_revenue_actual": round(per_day.get(dkey, 0.0), 2),
                    "recurring_orders": int(det.get("orders") or 0),
                    "recurring_net_sales": round(det.get("net_sales") or 0.0, 2),
                    "recurring_discounts": round(det.get("discounts") or 0.0, 2)}

        d = win_first_day
        end_d = now.astimezone(TZ).date()
        while d <= end_d:
            bucket(d.isoformat()).update(recurring_fields(d.isoformat()))
            d += timedelta(days=1)
        if backfill_first_day:
            d = backfill_first_day
            while d < win_first_day:
                if d.isoformat() in prev_daily:
                    recurring_backfill[d.isoformat()] = recurring_fields(d.isoformat())
                d += timedelta(days=1)
        shopify_meta = {
            "status": "ok",
            "orders_seen": shopify_result["orders_seen"],
            "orders_matched": shopify_result["orders_matched"],
            "orders_app_mismatch": shopify_result["orders_app_mismatch"],
            "backfilled_days": len(recurring_backfill),
        }
    else:
        shopify_meta = {"status": "skipped", "note": "recurring_revenue_actual left untouched this run (see log)"}

    # 2) MRR run-rate estimate from every currently-ACTIVE subscription's billing schedule.
    active_subs, active_complete = list_all("/subscription", {"status": "ACTIVE"})
    log(f"Active subscriptions: {len(active_subs)}" + ("" if active_complete else " (CUT SHORT - a page failed)"))
    weekly_run_rate = 0.0
    skipped_billing = 0
    for sub in active_subs:
        price = (sub.get("totalLineItemDiscountedPrice") or 0) + (sub.get("deliveryPrice") or 0)
        bp = sub.get("billingPolicy") or {}
        interval = bp.get("interval")
        count = bp.get("intervalCount") or 1
        days = INTERVAL_DAYS.get(interval)
        if not days or not price:
            skipped_billing += 1
            continue
        cycle_days = days * count
        if cycle_days <= 0:
            skipped_billing += 1
            continue
        weekly_run_rate += price * (7.0 / cycle_days)

    mrr_estimate = {
        "as_of": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "active_subscriptions": len(active_subs),
        "weekly_run_rate": round(weekly_run_rate, 2),
        "monthly_run_rate": round(weekly_run_rate * (30.4368 / 7.0), 2),
        "skipped_no_billing_info": skipped_billing,
        "note": ("ƯỚC TÍNH run-rate từ lịch billing của các subscription đang ACTIVE (giá mỗi chu kỳ ÷ số ngày chu kỳ) - "
                 "KHÔNG phải doanh thu tái diễn thực tế đã charge trong kỳ. Xem recurring_revenue_actual theo ngày để "
                 "có số thật đã charge (từ Shopify order feed, xem meta.shopify_recurring_revenue)."),
    }

    prev = {}
    if os.path.exists(OUTPUT_PATH):
        try:
            prev = json.load(open(OUTPUT_PATH, encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log(f"previous file unreadable ({e}) - starting fresh")
    # The day the window starts in is only partly inside it: keep the full figures the file already has.
    edge_day = window_start.astimezone(TZ).date().isoformat()
    edge_prev = (prev.get("daily") or {}).get(edge_day)
    edge_kept = isinstance(edge_prev, dict) and edge_day in daily
    if edge_kept:
        daily[edge_day] = dict(edge_prev)
    mrr_status = "ok"
    if not active_complete:   # never publish a run-rate computed from a cut-short list
        if isinstance(prev.get("mrr_estimate"), dict):
            mrr_estimate = prev["mrr_estimate"]
            mrr_status = "kept_previous"
        else:
            mrr_status = "incomplete"
    merged_daily = dict(prev.get("daily") or {})
    merged_daily.update(daily)  # window days get refreshed; older history outside the window is kept
    for d, row in daily.items():   # loop-1.3: a run whose Shopify fetch failed keeps the recurring figures already stored
        old_row = (prev.get("daily") or {}).get(d)
        if isinstance(old_row, dict):
            for k in ("recurring_revenue_actual", "recurring_orders", "recurring_net_sales", "recurring_discounts"):
                if row.get(k) is None and old_row.get(k) is not None:
                    row[k] = old_row[k]
    for d, fields in recurring_backfill.items():   # loop-1.3: one-time backfill of the recurring order counts
        if d not in daily and isinstance(merged_daily.get(d), dict):
            merged_daily[d] = dict(merged_daily[d], **fields)

    days_sorted = sorted(merged_daily)
    out = {
        "source": "loop_subscriptions",
        "schema": 1,
        "script_version": SCRIPT_VERSION,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "timezone": TZ_NAME,
        "daily": {d: merged_daily[d] for d in days_sorted},
        "mrr_estimate": mrr_estimate,
        "coverage": {"first_day": days_sorted[0], "last_day": days_sorted[-1], "days": len(days_sorted)} if days_sorted else {},
        "meta": {
            "note": ("New subscriptions / New subscribers / Checkout revenue: SỐ THẬT từ Loop Admin API (subscription + "
                     "customer + order/history), theo ngày America/Los_Angeles. recurring_revenue_actual: SỐ THẬT từ "
                     "Shopify order feed (đơn tag 'Subscription Recurring Order' + app 'Loop Subscriptions'), khớp "
                     "đúng số Loop tự hiển thị trên Home dashboard (\"Recurring revenue\") tới từng cent - xem "
                     "meta.shopify_recurring_revenue. mrr_estimate.weekly_run_rate/monthly_run_rate là ƯỚC TÍNH "
                     "run-rate riêng (xem field đó), không phải số kỳ thực tế."),
            "limitation": ("Loop Admin API không có GET /order (danh sách order toàn store) - xác nhận 404 ngày "
                           "2026-10-01. Chỉ có GET /subscription/{id}/order/history (theo từng subscription, dùng cho "
                           "checkout_revenue). recurring_revenue_actual KHÔNG đi qua Loop API nữa - lấy thẳng từ "
                           "Shopify order feed bằng cách lọc tag + app (xem docstring đầu file), rẻ và chính xác hơn "
                           "quét order/history của từng subscription active."),
            "window_days": LOOKBACK_DAYS,
            "new_subscriptions_in_window": len(new_subs),
            "customers_looked_up": len(customer_cache),
            "customer_lookup_failures": customer_lookup_failures,
            "mrr_status": mrr_status,
            "edge_day_kept": edge_day if edge_kept else None,
            "cache": dict(stats, entries=len(cache), cold_start=cold_start, unresolved=unresolved,
                          run_seconds=int(time.monotonic() - t0)),
            "shopify_recurring_revenue": shopify_meta,
        },
    }
    os.makedirs(os.path.dirname(OUTPUT_PATH) or ".", exist_ok=True)
    write_json_atomic(OUTPUT_PATH, out)
    log(f"Wrote {OUTPUT_PATH}: {len(days_sorted)} days, {len(new_subs)} new subs in window, "
        f"{len(active_subs)} active subs, weekly run-rate ${mrr_estimate['weekly_run_rate']}, "
        f"shopify_recurring_revenue status={shopify_meta['status']}; cache: {stats['hits']} from cache, "
        f"{stats['new_fetched']} new, {stats['provisional_rechecked']} provisional asked again, "
        f"{stats['reverified']} re-verified ({stats['changed']} changed), {unresolved} unresolved, "
        f"{int(time.monotonic() - t0)}s")


if __name__ == "__main__":
    main()
