#!/usr/bin/env python3
"""
Cattasaurus - data audit (layer 1 of the P&L checker) -> data/data_audit.json

Runs every hour in GitHub Actions on the repo's own checkout. It does NOT fetch business data and
holds no secrets: it only reads the files the sync scripts already wrote (data/*.json), asks the
GitHub API how the sync workflows themselves are doing, and writes one small file the dashboard
shows on the P&L page ("is what I am looking at right?").

Every check gives one of: ok / info / warn / fail / skip
  fail = a P&L number is wrong or a source is dead          -> red on the dashboard
  warn = a number may be off, or a source is late / at risk -> amber
  info = known and accepted (an estimate, a manual input, a warning already triaged)
  skip = the check could not be made this run (never counted as ok)

Groups: A freshness of every source - B problems the sync scripts report themselves -
        C cross-checks between independent sources - D health of the sync workflows (results and
        run time against the workflow's time limit) - E estimates and manual inputs in use.

Adding a check after an incident is the way this file is meant to grow: every bug found in the
P&L gets a check here that would have caught it (see HISTORY at the bottom).

usage: python tools/data_audit.py [--data data] [--site site/public] [--workflows .github/workflows]
                                  [--out data/data_audit.json] [--now ISO] [--runs runs.json]
Env (GitHub Actions): GITHUB_TOKEN + GITHUB_REPOSITORY -> group D asks the API; without them, or
without --runs, group D is "skip". stdlib only.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.request
from zoneinfo import ZoneInfo

VERSION = "audit-1.7"
LA = ZoneInfo("America/Los_Angeles")
AMAZON_STORE = "Cattasaurus - Amazon USA"

# file -> (max age in minutes, workflow that writes it, vi label, en label, P&L lines it feeds)
FRESH = {
    "shopify_pnl.json": (120, "shopify_pnl.yml", "Shopify", "Shopify", "Doanh thu, phí, hoàn tiền Shopify"),
    "amazon_pnl.json": (120, "amazon_pnl.yml", "Amazon", "Amazon", "Doanh thu và phí Amazon"),
    "meta_ads.json": (120, "meta_ads.yml", "Meta Ads", "Meta Ads", "Quảng cáo Meta"),
    "google_ads.json": (120, "google_ads.yml", "Google Ads", "Google Ads", "Quảng cáo Google"),
    "tiktok_ads.json": (120, "tiktok_ads.yml", "TikTok Ads", "TikTok Ads", "Quảng cáo TikTok"),
    "shipmonk.json": (120, "shipmonk.yml", "ShipMonk (theo đơn)", "ShipMonk (per order)", "Cước, pick & pack, hộp"),
    "paypal.json": (120, "paypal.yml", "PayPal", "PayPal", "Phí PayPal"),
    "walmart.json": (120, "walmart.yml", "Walmart", "Walmart", "Doanh thu và phí Walmart"),
    "tiktok_shop.json": (120, "tiktok_shop.yml", "TikTok Shop", "TikTok Shop", "Doanh thu và phí TikTok Shop"),
    "amazon_ads.json": (180, "sellerboard_ads.yml", "Amazon Ads (Sellerboard)", "Amazon Ads (Sellerboard)", "Quảng cáo Amazon"),
    "amazon_storage.json": (180, "amazon_storage.yml", "Kho FBA", "FBA storage", "Lưu kho FBA"),
    "klaviyo.json": (180, "klaviyo.yml", "Klaviyo", "Klaviyo", "Email (không vào P&L)"),
    "loop_subscriptions.json": (300, "loop_subscriptions.yml", "Loop (subscription)", "Loop (subscriptions)", "Khối subscription"),
    "shopify_promos.json": (480, "shopify_marketing.yml", "Shopify khuyến mãi", "Shopify promos", "Khối khuyến mãi"),
    "shopify_ltv.json": (480, "shopify_marketing.yml", "Shopify LTV", "Shopify LTV", "Khối giá trị khách hàng"),
    "meta_creatives.json": (480, "meta_ads.yml", "Meta creatives", "Meta creatives", "Khối creative"),
    "amazon_sns.json": (600, "amazon_sns.yml", "Amazon Subscribe & Save", "Amazon Subscribe & Save", "Khối S&S"),
    "slash_pnl.json": (1800, "slash.yml", "Slash (thẻ, chuyển khoản)", "Slash (card, transfers)", "G&A theo giao dịch"),
    "cogs_lots.json": (1800, "notion_lots.yml", "Lô giá vốn (Notion)", "Cost lots (Notion)", "Giá vốn FIFO"),
}
# daily series that must have a row for every day, with the field that must not be empty yesterday
SERIES = {"shopify_pnl.json": "orders", "amazon_pnl.json": "ordered_orders", "meta_ads.json": "spend",
          "google_ads.json": "spend", "shipmonk.json": "orders"}
# warnings the sync scripts print every run and that were looked at and accepted: (file, regex, why)
ACCEPTED = [
    ("amazon_pnl.json", r"^unmapped service fee type \(kept in service_fees\)", "số tiền vẫn nằm trong dòng phí dịch vụ Amazon"),
    ("amazon_storage.json", r"units_without_volume", "tháng hiện tại chưa có thể tích từ Amazon, dùng ước tính"),
    ("klaviyo.json", r"^several 'Placed Order' metrics", "đã chọn đúng metric của Shopify"),
    ("paypal.json", r"^transactions in currencies other than USD were summed as-is", "vài giao dịch CAD cộng như USD - lệch nhỏ"),
    ("shipmonk.json", r"orders had no cost estimate from ShipMonk yet", "được kiểm riêng ở E.shipmonk_cost_missing"),
    ("shipmonk.json", r"orders came back with no order_type", "tính như đơn D2C"),
    ("shipmonk.json", r"orders had no packaging line in the API", "hộp được suy ra từ các đơn có ghi hộp"),
    ("shipmonk.json", r"^charges stated in CAD", "đổi sang USD theo tỷ giá cố định"),
    ("shopify_pnl.json", r"orders carry the __snowball attribute but no", "Snowball từ chối / không theo dõi các đơn này"),
    ("shopify_pnl.json", r"orders not attributed by Shopify yet", "bình thường với đơn mới nhất"),
    ("shopify_pnl.json", r"^no rate known for Snowball program", "chương trình chưa có mức hoa hồng - đang tính 0"),
    ("shopify_pnl.json", r"^rate for Snowball program .* inferred from its name", "mức hoa hồng suy ra từ tên chương trình"),
]


def _meta_purchases_read(o):
    """fetch_meta_ads.py warns "no purchase action type" as soon as ONE day's actions hold no purchase. The first hour
    of every new day does that (clicks, no order yet), so the warning came up every night at 00:00 Los Angeles.
    Harmless when the last completed days that spent real money all carry purchases; a completed day with spend and
    no purchase keeps it a warning (that is the case the script means: Meta renamed the purchase action)."""
    daily = o.get("daily") if isinstance(o.get("daily"), dict) else {}
    done = sorted(daily)[:-1][-7:]                        # completed days = all but the newest one
    real = [d for d in done if isinstance(daily[d], dict) and (daily[d].get("spend") or 0) >= 500]
    return len(real) >= 3 and all((daily[d].get("purchases") or 0) > 0 for d in real)


# audit-1.3: warnings the data itself can clear - (file, regex, test(file content) -> True when harmless, why)
ACCEPTED_IF = [
    ("meta_ads.json", r"^no purchase action type found in actions", _meta_purchases_read,
     "chỉ ngày mới nhất (đang chạy) chưa có đơn; các ngày đã xong đều có purchases"),
]
AUTH_RE = re.compile(r"\b(401|403)\b|unauthor|expired|invalid[_ ]?(token|grant)|access[_ ]?denied|forbidden|revoked", re.I)
SKIP_WORKFLOWS = {"tick.yml", "applovin.yml"}   # the ticker runs ~6 h by design; AppLovin is switched off (TICK_SKIP)
ORDER = {"fail": 0, "warn": 1, "skip": 2, "info": 3, "ok": 4}


def ts(s):
    if not isinstance(s, str):
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def money(x):
    return "$" + f"{x:,.0f}".replace(",", ".")


class Audit:
    def __init__(self, data_dir, site_dir, now):
        self.data_dir, self.site_dir, self.now = data_dir, site_dir, now
        self.la = now.astimezone(LA)
        self.today = self.la.date()
        self.yday = self.today - dt.timedelta(days=1)
        self.checks, self._files, self.heal = [], {}, []

    def load(self, name, site=False):
        key = ("site/" if site else "") + name
        if key not in self._files:
            try:
                with open(os.path.join(self.site_dir if site else self.data_dir, name), encoding="utf-8") as f:
                    o = json.load(f)
                self._files[key] = o if isinstance(o, dict) else None
            except Exception:  # noqa: BLE001
                self._files[key] = None
        return self._files[key]

    def add(self, cid, status, vi, en, detail_vi="", detail_en="", affects=""):
        self.checks.append({"id": cid, "group": cid.split(".")[0], "status": status, "title": {"vi": vi, "en": en},
                            "detail": {"vi": detail_vi, "en": detail_en or detail_vi}, "affects": affects})

    def complete_days(self, n):
        """the last n complete Los Angeles days, oldest first"""
        return [(self.yday - dt.timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]

    # ------------------------------------------------------------------ A. freshness
    def check_freshness(self):
        for name, (lim, wf, vi, en, lines) in FRESH.items():
            o = self.load(name)
            cid = "A.fresh." + name[:-5]
            if o is None:
                self.add(cid, "fail", f"{vi}: không đọc được file", f"{en}: file unreadable", affects=lines)
                continue
            m = o.get("meta") if isinstance(o.get("meta"), dict) else {}
            t = ts(o.get("generated_at")) or ts(m.get("generated_at"))
            if t is None:
                self.add(cid, "warn", f"{vi}: file không ghi giờ cập nhật", f"{en}: no generated_at", affects=lines)
                continue
            age = (self.now - t).total_seconds() / 60
            when = t.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%d/%m %H:%M")
            if age <= lim:
                self.add(cid, "ok", f"{vi}: mới ({age:.0f} phút)", f"{en}: fresh ({age:.0f} min)", f"cập nhật {when} VN", f"updated {when} VN", lines)
                continue
            status = "fail" if age > max(360, 3 * lim) else "warn"
            h = age / 60
            self.add(cid, status, f"{vi}: trễ {h:.1f} giờ (giới hạn {lim / 60:.1f} giờ)", f"{en}: {h:.1f} h old (limit {lim / 60:.1f} h)",
                     f"cập nhật lần cuối {when} VN", f"last updated {when} VN", lines)
            self.heal.append(wf)

    # ------------------------------------------------------------------ B. what the scripts report
    def check_self_reported(self):
        for name in sorted(os.listdir(self.data_dir)):
            if not name.endswith(".json") or name in ("data_audit.json", "applovin.json"):
                continue
            o = self.load(name)
            if o is None:
                continue
            m = o.get("meta") if isinstance(o.get("meta"), dict) else {}
            msgs = []
            for src in (o, m):
                for k in ("warnings", "api_errors", "errors", "error", "last_error"):
                    v = src.get(k)
                    if isinstance(v, list):
                        msgs += [str(x) for x in v]
                    elif isinstance(v, dict):
                        msgs += [f"{kk}: {vv}" for kk, vv in v.items()]
                    elif v:
                        msgs.append(str(v))
            if not msgs:
                continue
            auth = [x for x in msgs if AUTH_RE.search(x)]
            new = [x for x in msgs if x not in auth
                   and not any(f == name and re.search(rx, x) for f, rx, _ in ACCEPTED)
                   and not any(f == name and re.search(rx, x) and test(o) for f, rx, test, _ in ACCEPTED_IF)]
            cid = "B.warnings." + name[:-5]
            if auth:
                self.add(cid, "fail", f"{name}: script báo lỗi quyền / token", f"{name}: the script reports an auth problem",
                         auth[0][:200], auth[0][:200])
            elif new:
                self.add(cid, "warn", f"{name}: {len(new)} cảnh báo mới của script chưa ai xem",
                         f"{name}: {len(new)} new script warning(s) nobody has looked at", " | ".join(x[:160] for x in new[:3]))
            else:
                self.add(cid, "info", f"{name}: {len(msgs)} cảnh báo đã biết", f"{name}: {len(msgs)} known warning(s)",
                         "đã xem và chấp nhận (danh sách ACCEPTED trong tools/data_audit.py)", "triaged (ACCEPTED list in tools/data_audit.py)")
        a = self.load("amazon_pnl.json") or {}
        ful = (a.get("meta") or {}).get("fulfilment")
        lines = "Phí FBA ước tính, cước ShipMonk đơn Amazon"
        if not isinstance(ful, dict):
            self.add("B.amazon_fulfilment", "fail", "Amazon: file không ghi cách giao hàng (FBA / tự ship) của từng dòng đơn",
                     "Amazon: the file does not record how each order line is fulfilled (FBA / merchant)",
                     "fetch_amazon_pnl.py cũ hơn 2.9.1: đơn tự ship bị ước phí FBA (lỗi 29/11/2026)",
                     "fetch_amazon_pnl.py older than 2.9.1: merchant-fulfilled lines get an FBA fee estimate (bug of 2026-11-29)", lines)
        elif ful.get("unknown_units"):
            self.add("B.amazon_fulfilment", "fail", f"Amazon: {ful['unknown_units']} sp có cách giao hàng script không nhận ra",
                     f"Amazon: {ful['unknown_units']} units with a fulfilment value the script does not recognise",
                     f"giá trị gặp: {json.dumps(ful.get('raw_values'), ensure_ascii=False)[:200]} - đang coi là FBA",
                     f"values seen: {json.dumps(ful.get('raw_values'))[:200]} - treated as FBA", lines)
        else:
            self.add("B.amazon_fulfilment", "ok", "Amazon: mọi dòng đơn đều rõ FBA hay tự ship",
                     "Amazon: every order line is known to be FBA or merchant-fulfilled",
                     f"FBA {ful.get('afn_units')} sp · tự ship {ful.get('mfn_units')} sp", f"FBA {ful.get('afn_units')} units · merchant {ful.get('mfn_units')} units", lines)
        # audit-1.2: money per SKU from each order line (sync 2.10). The Product filter of the P&L reads it; without
        # it the filter spreads Amazon's fees by revenue share (the Water Fountain case of 2026-12-01).
        det = (a.get("meta") or {}).get("sku_detail")
        lines2 = "P&L khi lọc theo sản phẩm (Amazon): phí FBA, referral, khuyến mãi, hoàn tiền"
        if not isinstance(det, dict):
            self.add("B.amazon_sku_detail", "fail", "Amazon: file không có số theo từng dòng đơn của SKU",
                     "Amazon: the file carries no per-SKU order-line figures",
                     "fetch_amazon_pnl.py cũ hơn 2.10: khi lọc theo sản phẩm, phí Amazon bị chia theo tỷ trọng doanh thu (lỗi 01/12/2026)",
                     "fetch_amazon_pnl.py older than 2.10: with a Product filter Amazon's fees are spread by revenue share (2026-12-01)", lines2)
        elif not det.get("published"):
            self.add("B.amazon_sku_detail", "warn", "Amazon: lượt này không ghi số theo SKU vì báo cáo đơn hàng chưa lấy đủ",
                     "Amazon: this run published no per-SKU figures because the orders report was incomplete",
                     "các ngày trong cửa sổ đang chia phí theo tỷ trọng doanh thu cho tới lượt chạy đủ",
                     "the days of the window fall back to the revenue share until a complete run", lines2)
        else:
            gaps = {k: v for k, v in (det.get("max_gap") or {}).items() if isinstance(v, (int, float)) and v > 1.0}
            if gaps:
                self.add("B.amazon_sku_detail", "warn", "Amazon: số theo SKU cộng lại không khớp tổng ngày",
                         "Amazon: the per-SKU figures do not add up to the day totals",
                         "lệch lớn nhất trong một ngày theo từng khoản: " + ", ".join(f"{k} {money(v)}" for k, v in sorted(gaps.items())),
                         "largest gap on one day per key: " + ", ".join(f"{k} {money(v)}" for k, v in sorted(gaps.items())), lines2)
            else:
                self.add("B.amazon_sku_detail", "ok", "Amazon: số theo từng dòng đơn của SKU khớp tổng ngày",
                         "Amazon: the per-SKU order-line figures add up to the day totals",
                         f"{det.get('days_this_run')} ngày trong lượt này", f"{det.get('days_this_run')} days this run", lines2)
        # audit-1.7 (2026-12-12): what Amazon charges to run a Deal, a Coupon or Vine is marketing (US GAAP, ASC 720); sync 2.11
        # keeps it apart (promo_fees_deal / _coupon / _vine, memo parts of service_fees) and the P&L books it in Marketing.
        # A file without the fields leaves those fees in OpEx (service fees); before 2.11 Coupon / Deal payments were not read at all.
        ad = a.get("daily") if isinstance(a.get("daily"), dict) else {}
        psince = ((a.get("meta") or {}).get("schema_info") or {}).get("promo_fees_since")
        pf = ("promo_fees_deal", "promo_fees_coupon", "promo_fees_vine")
        lines5 = "Marketing (phí Deal / Coupon / Vine của Amazon), phí dịch vụ Amazon (OpEx)"
        if not psince:
            self.add("B.amazon_promo_fees", "fail", "Amazon: file không tách phí Deal / Coupon / Vine",
                     "Amazon: the file does not keep Deal / Coupon / Vine fees apart",
                     "fetch_amazon_pnl.py cũ hơn 2.11: các phí này nằm trong phí dịch vụ (OpEx) thay vì Marketing; tiền Coupon / Deal trả qua sự kiện riêng không được đọc",
                     "fetch_amazon_pnl.py older than 2.11: these fees sit in service fees (OpEx) instead of Marketing; Coupon / Deal payments are not read", lines5)
        else:
            want = [d for d in sorted(ad) if d >= str(psince)[:10]]
            miss = [d for d in want if not isinstance(ad.get(d), dict) or any(f not in ad[d] for f in pf)]
            tot = sum(sum(ad[d].get(f) or 0 for f in pf) for d in want if isinstance(ad.get(d), dict))
            if miss:
                self.add("B.amazon_promo_fees", "warn", f"Amazon: {len(miss)} ngày chưa tách phí Deal / Coupon / Vine",
                         f"Amazon: {len(miss)} day(s) without Deal / Coupon / Vine fees kept apart",
                         f"từ {psince}: {', '.join(miss[:5])}{' …' if len(miss) > 5 else ''} - các ngày này phí vẫn nằm trong phí dịch vụ (OpEx) tới khi đọc lại",
                         f"since {psince}: {', '.join(miss[:5])}{' …' if len(miss) > 5 else ''} - on those days the fees stay in service fees (OpEx) until read again", lines5)
            else:
                self.add("B.amazon_promo_fees", "ok", "Amazon: phí Deal / Coupon / Vine tách riêng, ghi vào Marketing",
                         "Amazon: Deal / Coupon / Vine fees kept apart and booked in Marketing",
                         f"từ {psince}: {money(-tot)} trên {len(want)} ngày", f"since {psince}: {money(-tot)} over {len(want)} days", lines5)
        # audit-1.4: three figures the P&L did not book until the accountant's review of 2026-12-07 - tips, the units of
        # cancelled lines (Shopify sync 2.3) and the sale amounts chargebacks took back (payouts sync 1.2).
        s = self.load("shopify_pnl.json") or {}
        sd = s.get("daily") if isinstance(s.get("daily"), dict) else {}
        si = ((s.get("meta") or {}).get("schema_info") or {})
        recent = sorted(sd)[-8:-1]
        gaps = [d for d in recent if not isinstance(sd.get(d), dict) or "tips" not in sd[d] or "sku_units_void" not in sd[d]]
        lines3 = "Doanh thu Shopify (tip), giá vốn sản phẩm (dòng đơn đã huỷ)"
        if not si.get("tips_since") or not si.get("units_void_since"):
            self.add("B.shopify_tips_void", "fail", "Shopify: file không ghi tip và số món không giao (đơn huỷ, dòng bị gỡ)",
                     "Shopify: the file records neither tips nor the units that never ship",
                     "fetch_shopify_pnl.py cũ hơn 2.3: tip không vào doanh thu, dòng đơn đã huỷ vẫn bị tính giá vốn (kế toán chỉ ra 07/12/2026)",
                     "fetch_shopify_pnl.py older than 2.3: tips are not revenue, cancelled lines still take product cost (accountant, 2026-12-07)", lines3)
        elif gaps:
            self.add("B.shopify_tips_void", "warn", f"Shopify: {len(gaps)} ngày gần đây thiếu tip / số món không giao",
                     f"Shopify: {len(gaps)} recent day(s) lack tips / units that never ship", ", ".join(gaps), ", ".join(gaps), lines3)
        else:
            self.add("B.shopify_tips_void", "ok", "Shopify: có tip và số món không giao theo ngày",
                     "Shopify: tips and units that never ship are recorded per day", f"từ {si.get('tips_since')}", f"since {si.get('tips_since')}", lines3)
        p = self.load("shopify_payouts.json") or {}
        pdl = p.get("daily") if isinstance(p.get("daily"), dict) else {}
        precent = sorted(pdl)[-8:-1]
        pgaps = [d for d in precent if not isinstance(pdl.get(d), dict) or "disputes" not in pdl[d]]
        lines4 = "Doanh thu Shopify (chargeback)"
        if not precent or len(pgaps) == len(precent):
            self.add("B.payout_disputes", "fail", "Shopify Payments: file không ghi số tiền chargeback theo ngày",
                     "Shopify Payments: the file has no chargeback amounts per day",
                     "fetch_shopify_payouts.py cũ hơn 1.2: tiền bán bị thu hồi khi khách tranh chấp không được trừ khỏi doanh thu (kế toán chỉ ra 07/12/2026)",
                     "fetch_shopify_payouts.py older than 1.2: sale amounts taken back on disputes are not deducted from revenue (accountant, 2026-12-07)", lines4)
        elif pgaps:
            self.add("B.payout_disputes", "warn", f"Shopify Payments: {len(pgaps)} ngày gần đây thiếu số chargeback",
                     f"Shopify Payments: {len(pgaps)} recent day(s) lack chargeback amounts", ", ".join(pgaps), ", ".join(pgaps), lines4)
        else:
            self.add("B.payout_disputes", "ok", "Shopify Payments: có số tiền chargeback theo ngày",
                     "Shopify Payments: chargeback amounts are recorded per day", "", "", lines4)
        lp = self.load("loop_subscriptions.json") or {}
        lm = lp.get("meta") or {}
        cache = lm.get("cache")
        if isinstance(cache, dict):
            bad = []
            if cache.get("unresolved"):
                bad.append(f"{cache['unresolved']} subscription chưa lấy được")
            if lm.get("mrr_status") not in (None, "ok"):
                bad.append(f"run-rate: {lm.get('mrr_status')}")
            if (lm.get("shopify_recurring_revenue") or {}).get("status") != "ok":
                bad.append("doanh thu tái diễn từ Shopify bị bỏ qua lượt này")
            secs = cache.get("run_seconds")
            self.add("B.loop", "warn" if bad else "ok", "Loop: " + ("; ".join(bad) if bad else "lấy đủ mọi subscription"),
                     "Loop: " + ("; ".join(bad) if bad else "every subscription resolved"),
                     f"lượt chạy {secs} giây, {cache.get('hits')} lấy từ bộ đệm", f"run took {secs}s, {cache.get('hits')} from cache", "Khối subscription")

    # ------------------------------------------------------------------ C. cross-checks between sources
    def check_cross(self):
        a = (self.load("amazon_pnl.json") or {}).get("daily") or {}
        ads = (self.load("amazon_ads.json") or {}).get("daily") or {}
        sm = (self.load("shipmonk.json") or {}).get("daily") or {}

        # C1 Amazon sales (SP-API orders) against Sellerboard's own sales figure, day by day
        # The last 4 days get a wider margin: Amazon drops cancelled orders from a day right away while Sellerboard's
        # daily export catches up a day or more later (27-28/11/2026: 0.3-0.8% apart, then equal to the cent).
        rows, worst, tot_a, tot_b = [], None, 0.0, 0.0
        days14 = self.complete_days(14)
        for d in days14:
            x, y = (a.get(d) or {}).get("ordered_sales"), (ads.get(d) or {}).get("amazon_sales_day")
            if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or not y:
                continue
            diff = x - y
            ok_at, warn_at = ((max(500, 0.02 * y), max(1500, 0.05 * y)) if d in days14[-4:] else (max(100, 0.0075 * y), max(500, 0.03 * y)))
            lvl = 0 if abs(diff) <= ok_at else (1 if abs(diff) <= warn_at else 2)
            rows.append((d, diff, lvl))
            tot_a, tot_b = tot_a + x, tot_b + y
            if worst is None or abs(diff) > abs(worst[1]):
                worst = (d, diff, lvl)
        lines = "Doanh thu Amazon"
        if len(rows) < 7:
            self.add("C.amazon_sales_vs_sellerboard", "skip", "Doanh thu Amazon vs Sellerboard: chưa đủ ngày để so",
                     "Amazon sales vs Sellerboard: not enough days to compare",
                     f"chỉ {len(rows)}/14 ngày có số Sellerboard", f"only {len(rows)}/14 days have a Sellerboard figure", lines)
        else:
            lvl = max(r[2] for r in rows)
            pct = abs(tot_a - tot_b) / tot_b * 100 if tot_b else 0
            if pct > 2:
                lvl = 2
            elif pct > 0.5:
                lvl = max(lvl, 1)
            self.add("C.amazon_sales_vs_sellerboard", ("ok", "warn", "fail")[lvl],
                     f"Doanh thu Amazon khớp Sellerboard ({len(rows)} ngày, lệch {pct:.2f}%)" if lvl == 0
                     else f"Doanh thu Amazon lệch Sellerboard {pct:.2f}% ({len(rows)} ngày)",
                     f"Amazon sales match Sellerboard ({len(rows)} days, {pct:.2f}% apart)" if lvl == 0
                     else f"Amazon sales differ from Sellerboard by {pct:.2f}% ({len(rows)} days)",
                     f"ngày lệch nhiều nhất {worst[0]}: {worst[1]:+,.2f} USD", f"largest day {worst[0]}: {worst[1]:+,.2f} USD", lines)

        # C2 merchant-fulfilled Amazon units against what ShipMonk shipped for the Amazon store
        rows, missing_field = [], 0
        for d in self.complete_days(10):
            r = a.get(d) or {}
            if "ordered_units_mfn" not in r:
                missing_field += 1
                continue
            x = r.get("ordered_units_mfn") or 0
            y = (((sm.get(d) or {}).get("by_store") or {}).get(AMAZON_STORE) or {}).get("units") or 0
            diff = x - y
            big = max(x, y)
            lvl = 0 if abs(diff) <= max(3, 0.03 * big) else (1 if abs(diff) <= max(10, 0.10 * big) else 2)
            rows.append((d, x, y, lvl))
        lines = "Phí FBA ước tính, cước ShipMonk đơn Amazon"
        if not rows:
            self.add("C.amazon_fbm_vs_shipmonk", "fail" if missing_field else "skip",
                     "Đơn Amazon tự ship: file Amazon không có số sp tự ship theo ngày",
                     "Merchant-fulfilled Amazon units: the Amazon file has no daily count",
                     "thiếu trường ordered_units_mfn (fetch_amazon_pnl.py < 2.9.1)", "field ordered_units_mfn missing (fetch_amazon_pnl.py < 2.9.1)", lines)
        else:
            lvl = max(r[3] for r in rows)
            off = [r for r in rows if r[3]]
            sx, sy = sum(r[1] for r in rows), sum(r[2] for r in rows)
            self.add("C.amazon_fbm_vs_shipmonk", ("ok", "warn", "fail")[lvl],
                     f"Đơn Amazon tự ship khớp ShipMonk ({sx} vs {sy} sp, {len(rows)} ngày)" if lvl == 0
                     else f"Đơn Amazon tự ship lệch ShipMonk ở {len(off)} ngày",
                     f"Merchant-fulfilled Amazon units match ShipMonk ({sx} vs {sy}, {len(rows)} days)" if lvl == 0
                     else f"Merchant-fulfilled Amazon units differ from ShipMonk on {len(off)} day(s)",
                     "; ".join(f"{r[0]}: Amazon {r[1]} / ShipMonk {r[2]}" for r in (off or rows[-3:])),
                     "; ".join(f"{r[0]}: Amazon {r[1]} / ShipMonk {r[2]}" for r in (off or rows[-3:])), lines)

        # C3 ShipMonk: the per-store split must add up to the day
        bad = []
        for d in self.complete_days(14):
            r = sm.get(d)
            if not isinstance(r, dict) or not isinstance(r.get("by_store"), dict):
                continue
            bs = r["by_store"].values()
            if abs(sum(v.get("total_cost", 0) for v in bs) - (r.get("total_cost") or 0)) > 0.05 or sum(v.get("units", 0) for v in bs) != (r.get("units") or 0):
                bad.append(d)
        self.add("C.shipmonk_store_split", "fail" if bad else "ok",
                 "ShipMonk: chi phí theo store không cộng đủ thành tổng ngày" if bad else "ShipMonk: chi phí theo store cộng đúng tổng ngày",
                 "ShipMonk: the per-store split does not add up to the day" if bad else "ShipMonk: per-store split adds up to the day",
                 ", ".join(bad[:5]), ", ".join(bad[:5]), "Cước, pick & pack theo kênh")

        # C4 every daily series has a row for every day, and yesterday is not empty
        days = self.complete_days(35)
        for name, field in SERIES.items():
            daily = (self.load(name) or {}).get("daily")
            if not isinstance(daily, dict):
                continue
            holes = [d for d in days if d not in daily]
            y = (daily.get(self.yday.isoformat()) or {}).get(field)
            empty_y = self.la.hour >= 6 and not y
            label = FRESH[name][2]
            cid = "C.days." + name[:-5]
            if holes or empty_y:
                self.add(cid, "fail", f"{label}: thiếu ngày trong chuỗi dữ liệu", f"{FRESH[name][3]}: days missing from the series",
                         (f"thiếu {len(holes)} ngày ({', '.join(holes[:4])})" if holes else "") + (f" hôm qua {field} = {y}" if empty_y else ""),
                         (f"{len(holes)} day(s) missing ({', '.join(holes[:4])})" if holes else "") + (f" yesterday {field} = {y}" if empty_y else ""), FRESH[name][4])
            else:
                self.add(cid, "ok", f"{label}: đủ 35 ngày gần nhất", f"{FRESH[name][3]}: last 35 days all present", affects=FRESH[name][4])

    # ------------------------------------------------------------------ D. the sync workflows themselves
    def check_workflows(self, wf_dir, runs_by_file):
        if runs_by_file is None:
            self.add("D.workflows", "skip", "Không hỏi được GitHub về các workflow lượt này", "Could not ask GitHub about the workflows this run")
            return
        slow, broken, n_ok = [], [], 0
        for fn in sorted(os.listdir(wf_dir)) if os.path.isdir(wf_dir) else []:
            if not fn.endswith((".yml", ".yaml")) or fn in SKIP_WORKFLOWS:
                continue
            with open(os.path.join(wf_dir, fn), encoding="utf-8") as f:
                src = f.read()
            if "schedule:" not in src and fn not in {v[1] for v in FRESH.values()}:
                continue   # one-off / manual workflows
            m = re.search(r"^\s*timeout-minutes:\s*(\d+)", src, re.M)
            limit = int(m.group(1)) if m else 360
            runs = [r for r in (runs_by_file.get(fn) or []) if r.get("status") == "completed"]
            real = []
            for r in runs:
                a, b = ts(r.get("run_started_at")), ts(r.get("updated_at"))
                mins = (b - a).total_seconds() / 60 if a and b else None
                if r.get("conclusion") == "cancelled" and (mins is None or mins < 2):
                    continue   # a queued run replaced by a newer one - not a real run
                real.append((r.get("conclusion"), mins))
            if not real:
                continue
            streak = 0
            for c, _ in real:
                if c == "success":
                    break
                streak += 1
            longest = max((mm for c, mm in real[:6] if mm is not None), default=0)
            ratio = longest / limit if limit else 0
            if streak >= 3:
                broken.append((fn, streak, real[0][0]))
            elif ratio >= 0.8 or any(c in ("cancelled", "timed_out") and mm is not None and mm >= 0.95 * limit for c, mm in real[:6]):
                slow.append((fn, longest, limit))
            else:
                n_ok += 1
        if broken:
            self.add("D.workflows_failing", "fail", f"{len(broken)} workflow hỏng liên tiếp ≥ 3 lần", f"{len(broken)} workflow(s) failed 3+ times in a row",
                     "; ".join(f"{f}: {n} lần ({c})" for f, n, c in broken), "; ".join(f"{f}: {n} runs ({c})" for f, n, c in broken))
            self.heal += [f for f, _, _ in broken]
        else:
            self.add("D.workflows_failing", "ok", f"Không workflow nào hỏng liên tiếp ({n_ok + len(slow)} workflow)", f"No workflow is failing repeatedly ({n_ok + len(slow)} workflows)")
        if slow:
            self.add("D.workflows_near_limit", "warn", f"{len(slow)} workflow chạy sát giới hạn thời gian", f"{len(slow)} workflow(s) run close to their time limit",
                     "; ".join(f"{f}: {mm:.0f}/{lim} phút" for f, mm, lim in slow) + " - sẽ bị huỷ khi vượt (lỗi Loop 25/11/2026)",
                     "; ".join(f"{f}: {mm:.0f}/{lim} min" for f, mm, lim in slow) + " - gets cancelled once it passes (Loop bug of 2026-11-25)")
        else:
            self.add("D.workflows_near_limit", "ok", "Không workflow nào chạy sát giới hạn thời gian", "No workflow runs close to its time limit")

    # ------------------------------------------------------------------ E. estimates and manual inputs in use
    def check_estimates(self):
        a = (self.load("amazon_pnl.json") or {}).get("daily") or {}
        units = sum((a.get(d) or {}).get("ordered_units_pending_fees") or 0 for d in self.complete_days(30))
        est = sum(abs((a.get(d) or {}).get(k) or 0) for d in self.complete_days(30) for k in ("ordered_fba_fulfillment_fees_pending", "ordered_referral_fees_pending"))
        old = [d for d in a if d < (self.today - dt.timedelta(days=30)).isoformat() and (a[d].get("ordered_units_pending_fees") or 0) > 0]
        self.add("E.amazon_pending_fees", "warn" if old else "info",
                 f"Phí Amazon: {money(est)} của {units} sp còn là ước tính (Amazon chưa ghi phí)",
                 f"Amazon fees: {money(est)} on {units} units are still estimates (not posted by Amazon yet)",
                 (f"{len(old)} ngày cũ hơn 30 ngày vẫn chưa có phí thật: {', '.join(sorted(old)[:4])}" if old else "tự thay bằng số thật khi Amazon ghi phí (7-14 ngày)"),
                 (f"{len(old)} day(s) older than 30 days still have no real fees: {', '.join(sorted(old)[:4])}" if old else "replaced by real fees when Amazon posts them (7-14 days)"),
                 "Phí sàn và phí FBA Amazon")
        sm = (self.load("shipmonk.json") or {}).get("daily") or {}
        days = self.complete_days(14)
        miss = sum((sm.get(d) or {}).get("cost_missing_orders") or 0 for d in days)
        orders = sum((sm.get(d) or {}).get("orders") or 0 for d in days)
        cost = sum((sm.get(d) or {}).get("total_cost") or 0 for d in days)
        per = cost / (orders - miss) if orders - miss > 0 else 0
        gap = miss * per
        unshipped = sum((sm.get(d) or {}).get("orders_unshipped") or 0 for d in days)
        self.add("E.shipmonk_cost_missing", "warn" if gap > 0.03 * cost and gap > 1000 else "info",
                 f"ShipMonk: {miss} đơn chưa có chi phí (đang tính $0, thiếu khoảng {money(gap)})",
                 f"ShipMonk: {miss} orders have no cost yet (counted as $0, about {money(gap)} missing)",
                 f"14 ngày: {orders} đơn, {unshipped} đơn chưa giao đang dùng ước tính của ShipMonk",
                 f"14 days: {orders} orders, {unshipped} not shipped yet and on ShipMonk's estimate", "Cước, pick & pack")
        dsp = self.load("amazon_dsp.json") or {}
        last = (dsp.get("coverage") or {}).get("last_day")
        gap_d = (self.today - dt.date.fromisoformat(last)).days if last else 99
        self.add("E.dsp", "fail" if gap_d > 5 else ("warn" if gap_d > 3 else "info" if gap_d > 1 else "ok"),
                 f"Amazon DSP: số thật tới {last}, {max(gap_d - 1, 0)} ngày sau đó là ước tính" if gap_d > 1 else f"Amazon DSP: số thật tới {last}",
                 f"Amazon DSP: real figures to {last}, {max(gap_d - 1, 0)} later day(s) estimated" if gap_d > 1 else f"Amazon DSP: real figures to {last}",
                 "cần đăng nhập Xnurta trên máy để đọc số mới" if gap_d > 3 else "", "needs the Xnurta login on the computer to read new figures" if gap_d > 3 else "", "Quảng cáo Amazon DSP")
        ads = self.load("amazon_ads.json") or {}
        yrow = (ads.get("daily") or {}).get(self.yday.isoformat())
        if self.la.hour >= 15:
            final = bool(yrow) and yrow.get("spend_src") == "sellerboard_automation"
            self.add("E.amazon_ads_yesterday", "ok" if final else "warn",
                     "Amazon Ads hôm qua: số chốt từ Sellerboard" if final else "Amazon Ads hôm qua: chưa có số chốt từ export Sellerboard",
                     "Amazon Ads yesterday: final figure from Sellerboard" if final else "Amazon Ads yesterday: no final figure from the Sellerboard export yet",
                     affects="Quảng cáo Amazon")
        # audit-1.5 (2026-12-12): two hand-fed sources went stale and nobody was told - October and November ran on
        # September's Vietnam payroll / office / other costs until the owner noticed, and the ShipMonk invoice file
        # stopped at 14/11 while the 15-30/11 invoice ($260k) had been issued for ten days.
        ox = (self.load("opex_monthly.json") or {}).get("months")
        if isinstance(ox, dict) and ox:
            late = []
            y, m = self.today.year, self.today.month
            for _ in range(3):                                   # the three months before the current one
                y, m = (y - 1, 12) if m == 1 else (y, m - 1)
                end = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
                r = ox.get(f"{y:04d}-{m:02d}")
                have = isinstance(r, dict) and (r.get("salary_vn") is not None or r.get("salary") is not None) and r.get("office") is not None
                if not have:
                    late.append((f"{m:02d}/{y}", (self.today - end).days))
            worst = max((d for _, d in late), default=0)
            names = ", ".join(n for n, _ in sorted(late, key=lambda x: -x[1]))
            if late:
                self.add("E.opex_vn_actual", "warn" if worst > 15 else "info",
                         f"G&A Việt Nam tháng {names}: vẫn là số tạm tính (lấy bằng tháng đã chốt gần nhất)",
                         f"Vietnam G&A for {names}: still an estimate (the last closed month carried forward)",
                         "lương, BHXH, văn phòng, chi phí khác: nhập từ BCTC tháng của kế toán (sheet %CHIPHI-P&L, dòng 5.x) vào data/opex_monthly.json"
                         + (f" - tháng cũ nhất đã hết {worst} ngày" if worst > 15 else " - BCTC thường có trước ngày 10"),
                         "payroll, social insurance, office, other: enter them from the accountant's monthly statements (sheet %CHIPHI-P&L, lines 5.x) into data/opex_monthly.json"
                         + (f" - the oldest month ended {worst} days ago" if worst > 15 else " - the statements usually arrive by the 10th"),
                         "G&A: lương VN, văn phòng, khác")
            else:
                self.add("E.opex_vn_actual", "ok", "G&A Việt Nam: 3 tháng gần nhất đã có số thật", "Vietnam G&A: the last 3 months have actual figures",
                         affects="G&A: lương VN, văn phòng, khác")
        inv_last = ((self.load("shipmonk_invoices.json", site=True) or {}).get("meta") or {}).get("last_day")
        if inv_last:
            # billing periods end on the 14th and on the last day of the month; the invoice is issued 2-3 days later,
            # so a healthy file is never more than about 20 days behind
            gap_i = (self.today - dt.date.fromisoformat(inv_last)).days
            self.add("E.shipmonk_invoices", "fail" if gap_i > 40 else ("warn" if gap_i > 21 else "ok"),
                     f"Hoá đơn ShipMonk: có tới {inv_last}" + (f", đã {gap_i} ngày - thiếu ít nhất một kỳ đã đóng" if gap_i > 21 else ""),
                     f"ShipMonk invoices: in to {inv_last}" + (f", {gap_i} days ago - at least one closed period is missing" if gap_i > 21 else ""),
                     "kỳ thiếu đang dùng cước theo từng đơn từ API và lưu kho ước tính; cần đăng nhập app.shipmonk.com trên máy để kéo hoá đơn (tools/shipmonk_billing/RUNBOOK.md)" if gap_i > 21 else "",
                     "the missing period runs on per-order postage from the API and modelled storage; needs the app.shipmonk.com login on the computer to pull the invoice (tools/shipmonk_billing/RUNBOOK.md)" if gap_i > 21 else "",
                     "Cước ShipMonk, lưu kho, receiving, trả hàng")
        # audit-1.6 (2026-12-12): the Product filter of the P&L reads Amazon ad cost per product (amazon_ads.json -> products,
        # refreshed by the computer tasks with the same-day spend, script A) and ShipMonk storage per SKU
        # (shipmonk_storage_daily.json -> sku, refreshed with the invoices, RUNBOOK v1.3). When one stops, the dashboard keeps
        # the last mix for 14 / 62 days and then goes back to the revenue share - say so before that.
        ap = (self.load("amazon_ads.json") or {}).get("products")
        if isinstance(ap, dict) and ap.get("last_day"):
            gap_p = (self.today - dt.date.fromisoformat(ap["last_day"])).days
            self.add("E.amazon_ads_products", "fail" if gap_p > 14 else ("warn" if gap_p > 3 else "ok"),
                     f"Quảng cáo Amazon theo sản phẩm (Sellerboard): có tới {ap['last_day']}" + (f", đã {gap_p} ngày" if gap_p > 3 else ""),
                     f"Amazon ad cost per product (Sellerboard): in to {ap['last_day']}" + (f", {gap_p} days ago" if gap_p > 3 else ""),
                     ("lọc theo sản phẩm đang dùng tỷ lệ của các ngày cũ" if gap_p <= 14 else "lọc theo sản phẩm đã quay về chia theo doanh thu")
                     + "; task máy tính đọc Sellerboard (script A) cần Sellerboard còn đăng nhập trong trình duyệt của Claude" if gap_p > 3 else "",
                     ("the Product filter is using the mix of older days" if gap_p <= 14 else "the Product filter is back to the revenue share")
                     + "; the computer task reading Sellerboard (script A) needs the Sellerboard login in Claude's browser" if gap_p > 3 else "",
                     "Quảng cáo Amazon khi lọc theo sản phẩm")
        else:
            self.add("E.amazon_ads_products", "warn", "Quảng cáo Amazon theo sản phẩm: chưa có trong data/amazon_ads.json",
                     "Amazon ad cost per product: not in data/amazon_ads.json", "lọc theo sản phẩm chia quảng cáo Amazon theo doanh thu",
                     "the Product filter splits Amazon ads by revenue", "Quảng cáo Amazon khi lọc theo sản phẩm")
        smk = self.load("shipmonk_storage_daily.json", site=True) or {}
        sku = smk.get("sku")
        if isinstance(sku, dict) and sku.get("last_day"):
            gap_k = (self.today - dt.date.fromisoformat(sku["last_day"])).days
            self.add("E.shipmonk_storage_sku", "fail" if gap_k > 62 else ("warn" if gap_k > 21 else "ok"),
                     f"Lưu kho ShipMonk theo SKU: có tới {sku['last_day']}" + (f", đã {gap_k} ngày" if gap_k > 21 else ""),
                     f"ShipMonk storage per SKU: in to {sku['last_day']}" + (f", {gap_k} days ago" if gap_k > 21 else ""),
                     ("làm mới cùng lúc kéo hoá đơn ShipMonk: collect_storage_sku.js + --storage-sku (tools/shipmonk_billing/RUNBOOK.md v1.3)"
                      + ("; lọc theo sản phẩm đã quay về chia theo doanh thu" if gap_k > 62 else "; lọc theo sản phẩm đang dùng tỷ lệ của ngày cuối")) if gap_k > 21 else "",
                     ("refresh it with the ShipMonk invoices: collect_storage_sku.js + --storage-sku (tools/shipmonk_billing/RUNBOOK.md v1.3)"
                      + ("; the Product filter is back to the revenue share" if gap_k > 62 else "; the Product filter uses the last day's mix")) if gap_k > 21 else "",
                     "Lưu kho ShipMonk khi lọc theo sản phẩm")
        elif smk:
            self.add("E.shipmonk_storage_sku", "warn", "Lưu kho ShipMonk theo SKU: chưa có trong shipmonk_storage_daily.json",
                     "ShipMonk storage per SKU: not in shipmonk_storage_daily.json", "lọc theo sản phẩm chia lưu kho ShipMonk theo doanh thu",
                     "the Product filter splits ShipMonk storage by revenue", "Lưu kho ShipMonk khi lọc theo sản phẩm")
        fin = self.load("finance_inputs.json") or {}
        mc = fin.get("meta_credit") or {}
        live = (self.load("meta_ads.json") or {}).get("credit")
        if isinstance(live, dict) and live.get("limit"):
            self.add("E.meta_credit_limit", "ok", f"Hạn mức tín dụng Meta: {money(live['limit'])} (đọc từ Meta)", f"Meta credit limit: {money(live['limit'])} (read from Meta)",
                     affects="Thẻ hạn mức Meta (tab Tài chính)")
        elif mc.get("limit"):
            self.add("E.meta_credit_limit", "warn", f"Hạn mức tín dụng Meta {money(mc['limit'])} là số NHẬP TAY ngày {fin.get('updated_at')}",
                     f"Meta credit limit {money(mc['limit'])} is a MANUAL input of {fin.get('updated_at')}",
                     "Meta đổi hạn mức thì thẻ cảnh báo trên tab Tài chính sai cho tới khi sửa tay (29/11/2026: Meta đã nâng hạn mức, dashboard vẫn báo Gấp)",
                     "if Meta changes the limit the alert on the Finance tab is wrong until edited by hand (2026-11-29: Meta raised it, the dashboard still said Urgent)",
                     "Thẻ hạn mức Meta (tab Tài chính)")

    # ------------------------------------------------------------------ result
    def plan_heal(self, prev):
        """Workflows to start again now: at most once an hour and 6 times a day each, 4 per audit run."""
        log = {k: [t for t in v if isinstance(t, str) and (ts(t) or self.now) > self.now - dt.timedelta(hours=24)]
               for k, v in ((prev or {}).get("heal_log") or {}).items() if isinstance(v, list)}
        todo = []
        for wf in sorted(set(self.heal)):
            done = sorted(log.get(wf, []))
            if len(todo) >= 4 or len(done) >= 6 or (done and (ts(done[-1]) or self.now) > self.now - dt.timedelta(minutes=55)):
                continue
            todo.append(wf)
            log[wf] = done + [self.now.strftime("%Y-%m-%dT%H:%M:%SZ")]
        return todo, {k: v for k, v in log.items() if v}

    def result(self, prev=None):
        self.checks.sort(key=lambda c: (ORDER[c["status"]], c["id"]))
        counts = {k: sum(1 for c in self.checks if c["status"] == k) for k in ORDER}
        verdict = "fail" if counts["fail"] else ("warn" if counts["warn"] else "ok")
        heal, heal_log = self.plan_heal(prev)
        return {"source": "data_audit", "schema": 1, "script_version": VERSION,
                "generated_at": self.now.strftime("%Y-%m-%dT%H:%M:%SZ"), "timezone": "America/Los_Angeles",
                "verdict": verdict, "counts": counts, "checks": self.checks,
                "heal": heal, "heal_log": heal_log,
                "note": ("heal = sync workflows the audit workflow starts again right after this run (their file is late or they keep failing). "
                         "verdict: fail = a P&L number is wrong or a source is dead; warn = may be off / late / at risk; "
                         "ok = every check passed. info = estimates, manual inputs and triaged warnings in use. "
                         "skip = could not be checked this run.")}


def fetch_runs(wf_dir):
    """{workflow file: [latest runs]} from the GitHub API, or None when it cannot be asked."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo or not os.path.isdir(wf_dir):
        return None
    out = {}
    for fn in sorted(os.listdir(wf_dir)):
        if not fn.endswith((".yml", ".yaml")) or fn in SKIP_WORKFLOWS:
            continue
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/workflows/{fn}/runs?per_page=12&exclude_pull_requests=true",
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out[fn] = [{k: x.get(k) for k in ("status", "conclusion", "run_started_at", "updated_at", "event")}
                           for x in json.loads(r.read().decode()).get("workflow_runs", [])]
        except Exception as e:  # noqa: BLE001
            print(f"[data_audit] runs of {fn}: {e}", flush=True)
            return None
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--site", default="site/public")
    ap.add_argument("--workflows", default=".github/workflows")
    ap.add_argument("--out", default="data/data_audit.json")
    ap.add_argument("--now")
    ap.add_argument("--runs")
    args = ap.parse_args()
    now = ts(args.now) or dt.datetime.now(dt.timezone.utc)
    au = Audit(args.data, args.site, now)
    if args.runs:
        with open(args.runs, encoding="utf-8") as f:
            runs = json.load(f)
    else:
        runs = fetch_runs(args.workflows)
    for fn in (au.check_freshness, au.check_self_reported, au.check_cross, lambda: au.check_workflows(args.workflows, runs), au.check_estimates):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - one broken check must not hide the others
            au.add("X.audit_error", "warn", f"Một nhóm phép kiểm bị lỗi: {type(e).__name__}", f"A group of checks crashed: {type(e).__name__}", str(e)[:200])
    prev = None
    try:
        with open(args.out, encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:  # noqa: BLE001
        pass
    res = au.result(prev)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, args.out)
    c = res["counts"]
    print(f"[data_audit] {res['verdict'].upper()}: {c['fail']} fail, {c['warn']} warn, {c['skip']} skip, {c['info']} info, {c['ok']} ok -> {args.out}")
    for ch in res["checks"]:
        if ch["status"] in ("fail", "warn"):
            print(f"[data_audit]   {ch['status'].upper():4} {ch['id']}: {ch['title']['en']} - {ch['detail']['en']}")


# HISTORY - the incident behind each check (add a line with every new check)
#   B.amazon_fulfilment, C.amazon_fbm_vs_shipmonk  2026-11-29  merchant-fulfilled Amazon lines got an FBA fee estimate
#   B.amazon_sku_detail                            2026-12-01  the Product filter spread Amazon's FBA fees by revenue share
#                                                              (Water Fountain carried the cat caves' fees); sync 2.10 stores them per SKU
#   B.shopify_tips_void, B.payout_disputes         2026-12-07  the accountant's review: tips ($3.4k in 3 weeks) and chargebacks were
#                                                              not booked, cancelled order lines still took product cost
#   D.workflows_near_limit, B.loop                 2026-11-25  Loop sync outgrew its 15-minute limit, cancelled for 4 days
#   A.fresh.shopify_ltv                            2026-11-24  ShopifyQL throttled, file left unchanged for days
#   E.meta_credit_limit                            2026-11-29  Meta raised the credit limit, the manual figure kept the alert on "urgent"
#   E.dsp, E.amazon_ads_yesterday                  2026-11    sources that need a login on a computer
#   E.opex_vn_actual, E.shipmonk_invoices          2026-12-12 Oct + Nov G&A ran on September's Vietnam costs; the ShipMonk invoice file
#                                                             stopped at 14/11 (the 15-30/11 invoice moved November by -$21k)
#   E.amazon_ads_products, E.shipmonk_storage_sku  2026-12-12 new per-product sources of the Product filter (Sellerboard ad cost per
#                                                             product; ShipMonk bins and pallets per SKU) - stale = back to the revenue share
#   B.amazon_promo_fees                            2026-12-12 Amazon Deal / Coupon / Vine fees sat in service fees (OpEx); US GAAP puts
#                                                             them in marketing; Coupon / Deal payment events were not read before sync 2.11
# TUNING - false alarms that were corrected
#   C.amazon_sales_vs_sellerboard  2026-11-30  audit-1.1: warned on a 0.82% gap two days after Black Friday (cancelled orders;
#                                              Sellerboard's export lags) -> wider margin for the last 4 days only
#   B.warnings.meta_ads            2026-12-01  audit-1.3: Meta's "no purchase action type" came up in the first hour of the
#                                              new day (spend $171, no order yet) -> accepted while the completed days carry purchases
if __name__ == "__main__":
    sys.exit(main())
