#!/usr/bin/env python3
"""
Cattasaurus - Amazon SP-API P&L fetcher.

Runs on a schedule (GitHub Actions) completely independently of Claude.
Pulls real Finances API data (fees, refunds, adjustments - by the day Amazon POSTS the
money, i.e. ship date) AND the "All Orders by order date" report (sales by the day the
customer ORDERED - the number Seller Central / Sellerboard show) from the Selling Partner
API, aggregates both into one P&L-friendly JSON and writes it to data/amazon_pnl.json.

Credentials are read ONLY from environment variables (populated from GitHub
Actions Secrets at run time) - never hardcoded, never logged.

Required env vars:
  AMAZON_SP_API_CLIENT_ID
  AMAZON_SP_API_CLIENT_SECRET
  AMAZON_SP_API_REFRESH_TOKEN

Optional env vars:
  SP_API_REGION_HOST   default: https://sellingpartnerapi-na.amazon.com
  MARKETPLACE_IDS       comma separated, default: ATVPDKIKX0DER (US)
  WINDOW_DAYS            how many trailing days to (re)fetch, default 45
  HISTORY_START          days from this date on are kept in the file across runs (default
                         2025-01-01): a run refetches only its window and keeps the rest
  BACKFILL_START/_END    one-off run over a past range (YYYY-MM-DD, END defaults to today),
                         merged into the same file - run it in chunks of a few months
  ORDERS_REPORT          1 (default) = also pull GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL
                         (Reports API, role "Inventory and Order Tracking"); 0 = Finances only
  ORDERS_REPORT_CHUNK_DAYS  days per report request (default 30 -> 2 reports for 45 days)

Per-SKU units + order funnel (v2.8, additive - every earlier field keeps its exact value): each daily
row inside the published range also carries
  sku_units {sku: units}, sku_sales {sku: item-price sum}  - All Orders report lines by PURCHASE day,
            Amazon.com channel, cancelled lines excluded (same rows as ordered_units / ordered_sales,
            so the per-day sums match them to the cent);
  sku_refund_units {sku: units}  - Finances RefundEvent (and chargeback / A-to-z claim events, which
            `refunds` also contains) ShipmentItemAdjustmentList.QuantityShipped on the POSTED day,
            the day `refunds` is booked on;
  orders_placed / orders_fulfilled / orders_partially_fulfilled / orders_cancelled  - distinct
            Amazon.com order ids of the report by purchase day and order-status (Shipped /
            PartiallyShipped / Cancelled) at report time; orders_placed - orders_cancelled =
            ordered_orders unless an order has every line item-cancelled without being cancelled.
  SKU = raw seller SKU, trimmed; empty -> "(no sku)". meta.schema_info {sku_units_since,
  statuses_since} = first day in the file that carries these keys; older history days lack them.

Per-MARKET split (v2.9, additive - every earlier field, total and meta value keeps its exact value):
each daily row inside the published range also carries
  markets {"<CC>": {...}}  - the same-named daily fields of ONE marketplace each, keyed by the country
            of the marketplace: All Orders report rows by their `sales-channel` (Amazon.com -> US,
            Amazon.ca -> CA, Amazon.com.mx -> MX, Amazon.com.br -> BR ...), Finances events by their
            `MarketplaceName` (same names). A row / event without a marketplace name, and the
            "Non-Amazon" (Multi-Channel Fulfillment) report rows, go to the DEFAULT market = the
            country of the first MARKETPLACE_IDS entry (US today). Same day rules, signs and basis as
            the row's field of the same name, so per day: sum over markets of each field == the row's
            field (integers exactly, money to the cent, per-SKU dicts key by key). Fields a market
            cannot be told for (service / storage / adjustment events carry no marketplace, pending
            fees are priced with account-level rates, net_sales is derived) are left out of the
            bucket - see meta.markets.not_split. Every published day carries a bucket for every
            configured marketplace (zeros when nothing happened) plus any other market seen in the
            data. meta.schema_info.markets_since = first day in the file that carries the key.
            No new API call: the report is requested for all MARKETPLACE_IDS, and the NA Finances
            endpoint already returns every NA marketplace's events (one unified account).
"""
import base64
import csv
import gzip
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# Every day bucket, window boundary and "today" is computed in this timezone so the
# whole P&L (Shopify, Meta, Google, Amazon Ads) lines up on the same calendar days.
REPORT_TIMEZONE = os.environ.get("REPORT_TIMEZONE", "America/Los_Angeles").strip() or "UTC"
REPORT_TZ = ZoneInfo(REPORT_TIMEZONE) if ZoneInfo else timezone.utc

LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"
SP_API_HOST = os.environ.get("SP_API_REGION_HOST", "https://sellingpartnerapi-na.amazon.com")
MARKETPLACE_IDS = [m.strip() for m in os.environ.get("MARKETPLACE_IDS", "ATVPDKIKX0DER").split(",") if m.strip()]
WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "45"))
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "data/amazon_pnl.json")
ORDERS_REPORT = os.environ.get("ORDERS_REPORT", "1").strip() not in ("0", "false", "no")
ORDERS_REPORT_TYPE = "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL"
ORDERS_REPORT_CHUNK_DAYS = int(os.environ.get("ORDERS_REPORT_CHUNK_DAYS", "30"))
ORDERS_REPORT_POLL_SECONDS = int(os.environ.get("ORDERS_REPORT_POLL_SECONDS", "20"))
ORDERS_REPORT_MAX_WAIT = int(os.environ.get("ORDERS_REPORT_MAX_WAIT", "900"))   # per report

# SP-API Finances v0 rate limit for listFinancialEvents is 0.5 req/sec (burst 30).
MIN_REQUEST_INTERVAL = 2.1  # seconds, a little slower than the limit to be safe

FEE_BUCKET_MAP = {
    # referral / commission
    "Commission": "referral_fees",
    "GiftwrapChargeback": "referral_fees",
    "GiftwrapCommission": "referral_fees",       # Amazon's commission on gift-wrap revenue
    "SharedFixedFee": "referral_fees",
    "DigitalServicesFee": "referral_fees",
    "VariableClosingFee": "referral_fees",
    "FixedClosingFee": "referral_fees",
    # FBA fulfillment
    "FBAPerUnitFulfillmentFee": "fba_fulfillment_fees",
    "FBAPerOrderFulfillmentFee": "fba_fulfillment_fees",
    "FBAWeightBasedFee": "fba_fulfillment_fees",
    "FBAFulfillmentCODFee": "fba_fulfillment_fees",
    # other per-order selling fees (Amazon lists these under "Selling fees" in
    # its payment reports; they are real costs, kept separate from referral so
    # the referral line stays a clean commission figure)
    "SalesTaxCollectionFee": "other_fees",      # fee for Amazon collecting/remitting sales tax
    "ShippingChargeback": "other_fees",         # Amazon keeps the shipping credit on FBA orders
    "ShippingHB": "other_fees",                 # shipping holdback
    "RefundCommission": "other_fees",           # refund administration fee (Amazon keeps part of the commission)
    "RefundAdministrationFee": "other_fees",
}

# ItemChargeList types that are money FROM the customer (revenue side).
CHARGE_BUCKET_MAP = {
    "Principal": "gross_sales",
    "ShippingCharge": "shipping_credits",
    "Shipping": "shipping_credits",
    "GiftWrap": "giftwrap_credits",             # customer paid for gift wrap - revenue, netted by GiftwrapCommission
    "Giftwrap": "giftwrap_credits",
}
# Charge types that are tax pass-through - collected for the tax authority, not merchant P&L.
TAX_CHARGE_TYPES = {"Tax", "ShippingTax", "GiftWrapTax", "GiftwrapTax", "MarketplaceFacilitatorTax-Principal",
                    "MarketplaceFacilitatorTax-Shipping", "MarketplaceFacilitatorTax-Other"}
# In refund events every charge line is part of the refund transaction (signed as Amazon
# reports it: negative = money back to the customer, positive = kept by the seller), so
# they all net into `refunds`. RestockingFee is positive (seller keeps it).
REFUND_CHARGE_BUCKET_MAP = {
    "Principal": "refunds",
    "ShippingCharge": "refunds",
    "Shipping": "refunds",
    "ReturnShipping": "refunds",
    "GiftWrap": "refunds",
    "Giftwrap": "refunds",
    "RestockingFee": "refunds",
    "Goodwill": "refunds",
}

SERVICE_FEE_BUCKET_MAP = {
    # account / warehouse service fees -> service_fees
    "Subscription": "service_fees",
    "FBAStorageFee": "service_fees",
    "FBALongTermStorageFee": "service_fees",
    "FBARemovalFee": "service_fees",
    "FBADisposalFee": "service_fees",
    "CustomerReturnHRRUnitFee": "service_fees",          # FBA customer-returns processing fee
    "ReCommerceGradingAndListingFee": "service_fees",    # Grade & Resell
    "VineFee": "service_fees",                           # Vine enrollment (marketing - also in promo_fees_vine, v2.11)
    "CouponParticipationFee": "service_fees",            # coupon participation (marketing - also in promo_fees_coupon)
    # v2.11: types that reached the "unmapped" warning when 2025 was read again. Same bucket as before (the money
    # was already in service_fees); listed so the warning only fires for types nobody has looked at.
    "CouponPerformanceFee": "service_fees",              # 2.5 % of the sales made with a coupon (promo_fees_coupon)
    "CouponRedemptionFee": "service_fees",               # older per-redemption coupon fee (promo_fees_coupon)
    "DealParticipationFee": "service_fees",              # deal fees (promo_fees_deal)
    "DealPerformanceFee": "service_fees",
    "RunLightningDealFee": "service_fees",
    "ReCommerceGradingAndListingCharge": "service_fees",  # Grade & Resell (charge variant of the fee above)
    "STARStorageFee": "service_fees",                    # AWD (Amazon Warehousing & Distribution) storage
    "AmazonUpstreamProcessingFee": "service_fees",       # AWD processing
    "AmazonUpstreamStorageTransportationFee": "service_fees",   # AWD -> FBA transport
    # inbound logistics -> inbound_freight. Freight, duties and placement fees for moving
    # inventory INTO FBA are landed cost of inventory (COGS), not a selling fee, and Amazon
    # bills them in large lumps on the invoice date - keep them out of the per-order fee lines.
    "FBAInternationalInboundFreightFee": "inbound_freight",
    "FBAInternationalInboundFreightTaxAndDuty": "inbound_freight",
    "FBAInboundTransportationFee": "inbound_freight",
    "FBAInboundConvenienceFee": "inbound_freight",       # inbound placement service fee
}

DAILY_FIELDS = [
    "gross_sales", "refunds", "net_sales", "referral_fees", "fba_fulfillment_fees",
    "service_fees", "inbound_freight", "other_fees", "ad_spend", "promotions", "shipping_credits",
    "giftwrap_credits", "adjustments", "unclassified_other", "orders", "units",
]
# Order-date fields (schema 3) filled from the All Orders report: what the customer ordered on
# that calendar day (REPORT_TZ), the way Seller Central's "Sales" and Sellerboard count it.
# Amazon.com channel only - Multi-Channel Fulfillment ("Non-Amazon") orders are counted apart
# because their revenue is already in Shopify.
ORDERED_FIELDS = [
    "ordered_sales",          # item-price sum (tax excluded, before promotions), Amazon.com orders
    "ordered_shipping",       # shipping-price + gift-wrap-price charged to the customer
    "ordered_promotions",     # item + ship promotion discounts (positive number = discount given)
    "ordered_units",          # quantity ordered (cancelled lines excluded)
    "ordered_orders",         # distinct Amazon order ids
    "ordered_pending_units",  # units on orders still Pending (Amazon leaves their price blank)
    "mcf_units",              # Multi-Channel Fulfillment (Non-Amazon sales channel) units
    "mcf_orders",
]
DAILY_FIELDS += ORDERED_FIELDS
# Order-date FEES (schema 4): every ItemFeeList fee of a ShipmentEvent is booked a second time on
# the day the order was PLACED (order id -> purchase day from the All Orders report), so the
# management P&L shows each order's revenue and its fees on the same day. `refund_fee_adjustments`
# (fees Amazon gives back when it refunds) stays on the refund's posted day. `fba_storage_posted`
# is the monthly FBA inventory storage fee on the day Amazon posts it (the 7th-15th of the NEXT
# month); the same amount goes to top-level monthly_storage_fees[<month stored>].
ORDERED_FEE_FIELDS = ["ordered_referral_fees", "ordered_fba_fulfillment_fees", "ordered_other_fees",
                      "refund_fee_adjustments", "fba_storage_posted"]
DAILY_FIELDS += ORDERED_FEE_FIELDS
# v2.7 (schema 5): Amazon posts an order's fees (ShipmentEvent) days after the purchase, so the
# newest order days are short of fees. For every order line placed in the last PENDING_FEE_DAYS
# whose units have no posted fee yet, the expected fee is priced with THAT SKU's real per-unit
# FBA fee and referral rate learned from the posted shipments in the window (fallback: account
# averages), and booked in these *_pending fields on the order day. They shrink to 0 as Amazon posts.
PENDING_FEE_FIELDS = ["ordered_referral_fees_pending", "ordered_fba_fulfillment_fees_pending",
                      "ordered_units_pending_fees", "ordered_lines_pending_fees"]
DAILY_FIELDS += PENDING_FEE_FIELDS
PENDING_FEE_DAYS = int(os.environ.get("PENDING_FEE_DAYS", "21"))
ORDER_MAP_LOOKBACK_DAYS = int(os.environ.get("ORDER_MAP_LOOKBACK_DAYS", "14"))   # orders placed before the window but shipped inside it
FEE_LAG_DAYS = int(os.environ.get("FEE_LAG_DAYS", "14"))                         # backfill: shipments posted after the range for orders inside it
ORDER_DAYS = {}          # amazon-order-id -> purchase day (REPORT_TZ), from the All Orders report
MONTHLY_STORAGE = {}     # "YYYY-MM" (month the inventory was stored) -> FBAStorageFee posted the month after
KEEP_RANGE = [None, None]
FEE_MAP = {"mapped_orders": set(), "unmapped_orders": set(), "unmapped_amount": 0.0}
ORDER_LINES = {}         # amazon-order-id -> [ {day, sku, qty, price, afn} ] from the All Orders report (Amazon.com, not cancelled)
POSTED_UNITS = {}        # (order id, sku) -> units whose ShipmentEvent fees are posted
SKU_STATS = {}           # sku -> {"units", "fba", "commission", "principal"} from posted ShipmentItemList (the real fee per SKU)
# v2.9.1: who ships an order line. The All Orders flat file writes the `fulfillment-channel` column as
# "Amazon" / "Merchant"; the Orders API writes "AFN" / "MFN". Both spellings are read here. (2.9 only knew
# "MFN", so every merchant-fulfilled line counted as FBA and got an expected FBA fee it never pays.)
FULFILMENT_FIELDS = ["ordered_units_mfn"]   # units on merchant-fulfilled (FBM) lines, Amazon.com channel, by order day
DAILY_FIELDS += FULFILMENT_FIELDS
# v2.11 (owner 12/12/2026: "deal and coupon where US GAAP puts them"): fees Amazon charges for running a Deal, a
# Coupon or Vine are a selling / marketing expense of the seller (a service bought from Amazon, not a price cut given
# to the customer - the discount itself stays in promotions, a reduction of revenue). They are memo parts of
# service_fees (like fba_storage_posted is the storage part), so every earlier total stays what it was and the
# dashboard moves them from the service-fee line to Marketing. Negative = cost, on the day Amazon posts them.
PROMO_FEE_FIELDS = ["promo_fees_deal", "promo_fees_coupon", "promo_fees_vine"]
DAILY_FIELDS += PROMO_FEE_FIELDS
PROMO_FEE_FIELD = {"DealParticipationFee": "promo_fees_deal", "DealPerformanceFee": "promo_fees_deal", "RunLightningDealFee": "promo_fees_deal",
                   "CouponParticipationFee": "promo_fees_coupon", "CouponPerformanceFee": "promo_fees_coupon",
                   "CouponRedemptionFee": "promo_fees_coupon", "VineFee": "promo_fees_vine"}
FULFILMENT_COUNTS = {"raw_values": {}, "afn_units": 0, "mfn_units": 0, "unknown_units": 0}


def fulfilment_of(raw):
    """'afn' = Amazon ships the line (FBA), 'mfn' = the seller ships it (FBM), 'unknown' = value not recognised."""
    v = (raw or "").strip().upper().replace("-", " ").replace("_", " ")
    if v in ("AFN", "FBA") or v.startswith("AMAZON"):
        return "afn"
    if v in ("MFN", "FBM", "DEFAULT", "SELLER") or v.startswith("MERCHANT"):
        return "mfn"
    return "unknown"

# ---------------------------------------------------------------- v2.8: per-SKU units + order funnel
# These keys live INSIDE the daily rows next to the earlier fields but are deliberately kept out of
# DAILY_FIELDS, so sum_range() (the totals block), compute_net_sales() and every earlier computation
# stay byte-for-byte what they were. Older history days lack them (history_merge keeps old rows as-is).
SKU_FIELDS = ["sku_units", "sku_sales"]          # from the All Orders report (purchase day)
SKU_REFUND_FIELD = "sku_refund_units"            # from the Finances refund events (posted day)
STATUS_FIELDS = ["orders_placed", "orders_fulfilled", "orders_partially_fulfilled", "orders_cancelled"]   # from the report
NO_SKU = "(no sku)"
SKU_COUNTS = {"report_lines": 0, "report_lines_without_sku": 0, "report_lines_zero_qty": 0,
              "refund_items": 0, "refund_items_without_qty": 0, "refund_items_without_sku": 0}


def sku_key(sku):
    """Raw seller SKU, trimmed; empty / missing / non-string -> "(no sku)"."""
    s = sku.strip() if isinstance(sku, str) else ""
    return s or NO_SKU


def add_sku_fields(d):
    """Add the v2.8 keys (empty per-SKU dicts, zero counters) to a daily row; existing keys untouched.
    The report-derived keys exist only when the report is enabled (otherwise the script cannot know them)."""
    d.setdefault(SKU_REFUND_FIELD, {})
    if ORDERS_REPORT:
        for f in SKU_FIELDS:
            d.setdefault(f, {})
        for f in STATUS_FIELDS:
            d.setdefault(f, 0)
    return d


def finalise_sku_fields(daily):
    """Every published day carries the keys (an empty dict = "no units", a missing key = "no data");
    sku_sales rounded like the money fields."""
    for d in daily.values():
        add_sku_fields(d)
        for k in list(d.get("sku_sales") or {}):
            d["sku_sales"][k] = round(d["sku_sales"][k], 2)


def schema_info(daily):
    """meta.schema_info: the first day in the (merged) file that carries the v2.8 keys, so the
    dashboard can show "no data yet" before it. Days after that date can still lack the keys (a
    backfill chunk run with an older script), so a missing key always means "unknown"."""
    sku_days = [day for day, row in daily.items() if isinstance(row, dict) and "sku_units" in row]
    status_days = [day for day, row in daily.items() if isinstance(row, dict) and "orders_placed" in row]
    market_days = [day for day, row in daily.items() if isinstance(row, dict) and MARKETS_KEY in row]   # v2.9
    detail_days = [day for day, row in daily.items() if isinstance(row, dict) and "sku_detail" in row]   # v2.10
    return {"sku_units_since": min(sku_days) if sku_days else None,
            "statuses_since": min(status_days) if status_days else None,
            "markets_since": min(market_days) if market_days else None,
            "sku_detail_since": min(detail_days) if detail_days else None,
            "sku_detail_days": len(detail_days),
            "promo_fees_since": min((day for day, row in daily.items() if isinstance(row, dict) and "promo_fees_deal" in row), default=None)}   # v2.11


# ---------------------------------------------------------------- v2.10: money per SKU, from each order line
# daily[day]["sku_detail"][<sku>] = the parts of that day's totals that belong to the SKU, read from the order
# line / shipment item / refund item itself - nothing is allocated. The dashboard's Product filter uses it.
#   ref / fba / oth      posted ItemFeeList fees on the ORDER day (same sign and day as ordered_referral_fees /
#                        ordered_fba_fulfillment_fees / ordered_other_fees; they sum to those fields)
#   ref_p / fba_p / u_p  expected fees and units of the lines Amazon has not posted yet (sum to the *_pending fields)
#   promo / ship         item + ship promotion discounts, shipping + gift wrap charged (sum to ordered_promotions /
#                        ordered_shipping)
#   mfn                  merchant-fulfilled units (sum to ordered_units_mfn)
#   rfd / rff            refund charges and the fees Amazon returns with them, on the refund's posted day (sum to
#                        refunds / refund_fee_adjustments)
# Kept out of DAILY_FIELDS like the v2.8 keys. A day without the key (older script, or a run whose orders report
# was incomplete) = unknown: the dashboard then falls back to the revenue share for that day.
SKU_DETAIL_KEY = "sku_detail"
SKU_DETAIL_FEE = {"referral_fees": "ref", "fba_fulfillment_fees": "fba", "other_fees": "oth"}
SKU_DETAIL_SUMS = {"ref": "ordered_referral_fees", "fba": "ordered_fba_fulfillment_fees", "oth": "ordered_other_fees",
                   "ref_p": "ordered_referral_fees_pending", "fba_p": "ordered_fba_fulfillment_fees_pending",
                   "u_p": "ordered_units_pending_fees", "promo": "ordered_promotions", "ship": "ordered_shipping",
                   "mfn": "ordered_units_mfn", "rfd": "refunds", "rff": "refund_fee_adjustments"}
SKU_DETAIL_UNITS = ("u_p", "mfn")


def sku_detail_add(d, sku, key, value):
    """daily row `d` -> sku_detail[sku][key] += value (a zero is not stored)."""
    if not value:
        return
    row = d.setdefault(SKU_DETAIL_KEY, {}).setdefault(sku_key(sku), {})
    row[key] = row.get(key, 0) + value


def finalise_sku_detail(daily, publish=True):
    """Every published day carries the key: money rounded to cents, empty entries dropped. With publish=False
    (the orders report did not complete, so the per-line data is short) the key is removed instead.
    Returns, per key, the largest gap between a day's per-SKU sum and the day's own total (meta.sku_detail)."""
    gaps = {}
    for d in daily.values():
        if not publish:
            d.pop(SKU_DETAIL_KEY, None)
            continue
        det = d.setdefault(SKU_DETAIL_KEY, {})
        for sku in list(det):
            row = {k: (int(round(v)) if k in SKU_DETAIL_UNITS else round(v, 2)) for k, v in det[sku].items()}
            row = {k: v for k, v in row.items() if v}
            if row:
                det[sku] = row
            else:
                del det[sku]
        for key, field in SKU_DETAIL_SUMS.items():
            gap = round(abs(sum(r.get(key, 0) for r in det.values()) - (d.get(field, 0) or 0)), 2)
            if gap > gaps.get(key, 0):
                gaps[key] = gap
    return gaps


# ---------------------------------------------------------------- v2.9: per-MARKET split of the daily row
# daily[day]["markets"][<CC>] = the same-named fields of ONE marketplace. Kept out of DAILY_FIELDS like the
# v2.8 keys, so sum_range() / compute_net_sales() and every earlier value stay byte-for-byte the same.
MARKETS_KEY = "markets"
# SP-API marketplace id -> country (NA + EU). The report is requested with MARKETPLACE_IDS; the data itself
# names the marketplace by domain, which MARKETPLACE_DOMAIN_COUNTRY maps to the same codes.
MARKETPLACE_COUNTRY = {
    "ATVPDKIKX0DER": "US", "A2EUQ1WTGCTBG2": "CA", "A1AM78C64UM0Y8": "MX", "A2Q3Y263D00KWC": "BR",
    "A1F83G8C2ARO7P": "UK", "A1PA6795UKMFR9": "DE", "A13V1IB3VIYZZH": "FR", "APJ6JRA9NG5V4": "IT", "A1RKKUPIHCS9HS": "ES",
}
# report `sales-channel` / Finances `MarketplaceName` (lower-cased, "www." stripped) -> country
MARKETPLACE_DOMAIN_COUNTRY = {
    "amazon.com": "US", "amazon.ca": "CA", "amazon.com.mx": "MX", "amazon.com.br": "BR",
    "amazon.co.uk": "UK", "amazon.de": "DE", "amazon.fr": "FR", "amazon.it": "IT", "amazon.es": "ES",
}
# Country of the first configured marketplace: where rows/events without a marketplace name and the
# "Non-Amazon" (MCF) report rows are booked. An id not in MARKETPLACE_COUNTRY is used verbatim as the key.
DEFAULT_MARKET = (MARKETPLACE_COUNTRY.get(MARKETPLACE_IDS[0], MARKETPLACE_IDS[0]) if MARKETPLACE_IDS else "US")
CONFIGURED_MARKETS = []       # every published day carries a bucket for each of these (zeros when idle)
for _mid in MARKETPLACE_IDS:
    _cc = MARKETPLACE_COUNTRY.get(_mid, _mid)
    if _cc not in CONFIGURED_MARKETS:
        CONFIGURED_MARKETS.append(_cc)
# Row fields that split EXACTLY by market (the source row / event names its marketplace):
#  - every order-date field of the All Orders report (sales-channel column), MCF rows -> DEFAULT_MARKET;
#  - the ShipmentEvent / RefundEvent (chargeback, A-to-z) parts of the Finances fields (MarketplaceName),
#    including the order-day copies of the shipment fees and the refund fee adjustments.
# Row fields NOT in the bucket (MARKET_NOT_SPLIT) are those whose source carries no marketplace or whose
# value is modelled, so a split would be a guess: they are left out rather than approximated.
MARKET_FIELDS = list(ORDERED_FIELDS) + [
    "gross_sales", "refunds", "referral_fees", "fba_fulfillment_fees", "promotions", "shipping_credits",
    "giftwrap_credits", "orders", "units",
    "ordered_referral_fees", "ordered_fba_fulfillment_fees", "ordered_other_fees", "refund_fee_adjustments",
]
MARKET_SPLIT = set(MARKET_FIELDS)
MARKET_NOT_SPLIT = {
    "net_sales": "derived - per market it is gross_sales + refunds + promotions + shipping_credits + giftwrap_credits of the bucket",
    "service_fees": "ServiceFeeEvent / RemovalShipmentEvent carry no MarketplaceName",
    "inbound_freight": "ServiceFeeEvent carries no MarketplaceName",
    "fba_storage_posted": "ServiceFeeEvent carries no MarketplaceName",
    "adjustments": "AdjustmentEvent / SAFE-T / removal revenue carry no MarketplaceName",
    "other_fees": "also receives postage AdjustmentEvents without MarketplaceName (the ShipmentEvent part is split as ordered_other_fees)",
    "ad_spend": "ProductAdsPaymentEvent carries no MarketplaceName",
    "unclassified_other": "mixed sources, some without MarketplaceName",
    "ordered_referral_fees_pending": "expected fees priced with account-level SKU rates, not per market",
    "ordered_fba_fulfillment_fees_pending": "expected fees priced with account-level SKU rates, not per market",
    "ordered_units_pending_fees": "belongs to the pending-fee model",
    "ordered_lines_pending_fees": "belongs to the pending-fee model",
    "ordered_units_mfn": "fulfilment split of ordered_units (v2.9.1), kept at account level",
    "promo_fees_deal": "ServiceFeeEvent / SellerDealPaymentEvent carry no MarketplaceName (part of service_fees)",
    "promo_fees_coupon": "ServiceFeeEvent / CouponPaymentEvent carry no MarketplaceName (part of service_fees)",
    "promo_fees_vine": "ServiceFeeEvent carries no MarketplaceName (part of service_fees)",
}
MARKET_COUNTS = {"report_names": {}, "finances_names": {}, "unmapped_names": {}, "currencies": {}}


def _bump(table, key):
    table[key] = table.get(key, 0) + 1


def market_of(name, source=None):
    """Country code of a marketplace name: "Amazon.com" -> US, "Amazon.ca" -> CA, a marketplace id ->
    MARKETPLACE_COUNTRY, "www.amazon.co.uk" -> UK, an unlisted amazon.<tld> -> <TLD> upper-cased
    (amazon.nl -> NL). Empty / missing / non-string -> DEFAULT_MARKET; any other string -> DEFAULT_MARKET
    and counted in meta.markets.unmapped_names (never silently dropped, never a guessed key).
    `source` ("report" / "finances") records the raw names seen in meta.markets."""
    s = name.strip() if isinstance(name, str) else ""
    if source:
        _bump(MARKET_COUNTS[source + "_names"], s or "(missing)")
    if not s:
        return DEFAULT_MARKET
    if s in MARKETPLACE_COUNTRY:
        return MARKETPLACE_COUNTRY[s]
    host = s.lower()
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    host = host.split("/")[0].strip()
    if host.startswith("www."):
        host = host[4:]
    cc = MARKETPLACE_DOMAIN_COUNTRY.get(host)
    if cc:
        return cc
    labels = host.split(".")
    if len(labels) >= 2 and labels[0] == "amazon" and labels[-1].isalpha() and 2 <= len(labels[-1]) <= 3:
        return "US" if labels[-1] == "com" else labels[-1].upper()
    _bump(MARKET_COUNTS["unmapped_names"], s)
    return DEFAULT_MARKET


def event_market(ev):
    """Market of a Finances event (ShipmentEvent / RefundEvent / chargeback / A-to-z carry MarketplaceName)."""
    return market_of(ev.get("MarketplaceName") or ev.get("marketplaceName"), "finances")


def note_currency(market, code):
    """meta.markets.currencies[<CC>][<code>] += 1 - the report `currency` column / a Money's CurrencyCode,
    so a market whose amounts are not USD (Amazon.ca pays in CAD) is visible to the dashboard."""
    if isinstance(code, dict):
        code = code.get("CurrencyCode")
    code = code.strip() if isinstance(code, str) else ""
    if code:
        _bump(MARKET_COUNTS["currencies"].setdefault(market, {}), code)


def new_market_bucket():
    """Zero bucket with every split field; the report-derived per-SKU / funnel keys mirror add_sku_fields()."""
    b = {f: 0 for f in MARKET_FIELDS}
    b[SKU_REFUND_FIELD] = {}
    if ORDERS_REPORT:
        for f in SKU_FIELDS:
            b[f] = {}
        for f in STATUS_FIELDS:
            b[f] = 0
    return b


def market_bucket(d, market):
    """The per-market sub-row of a daily row (created zeroed on first use)."""
    mk = d.setdefault(MARKETS_KEY, {})
    b = mk.get(market)
    if b is None:
        b = mk[market] = new_market_bucket()
    return b


def madd(d, market, field, value):
    """add() mirrored into the market bucket - only for fields that split exactly (MARKET_SPLIT); every
    other field is ignored here so the bucket never carries an approximation."""
    if field in MARKET_SPLIT:
        add(market_bucket(d, market), field, value)


def finalise_markets(daily):
    """Every published day carries `markets` with a bucket per configured marketplace (plus any other market
    seen); money rounded like the row's fields (compute_net_sales / finalise_sku_fields)."""
    for d in daily.values():
        mk = d.setdefault(MARKETS_KEY, {})
        for cc in CONFIGURED_MARKETS:
            if cc not in mk:
                mk[cc] = new_market_bucket()
        for b in mk.values():
            for f, v in list(b.items()):
                if isinstance(v, float):
                    b[f] = round(v, 2)
            for k in list(b.get("sku_sales") or {}):
                b["sku_sales"][k] = round(b["sku_sales"][k], 2)
        d[MARKETS_KEY] = {cc: mk[cc] for cc in sorted(mk)}


def market_meta():
    """meta.markets: configuration, which fields the bucket carries, the raw marketplace names seen this run
    (the moment Amazon.ca appears it shows here), the names that fell back to the default, currencies."""
    def sorted_dict(t):
        return {k: t[k] for k in sorted(t)}
    fields = list(MARKET_FIELDS) + [SKU_REFUND_FIELD] + ((SKU_FIELDS + STATUS_FIELDS) if ORDERS_REPORT else [])
    return {
        "configured": {mid: MARKETPLACE_COUNTRY.get(mid, mid) for mid in MARKETPLACE_IDS},
        "default": DEFAULT_MARKET,
        "split_fields": sorted(fields),
        "not_split": MARKET_NOT_SPLIT,
        "report_names": sorted_dict(MARKET_COUNTS["report_names"]),
        "finances_names": sorted_dict(MARKET_COUNTS["finances_names"]),
        "unmapped_names": sorted_dict(MARKET_COUNTS["unmapped_names"]),
        "currencies": {m: sorted_dict(MARKET_COUNTS["currencies"][m]) for m in sorted(MARKET_COUNTS["currencies"])},
        "basis": "daily[day].markets[CC] = the same-named fields of that marketplace only: All Orders report rows by sales-channel "
                 "(Non-Amazon / MCF rows and rows without one -> default), Finances events by MarketplaceName (missing -> default); "
                 "same day rules and signs as the row, so per day the sum over markets of each split field equals the row's field",
    }


# ---------------------------------------------------------------- history (shared block)
# Every fetcher keeps ONE file per source in the repo. A normal run refetches only the
# trailing WINDOW_DAYS and keeps every older day from the previous copy of the file, so
# data/<source>.json grows into a full history (HISTORY_START -> today). A one-off
# BACKFILL_START/BACKFILL_END run (workflow_dispatch inputs) fetches an arbitrary past
# range and merges it the same way - run it in a few chunks to build 2025 -> now.
HISTORY_START = os.environ.get("HISTORY_START", "2025-01-01").strip() or "2025-01-01"
BACKFILL_START = os.environ.get("BACKFILL_START", "").strip()
BACKFILL_END = os.environ.get("BACKFILL_END", "").strip()


def history_previous(path):
    """The copy of the output file already in the repo checkout (None on first run / bad JSON)."""
    try:
        with open(path) as f:
            prev = json.load(f)
        return prev if isinstance(prev, dict) and isinstance(prev.get("daily"), dict) else None
    except (OSError, ValueError):
        return None


def history_merge(previous, fetched_daily, fetched_start, fetched_end, key="daily"):
    """Days from the previous file that lie outside [fetched_start, fetched_end] (and on/after
    HISTORY_START) survive; the freshly fetched days replace everything inside the range."""
    merged = {}
    for day, row in ((previous or {}).get(key) or {}).items():
        if day >= HISTORY_START and (day < fetched_start or day > fetched_end):
            merged[day] = row
    merged.update(fetched_daily)
    return dict(sorted(merged.items()))


def history_meta(previous, mode, fetched_start, fetched_end, merged_daily, today_key):
    """Coverage report for the dashboard/sync logs: which days between HISTORY_START and today
    are still missing, and which backfill ranges have been run so far."""
    from datetime import date as _date
    backfills = list(((previous or {}).get("meta") or {}).get("history", {}).get("backfills") or [])
    if mode == "backfill":
        backfills.append({"start": fetched_start, "end": fetched_end, "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        backfills = backfills[-60:]
    missing = []
    try:
        y, m, d = (int(x) for x in HISTORY_START.split("-"))
        cur = _date(y, m, d)
        y, m, d = (int(x) for x in today_key.split("-"))
        end = _date(y, m, d)
        while cur <= end:
            k = cur.isoformat()
            if k not in merged_daily:
                missing.append(k)
            cur += timedelta(days=1)
    except ValueError:
        pass
    return {
        "start": HISTORY_START,
        "mode": mode,
        "fetched": {"start": fetched_start, "end": fetched_end},
        "first_day": min(merged_daily) if merged_daily else None,
        "last_day": max(merged_daily) if merged_daily else None,
        "days": len(merged_daily),
        "missing_count": len(missing),
        "missing_days": missing[:60],
        "backfills": backfills,
    }


def backfill_range(today_key):
    """(start, end) 'YYYY-MM-DD' when this run is a backfill, else None. END defaults to today;
    both are validated so a typo in the workflow input cannot wipe the file."""
    if not BACKFILL_START:
        return None
    try:
        s = datetime.strptime(BACKFILL_START, "%Y-%m-%d")
        e = datetime.strptime(BACKFILL_END or today_key, "%Y-%m-%d")
    except ValueError:
        log(f"BACKFILL_START/BACKFILL_END must be YYYY-MM-DD (got {BACKFILL_START!r} / {BACKFILL_END!r})")
        sys.exit(1)
    if e < s:
        log("BACKFILL_END is before BACKFILL_START")
        sys.exit(1)
    return s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")


def log(msg):
    print(f"[amazon_pnl] {msg}", file=sys.stderr, flush=True)


def new_daily_bucket():
    return {f: 0 for f in DAILY_FIELDS}


class Diag:
    """Diagnostics written to meta.* so the next sync tells us exactly which
    fee/adjustment/event types Amazon is sending and how much money sits in
    each - the way to find where subscription / FBA storage fees actually land."""

    def __init__(self):
        self.event_lists = {}          # event list key -> number of events seen (handled or not)
        self.fee_types = {}            # "ItemFeeList:Commission" -> summed amount
        self.charge_types = {}         # "ItemChargeList:Principal" -> summed amount
        self.service_fee_types = {}    # ServiceFeeEventList FeeType -> summed amount
        self.adjustment_types = {}     # AdjustmentEventList AdjustmentType -> summed amount
        self.ignored = {}              # cash-flow / tax-only event lists deliberately not in P&L -> count
        self.promo_events = []         # v2.11: SellerDeal / CouponPayment events as read (type, fee type, amounts) - to check signs

    def bump(self, table, key, value=None):
        if value is None:
            table[key] = table.get(key, 0) + 1
        else:
            table[key] = round(table.get(key, 0.0) + value, 2)

    def as_dict(self):
        def sorted_dict(d):
            return {k: d[k] for k in sorted(d)}
        return {
            "event_lists": sorted_dict(self.event_lists),
            "charge_types": sorted_dict(self.charge_types),
            "fee_types": sorted_dict(self.fee_types),
            "service_fee_types": sorted_dict(self.service_fee_types),
            "adjustment_types": sorted_dict(self.adjustment_types),
            "ignored_event_lists": sorted_dict(self.ignored),
            "promo_events": self.promo_events[-60:],
        }


diag = Diag()


class RateLimiter:
    def __init__(self, min_interval):
        self.min_interval = min_interval
        self._last = 0.0

    def wait(self):
        now = time.monotonic()
        delta = now - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = time.monotonic()


rl = RateLimiter(MIN_REQUEST_INTERVAL)


def get_access_token(client_id, client_secret, refresh_token):
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode()
    req = urllib.request.Request(LWA_TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        log(f"LWA token exchange failed: HTTP {e.code} - {err_body[:1000]}")
        log(f"client_id used (first/last 6 chars): {client_id[:6]}...{client_id[-6:]} (len={len(client_id)})")
        log(f"refresh_token length: {len(refresh_token)} (starts with: {refresh_token[:5]})")
        raise
    return body["access_token"]


def sp_api_get(path, access_token, params=None, max_retries=5):
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    url = f"{SP_API_HOST}{path}{qs}"
    for attempt in range(1, max_retries + 1):
        rl.wait()
        req = urllib.request.Request(url, method="GET")
        req.add_header("x-amz-access-token", access_token)
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 429 or e.code >= 500:
                backoff = min(30, 2 ** attempt)
                log(f"HTTP {e.code} on {path}, retry {attempt}/{max_retries} in {backoff}s: {body[:300]}")
                time.sleep(backoff)
                continue
            log(f"HTTP {e.code} on {path}: {body[:500]}")
            raise
    raise RuntimeError(f"Exceeded retries calling {path}")


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def day_key(iso_str):
    """Amazon PostedDate looks like 2026-09-17T13:45:22.123Z (UTC) -> calendar day in REPORT_TZ."""
    try:
        s = iso_str.replace("Z", "+00:00")
        if "." in s:  # trim sub-second digits beyond 6 (fromisoformat is strict)
            head, tail = s.split(".", 1)
            frac = "".join(ch for ch in tail if ch.isdigit())[:6]
            tz_part = tail[len("".join(ch for ch in tail if ch.isdigit())):]
            s = f"{head}.{frac.ljust(6, '0')}{tz_part}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(REPORT_TZ).strftime("%Y-%m-%d")
    except ValueError:
        return iso_str[:10]


def amt(money_obj):
    if not money_obj:
        return 0.0
    try:
        return float(money_obj.get("CurrencyAmount", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def add(bucket, field, value):
    bucket[field] = bucket.get(field, 0) + value


# Several Finances event types carry NO PostedDate (ServiceFeeEvent - i.e. subscription and
# FBA storage fees - and DebtRecoveryEvent among them). Events are therefore fetched one
# calendar day at a time, and an event without its own PostedDate is attributed to the day
# of the query window it came back in. `_current_day` is set by fetch_all_financial_events.
_current_day = None


def event_day(ev):
    posted = ev.get("PostedDate") or ev.get("postedDate")
    return day_key(posted) if posted else _current_day


def process_shipment_event(ev, daily, warnings):
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    mkt = event_market(ev)   # v2.9: the event's marketplace (missing -> DEFAULT_MARKET)
    order_ids = set()
    order_id = ev.get("AmazonOrderId")
    if order_id:
        order_ids.add(order_id)
    for item in ev.get("ShipmentItemList", []) or []:
        d["units"] += item.get("QuantityShipped", 0) or 0
        madd(d, mkt, "units", item.get("QuantityShipped", 0) or 0)
        sku = (item.get("SellerSKU") or "").strip()
        st = SKU_STATS.setdefault(sku, {"units": 0, "fba": 0.0, "commission": 0.0, "principal": 0.0})
        st["units"] += item.get("QuantityShipped", 0) or 0
        if order_id:
            POSTED_UNITS[(order_id, sku)] = POSTED_UNITS.get((order_id, sku), 0) + (item.get("QuantityShipped", 0) or 0)
        for charge in item.get("ItemChargeList", []) or []:
            if charge.get("ChargeType") == "Principal":
                st["principal"] += amt(charge.get("ChargeAmount"))
            ctype = charge.get("ChargeType")
            v = amt(charge.get("ChargeAmount"))
            note_currency(mkt, charge.get("ChargeAmount"))
            diag.bump(diag.charge_types, f"ItemChargeList:{ctype}", v)
            bucket = CHARGE_BUCKET_MAP.get(ctype)
            if bucket:
                add(d, bucket, v)
                madd(d, mkt, bucket, v)
            elif ctype in TAX_CHARGE_TYPES:
                pass  # tax pass-through, not part of merchant P&L revenue/cost
            else:
                add(d, "unclassified_other", v)
                warnings.add(f"unclassified ItemChargeList type: {ctype}")
        for promo in item.get("PromotionList", []) or []:
            add(d, "promotions", amt(promo.get("PromotionAmount")))
            madd(d, mkt, "promotions", amt(promo.get("PromotionAmount")))
        for fee in item.get("ItemFeeList", []) or []:
            ftype = fee.get("FeeType")
            v = amt(fee.get("FeeAmount"))
            diag.bump(diag.fee_types, f"ItemFeeList:{ftype}", v)
            bucket = FEE_BUCKET_MAP.get(ftype)
            if bucket == "fba_fulfillment_fees":
                st["fba"] += v
            elif bucket == "referral_fees":
                st["commission"] += v
            if bucket:
                add(d, bucket, v)
                madd(d, mkt, bucket, v)   # referral / FBA split; other_fees is not (postage adjustments share it)
                # order-date copy of the same fee (falls back to the posted day when the order
                # id is not in the report map, so no dollar is dropped)
                od = ORDER_DAYS.get(order_id) if order_id else None
                if od:
                    FEE_MAP["mapped_orders"].add(order_id)
                    target = daily.setdefault(od, new_daily_bucket())
                else:
                    if order_id:
                        FEE_MAP["unmapped_orders"].add(order_id)
                    FEE_MAP["unmapped_amount"] += v
                    target = d
                add(target, "ordered_" + bucket, v)
                madd(target, mkt, "ordered_" + bucket, v)
                sku_detail_add(target, sku, SKU_DETAIL_FEE.get(bucket, "oth"), v)   # v2.10: the same fee on the item's SKU
            else:
                add(d, "unclassified_other", v)
                warnings.add(f"unclassified ItemFeeList type: {ftype}")
    if order_ids:
        d["orders"] += len(order_ids)
        madd(d, mkt, "orders", len(order_ids))
    return order_ids


def _add_refund_units(d, item, market=None):
    """v2.8: units refunded per SKU on the refund's posted day (ShipmentItem.QuantityShipped is the
    refunded quantity in refund events; an item without it is counted in meta.sku_counts, not guessed).
    v2.9: the same units into markets[market].sku_refund_units."""
    SKU_COUNTS["refund_items"] += 1
    try:
        qty = int(item.get("QuantityShipped") or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0:
        SKU_COUNTS["refund_items_without_qty"] += 1
        return
    key = sku_key(item.get("SellerSKU"))
    if key == NO_SKU:
        SKU_COUNTS["refund_items_without_sku"] += 1
    units = add_sku_fields(d)[SKU_REFUND_FIELD]
    units[key] = units.get(key, 0) + qty
    if market is not None:
        munits = market_bucket(d, market)[SKU_REFUND_FIELD]
        munits[key] = munits.get(key, 0) + qty


def process_refund_event(ev, daily, warnings):
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    mkt = event_market(ev)   # v2.9
    for item in ev.get("ShipmentItemAdjustmentList", []) or []:
        _add_refund_units(d, item, mkt)
        for charge in item.get("ItemChargeAdjustmentList", []) or []:
            ctype = charge.get("ChargeType")
            v = amt(charge.get("ChargeAmount"))
            note_currency(mkt, charge.get("ChargeAmount"))
            diag.bump(diag.charge_types, f"RefundChargeList:{ctype}", v)
            bucket = REFUND_CHARGE_BUCKET_MAP.get(ctype)
            if bucket:
                add(d, bucket, v)
                madd(d, mkt, bucket, v)
                sku_detail_add(d, item.get("SellerSKU"), "rfd", v)   # v2.10 (every refund charge type maps to `refunds`)
            elif ctype in TAX_CHARGE_TYPES:
                pass
            else:
                add(d, "unclassified_other", v)
                warnings.add(f"unclassified refund charge type: {ctype}")
        for fee in item.get("ItemFeeAdjustmentList", []) or []:
            ftype = fee.get("FeeType")
            v = amt(fee.get("FeeAmount"))
            diag.bump(diag.fee_types, f"RefundFeeList:{ftype}", v)
            bucket = FEE_BUCKET_MAP.get(ftype)
            if bucket:
                add(d, bucket, v)   # signed: a refunded fee comes back positive and reduces the bucket
                madd(d, mkt, bucket, v)
                add(d, "refund_fee_adjustments", v)   # order-date view: shown with the refund, on the refund day
                madd(d, mkt, "refund_fee_adjustments", v)
                sku_detail_add(d, item.get("SellerSKU"), "rff", v)   # v2.10
            else:
                add(d, "unclassified_other", v)
                warnings.add(f"unclassified refund fee type: {ftype}")


def process_service_fee_event(ev, daily, warnings):
    # ServiceFeeEvent has no PostedDate in the Finances v0 schema -> dated by the query day.
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    reason = ev.get("FeeReason") or ev.get("FeeDescription") or ""
    for fee in ev.get("FeeList", []) or []:
        ftype = fee.get("FeeType")
        v = amt(fee.get("FeeAmount"))
        diag.bump(diag.service_fee_types, f"{ftype}" + (f" ({reason[:40]})" if reason else ""), v)
        bucket = SERVICE_FEE_BUCKET_MAP.get(ftype)
        if bucket:
            add(d, bucket, v)
            if ftype in PROMO_FEE_FIELD:
                add(d, PROMO_FEE_FIELD[ftype], v)   # v2.11: memo - the marketing part of service_fees
            if ftype == "FBAStorageFee":
                # Monthly inventory storage fee: Amazon posts it between the 7th and 15th for the
                # PREVIOUS month. Keep it on the posted day (cash view) and allocate it to the month stored.
                add(d, "fba_storage_posted", v)
                y, m = int(dk[:4]), int(dk[5:7])
                stored = f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
                MONTHLY_STORAGE[stored] = round(MONTHLY_STORAGE.get(stored, 0.0) + v, 2)
        else:
            # Unknown service fee: it is still a service-type charge, so keep it in
            # service_fees (not "other") and flag it so the mapping can be extended.
            add(d, "service_fees", v)
            warnings.add(f"unmapped service fee type (kept in service_fees): {ftype}")


def process_removal_shipment_event(ev, daily, warnings):
    """FBA removal orders: fees (Return/Disposal/Liquidation) are service-type costs;
    liquidation revenue is other income."""
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    for item in ev.get("RemovalShipmentItemList", []) or []:
        fee = amt(item.get("FeeAmount"))
        rev = amt(item.get("Revenue"))
        add(d, "service_fees", fee)
        add(d, "adjustments", rev)
        diag.bump(diag.service_fee_types, f"RemovalShipment:{ev.get('TransactionType') or 'fee'}", fee)
        if rev:
            diag.bump(diag.adjustment_types, "RemovalShipmentRevenue", rev)
        # TaxAmount is pass-through, ignored.


def process_removal_shipment_adjustment_event(ev, daily, warnings):
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    for item in ev.get("RemovalShipmentItemAdjustmentList", []) or []:
        rev = amt(item.get("RevenueAdjustment"))
        add(d, "adjustments", rev)
        diag.bump(diag.adjustment_types, "RemovalShipmentRevenueAdjustment", rev)


def process_product_ads_event(ev, daily, warnings):
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    invoice_amt = ev.get("invoiceAmount") or {}
    try:
        v = float(invoice_amt.get("amount", 0) or 0)
    except (TypeError, ValueError):
        v = 0.0
    ttype = (ev.get("transactionType") or "").lower()
    if ttype == "charge":
        add(d, "ad_spend", v)
    elif ttype == "refund":
        add(d, "ad_spend", -v)
    else:
        add(d, "unclassified_other", v)
        warnings.add(f"unclassified ProductAdsPayment transactionType: {ev.get('transactionType')}")


# AdjustmentEvent types that are NOT P&L:
#  - ReserveCredit / ReserveDebit: Amazon holding back and later releasing funds. Pure cash
#    flow; within any window they show up as a fake -$X one day and +$X another day.
CASHFLOW_ADJUSTMENT_TYPES = {"ReserveCredit", "ReserveDebit", "ReserveEvent"}
# AdjustmentEvent types that are real shipping costs (Amazon Buy Shipping postage for
# merchant-fulfilled / return labels) -> per-order "other fees", not reimbursements.
POSTAGE_ADJUSTMENT_PREFIXES = ("PostageBilling", "PostageRefund", "ReturnPostageBilling")


def process_adjustment_event(ev, daily, warnings):
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    v = amt(ev.get("AdjustmentAmount"))
    atype = str(ev.get("AdjustmentType") or "unknown")
    diag.bump(diag.adjustment_types, atype, v)
    if atype in CASHFLOW_ADJUSTMENT_TYPES:
        diag.ignored[f"Adjustment:{atype}"] = diag.ignored.get(f"Adjustment:{atype}", 0) + 1
        return
    if atype.startswith(POSTAGE_ADJUSTMENT_PREFIXES):
        add(d, "other_fees", v)
        return
    add(d, "adjustments", v)   # reimbursements, clawbacks, warehouse lost/damage, etc.


# Event lists that are deliberately NOT part of the P&L:
#  - DebtRecoveryEventList: Amazon collecting a negative balance - a cash movement whose
#    underlying charges were already recorded as fees/refunds; adding it would double count.
#  - RetrochargeEventList: retroactive TAX charges/reversals - tax is pass-through here.
#  - ChargebackEventList / GuaranteeClaimEventList: same shape as refunds and would be
#    handled below if they ever appear (they are processed like refunds).
CASHFLOW_ONLY_LISTS = {"DebtRecoveryEventList", "RetrochargeEventList", "LoanServicingEventList", "AdhocDisbursementEventList",
                       "PayWithAmazonEventList", "AffordabilityExpenseEventList",
                       "AffordabilityExpenseReversalEventList"}


def money_any(obj):
    """v2.11: an amount in any of the shapes the Finances API uses (Currency object in either case, or a number)."""
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return float(obj)
    if isinstance(obj, dict):
        for k in ("CurrencyAmount", "currencyAmount", "Amount", "amount"):
            if obj.get(k) is not None:
                try:
                    return float(obj.get(k) or 0)
                except (TypeError, ValueError):
                    return 0.0
    return 0.0


def promo_cost(total, kind, warnings):
    """v2.11: a Deal / Coupon payment is a charge to the seller. The API documents the amount but not its sign, so a
    charge is booked as a cost whatever sign it carries; an event whose type says it gives money back is booked as
    a credit. Every event is kept in meta.diagnostics.promo_events so the reading can be checked."""
    k = (kind or "").lower()
    if any(w in k for w in ("refund", "reversal", "reverse", "credit", "cancel")):
        return abs(total)
    if total > 0:
        warnings.add("promo payment with a positive amount booked as a cost: " + (kind or "?"))
    return -abs(total)


def process_seller_deal_payment_event(ev, daily, warnings):
    """v2.11: fees for running a Deal (Lightning / Best Deal), paid to Amazon -> service_fees + promo_fees_deal."""
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    g = lambda *ks: next((ev.get(k) for k in ks if ev.get(k) is not None), None)
    fee, tax, total = money_any(g("FeeAmount", "feeAmount")), money_any(g("TaxAmount", "taxAmount")), money_any(g("TotalAmount", "totalAmount"))
    if not total:
        total = fee + tax
    kind = f"{g('EventType', 'eventType') or ''} {g('FeeType', 'feeType') or ''}".strip()
    v = round(promo_cost(total, kind, warnings), 2)
    add(d, "service_fees", v)
    add(d, "promo_fees_deal", v)
    diag.bump(diag.service_fee_types, "SellerDealPayment:" + (g("FeeType", "feeType") or "fee"), v)
    diag.promo_events.append({"day": dk, "list": "SellerDealPayment", "type": kind, "fee": fee, "tax": tax, "total": total, "booked": v})


def process_coupon_payment_event(ev, daily, warnings):
    """v2.11: coupon clip / redemption charges, paid to Amazon -> service_fees + promo_fees_coupon."""
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    fc, cc = ev.get("FeeComponent") or ev.get("feeComponent") or {}, ev.get("ChargeComponent") or ev.get("chargeComponent") or {}
    fee = money_any(fc.get("FeeAmount") or fc.get("feeAmount"))
    charge = money_any(cc.get("ChargeAmount") or cc.get("chargeAmount"))
    total = money_any(ev.get("TotalAmount") or ev.get("totalAmount")) or (fee + charge)
    kind = f"{fc.get('FeeType') or fc.get('feeType') or ''} {cc.get('ChargeType') or cc.get('chargeType') or ''}".strip() or "coupon"
    v = round(promo_cost(total, kind, warnings), 2)
    add(d, "service_fees", v)
    add(d, "promo_fees_coupon", v)
    diag.bump(diag.service_fee_types, "CouponPayment:" + (fc.get("FeeType") or cc.get("ChargeType") or "fee"), v)
    diag.promo_events.append({"day": dk, "list": "CouponPayment", "type": kind, "count": ev.get("ClipOrRedemptionCount"), "fee": fee, "charge": charge, "total": total, "booked": v})


def process_safet_reimbursement_event(ev, daily, warnings):
    """SAFE-T claim reimbursements: Amazon pays the seller back - other income."""
    dk = event_day(ev)
    if not dk:
        return
    d = daily.setdefault(dk, new_daily_bucket())
    v = amt(ev.get("ReimbursedAmount"))
    add(d, "adjustments", v)
    diag.bump(diag.adjustment_types, "SAFETReimbursement", v)


def fetch_all_financial_events(access_token, window_start, window_end, daily, warnings):
    """Fetch the window ONE CALENDAR DAY (UTC) AT A TIME. Amazon filters every event list by
    its posting time even for event types whose JSON carries no PostedDate (ServiceFeeEvent =
    subscription + FBA storage fees, DebtRecoveryEvent...), so a one-day query window is what
    lets those events be dated. Request count is about the same as one big window: the
    paging is per 100 events either way, plus one call per day."""
    global _current_day
    events_count = 0
    # Calendar days in REPORT_TZ: local midnight -> UTC for the PostedAfter/PostedBefore filter.
    day_start = window_start.astimezone(REPORT_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    while day_start.astimezone(timezone.utc) < window_end:
        day_end = min(day_start + timedelta(days=1), window_end.astimezone(REPORT_TZ))
        _current_day = day_start.strftime("%Y-%m-%d")
        daily.setdefault(_current_day, new_daily_bucket())   # a day with no events still exists
        events_count += _fetch_window(access_token, iso(day_start.astimezone(timezone.utc)),
                                      iso(day_end.astimezone(timezone.utc)), daily, warnings)
        day_start += timedelta(days=1)
    _current_day = None
    return events_count


def _fetch_window(access_token, posted_after, posted_before, daily, warnings):
    params = {
        "PostedAfter": posted_after,
        "PostedBefore": posted_before,
        "MaxResultsPerPage": 100,
    }
    next_token = None
    events_count = 0
    page = 0
    while True:
        page += 1
        if next_token:
            call_params = {"NextToken": next_token}
            path = "/finances/v0/financialEvents"
        else:
            call_params = params
            path = "/finances/v0/financialEvents"
        resp = sp_api_get(path, access_token, call_params)
        payload = resp.get("payload", {})
        fe = payload.get("FinancialEvents", {})

        # Count every event list Amazon returns (even empty ones) so the diagnostics show
        # exactly what the API is sending for this account and window.
        for key, val in fe.items():
            if isinstance(val, list):
                diag.event_lists[key] = diag.event_lists.get(key, 0) + len(val)

        handlers = {
            "ShipmentEventList": process_shipment_event,
            "RefundEventList": process_refund_event,
            # Chargebacks and A-to-z guarantee claims have the same shape as refunds.
            "ChargebackEventList": process_refund_event,
            "GuaranteeClaimEventList": process_refund_event,
            "ServiceFeeEventList": process_service_fee_event,
            "ProductAdsPaymentEventList": process_product_ads_event,
            "AdjustmentEventList": process_adjustment_event,
            "RemovalShipmentEventList": process_removal_shipment_event,
            "RemovalShipmentAdjustmentEventList": process_removal_shipment_adjustment_event,
            "SAFETReimbursementEventList": process_safet_reimbursement_event,
            "SellerDealPaymentEventList": process_seller_deal_payment_event,   # v2.11
            "CouponPaymentEventList": process_coupon_payment_event,             # v2.11
        }
        for key, fn in handlers.items():
            for ev in fe.get(key, []) or []:
                fn(ev, daily, warnings)
                events_count += 1

        for key, val in fe.items():
            if key in handlers or not val:
                continue
            if key in CASHFLOW_ONLY_LISTS:
                diag.ignored[key] = diag.ignored.get(key, 0) + len(val)
            else:
                warnings.add(f"unhandled event list present: {key} ({len(val)} items)")

        next_token = payload.get("NextToken")
        if not next_token:
            break
    log(f"{_current_day}: {events_count} events in {page} page(s)")
    return events_count


# ---------------------------------------------------------------------------------------
# Reports API: "All Orders by order date" (sales the way Seller Central / Sellerboard count)
# ---------------------------------------------------------------------------------------
def sp_api_post(path, access_token, body, max_retries=5):
    url = f"{SP_API_HOST}{path}"
    data = json.dumps(body).encode()
    for attempt in range(1, max_retries + 1):
        rl.wait()
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("x-amz-access-token", access_token)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            err = e.read().decode(errors="replace")
            if e.code == 429 or e.code >= 500:
                backoff = min(60, 5 * attempt)
                log(f"HTTP {e.code} on POST {path}, retry {attempt}/{max_retries} in {backoff}s: {err[:300]}")
                time.sleep(backoff)
                continue
            log(f"HTTP {e.code} on POST {path}: {err[:500]}")
            raise
    raise RuntimeError(f"Exceeded retries calling POST {path}")


def download_report_document(access_token, document_id):
    doc = sp_api_get(f"/reports/2021-06-30/documents/{document_id}", access_token)
    url = doc.get("url")
    if not url:
        raise RuntimeError("report document has no download url")
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    if (doc.get("compressionAlgorithm") or "").upper() == "GZIP":
        raw = gzip.decompress(raw)
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def request_orders_report(access_token, start, end):
    """Create the report, wait for DONE, return the TSV text (or None on FATAL/CANCELLED/timeout)."""
    body = {
        "reportType": ORDERS_REPORT_TYPE,
        "marketplaceIds": MARKETPLACE_IDS,
        "dataStartTime": iso(start),
        "dataEndTime": iso(end),
    }
    created = sp_api_post("/reports/2021-06-30/reports", access_token, body)
    report_id = created.get("reportId")
    if not report_id:
        raise RuntimeError(f"createReport returned no reportId: {json.dumps(created)[:300]}")
    log(f"orders report {report_id} requested for {body['dataStartTime']}..{body['dataEndTime']}")
    waited = 0
    while waited <= ORDERS_REPORT_MAX_WAIT:
        time.sleep(ORDERS_REPORT_POLL_SECONDS)
        waited += ORDERS_REPORT_POLL_SECONDS
        status = sp_api_get(f"/reports/2021-06-30/reports/{report_id}", access_token)
        state = status.get("processingStatus")
        if state == "DONE":
            log(f"orders report {report_id} DONE after ~{waited}s")
            return download_report_document(access_token, status["reportDocumentId"])
        if state in ("CANCELLED", "FATAL"):
            log(f"orders report {report_id} ended {state} - Amazon returns CANCELLED when the range has no orders, FATAL on errors")
            return "" if state == "CANCELLED" else None
    log(f"orders report {report_id} still not DONE after {ORDERS_REPORT_MAX_WAIT}s - giving up on this chunk")
    return None


def _num(v):
    try:
        return float((v or "").replace(",", "").strip() or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _count_order_status(daily, stats, order_id, day, status, market=None):
    """v2.8 order funnel: each Amazon.com order id once, on its purchase day, by the report's
    order-status (Shipped / PartiallyShipped / Cancelled / Pending / Unshipped / Shipping).
    v2.9: the same counters in markets[market] (an order has one sales-channel, so one market)."""
    seen = stats.setdefault("_status_seen", {})
    if seen.get(order_id) == day:
        return
    seen[order_id] = day
    d = add_sku_fields(daily.setdefault(day, new_daily_bucket()))
    targets = [d, market_bucket(d, market if market is not None else DEFAULT_MARKET)]
    for t in targets:
        t["orders_placed"] += 1
    s = status.lower().replace(" ", "")
    if s == "shipped":
        for t in targets:
            t["orders_fulfilled"] += 1
    elif s == "partiallyshipped":
        for t in targets:
            t["orders_partially_fulfilled"] += 1
    elif s in ("cancelled", "canceled"):
        for t in targets:
            t["orders_cancelled"] += 1


def ingest_orders_report(tsv_text, daily, warnings, stats):
    """Fold report rows (one per order line) into daily[order_day].ordered_*."""
    if not tsv_text or not tsv_text.strip():
        return 0
    reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
    headers = [h.strip().lower() for h in (reader.fieldnames or [])]
    reader.fieldnames = headers
    need = {"amazon-order-id", "purchase-date", "order-status", "quantity", "item-price"}
    missing = need - set(headers)
    if missing:
        warnings.add(f"orders report missing columns: {sorted(missing)}")
        return 0
    rows = 0
    seen_orders = stats.setdefault("_order_days", {})   # order id -> (day, channel) for distinct counting
    for row in reader:
        rows += 1
        status = (row.get("order-status") or "").strip()
        item_status = (row.get("item-status") or "").strip()
        cancelled = status.lower() == "cancelled" or item_status.lower() == "cancelled"
        day = day_key((row.get("purchase-date") or "").strip())
        if not day or len(day) != 10:
            warnings.add("orders report row without purchase-date")
            continue
        order_id = (row.get("amazon-order-id") or "").strip()
        if order_id:
            ORDER_DAYS[order_id] = day        # fees of this order (whenever it ships) are booked on this day
        channel = (row.get("sales-channel") or "").strip()   # column guarded: missing -> "" (-> default market, not MCF)
        mcf = channel.lower() == "non-amazon"
        # v2.9: the row's market - Amazon.com -> US, Amazon.ca -> CA ...; MCF rows and rows without a
        # sales-channel -> DEFAULT_MARKET (country of MARKETPLACE_IDS[0])
        mkt = DEFAULT_MARKET if mcf else market_of(channel, "report")
        # v2.8 funnel: counted BEFORE the cancelled skip (a cancelled order is placed + cancelled),
        # Amazon.com channel only, inside the published range (same scope as ordered_orders)
        if order_id and not mcf \
                and not (KEEP_RANGE[0] and (day < KEEP_RANGE[0] or day > KEEP_RANGE[1])):
            _count_order_status(daily, stats, order_id, day, status, mkt)
        if cancelled:
            stats["cancelled_lines"] = stats.get("cancelled_lines", 0) + 1
            continue
        if KEEP_RANGE[0] and (day < KEEP_RANGE[0] or day > KEEP_RANGE[1]):
            continue                          # look-back / look-ahead rows: only needed for the order map
        d = daily.setdefault(day, new_daily_bucket())
        qty = int(_num(row.get("quantity")))
        if mcf:
            add(d, "mcf_units", qty)
            madd(d, mkt, "mcf_units", qty)
            if order_id and seen_orders.get(order_id) != (day, "mcf"):
                seen_orders[order_id] = (day, "mcf")
                add(d, "mcf_orders", 1)
                madd(d, mkt, "mcf_orders", 1)
            continue
        price_raw = (row.get("item-price") or "").strip()
        if status.lower() == "pending" and price_raw == "":
            add(d, "ordered_pending_units", qty)   # price not released by Amazon yet - counted as units only
            madd(d, mkt, "ordered_pending_units", qty)
            stats["pending_no_price_lines"] = stats.get("pending_no_price_lines", 0) + 1
        add(d, "ordered_sales", _num(price_raw))
        madd(d, mkt, "ordered_sales", _num(price_raw))
        add(d, "ordered_shipping", _num(row.get("shipping-price")) + _num(row.get("gift-wrap-price")))
        madd(d, mkt, "ordered_shipping", _num(row.get("shipping-price")) + _num(row.get("gift-wrap-price")))
        add(d, "ordered_promotions", _num(row.get("item-promotion-discount")) + _num(row.get("ship-promotion-discount")))
        madd(d, mkt, "ordered_promotions", _num(row.get("item-promotion-discount")) + _num(row.get("ship-promotion-discount")))
        add(d, "ordered_units", qty)
        madd(d, mkt, "ordered_units", qty)
        # v2.8: the same line, per SKU (item-price is the LINE total, so sku_sales sums it as-is;
        # per day: sum(sku_units) == ordered_units and sum(sku_sales) == ordered_sales)
        skey = sku_key(row.get("sku"))
        SKU_COUNTS["report_lines"] += 1
        if skey == NO_SKU:
            SKU_COUNTS["report_lines_without_sku"] += 1
        add_sku_fields(d)
        mb = market_bucket(d, mkt)   # v2.9: the same per-SKU line inside the market bucket
        if qty > 0:
            d["sku_units"][skey] = d["sku_units"].get(skey, 0) + qty
            mb["sku_units"][skey] = mb["sku_units"].get(skey, 0) + qty
        else:
            SKU_COUNTS["report_lines_zero_qty"] += 1
        d["sku_sales"][skey] = d["sku_sales"].get(skey, 0.0) + _num(price_raw)
        mb["sku_sales"][skey] = mb["sku_sales"].get(skey, 0.0) + _num(price_raw)
        # v2.10: the line's own promotion discount and shipping charged (the amounts ordered_promotions / ordered_shipping add up)
        sku_detail_add(d, skey, "promo", _num(row.get("item-promotion-discount")) + _num(row.get("ship-promotion-discount")))
        sku_detail_add(d, skey, "ship", _num(row.get("shipping-price")) + _num(row.get("gift-wrap-price")))
        # v2.9.1: who ships this line (fulfilment_of) - merchant-fulfilled units pay no FBA fee
        ff_raw = (row.get("fulfillment-channel") or "").strip()
        ff = fulfilment_of(ff_raw)
        FULFILMENT_COUNTS["raw_values"][ff_raw or "(blank)"] = FULFILMENT_COUNTS["raw_values"].get(ff_raw or "(blank)", 0) + 1
        FULFILMENT_COUNTS[ff + "_units"] += qty
        if ff == "mfn":
            add(d, "ordered_units_mfn", qty)
            sku_detail_add(d, skey, "mfn", qty)   # v2.10
        elif ff == "unknown":
            warnings.add(f"orders report: fulfillment-channel value {ff_raw!r} not recognised - line treated as FBA")
        if order_id:
            ORDER_LINES.setdefault(order_id, []).append({
                "day": day, "sku": (row.get("sku") or "").strip(), "qty": qty, "price": _num(price_raw),
                "afn": ff != "mfn",   # FBA unless merchant-fulfilled
            })
        if order_id and seen_orders.get(order_id) != (day, "amz"):
            seen_orders[order_id] = (day, "amz")
            add(d, "ordered_orders", 1)
            madd(d, mkt, "ordered_orders", 1)
        note_currency(mkt, row.get("currency"))
        if (row.get("currency") or "").strip() not in ("", "USD"):
            warnings.add(f"orders report currency {row.get('currency')}")
    return rows


def probe_token_roles(access_token, refresh_token):
    """Endpoints chosen so each answer is decisive (never fatal):
      - FBA inventory summaries: roles Amazon Fulfillment / Inventory and Order Tracking / Product
        Listing ONLY (Finance and Accounting is NOT enough) -> proves whether the refresh token was
        generated after the new roles were saved.
      - reports list filtered to a Finance-role report (settlement) -> proves whether the Reports
        API works at all for this token.
      - reports list filtered to the All Orders report -> the exact permission createReport needs."""
    import hashlib
    fp = hashlib.sha256((refresh_token or "").encode()).hexdigest()[:10]
    log(f"token fingerprint sha256[:10]={fp} len={len(refresh_token or '')} (same fingerprint across runs = same secret)")
    mk = MARKETPLACE_IDS[0]
    probes = [
        ("fba_inventory", "FBA inventory (needs Inventory and Order Tracking / Amazon Fulfillment - Finance role is NOT enough)",
         "/fba/inventory/v1/summaries", {"details": "false", "granularityType": "Marketplace", "granularityId": mk, "marketplaceIds": mk}),
        ("reports_finance", "reports list, settlement report (Finance and Accounting role)",
         "/reports/2021-06-30/reports", {"reportTypes": "GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE", "pageSize": 1}),
        ("reports_orders", "reports list, All Orders report (Inventory and Order Tracking role)",
         "/reports/2021-06-30/reports", {"reportTypes": ORDERS_REPORT_TYPE, "pageSize": 1}),
    ]
    result = {}
    for key, label, path, params in probes:
        try:
            sp_api_get(path, access_token, params)
            result[key] = "OK"
        except urllib.error.HTTPError as e:
            result[key] = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            result[key] = f"error {str(e)[:80]}"
        log(f"role probe: {label} -> {result[key]}")
    return result


def fetch_orders_by_order_date(access_token, window_start, window_end, daily, warnings):
    """Ask Amazon for the All Orders report in <= ORDERS_REPORT_CHUNK_DAYS chunks and ingest it.
    Any failure is a warning, never fatal: the Finances numbers still publish."""
    stats = {"reports": 0, "rows": 0}
    chunk_start = window_start
    ok = True
    while chunk_start < window_end:
        chunk_end = min(chunk_start + timedelta(days=ORDERS_REPORT_CHUNK_DAYS), window_end)
        try:
            text = request_orders_report(access_token, chunk_start, chunk_end)
        except Exception as e:  # noqa: BLE001 - keep the Finances sync alive whatever the report does
            log(f"orders report failed for {iso(chunk_start)}..{iso(chunk_end)}: {str(e)[:300]}")
            warnings.add("orders report request failed (see log) - ordered_* fields incomplete")
            ok = False
            break
        if text is None:
            warnings.add("orders report FATAL/timeout - ordered_* fields incomplete")
            ok = False
            break
        stats["reports"] += 1
        stats["rows"] += ingest_orders_report(text, daily, warnings, stats)
        chunk_start = chunk_end
    stats.pop("_order_days", None)
    stats.pop("_status_seen", None)   # v2.8 working set, never published
    stats["complete"] = ok
    return stats


def sku_fee_rates():
    """Per-SKU real FBA fee per unit and referral rate from the posted shipments, plus account fallbacks."""
    tot_units = sum(v["units"] for v in SKU_STATS.values())
    tot_fba = sum(v["fba"] for v in SKU_STATS.values())
    tot_comm = sum(v["commission"] for v in SKU_STATS.values())
    tot_prin = sum(v["principal"] for v in SKU_STATS.values())
    fallback_fba = (-tot_fba / tot_units) if tot_units else 0.0          # fees are negative in the JSON -> positive cost
    fallback_rate = (-tot_comm / tot_prin) if tot_prin else 0.15
    rates = {}
    for sku, v in SKU_STATS.items():
        if not sku or v["units"] <= 0:
            continue
        rates[sku] = {"units": v["units"], "fba_per_unit": round(-v["fba"] / v["units"], 4),
                      "referral_rate": round(-v["commission"] / v["principal"], 4) if v["principal"] > 0 else round(fallback_rate, 4)}
    return rates, round(fallback_fba, 4), round(fallback_rate, 4)


def book_pending_fees(daily, today_key):
    """Order lines of the last PENDING_FEE_DAYS whose units have no posted fee yet: expected fees on the order day."""
    rates, fallback_fba, fallback_rate = sku_fee_rates()
    since = (datetime.strptime(today_key, "%Y-%m-%d") - timedelta(days=PENDING_FEE_DAYS)).strftime("%Y-%m-%d")
    stats = {"orders": 0, "lines": 0, "units": 0, "fba": 0.0, "referral": 0.0, "sku_rates": len(rates),
             "fallback_fba_per_unit": fallback_fba, "fallback_referral_rate": fallback_rate, "since": since, "days": PENDING_FEE_DAYS}
    for order_id, lines in ORDER_LINES.items():
        touched = False
        for ln in lines:
            if ln["day"] < since or ln["day"] > today_key or ln["day"] not in daily:
                continue
            pending_units = ln["qty"] - POSTED_UNITS.get((order_id, ln["sku"]), 0)
            if pending_units <= 0:
                continue
            r = rates.get(ln["sku"])
            fba_unit = r["fba_per_unit"] if r else fallback_fba
            rate = r["referral_rate"] if r else fallback_rate
            unit_price = ln["price"] / ln["qty"] if ln["qty"] else 0.0
            fba = pending_units * fba_unit if ln["afn"] else 0.0
            if not ln["afn"]:
                stats["units_mfn"] = stats.get("units_mfn", 0) + pending_units   # merchant-fulfilled: referral fee only
            ref = pending_units * unit_price * rate
            d = daily[ln["day"]]
            add(d, "ordered_fba_fulfillment_fees_pending", -round(fba, 2))   # same sign convention as the posted fees (negative = cost)
            add(d, "ordered_referral_fees_pending", -round(ref, 2))
            add(d, "ordered_units_pending_fees", pending_units)
            add(d, "ordered_lines_pending_fees", 1)
            sku_detail_add(d, ln["sku"], "fba_p", -round(fba, 2))   # v2.10: the same expected fees on the line's SKU
            sku_detail_add(d, ln["sku"], "ref_p", -round(ref, 2))
            sku_detail_add(d, ln["sku"], "u_p", pending_units)
            stats["lines"] += 1
            stats["units"] += pending_units
            stats["fba"] += fba
            stats["referral"] += ref
            touched = True
        if touched:
            stats["orders"] += 1
    stats["fba"] = round(stats["fba"], 2)
    stats["referral"] = round(stats["referral"], 2)
    return stats, rates


def compute_net_sales(daily):
    for d in daily.values():
        d["net_sales"] = round(
            d.get("gross_sales", 0) + d.get("refunds", 0) + d.get("promotions", 0)
            + d.get("shipping_credits", 0) + d.get("giftwrap_credits", 0),
            2,
        )
        for f in DAILY_FIELDS:
            if isinstance(d.get(f), float):
                d[f] = round(d[f], 2)


def sum_range(daily, start_key, end_key):
    out = new_daily_bucket()
    for k, d in daily.items():
        if start_key <= k <= end_key:
            for f in DAILY_FIELDS:
                out[f] += d.get(f, 0)
    for f in DAILY_FIELDS:
        out[f] = round(out[f], 2)
    return out


def main():
    client_id = os.environ.get("AMAZON_SP_API_CLIENT_ID")
    client_secret = os.environ.get("AMAZON_SP_API_CLIENT_SECRET")
    refresh_token = os.environ.get("AMAZON_SP_API_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        log("Missing one or more required env vars (AMAZON_SP_API_CLIENT_ID / _CLIENT_SECRET / _REFRESH_TOKEN)")
        sys.exit(1)

    log("Exchanging refresh token for access token...")
    access_token = get_access_token(client_id, client_secret, refresh_token)
    log("Got access token.")

    now = datetime.now(timezone.utc)
    now_local = now.astimezone(REPORT_TZ)
    today_key = now_local.strftime("%Y-%m-%d")
    # Amazon rejects a PostedBefore too close to "now" (clock-skew tolerance is only ~2 min);
    # back off by 5 minutes for safety margin.
    bf = backfill_range(today_key)
    local_midnight = lambda key: datetime.strptime(key, "%Y-%m-%d").replace(tzinfo=REPORT_TZ)
    if bf:
        mode = "backfill"
        keep_start, keep_end = bf[0], bf[1]
        window_start = local_midnight(keep_start).astimezone(timezone.utc)
        # Finances: FEE_LAG_DAYS beyond the range, so fees of orders placed inside the range but
        # shipped just after it can be booked on their order day. Those extra days are not published.
        window_end = min(now - timedelta(minutes=5),
                         (local_midnight(keep_end) + timedelta(days=1 + FEE_LAG_DAYS)).astimezone(timezone.utc))
    else:
        mode = "rolling"
        window_start = now - timedelta(days=WINDOW_DAYS)
        window_end = now - timedelta(minutes=5)
        ws_local = window_start.astimezone(REPORT_TZ)
        # the first day of the window is partial (now-45d is not midnight) -> publish from the next day
        keep_start = (ws_local + timedelta(days=1)).strftime("%Y-%m-%d") if ws_local.strftime("%H:%M") != "00:00" else ws_local.strftime("%Y-%m-%d")
        keep_end = today_key
    KEEP_RANGE[0], KEEP_RANGE[1] = keep_start, keep_end
    log(f"Report timezone {REPORT_TIMEZONE}; local now {now_local.strftime('%Y-%m-%d %H:%M')}; {mode} {keep_start}..{keep_end} "
        f"(finances fetched {window_start.astimezone(REPORT_TZ).strftime('%Y-%m-%d')}..{window_end.astimezone(REPORT_TZ).strftime('%Y-%m-%d')}); history from {HISTORY_START}")

    daily = {}
    warnings = set()
    orders_stats = {"enabled": False}
    if ORDERS_REPORT:
        # The All Orders report FIRST: it gives the order id -> purchase day map that books each
        # shipment's fees on the order day. Look back ORDER_MAP_LOOKBACK_DAYS before the range for
        # orders placed earlier but shipped inside it; look ahead as far as the finances window.
        od_start = (local_midnight(keep_start) - timedelta(days=ORDER_MAP_LOOKBACK_DAYS)).astimezone(timezone.utc)
        probes = probe_token_roles(access_token, refresh_token)
        od_end = (now - timedelta(minutes=2)) if mode == "rolling" else min(now - timedelta(minutes=2), window_end)
        orders_stats = fetch_orders_by_order_date(access_token, od_start, od_end, daily, warnings)
        orders_stats["enabled"] = True
        orders_stats["role_probes"] = probes
        if not orders_stats.get("complete"):
            inv, rep_fin, rep_ord = probes.get("fba_inventory", ""), probes.get("reports_finance", ""), probes.get("reports_orders", "")
            if inv.startswith("HTTP 403"):
                log("DIAGNOSIS: the refresh token in AMAZON_SP_API_REFRESH_TOKEN was generated BEFORE the new roles were saved on the app "
                    "(FBA inventory, which the old Finance role cannot open, is refused). Fix: Developer Console > app > Authorize > "
                    "'Authorize app' > copy the NEW refresh token > update the GitHub secret > run again.")
            elif rep_fin.startswith("HTTP 403") and rep_ord.startswith("HTTP 403"):
                log("DIAGNOSIS: token carries the new roles (FBA inventory OK) but the Reports API is refused for EVERY report type, "
                    "even Finance ones - the Reports API itself is blocked for this app/account, not a role problem. "
                    "Next: Amazon SP-API support case, or switch the order-date feed to the Orders API.")
            elif rep_ord.startswith("HTTP 403"):
                log("DIAGNOSIS: Reports API works for Finance reports but refuses the All Orders report - Amazon has not yet applied "
                    "the new role to this authorization. Usually clears within a few hours; if not, revoke the self-authorization "
                    "and authorize again.")
            else:
                log("DIAGNOSIS: probes pass but createReport still failed - see the HTTP error above (parameter or report-type issue).")
    total_events = fetch_all_financial_events(access_token, window_start, window_end, daily, warnings)
    # Only the complete days of the requested range are published: the partial first day of a
    # rolling window, the look-back/look-ahead days and any order day outside the range (fees of
    # orders placed before the range belong to the run that covered those days) are dropped.
    for k in [k for k in daily if k < keep_start or k > keep_end]:
        daily.pop(k, None)
    for k in (keep_start, keep_end):
        if k <= today_key:
            daily.setdefault(k, new_daily_bucket())
    compute_net_sales(daily)
    finalise_sku_fields(daily)   # v2.8: every published day carries the per-SKU / funnel keys (empty when nothing happened)
    finalise_markets(daily)      # v2.9: every published day carries `markets` (a zero bucket per configured marketplace when idle)
    pending_stats, sku_rates = book_pending_fees(daily, today_key)
    # v2.10: per-SKU money of every published day - only when the orders report (the per-line source) completed
    sku_detail_ok = bool(orders_stats.get("enabled") and orders_stats.get("complete"))
    sku_detail_gaps = finalise_sku_detail(daily, publish=sku_detail_ok)
    log(f"Per-SKU detail: {'published' if sku_detail_ok else 'NOT published (orders report incomplete)'} for {len(daily)} days; "
        f"largest gap to the day totals per key: {sku_detail_gaps or 'none'}")
    log(f"Pending fees (orders since {pending_stats['since']} not yet posted by Amazon): {pending_stats['orders']} orders / "
        f"{pending_stats['units']} units -> FBA {pending_stats['fba']:.2f} + referral {pending_stats['referral']:.2f} expected, "
        f"priced with {pending_stats['sku_rates']} SKU rates (fallback {pending_stats['fallback_fba_per_unit']}/unit, {pending_stats['fallback_referral_rate']*100:.1f}%)")
    log(f"Order-date fees: {len(FEE_MAP['mapped_orders'])} orders mapped to their purchase day, "
        f"{len(FEE_MAP['unmapped_orders'])} not in the report map (kept on the posted day, {FEE_MAP['unmapped_amount']:.2f}); "
        f"FBA storage fee months seen: {sorted(MONTHLY_STORAGE)}")

    # merge with the copy already in the repo: days outside the fetched range are kept
    fetched_start, fetched_end = keep_start, keep_end
    previous = history_previous(OUTPUT_PATH)
    monthly_storage = dict((previous or {}).get("monthly_storage_fees") or {})
    monthly_storage.update({k: v for k, v in MONTHLY_STORAGE.items() if k >= HISTORY_START[:7]})
    monthly_storage = dict(sorted(monthly_storage.items()))
    daily = history_merge(previous, daily, fetched_start, fetched_end)
    hist = history_meta(previous, mode, fetched_start, fetched_end, daily, today_key)
    log(f"History: {hist['first_day']}..{hist['last_day']} ({hist['days']} days, {hist['missing_count']} missing since {HISTORY_START})")

    month_key_prefix = now_local.strftime("%Y-%m")
    mtd_start = f"{month_key_prefix}-01"
    last30_start = (now_local - timedelta(days=30)).strftime("%Y-%m-%d")

    out = {
        "source": "amazon_sp_api",
        "generated_at": iso(now),
        "marketplaces": MARKETPLACE_IDS,
        "timezone": REPORT_TIMEZONE,
        "window_days": WINDOW_DAYS,
        "daily": daily,
        # FBA monthly inventory storage fee by the month the inventory was stored (Amazon posts it the
        # 7th-15th of the following month; the posted-day amount is also in daily[].fba_storage_posted).
        "monthly_storage_fees": monthly_storage,
        "totals": {
            "today": sum_range(daily, today_key, today_key),
            "mtd": sum_range(daily, mtd_start, today_key),
            "last_30d": sum_range(daily, last30_start, today_key),
        },
        "meta": {
            "events_processed": total_events,
            "warnings": sorted(warnings),
            "schema": 5,   # 2 = other_fees + giftwrap_credits + diagnostics; 3 = ordered_* fields by order date; 4 = ordered_* fees + monthly storage; 5 = *_pending expected fees per SKU
                           # (kept at 5 in v2.8 / v2.9: the dashboard compares it numerically; the per-SKU / funnel / market keys are announced by schema_info)
            "script_version": "2.11",   # 2.11 = Deal / Coupon / Vine fees as memo parts of service_fees (promo_fees_*), SellerDealPayment + CouponPayment events read; 2.10 = sku_detail: fees, pending fees, promotions, shipping, refunds and merchant-fulfilled units per SKU from each order line; 2.9.1 = fulfillment-channel read as Amazon/Merchant (FBM lines get no expected FBA fee) + ordered_units_mfn; 2.4 = All Orders report; 2.5 = history + backfill; 2.6 = fees by order date, FBA storage by month stored; 2.7 = pending fees priced per SKU; 2.8 = sku_units / sku_sales / sku_refund_units + order status counters per day; 2.9 = per-market split (daily[].markets)
            "schema_info": schema_info(daily),   # v2.8 (additive): first day carrying the per-SKU / funnel keys; v2.9: + markets_since
            "sku_counts": dict(SKU_COUNTS),      # v2.8: report lines / refund items read for them, and the ones without SKU or quantity
            "markets": market_meta(),            # v2.9: configured marketplaces, split / not-split fields, marketplace names + currencies seen
            "history": hist,
            "orders_report": orders_stats,
            "fulfilment": {   # v2.9.1: what the fulfillment-channel column said this run
                "raw_values": dict(sorted(FULFILMENT_COUNTS["raw_values"].items())),
                "afn_units": FULFILMENT_COUNTS["afn_units"], "mfn_units": FULFILMENT_COUNTS["mfn_units"],
                "unknown_units": FULFILMENT_COUNTS["unknown_units"],
                "basis": "All Orders report, column fulfillment-channel per order line (Amazon.com channel, not cancelled, published range): "
                         "Amazon / AFN = FBA; Merchant / MFN = merchant-fulfilled - no expected FBA fee, counted in daily ordered_units_mfn; "
                         "a value that is not recognised is treated as FBA and listed in warnings",
            },
            "sales_basis": {
                "ordered": "ordered_* = All Orders report by purchase date (Seller Central / Sellerboard basis), Amazon.com channel, cancelled excluded",
                "posted": "gross_sales / fees / refunds = Finances API by posted (ship) date",
            },
            "fee_basis": {
                "ordered_fees": "ordered_referral_fees / ordered_fba_fulfillment_fees / ordered_other_fees = the same ItemFeeList fees booked on the order's purchase day (order id -> day from the All Orders report; unmapped orders stay on the posted day)",
                "refund_fee_adjustments": "fees Amazon returns on refunds, on the refund's posted day",
                "fba_storage": "monthly_storage_fees[YYYY-MM] = FBAStorageFee posted the following month, allocated to the month stored; daily fba_storage_posted keeps the cash-day amount",
                "mapping": {"mapped_orders": len(FEE_MAP["mapped_orders"]), "unmapped_orders": len(FEE_MAP["unmapped_orders"]),
                            "unmapped_amount": round(FEE_MAP["unmapped_amount"], 2), "lookback_days": ORDER_MAP_LOOKBACK_DAYS, "fee_lag_days": FEE_LAG_DAYS},
                "pending": dict(pending_stats, note="ordered_*_pending = expected referral / FBA fee of order lines (last PENDING_FEE_DAYS) whose units Amazon has not posted fees for yet, "
                                                    "priced with the SKU's own posted fee per unit and referral rate (fallback: account averages); replaced by the real fee as Amazon posts it"),
            },
            "sku_fees": sku_rates,
            "sku_detail": {   # v2.10
                "published": sku_detail_ok, "days_this_run": len([1 for k in daily if fetched_start <= k <= fetched_end and "sku_detail" in daily[k]]),
                "max_gap": sku_detail_gaps,
                "keys": {"ref": "referral fee posted, order day", "fba": "FBA fulfilment fee posted, order day", "oth": "other item fees posted, order day",
                         "ref_p": "expected referral fee, not posted yet", "fba_p": "expected FBA fee, not posted yet", "u_p": "units with expected fees",
                         "promo": "promotion discounts of the lines", "ship": "shipping + gift wrap charged", "mfn": "merchant-fulfilled units",
                         "rfd": "refund charges, refund day", "rff": "fees returned with refunds, refund day"},
                "basis": "each value is read from the order line / shipment item / refund item of that SKU; per day they add up to the day fields named in the script (SKU_DETAIL_SUMS)",
            },
            "diagnostics": diag.as_dict(),
        },
    }

    os.makedirs(os.path.dirname(OUTPUT_PATH) or ".", exist_ok=True)
    with open(OUTPUT_PATH, "w") as f:
        json.dump(out, f, indent=2, sort_keys=True)
    log(f"Wrote {OUTPUT_PATH} ({total_events} events, {len(daily)} days in file, {len(warnings)} warning types).")


if __name__ == "__main__":
    main()
