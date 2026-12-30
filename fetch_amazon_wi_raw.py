#!/usr/bin/env python3
"""One-off: save the ORIGINAL Amazon report files needed for the Wisconsin questionnaire into ./wi_raw/.
The workflow encrypts that folder with a public key before committing, so no raw data is readable in the repo.
Read-only against SP-API. Reuses the pacing / polling of fetch_amazon_wi_check.py."""
import json, os, re
from datetime import datetime, timedelta, timezone
import fetch_amazon_wi_check as w

OUT = "wi_raw"
os.makedirs(OUT, exist_ok=True)
status = {}
WI = w.WI_NAMES


def save(name, text):
    with open(os.path.join(OUT, name), "w", encoding="utf-8", newline="") as f:
        f.write(text)


def slug(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s)


def keep_state_rows(text):
    """Header + rows whose state column(s) say Wisconsin. Returns (text, kept, total); whole text if no state column."""
    lines = text.splitlines()
    if not lines:
        return text, 0, 0
    head = [h.strip().lower() for h in lines[0].split("\t")]
    idx = [i for i, h in enumerate(head) if "state" in h and "status" not in h]
    if not idx:
        return text, len(lines) - 1, len(lines) - 1
    out = [lines[0]]
    for ln in lines[1:]:
        p = ln.split("\t")
        if any(i < len(p) and p[i].strip().upper() in WI for i in idx):
            out.append(ln)
    return "\n".join(out) + "\n", len(out) - 1, len(lines) - 1


def main():
    tok = w.Token(); tok.get()
    now = datetime.now(timezone.utc)
    cur = now.strftime("%Y-%m")
    # 1) Inventory Ledger, summary by fulfillment center, monthly - full original files
    jobs, mk = [], w.month_add(cur, -17)
    while mk <= cur:
        last = min(w.month_add(mk, 5), cur)
        end = min(w.month_start(w.month_add(last, 1)) - timedelta(seconds=1), now - timedelta(hours=1))
        jobs.append({"label": f"inventory_ledger_by_fulfillment_center_monthly_{mk}_to_{last}", "type": "GET_LEDGER_SUMMARY_VIEW_DATA", "start": w.month_start(mk), "end": end,
                     "options": {"aggregateByLocation": "FC", "aggregatedByTimePeriod": "MONTHLY"}})
        mk = w.month_add(last, 1)
    # 2) Monthly storage fee reports (rows per ASIN x fulfillment center) - full original files
    mk = "2025-11"
    while mk >= "2024-07":
        jobs.append({"label": f"monthly_storage_fees_{mk}", "type": "GET_FBA_STORAGE_FEE_CHARGES_DATA", "start": w.month_start(mk), "end": w.month_start(w.month_add(mk, 1)) - timedelta(seconds=1)})
        mk = w.month_add(mk, -1)

    def on_full(job, text):
        save(slug(job["label"]) + ".txt", text or "")
        return max(0, len((text or "").splitlines()) - 1)
    full_jobs = [j for j in jobs if not j['label'].endswith('2025-07_to_2025-12')]   # that chunk was already exported
    full_jobs = [j for j in full_jobs if j['type'] != 'GET_LEDGER_SUMMARY_VIEW_DATA'] + [j for j in full_jobs if j['type'] == 'GET_LEDGER_SUMMARY_VIEW_DATA']

    # 3) All Orders report: original rows (all columns) of orders shipped to Wisconsin
    header, rows, seen = [None], [], set()

    def on_orders(job, text):
        t, kept, total = keep_state_rows(text or "")
        ls = t.splitlines()
        if ls:
            header[0] = header[0] or ls[0]
            for ln in ls[1:]:
                if ln not in seen:
                    seen.add(ln); rows.append(ln)
        return f"{kept}_of_{total}"
    jobs, c = [], datetime(2024, 11, 25, tzinfo=timezone.utc)
    stop = now - timedelta(minutes=10)
    while c < stop:
        e = min(c + timedelta(days=30), stop)
        jobs.append({"label": f"all_orders_{c.strftime('%Y-%m-%d')}", "type": "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL", "start": c, "end": e - timedelta(seconds=1)})
        c = e
    status.update(w.run_reports(tok, jobs, on_orders))
    if header[0]:
        save("all_orders_shipped_to_wisconsin_2024-11-25_to_%s.txt" % now.strftime("%Y-%m-%d"), header[0] + "\n" + "\n".join(rows) + "\n")
    status["all_orders_wisconsin_rows"] = len(rows)

    # 4) Amazon sales tax (marketplace tax collection) report, if the app is allowed to read it
    def on_tax(job, text):
        t, kept, total = keep_state_rows(text or "")
        save(slug(job["label"]) + "_wisconsin_rows.txt", t)
        return f"{kept}_of_{total}"
    jobs = []
    for y in (2023, 2024):
        for q in range(4):
            s = datetime(y, 3 * q + 1, 1, tzinfo=timezone.utc)
            e = datetime(y + (q == 3), (3 * q + 4 - 1) % 12 + 1, 1, tzinfo=timezone.utc) - timedelta(seconds=1)
            jobs.append({"label": f"sales_tax_report_{y}Q{q + 1}", "type": "GET_FLAT_FILE_SALES_TAX_DATA", "start": s, "end": e})
    def on_any(job, text):
        return on_tax(job, text) if job['type'] == 'GET_FLAT_FILE_SALES_TAX_DATA' else on_full(job, text)
    status.update(w.run_reports(tok, full_jobs + jobs, on_any))

    info = {"generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": {k: str(v) for k, v in status.items()}, "files": sorted(os.listdir(OUT))}
    save("_status.json", json.dumps(info, indent=1))
    os.makedirs("data", exist_ok=True)
    json.dump(info, open("data/wi_raw_status.json", "w"), indent=1)
    print(json.dumps(info["status"], indent=1))


if __name__ == "__main__":
    main()
