#!/usr/bin/env python3
"""test_storage_sku.py - toolkit v1.3: the per-SKU section of shipmonk_storage_daily.json (stdlib only).
  1. a rebuild without --storage-sku keeps the previous file's sku section byte-for-byte
  2. --storage-sku replaces it after validation
  3. a broken section (index out of range / shares not ~10000 / day without storage) is rejected, nothing written
  4. a previous file without the section builds exactly as toolkit v1.2 did
"""
import json, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
B = os.path.join(HERE, "build_shipmonk_billing.py")
ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("  ok  ", name)
    else: fail += 1; print("  FAIL", name, extra)
def run(args):
    return subprocess.run([sys.executable, B] + args, capture_output=True, text=True)
def dump(o, p): json.dump(o, open(p, "w", encoding="utf-8"), separators=(",", ":"), ensure_ascii=False)
tmp = tempfile.mkdtemp()
inv = {"source": "t", "schema": 1, "script_version": "1.0", "generated_at": "2026-01-01T00:00:00Z", "currency": "USD", "invoices": [], "daily": {}, "monthly": {}, "meta": {}}
st = {"source": "t", "schema": 1, "script_version": "1.0", "generated_at": "2026-01-01T00:00:00Z", "currency": "USD", "first_day": "2026-12-01", "last_day": "2026-12-02", "days": 2,
      "warehouses": ["Nevada 3", "Toronto"], "daily": {"2026-12-01": {"inv": 30.0, "tru": 31.0, "wh": {"Nevada 3": [21.0, 20.0], "Toronto": [10.0, 10.0]}}, "2026-12-02": {"inv": 30.5, "tru": 31.5, "wh": {"Nevada 3": [21.5, 20.5], "Toronto": [10.0, 10.0]}}}, "meta": {}}
sku = {"schema": 1, "first_day": "2026-12-01", "last_day": "2026-12-02", "skus": ["AP03", "CLMDNT-V1", "PKCTCV-L-BL"], "daily": {"2026-12-01": [2, 7000, 0, 2500, 1, 500], "2026-12-02": [2, 6990, 0, 2510, 1, 499]}}
blob = {"storage": {"chunks": [{"cols": ["STORAGE_DAY", "WAREHOUSE_NAME", "TRUE_STORAGE_USD_SUM", "STORAGE_CAPPING_SUM", "INVOICED_SUM", "WINNING_STRATEGY"], "rows": [["2026-12-03", "Nevada 3", 22, 25, 22, "True storage"], ["2026-12-03", "Toronto", 10, 9, 9, "Capped storage"]]}]}}
p_inv, p_st, p_st_sku, p_blob, p_sku = [os.path.join(tmp, n) for n in ("inv.json", "st.json", "st_sku.json", "blob.json", "sku.json")]
dump(inv, p_inv); dump(st, p_st); dump(dict(st, sku=sku), p_st_sku); dump(blob, p_blob)
base = ["--storage-blob", p_blob, "--inv-prev", p_inv, "--generated-at", "2026-12-12T00:00:00Z"]

o1 = os.path.join(tmp, "o1"); r = run(base + ["--storage-prev", p_st_sku, "--out-dir", o1])
d1 = json.load(open(os.path.join(o1, "shipmonk_storage_daily.json"))) if r.returncode == 0 else {}
check("1 rebuild runs", r.returncode == 0, r.stderr[-300:])
check("1 new storage day merged", d1.get("last_day") == "2026-12-03" and d1.get("days") == 3)
check("1 sku section kept unchanged", d1.get("sku") == sku)
check("1 sku is the last key", list(d1)[-1] == "sku" if d1 else False)
rep = open(os.path.join(o1, "report.txt"), encoding="utf-8").read() if os.path.exists(os.path.join(o1, "report.txt")) else r.stdout
check("1 report says the section was kept", "sku section kept" in (rep + r.stdout))

sku2 = {"schema": 1, "first_day": "2026-12-01", "last_day": "2026-12-03", "skus": ["AP03", "PKCTCV-L-BL"], "daily": {"2026-12-01": [1, 7400, 0, 2600], "2026-12-02": [1, 7400, 0, 2600], "2026-12-03": [1, 7350, 0, 2648]}}
dump(sku2, p_sku)
o2 = os.path.join(tmp, "o2"); r = run(base + ["--storage-prev", p_st_sku, "--storage-sku", p_sku, "--out-dir", o2])
d2 = json.load(open(os.path.join(o2, "shipmonk_storage_daily.json"))) if r.returncode == 0 else {}
check("2 --storage-sku accepted", r.returncode == 0, r.stderr[-300:])
check("2 section replaced", d2.get("sku") == sku2)
check("2 daily amounts same as without it", d2.get("daily") == d1.get("daily"))

for name, broken in (("index out of range", dict(sku2, daily={"2026-12-01": [5, 10000]})), ("shares not ~10000", dict(sku2, daily={"2026-12-01": [0, 5000, 1, 3000]})),
                     ("day without storage", dict(sku2, daily={"2026-11-01": [0, 10000]})), ("odd list", dict(sku2, daily={"2026-12-01": [0, 10000, 1]})),
                     ("repeated sku", dict(sku2, skus=["AP03", "AP03"])), ("zero share", dict(sku2, daily={"2026-12-01": [0, 10000, 1, 0]}))):
    dump(broken, p_sku); o3 = os.path.join(tmp, "o3_" + name.replace(" ", "_")); r = run(base + ["--storage-prev", p_st_sku, "--storage-sku", p_sku, "--out-dir", o3])
    check("3 rejected: " + name, r.returncode != 0 and "storage-sku rejected" in (r.stderr + r.stdout) and not os.path.exists(os.path.join(o3, "shipmonk_storage_daily.json")), (r.stdout + r.stderr)[-200:])

o4 = os.path.join(tmp, "o4"); r = run(base + ["--storage-prev", p_st, "--out-dir", o4])
d4 = json.load(open(os.path.join(o4, "shipmonk_storage_daily.json"))) if r.returncode == 0 else {}
check("4 no section in, no section out", r.returncode == 0 and "sku" not in d4)
check("4 same amounts as the run with the section", d4.get("daily") == d1.get("daily") and {k: v for k, v in d1.items() if k != "sku"} == d4)
print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
