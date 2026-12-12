// collect_storage_sku.js - toolkit v1.3 (2026-12-12). Run in Claude's browser on app.shipmonk.com (owner signed in). READ-ONLY.
//
// ShipMonk moved the "Storage Fees Capping Breakdown" report into the app (the old embedded Metabase report no longer
// loads). The app reads it with POST https://app.shipmonk.com/api/v1/reports/storage-fees-capping-breakdown/<endpoint>
//   body  {"paginator":{"page":N,"pageSize":1000},"filter":{"storageDay":{"greaterThanOrEquals":"YYYY-MM-DD","lessThanOrEquals":"YYYY-MM-DD"}}}
//   reply {status, data:{items:[...], has_next_page}}       (a query returns at most 5,000 rows: split the dates)
//   auth  Authorization: Bearer <localStorage.api_token>   (a JSON-quoted string; never print it)
// Endpoints used:
//   warehouse-daily-totals/list  storage_day, warehouse_name, true_storage_usd, capped_storage_usd, invoiced_usd, invoiced_approach
//                                -> what shipmonk_storage_daily.json -> daily holds (rows for build_shipmonk_billing.py --storage-blob:
//                                   cols STORAGE_DAY, WAREHOUSE_NAME, TRUE_STORAGE_USD_SUM, STORAGE_CAPPING_SUM, INVOICED_SUM, WINNING_STRATEGY)
//   storage-quantities/list      storage_day, warehouse_name, location_type (Small/Medium/Large/X-Large Bin, Pallet), per_day_rate, currency
//   sku-breakdown/list           storage_day, sku, warehouse_name, ideal_small/medium/large/x_large_bin_count, ideal_pallet_count
//                                (the bins and pallets each SKU needs; their totals are storage-quantities' ideal_quantity)
//
// This snippet builds the per-SKU split: for every day and warehouse, SKU cost = sum(ideal count x that day's rate of the
// location type), then scaled so the warehouse's SKUs add up to the amount ShipMonk invoiced for that warehouse and day.
// Result: window.__skuJob.out = {skus:[...], daily:{iso:[index, bp, index, bp, ...]}, check, monthly, meta}
//   bp = 1/10000 of the day's invoiced storage. Check before use: meta.unallocated_usd = 0, meta.rate_fallbacks = 0,
//   every check[iso][1] within 9,990..10,010, and monthly totals = the invoices' storage.
// Merge into the site file (it becomes the "sku" section, last key of shipmonk_storage_daily.json):
//   python3 build_shipmonk_billing.py --storage-prev shipmonk_storage_daily.json --inv-prev shipmonk_invoices.json \
//           --storage-blob BLOB.json --storage-sku SKU.json --out-dir OUT        (SKU.json = {skus, daily, first_day, last_day, ...})
//   Without --storage-sku the builder keeps the section of the previous file as it is.
// The run takes about 5-10 minutes for 18 months (about 70 requests); it runs in the page, poll window.__skuJob.state.
// For a refresh, FIRST can be the first day of the month before the file's sku.last_day: merge the new days over the old.
(() => {
  const FIRST = '2025-06-01';           // the report starts on 2025-06-01
  const LAST = new Date(Date.now() - 86400000).toISOString().slice(0, 10);   // yesterday (the report refreshes ~04:00 warehouse time)
  const J = window.__skuJob = { state: 'running', step: '', req: 0, rows: 0, err: null, t0: Date.now(), rateFallback: 0 };
  (async () => {
    const raw = localStorage.getItem('api_token'); let t = raw; try { const p = JSON.parse(raw); if (typeof p === 'string') t = p; } catch (e) {}
    const post = async (name, body) => {
      for (let a = 0; a < 4; a++) {
        const r = await fetch('/api/v1/reports/storage-fees-capping-breakdown/' + name, { method: 'POST', headers: { Authorization: 'Bearer ' + t, Accept: 'application/json', 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        J.req++;
        if (r.status === 200) return (await r.json()).data;
        if (r.status === 429 || r.status >= 500) { await new Promise(z => setTimeout(z, 3000 * (a + 1))); continue; }
        throw new Error(name + ' HTTP ' + r.status);
      }
      throw new Error(name + ' retries exhausted');
    };
    const all = async (name, from, to) => {
      const out = [];
      for (let p = 1; p < 500; p++) { const d = await post(name, { paginator: { page: p, pageSize: 1000 }, filter: { storageDay: { greaterThanOrEquals: from, lessThanOrEquals: to } } }); (d.items || []).forEach(x => out.push(x)); if (!d.has_next_page) break; }
      if (out.length >= 5000) throw new Error(name + ' ' + from + '..' + to + ' hit the 5,000-row cap - use a shorter range');
      return out;
    };
    const months = []; { let y = +FIRST.slice(0, 4), m = +FIRST.slice(5, 7); for (;;) { const mm = String(m).padStart(2, '0'), from = y + '-' + mm + '-01'; if (from > LAST) break; const end = new Date(Date.UTC(y, m, 0)).getUTCDate(), to0 = y + '-' + mm + '-' + String(end).padStart(2, '0'); months.push([from < FIRST ? FIRST : from, to0 > LAST ? LAST : to0]); if (++m > 12) { m = 1; y++; } } }
    const byChunks = async (name, n) => { const out = []; for (let i = 0; i < months.length; i += n) { J.step = name + ' ' + months[i][0]; (await all(name, months[i][0], months[Math.min(i + n, months.length) - 1][1])).forEach(x => out.push(x)); } return out; };
    const tot = await byChunks('warehouse-daily-totals/list', 9), rates = await byChunks('storage-quantities/list', 4);
    const inv = {}; tot.forEach(x => { (inv[x.storage_day] = inv[x.storage_day] || {})[x.warehouse_name] = parseFloat(x.invoiced_usd) || 0; });
    const rate = {}, byWT = {}, byDT = {};
    rates.forEach(x => { const v = parseFloat(x.per_day_rate); if (!(v > 0)) return; rate[x.storage_day + '|' + x.warehouse_name + '|' + x.location_type] = v; (byWT[x.warehouse_name + '|' + x.location_type] = byWT[x.warehouse_name + '|' + x.location_type] || []).push([x.storage_day, v]); if (x.currency === 'USD') byDT[x.storage_day + '|' + x.location_type] = v; });
    // a location type a warehouse did not use that day has no rate row: that warehouse's rate of the nearest day (45 days), else another warehouse's rate that day
    const rateOf = (day, wh, type) => { const v = rate[day + '|' + wh + '|' + type]; if (v) return v; J.rateFallback++; const a = byWT[wh + '|' + type]; let best = null; (a || []).forEach(p => { if (!best || Math.abs(Date.parse(p[0]) - Date.parse(day)) < Math.abs(Date.parse(best[0]) - Date.parse(day))) best = p; }); if (best && Math.abs(Date.parse(best[0]) - Date.parse(day)) <= 45 * 864e5) return best[1]; return byDT[day + '|' + type] || (best ? best[1] : 0); };
    const cost = {};   // day -> warehouse -> sku -> cost of the bins and pallets it needs
    for (const [from, to] of months) {
      J.step = 'sku-breakdown ' + from; const rows = await all('sku-breakdown/list', from, to); J.rows += rows.length;
      rows.forEach(x => { const day = x.storage_day, wh = x.warehouse_name, sku = String(x.sku || '').replace(/[\u0000-\u001f\u007f]/g, '').trim();
        let c = 0; [['Small Bin', x.ideal_small_bin_count], ['Medium Bin', x.ideal_medium_bin_count], ['Large Bin', x.ideal_large_bin_count], ['X-Large Bin', x.ideal_x_large_bin_count], ['Pallet', x.ideal_pallet_count]].forEach(([ty, q]) => { if (+q > 0) c += (+q) * rateOf(day, wh, ty); });
        const d = cost[day] = cost[day] || {}, w = d[wh] = d[wh] || {}; w[sku] = (w[sku] || 0) + c; });
    }
    J.step = 'build';
    const skuIdx = {}, skus = [], daily = {}, check = {}, monthly = {}; let unalloc = 0, noTotals = 0;
    Object.keys(inv).sort().forEach(day => {
      const g = inv[day], cw = cost[day] || {}, amt = {}, whs = Object.keys(g); let total = 0;
      if (whs.length === 1 && whs[0] === 'All Warehouses') {   // 06/2025: the report has one row for all warehouses
        const flat = {}; let S = 0; Object.values(cw).forEach(w => Object.entries(w).forEach(([s, c]) => { flat[s] = (flat[s] || 0) + c; S += c; }));
        if (S > 0) Object.entries(flat).forEach(([s, c]) => { amt[s] = c / S * g[whs[0]]; }); else unalloc += g[whs[0]];
        total = g[whs[0]];
      } else whs.forEach(wh => { if (wh === 'All Warehouses') return; const w = cw[wh] || {}; let S = 0; Object.values(w).forEach(c => { S += c; }); total += g[wh]; if (S > 0) Object.entries(w).forEach(([s, c]) => { amt[s] = (amt[s] || 0) + c / S * g[wh]; }); else unalloc += g[wh]; });
      Object.keys(cw).forEach(wh => { if (!(wh in g) && !('All Warehouses' in g)) noTotals++; });
      if (!(total > 0)) return;
      const arr = [], mo = monthly[day.slice(0, 7)] = monthly[day.slice(0, 7)] || {}; let sumBp = 0;
      Object.entries(amt).sort((a, b) => b[1] - a[1]).forEach(([s, a]) => { mo[s] = (mo[s] || 0) + a; const bp = Math.round(a / total * 10000); if (bp <= 0) return; if (!(s in skuIdx)) { skuIdx[s] = skus.length; skus.push(s); } arr.push(skuIdx[s], bp); sumBp += bp; });
      daily[day] = arr; check[day] = [Math.round(total * 100) / 100, sumBp];
    });
    Object.keys(monthly).forEach(m => Object.keys(monthly[m]).forEach(s => { monthly[m][s] = Math.round(monthly[m][s] * 100) / 100; }));
    const ds = Object.keys(daily).sort();
    J.out = { skus, daily, check, monthly, meta: { first_day: ds[0], last_day: ds[ds.length - 1], days: ds.length, rows: J.rows, requests: J.req, unallocated_usd: Math.round(unalloc * 100) / 100, wh_without_totals: noTotals, rate_fallbacks: J.rateFallback, totals_rows: tot.length, rate_rows: rates.length } };
    J.state = 'done'; J.ms = Date.now() - J.t0;
  })().catch(e => { J.state = 'error'; J.err = String(e && e.message || e); });
  return 'started - poll window.__skuJob.state / .step';
})()
