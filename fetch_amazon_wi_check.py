#!/usr/bin/env python3
"""
Cattasaurus - one-off Wisconsin check (Form A-816, Dec 2026). Read-only against Amazon SP-API.

PART=inventory  Where FBA stock sat, by fulfillment center:
                - Inventory Ledger summary, aggregated by FC and month (Amazon keeps ~18 months)
                - Monthly storage fee reports (rows are per ASIN x fulfillment center) for older months
PART=orders     Amazon.com sales shipped to Wisconsin, from the All Orders report (by order date),
                by month - to compare with the figures our sales tax agent reported.

Writes aggregates only (no order ids, no customer data) to data/amazon_wi_check.json.
Credentials come from the same environment variables as fetch_amazon_pnl.py - never logged.
"""
import csv
import io
import json
import os
import sys
import time
import urllib.error
from datetime import datetime, timedelta, timezone

import fetch_amazon_pnl as base

SCRIPT_VERSION = "wi-check-1.0"
OUT = "data/amazon_wi_check.json"
PART = os.environ.get("PART", "inventory").strip().lower()
BUDGET_MIN = float(os.environ.get("TIME_BUDGET_MIN", "60"))
MAX_OUTSTANDING = int(os.environ.get("MAX_OUTSTANDING", "6"))
ORDERS_START = os.environ.get("ORDERS_START", "2023-01-01")
ORDERS_END = os.environ.get("ORDERS_END", "2026-12-14")          # inclusive, the agent's cut-off
STORAGE_FIRST = os.environ.get("STORAGE_FIRST", "2023-01")
STORAGE_LAST = os.environ.get("STORAGE_LAST", "2025-06")
LEDGER_MONTHS = int(os.environ.get("LEDGER_MONTHS", "17"))
WI_NAMES = {"WI", "WI.", "WIS", "WIS.", "WISC", "WISC.", "WISCONSIN"}

T0 = time.time()
DEADLINE = T0 + BUDGET_MIN * 60
LOG = []


def log(msg):
    line = f"[{int(time.time() - T0):5d}s] {msg}"
    LOG.append(line)
    print(line, flush=True)


class Token:
    def __init__(self):
        self.cid = os.environ["AMAZON_SP_API_CLIENT_ID"]
        self.sec = os.environ["AMAZON_SP_API_CLIENT_SECRET"]
        self.ref = os.environ["AMAZON_SP_API_REFRESH_TOKEN"]
        self.tok, self.ts = None, 0

    def get(self):
        if not self.tok or time.time() - self.ts > 40 * 60:
            self.tok = base.get_access_token(self.cid, self.sec, self.ref)
            self.ts = time.time()
        return self.tok


def num(v):
    try:
        return float((v or "").replace(",", "").strip() or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def month_add(mk, n):
    y, m = int(mk[:4]), int(mk[5:7])
    i = y * 12 + (m - 1) + n
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def month_start(mk):
    return datetime(int(mk[:4]), int(mk[5:7]), 1, tzinfo=timezone.utc)


def run_reports(token, jobs, handler):
    """jobs: [{label, type, start, end, options}] -> status per label. Creates with pacing, polls, downloads."""
    todo = list(jobs)
    pending = []
    status = {}
    next_create = 0.0
    while todo or pending:
        if time.time() > DEADLINE:
            for j in todo:
                status[j["label"]] = "not_run_time_budget"
            for j, rid, _ in pending:
                status[j["label"]] = "timeout_waiting"
            log(f"time budget reached: {len(todo)} not requested, {len(pending)} still processing")
            break
        if todo and len(pending) < MAX_OUTSTANDING and time.time() >= next_create:
            j = todo[0]
            body = {"reportType": j["type"], "marketplaceIds": base.MARKETPLACE_IDS,
                    "dataStartTime": base.iso(j["start"]), "dataEndTime": base.iso(j["end"])}
            if j.get("options"):
                body["reportOptions"] = j["options"]
            try:
                created = base.sp_api_post("/reports/2021-06-30/reports", token.get(), body, max_retries=2)
                rid = created.get("reportId")
                if rid:
                    pending.append((j, rid, time.time()))
                    todo.pop(0)
                    next_create = time.time() + 4
                else:
                    status[j["label"]] = "no_report_id"
                    todo.pop(0)
            except urllib.error.HTTPError as e:
                status[j["label"]] = f"create_http_{e.code}"
                log(f"{j['label']}: createReport HTTP {e.code}")
                todo.pop(0)
            except RuntimeError:
                todo.append(todo.pop(0))                # throttled: let the next report type try, come back to this one later
                next_create = time.time() + 61          # quota: 1 per minute once the burst is used
        for item in list(pending):
            j, rid, t_req = item
            try:
                st = base.sp_api_get(f"/reports/2021-06-30/reports/{rid}", token.get())
            except Exception as e:                      # noqa: BLE001 - keep going, try again next loop
                log(f"{j['label']}: status check failed ({type(e).__name__})")
                continue
            state = st.get("processingStatus")
            if state == "DONE":
                try:
                    text = base.download_report_document(token.get(), st["reportDocumentId"])
                    n = handler(j, text)
                    status[j["label"]] = f"done rows={n}"
                except Exception as e:                  # noqa: BLE001
                    status[j["label"]] = f"download_or_parse_failed {type(e).__name__}"
                    log(f"{j['label']}: {status[j['label']]}")
                pending.remove(item)
            elif state in ("CANCELLED", "FATAL"):
                status[j["label"]] = state.lower()
                pending.remove(item)
            elif time.time() - t_req > 20 * 60:
                status[j["label"]] = "timeout_20min"
                pending.remove(item)
        time.sleep(12)
    return status


def rows_of(text, dash=False):
    if not text or not text.strip():
        return [], []
    rd = csv.DictReader(io.StringIO(text), delimiter="\t")
    out = []
    for r in rd:
        if dash:
            out.append({(k or "").strip().lower(): (v or "").strip() for k, v in r.items()})
        else:
            out.append({(k or "").strip().lower().replace(" ", "_").replace("-", "_"): (v or "").strip() for k, v in r.items()})
    return out, (list(out[0].keys()) if out else [])


# ------------------------------------------------------------------ inventory by fulfillment center
def part_inventory(token):
    res = {"ledger": {"by_month_fc": {}, "columns": [], "status": {}},
           "storage": {"by_month_fc": {}, "columns": [], "status": {}}}

    def on_ledger(job, text):
        rows, cols = rows_of(text)
        if cols:
            res["ledger"]["columns"] = cols
        for r in rows:
            raw = r.get("date") or ""
            mk = None
            for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%Y", "%Y-%m"):
                try:
                    mk = datetime.strptime(raw[:10] if "d" in fmt else raw[:7], fmt).strftime("%Y-%m")
                    break
                except ValueError:
                    continue
            if not mk:
                mk = "unknown:" + raw[:10]
            fc = (r.get("location") or r.get("fulfillment_center") or "?").upper()
            d = res["ledger"]["by_month_fc"].setdefault(mk, {}).setdefault(
                fc, {"ending": 0, "receipts": 0, "customer_shipments": 0, "customer_returns": 0, "rows": 0, "country": r.get("country") or ""})
            d["ending"] += int(round(num(r.get("ending_warehouse_balance"))))
            d["receipts"] += int(round(num(r.get("receipts"))))
            d["customer_shipments"] += int(round(num(r.get("customer_shipments"))))
            d["customer_returns"] += int(round(num(r.get("customer_returns"))))
            d["rows"] += 1
        return len(rows)

    def on_storage(job, text):
        rows, cols = rows_of(text)
        if cols:
            res["storage"]["columns"] = cols
        for r in rows:
            mk = (r.get("month_of_charge") or job["label"].split()[-1])[:7]
            fc = (r.get("fulfillment_center") or "?").upper()
            d = res["storage"]["by_month_fc"].setdefault(mk, {}).setdefault(
                fc, {"avg_units": 0.0, "fee": 0.0, "rows": 0, "country": r.get("country_code") or ""})
            d["avg_units"] = round(d["avg_units"] + num(r.get("average_quantity_on_hand")), 2)
            d["fee"] = round(d["fee"] + num(r.get("estimated_monthly_storage_fee")), 2)
            d["rows"] += 1
        return len(rows)

    now = datetime.now(timezone.utc)
    cur = now.strftime("%Y-%m")
    first = month_add(cur, -LEDGER_MONTHS)
    jobs = []
    mk = first
    while mk <= cur:                                   # 6-month ledger chunks
        last = min(month_add(mk, 5), cur)
        end = min(month_start(month_add(last, 1)) - timedelta(seconds=1), now - timedelta(hours=1))
        jobs.append({"label": f"ledger {mk}..{last}", "type": "GET_LEDGER_SUMMARY_VIEW_DATA", "start": month_start(mk), "end": end,
                     "options": {"aggregateByLocation": "FC", "aggregatedByTimePeriod": "MONTHLY"}})
        mk = month_add(last, 1)
    res["ledger"]["status"] = run_reports(token, jobs, on_ledger)

    jobs = []
    mk = STORAGE_LAST
    while mk >= STORAGE_FIRST:                         # newest first
        end = month_start(month_add(mk, 1)) - timedelta(seconds=1)
        jobs.append({"label": f"storage {mk}", "type": "GET_FBA_STORAGE_FEE_CHARGES_DATA", "start": month_start(mk), "end": end})
        mk = month_add(mk, -1)
    res["storage"]["status"] = run_reports(token, jobs, on_storage)
    return res


# ------------------------------------------------------------------ orders shipped to Wisconsin
def part_orders(token):
    res = {"basis": "All Orders report by order date; day = purchase-date in America/Los_Angeles; cancelled lines excluded; "
                    "Non-Amazon (Multi-Channel Fulfillment) rows counted separately; amounts before tax",
           "range": [ORDERS_START, ORDERS_END], "wi_monthly": {}, "wi_mcf_monthly": {}, "all_monthly": {}, "wi_daily": {},
           "state_spellings_seen_for_wi": {}, "columns": [], "status": {}}
    seen_chunk = {}                                    # order id -> chunk label (an order is read from one chunk only)
    wi_orders, all_orders, mcf_orders = {}, {}, {}

    def bucket(d, mk):
        return d.setdefault(mk, {"orders": 0, "units": 0, "item_price": 0.0, "shipping_price": 0.0, "item_promo": 0.0,
                                 "ship_promo": 0.0, "gift_wrap": 0.0, "item_tax": 0.0, "shipping_tax": 0.0, "lines_without_price": 0})

    def on_orders(job, text):
        rows, cols = rows_of(text, dash=True)
        if cols:
            res["columns"] = cols
        for r in rows:
            oid = r.get("amazon-order-id") or ""
            if seen_chunk.setdefault(oid, job["label"]) != job["label"]:
                continue
            if (r.get("order-status") or "").lower() == "cancelled" or (r.get("item-status") or "").lower() == "cancelled":
                continue
            day = base.day_key(r.get("purchase-date") or "")
            if not day or len(day) != 10 or day < ORDERS_START or day > ORDERS_END:
                continue
            mk = day[:7]
            mcf = (r.get("sales-channel") or "").strip().lower() == "non-amazon"
            price = num(r.get("item-price"))
            vals = {"units": int(round(num(r.get("quantity")))), "item_price": price, "shipping_price": num(r.get("shipping-price")),
                    "item_promo": num(r.get("item-promotion-discount")), "ship_promo": num(r.get("ship-promotion-discount")),
                    "gift_wrap": num(r.get("gift-wrap-price")), "item_tax": num(r.get("item-tax")), "shipping_tax": num(r.get("shipping-tax"))}
            state = (r.get("ship-state") or "").strip().upper()
            country = (r.get("ship-country") or "").strip().upper()
            is_wi = state in WI_NAMES and country in ("US", "USA", "")
            targets = []
            if not mcf:
                targets.append((res["all_monthly"], all_orders))
                if is_wi:
                    targets.append((res["wi_monthly"], wi_orders))
            elif is_wi:
                targets.append((res["wi_mcf_monthly"], mcf_orders))
            for store, seen in targets:
                b = bucket(store, mk)
                for k, v in vals.items():
                    b[k] = round(b[k] + v, 2) if isinstance(v, float) else b[k] + v
                if not price:
                    b["lines_without_price"] += 1
                if oid not in seen:
                    seen[oid] = 1
                    b["orders"] += 1
            if is_wi:
                res["state_spellings_seen_for_wi"][state] = res["state_spellings_seen_for_wi"].get(state, 0) + 1
                if not mcf:
                    dd = res["wi_daily"].setdefault(day, [0, 0.0])
                    dd[0] += 1                           # lines
                    dd[1] = round(dd[1] + price + vals["shipping_price"] - abs(vals["item_promo"]) - abs(vals["ship_promo"]), 2)
        return len(rows)

    start = datetime.strptime(ORDERS_START, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    stop = min(datetime.strptime(ORDERS_END, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=2), datetime.now(timezone.utc) - timedelta(minutes=10))
    chunks = []
    c = start
    while c < stop:
        e = min(c + timedelta(days=30), stop)
        chunks.append({"label": f"orders {c.strftime('%Y-%m-%d')}", "type": "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL",
                       "start": c, "end": e - timedelta(seconds=1)})
        c = e
    chunks.reverse()                                   # newest first
    res["status"] = run_reports(token, chunks, on_orders)
    return res


def main():
    token = Token()
    out = {}
    if os.path.exists(OUT):
        try:
            out = json.load(open(OUT))
        except Exception:                               # noqa: BLE001
            out = {}
    out.setdefault("parts", {})
    err = None
    try:
        token.get()
        log(f"part={PART} budget={BUDGET_MIN}min")
        out["parts"][PART] = part_inventory(token) if PART == "inventory" else part_orders(token)
    except Exception as e:                              # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:300]}"
        log(f"FAILED {err}")
    out["script_version"] = SCRIPT_VERSION
    out["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out.setdefault("log", {})[PART] = LOG[-400:]
    out.setdefault("errors", {})[PART] = err
    os.makedirs("data", exist_ok=True)
    json.dump(out, open(OUT, "w"), indent=1, sort_keys=True)
    log(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
