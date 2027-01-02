// Cattasaurus dashboard — "KPI Marketing" page (V12.31). Hand-written file, NOT produced by build_site.py (see site/README.md).
// Scores the Marketing department and its 14 people against the 2027 KPI decision (QĐ 22/2026/QĐ-TAT).
//  - money figures: the P&L's own aggregate, handed over by pnl.js (KPI_API.sum) -> always equal to the P&L / Marketing tabs
//  - Meta per person tag and month: data/meta_kpi_monthly.json (fetch_meta_ads.py)
//  - figures with no API (NPS, approved concepts, tested insights, SLA...): typed here, kept in private storage (/api/mktkpi)
// Every figure carries its source, and a KPI without a figure is shown as missing, never as zero.
// This file is in a PUBLIC repository: short names only, no salaries, no personal scores.
(function(){
  'use strict';
  let API = null, tv = (en, vi) => vi;
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  // ---------- the decision: plan, people, targets ----------
  const PLAN = {   // USD net revenue: Web = Shopify + TikTok Shop, Amazon = Amazon + Walmart. Q3 / Q4 are issued later: add the months here.
    '2027-01': {web: 542974, amz: 336512}, '2027-02': {web: 450423, amz: 203126}, '2027-03': {web: 437584, amz: 285520},
    '2027-04': {web: 697769, amz: 416242}, '2027-05': {web: 732047, amz: 237615}, '2027-06': {web: 577040, amz: 281177} };
  const START = '2027-01';
  const BASE = 'https://workflow.base.vn/';
  const LINK = {nps: BASE+'mkt01muctieuvanpsnoibo-15546', concept: BASE+'mkt02conceptquangcao-15545', insight: BASE+'mkt03testedinsight-15544', design: BASE+'mkt04yeucauthietkecreative-15547', creator: BASE+'mkt05chiphicreatortratay-15548', score: BASE+'kpiperformancemanagementpiptrackingcopy-15549'};
  const EDITORS = [['theanh','Thế Anh','ED-AnhNPT','Tín'],['tthanh','Tuấn Thành','ED-ThanhHT','Tín'],['mthanh','Minh Thành','ED-ThanhTM','Tín'],
    ['knguyen','Khải Nguyên','ED-NguyenNK','Thy'],['tthao','Thanh Thảo','ED-ThaoNTT','Thy'],['ntung','Nhật Tùng','ED-TungHN','Thy']];

  // ---------- helpers ----------
  const pad = n => String(n).padStart(2, '0');
  const monthEnd = m => { const [y, mo] = m.split('-').map(Number); return m + '-' + pad(new Date(Date.UTC(y, mo, 0)).getUTCDate()); };
  const addMonth = (m, n) => { const [y, mo] = m.split('-').map(Number), d = new Date(Date.UTC(y, mo - 1 + n, 1)); return d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1); };
  const quarterOf = m => { const q = Math.floor((+m.slice(5) - 1) / 3), a = m.slice(0, 5) + pad(q * 3 + 1); return {n: q + 1, months: [a, addMonth(a, 1), addMonth(a, 2)]}; };
  const mLabel = m => tv(['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+m.slice(5) - 1] + ' ' + m.slice(0, 4), 'T' + (+m.slice(5)) + '/' + m.slice(0, 4));
  const dLabel = iso => iso ? iso.slice(8, 10) + '/' + iso.slice(5, 7) : '';
  const num = (v, d) => v == null ? '—' : Number(v).toLocaleString('en-US', {minimumFractionDigits: d || 0, maximumFractionDigits: d == null ? 1 : d});
  const fmt = {usd: v => '$' + num(Math.round(v), 0), pct: v => num(v, 1) + '%', x: v => num(v, 2), n: v => num(v), s: v => num(v, 1) + ' ' + tv('s', 'giây'), pt: v => num(v, 1) + '/10'};
  const when = iso => { try { return new Date(iso).toLocaleString('vi-VN', {timeZone: 'Asia/Ho_Chi_Minh', hour: '2-digit', minute: '2-digit', day: '2-digit', month: '2-digit'}); } catch (e) { return ''; } };
  const div = (a, b) => b > 0 ? a / b : null;
  // completion of one KPI, 0..1.5: below the floor -> 0, capped at 150% (or the KPI's own cap)
  const complete = (k, v, target) => { if (v == null || !(target > 0)) return null;
    if (k.floor != null && v < k.floor) return 0;
    const c = k.inverse ? (v > 0 ? target / v : 1.5) : v / target;
    return Math.max(0, Math.min(k.cap || 1.5, c)); };
  const kSpend = v => v >= 1e5 ? 1.5 : v >= 8e4 ? 1.4 : v >= 6e4 ? 1.3 : v >= 4e4 ? 1.2 : v >= 2e4 ? 1.1 : 1;
  const kRoas = v => v == null ? 1 : v >= 2.8 ? 1.5 : v >= 2.6 ? 1.4 : v >= 2.4 ? 1.3 : v >= 2.2 ? 1.2 : v >= 2 ? 1.1 : 1;
  const kOf = (spend, roas) => Math.round(Math.sqrt(kSpend(spend) * kRoas(roas)) * 100) / 100;
  const grade = s => s >= 105 ? ['ok', tv('Exceeds', 'Vượt kỳ vọng')] : s >= 80 ? ['ok', tv('Meets', 'Đạt')] : s >= 65 ? ['warn', tv('Needs improvement', 'Cần cải thiện')] : ['bad', tv('Below', 'Không đạt')];

  // ---------- manual figures ----------
  const STORE = {months: {}, canEdit: false, at: 0, err: '', busy: false};
  const mv = (m, id) => { const r = STORE.months[m] && STORE.months[m].values[id]; return r ? r.v : null; };
  const mSum = (m, ids) => { const v = ids.map(i => mv(m, i)).filter(x => x != null); return v.length ? v.reduce((a, b) => a + b, 0) : null; };
  async function loadStore(months){
    if (STORE.busy) return; STORE.busy = true;
    try { const r = await fetch('/api/mktkpi?months=' + months.join(','), {credentials: 'same-origin', headers: {'X-Requested-With': 'ctu'}, cache: 'no-store'});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const j = await r.json(); Object.assign(STORE.months, j.months); STORE.canEdit = !!j.can_edit; STORE.err = ''; }
    catch (e) { STORE.err = String(e && e.message || e); }
    STORE.at = Date.now(); STORE.busy = false;
  }
  // form definition: [id, label en, label vi, unit, max]
  const FORM = [
    {who: 'An', rows: [['an.bonus','Team bonuses HR14, HR19, HR21','Thưởng HR14, HR19, HR21 của đội','USD'],['an.qbonus','Quarterly KPI bonus (left out of the profit gate)','Thưởng Quý theo KPI (không tính vào cổng lợi nhuận)','USD']]},
    ...[['tin','Tín'],['thy','Thy']].map(([k, n]) => ({who: n, link: LINK.concept, rows: [[k+'.video','Video concepts approved and live','Concept video đã duyệt và lên ads','n'],[k+'.image','Image concepts approved and live','Concept ảnh đã duyệt và lên ads','n'],[k+'.insight','Tested insights approved','Tested Insight được duyệt','n']]})),
    {who: tv('Video editors', 'Video Editor'), vi: 'Video Editor', en: 'Video editors', link: LINK.nps, rows: EDITORS.flatMap(e => [[e[0]+'.nps', e[1]+': internal NPS', e[1]+': NPS nội bộ', '/10', 10], [e[0]+'.watch', e[1]+': average watch time (only while Meta gives none)', e[1]+': thời gian xem TB (chỉ khi chưa có số Meta)', 's']])},
    {who: 'Đức', link: LINK.nps, rows: [['duc.nps_tin','NPS scored by Tín','NPS do Tín chấm','/10',10],['duc.nps_thy','NPS scored by Thy','NPS do Thy chấm','/10',10]]},
    {who: 'Tuấn', link: LINK.design, rows: [['tuan.total','Design tasks assigned','Số đầu việc được giao','n'],['tuan.done','Design tasks on time','Số đầu việc giao đúng hạn','n'],['tuan.nps_ka','NPS scored by Kim Anh','NPS do Kim Anh chấm','/10',10],['tuan.nps_my','NPS scored by My','NPS do My chấm','/10',10],['tuan.nps_nhu','NPS scored by Như','NPS do Như chấm','/10',10],['tuan.eff','Design budget efficiency (100% until the price list is issued)','Hiệu quả ngân sách thiết kế (100% khi chưa có bảng đơn giá)','%',150]]},
    {who: 'My', link: LINK.insight, rows: [['my.insight','Tested insights approved','Tested Insight được duyệt','n']]},
    {who: 'Như', link: LINK.creator, rows: [['nhu.cost','Creator costs paid by hand, not on the dashboard yet','Chi phí creator trả tay chưa có trên dashboard','USD'],['nhu.rev','Creator revenue outside Partnership ads and Snowball (codes, original creatives)','Doanh thu creator ngoài ads Partnership và Snowball (mã giảm giá, creative gốc)','USD'],['nhu.top5','Creator videos in the top 5 (confirmed)','Số video creator trong top 5 (đã xác nhận)','n',5],['nhu.insight','Tested insights approved','Tested Insight được duyệt','n']]},
  ];

  // ---------- data of one month ----------
  const PEND_KEYS = {meta: 'Meta', google: 'Google Ads', amazonads: 'Amazon Ads', tiktokads: 'TikTok Ads', applovin: 'AppLovin'};
  function costGroups(s, months){   // the 6 groups of the decision, same lines as the P&L
    const a = s.a, sl = s.sl || {};
    const manual = ids => months.reduce((t, m) => t + (mSum(m, ids) || 0), 0);
    return {
      ads: (a.ads.meta||0) + (a.ads.google||0) + (s.amzAds||0) + (a.ads.tiktokads||0) + (a.ads.applovin||0) + (a.walmartAds||0) + (s.dsp||0) + (a.amazonPromoFees||0),
      creator: (a.snowballCommission||0) + (a.mktCreator||0) + (a.mktSamples||0) + (a.tiktokAffiliate||0),
      agency: (a.mktAgency||0) + (a.mktOther||0),
      soft: (a.klaviyoCost||0) + (sl.tools||0) + (sl.ai||0),
      bonus: manual(['an.bonus']), qbonus: manual(['an.qbonus']),
      market: (a.amazonReferralFeesReal||0) + (a.walmartFees||0) + (a.tiktokFees||0) + (a.tiktokSmart||0) };
  }
  const gTotal = (g, withQ) => g.ads + g.creator + g.agency + g.soft + g.bonus + g.market + (withQ ? g.qbonus : 0);
  const revOf = s => ({web: s.ce.shopify.net + s.ce.tiktok.net, amz: s.ce.amazon.net + s.ce.walmart.net, all: s.a.netRevenue});
  function tagRow(month, tag){   // case-insensitive: CS-TinQT = cs-tinqt, but never CS-TinQTED
    const r = (API.meta() && API.meta().months || {})[month]; if (!r) return null;
    const out = {spend: 0, value: 0, impr: 0, v_impr: 0, v3: 0, w_s: 0, w_n: 0, ads: 0, new_video: 0, new_image: 0}; let hit = false;
    Object.keys(r.tags || {}).forEach(k => { if (k.toLowerCase() === tag.toLowerCase()) { hit = true; Object.keys(out).forEach(f => { out[f] += r.tags[k][f] || 0; }); } });
    return hit ? out : null;
  }
  function gate(ratio, revShare){   // profit gate of the quarter (bonus appendix)
    const L = [[40, 'ok', tv('Exceeds', 'Vượt')],[44.2, 'ok', tv('Meets', 'Đạt')],[47.2, 'warn', tv('Needs improvement', 'Cần cải thiện')],[51.2, 'bad', tv('Below', 'Không đạt')],[1e9, 'bad', tv('Fail', 'Điểm liệt')]];
    let i = L.findIndex(x => ratio <= x[0] + 1e-9); const capped = revShare != null && revShare < 85 && i < 2; if (capped) i = 2;
    return {cls: L[i][1], label: L[i][2], capped};
  }

  function compute(month){
    const today = API.today(), running = today.slice(0, 7) === month, end = monthEnd(month), s = API.sum(month + '-01', end);
    if (!s) return null;
    const dim = +end.slice(8), share = running ? Math.min(1, (+today.slice(8) - 1 + API.dayShare()) / dim) : 1;
    const Q = quarterOf(month), qm = Q.months.filter(m => m <= month), q = API.sum(Q.months[0] + '-01', end);
    const plan = PLAN[month] || null, planSum = (ms, f) => ms.every(m => PLAN[m]) ? ms.reduce((t, m) => t + f(PLAN[m]), 0) : null;
    const tot = p => p.web + p.amz;
    const rev = revOf(s), qrev = revOf(q), g = costGroups(s, [month]), qg = costGroups(q, qm);
    const before = qm.slice(0, -1), planQtd = plan && planSum(before, tot) != null ? planSum(before, tot) + tot(plan) : null, planQnow = planQtd == null ? null : planQtd - tot(plan) * (1 - share);
    // an ad source that stopped short inside the month: say so, and never divide by a cost that is not there yet
    const pend = Object.keys(s.pend || {}).filter(k => PEND_KEYS[k] && s.pend[k] >= addMonth(month, -1) + '-20');
    const pendTxt = pend.length ? tv('Cost not complete yet: ', 'Chi phí chưa đủ: ') + pend.map(k => PEND_KEYS[k] + tv(' up to ', ' mới đến ') + dLabel(s.pend[k])).join(', ') : '';
    const metaAt = (API.meta() && API.meta().months || {})[month], metaTxt = metaAt ? tv('Meta as of ', 'Meta lúc ') + when(metaAt.updated_at) : '';
    const people = [];
    const AUTO = 'auto', HAND = 'hand', PART = 'part';
    // k = {n: [en, vi], w: weight %, t: target, u: unit, v: value, src, pace: compare with the elapsed share, floor, inverse, cap, note, c: completion computed elsewhere}
    const person = (id, name, role, kpis, extra) => {
      const P = Object.assign({id, name, role, k: null}, extra || {});
      P.kpis = kpis.map(k => { const t = k.pace && running && k.t != null ? k.t * share : k.t;
        const c = k.c !== undefined ? k.c : complete(k, k.v, t);
        return Object.assign({}, k, {tNow: k.pace && running ? t : null, c, pts: c == null ? null : c * k.w}); });
      P.have = P.kpis.reduce((x, k) => x + (k.c == null ? 0 : k.w), 0);
      const raw = P.kpis.reduce((x, k) => x + (k.pts || 0), 0);
      P.raw = raw; P.score = P.have ? raw * (P.k || 1) : null; P.rate = P.have ? raw / P.have * 100 * (P.k || 1) : null;
      P.full = P.have === 100; people.push(P); return P; };
    const H = (id, link) => ({src: HAND, ids: [].concat(id), link});

    // Head of department: quarter to date, both figures
    const qRatio = div(gTotal(qg, true), qrev.all);
    const revNow = complete({}, qrev.all, planQnow);
    person('an', 'An', tv('Head of Marketing', 'Trưởng phòng'), [
      {n: ['Net revenue, quarter to date','Doanh thu thuần lũy kế Quý'], w: 50, t: planQtd, v: qrev.all, u: 'usd', src: AUTO, c: revNow, now: running ? planQnow : null, none: planQtd == null ? tv('plan not issued', 'chưa ban hành kế hoạch') : ''},
      {n: ['Marketing cost ÷ net revenue, quarter to date','Chi phí Marketing ÷ doanh thu thuần, lũy kế Quý'], w: 50, t: 40, v: qRatio == null ? null : qRatio * 100, u: 'pct', inverse: true, src: pend.length || qm.some(m => mv(m, 'an.bonus') == null) ? PART : AUTO,
        note: [pendTxt, qm.some(m => mv(m, 'an.bonus') == null) ? tv('team bonuses not entered yet', 'chưa nhập thưởng của đội') : ''].filter(Boolean).join('; ')} ]);

    [['tin','Tín','CS-TinQT',48],['thy','Thy','CS-ThyTMX',48]].forEach(([id, name, tag, vids]) => { const r = tagRow(month, tag);
      person(id, name, 'Content Strategist', [
        {n: ['Team Meta ROAS','ROAS Meta của team'], w: 30, t: 2.5, floor: 1.2, v: r ? div(r.value, r.spend) : null, u: 'x', src: AUTO, note: r ? tv('spend ', 'đã chi ') + API.money(r.spend, {compact: true}) : ''},
        {n: ['Video concepts','Concept video'], w: 15, t: vids, v: mv(month, id+'.video'), u: 'n', pace: true, ...H(id+'.video', LINK.concept), note: r ? tv('Meta sees ', 'Meta thấy ') + r.new_video + tv(' new videos with this tag', ' video mới mang tag này') : ''},
        {n: ['Image concepts','Concept ảnh'], w: 15, t: 30, v: mv(month, id+'.image'), u: 'n', pace: true, ...H(id+'.image', LINK.concept), note: r ? tv('Meta sees ', 'Meta thấy ') + r.new_image + tv(' new images with this tag', ' ảnh mới mang tag này') : ''},
        {n: ['Tested insights','Tested Insight'], w: 40, t: 10, v: mv(month, id+'.insight'), u: 'n', pace: true, ...H(id+'.insight', LINK.insight)} ], {tag}); });

    EDITORS.forEach(([id, name, tag, team]) => { const r = tagRow(month, tag), roas = r ? div(r.value, r.spend) : null, hook = r ? div(r.v3, r.impr) : null;
      const auto = r && r.w_n > 0 ? r.w_s / r.w_n : null, hand = mv(month, id+'.watch');
      person(id, name, tv('Video editor, team ', 'Video Editor, team ') + team, [
        {n: ['Hook rate','Hook rate'], w: 30, t: 44, v: hook == null ? null : hook * 100, u: 'pct', src: AUTO},
        {n: ['Average watch time','Thời gian xem trung bình'], w: 20, t: 9, v: auto != null ? auto : hand, u: 's', ...(auto != null || hand == null ? {src: AUTO} : H(id+'.watch')), none: tv('waiting for the next Meta sync', 'chờ lần đồng bộ Meta tới')},
        {n: ['Internal NPS','NPS nội bộ'], w: 50, t: 10, floor: 6.5, v: mv(month, id+'.nps'), u: 'pt', ...H(id+'.nps', LINK.nps)} ],
        {tag, k: r ? kOf(r.spend, roas) : 1, kNote: r ? tv('spend ', 'đã chi ') + API.money(r.spend, {compact: true}) + ', ROAS ' + num(roas, 2) : tv('no ad with this tag yet', 'chưa có ads mang tag này')}); });

    { const r = tagRow(month, 'DS-DucNV'), im = ['tin','thy'].map(x => mv(month, x+'.image')), t = 30 * share, fl = 20 * share;
      const c = im.every(x => x != null) ? im.map(x => x < fl ? 0 : Math.min(1.5, x / t)).reduce((a, b) => a + b, 0) / 2 : null;
      const n1 = mv(month, 'duc.nps_tin'), n2 = mv(month, 'duc.nps_thy');
      person('duc', 'Đức', 'Performance Designer', [
        {n: ['Image concepts, both teams','Concept ảnh của 2 team'], w: 30, t: 60, v: im.every(x => x != null) ? im[0] + im[1] : null, c, now: running ? t * 2 : null, u: 'n', ...H(['tin.image','thy.image'], LINK.concept), note: im.some(x => x != null) ? 'Tín ' + num(im[0]) + ', Thy ' + num(im[1]) : ''},
        {n: ['ROAS of own images','ROAS ads dùng ảnh của mình'], w: 25, t: 2.7, floor: 2, v: r ? div(r.value, r.spend) : null, u: 'x', src: AUTO, note: r ? tv('spend ', 'đã chi ') + API.money(r.spend, {compact: true}) : ''},
        {n: ['Internal NPS','NPS nội bộ'], w: 45, t: 10, floor: 6.5, cap: 1, v: n1 != null && n2 != null ? (n1 + n2) / 2 : null, u: 'pt', ...H(['duc.nps_tin','duc.nps_thy'], LINK.nps)} ], {tag: 'DS-DucNV'}); }

    { const tt = mv(month, 'tuan.total'), dn = mv(month, 'tuan.done'), np = ['ka','my','nhu'].map(x => mv(month, 'tuan.nps_'+x)), ef = mv(month, 'tuan.eff');
      person('tuan', 'Tuấn', 'Designer Creative', [
        {n: ['SLA, tasks on time','SLA, giao đúng hạn'], w: 30, t: 95, v: tt > 0 && dn != null ? dn / tt * 100 : null, u: 'pct', ...H(['tuan.total','tuan.done'], LINK.design), note: tt > 0 && dn != null ? num(dn) + '/' + num(tt) + tv(' tasks', ' đầu việc') : ''},
        {n: ['Internal NPS','NPS nội bộ'], w: 45, t: 9, v: np.every(x => x != null) ? np.reduce((a, b) => a + b, 0) / 3 : null, u: 'pt', ...H(['tuan.nps_ka','tuan.nps_my','tuan.nps_nhu'], LINK.nps)},
        {n: ['Design budget efficiency','Hiệu quả ngân sách thiết kế'], w: 25, t: 100, v: ef == null ? 100 : ef, u: 'pct', ...(ef == null ? {src: 'rule', note: tv('100% by rule until the price list is issued', 'mặc định 100% theo quyết định khi chưa có bảng đơn giá')} : H('tuan.eff'))} ]); }

    { const em = s.kl && s.kl.attributedRevenue, cost = s.a.klaviyoCost;
      person('my', 'My', 'Email/SMS', [
        {n: ['Email + SMS ÷ Web revenue','Doanh thu Email + SMS ÷ doanh thu Web'], w: 35, t: 20, v: em != null && s.ce.shopify.net > 0 ? em / s.ce.shopify.net * 100 : null, u: 'pct', src: AUTO, note: em != null ? API.money(em, {compact: true}) + tv(' of ', ' trên ') + API.money(s.ce.shopify.net, {compact: true}) : ''},
        {n: ['Email + SMS ROAS','ROAS Email + SMS'], w: 30, t: Q.n === 1 ? 80 : 120, v: em != null && cost > 0 ? em / cost : null, u: 'x', src: running ? PART : AUTO, note: cost > 0 ? tv('Klaviyo cost ', 'phí Klaviyo ') + API.money(cost) + (running ? tv(', spread by day until the invoice', ', chia đều theo ngày tới khi có hóa đơn') : '') : ''},
        {n: ['Tested insights','Tested Insight'], w: 35, t: 10, v: mv(month, 'my.insight'), u: 'n', pace: true, ...H('my.insight', LINK.insight)} ]); }

    { const cr = metaAt && metaAt.creator, a = s.a, xr = mv(month, 'nhu.rev'), xc = mv(month, 'nhu.cost');
      const R = cr ? cr.value + (a.snowballRevenue||0) + (xr||0) : null, C = cr ? cr.spend + (a.snowballCommission||0) + (a.mktCreator||0) + (a.mktSamples||0) + (xc||0) : null;
      const auto5 = metaAt ? metaAt.top5.filter(x => x.creator).length : null, hand5 = mv(month, 'nhu.top5');
      person('nhu', 'Như', 'Creator', [
        {n: ['Blended creator ROAS','Blended Creator ROAS'], w: 40, t: 2.5, floor: 1.2, v: R == null ? null : div(R, C), u: 'x', src: xc == null || xr == null ? PART : AUTO, note: R == null ? '' : API.money(R, {compact: true}) + ' ÷ ' + API.money(C, {compact: true}) + (xc == null || xr == null ? tv('; Partnership ads + Snowball only, hand-paid costs not entered', '; mới gồm ads Partnership và Snowball, chưa nhập khoản trả tay') : '')},
        {n: ['Creator videos in the Meta top 5','Video creator trong top 5 chi tiêu Meta'], w: 30, t: Q.n === 1 ? 1 : 2, v: hand5 != null ? hand5 : auto5, u: 'n', ...(hand5 != null ? H('nhu.top5') : {src: PART, note: tv('counted from ads named Partnership', 'đếm theo ads có chữ Partnership trong tên')})},
        {n: ['Tested insights','Tested Insight'], w: 30, t: 10, v: mv(month, 'nhu.insight'), u: 'n', pace: true, ...H('nhu.insight', LINK.insight)} ]); }

    { const A = s.ce.amazon, sl = s.pend && s.pend.amazonads, cut = sl && sl < s.to ? (sl >= month + '-01' ? API.sum(month + '-01', sl) : null) : s;
      const spend = cut ? cut.amzAds + cut.dsp : 0, gm = A.net > 0 ? (A.net - A.cogs - s.a.fulfillment - (s.a.amazonReferralFeesReal||0)) / A.net * 100 : null, p = x => A.net > 0 ? num(x / A.net * 100, 0) + '%' : '—';
      person('ka', 'Kim Anh', 'Amazon', [
        {n: ['Amazon + Walmart net revenue','Doanh thu thuần Amazon + Walmart'], w: 30, t: plan ? plan.amz : null, v: rev.amz, u: 'usd', pace: true, src: AUTO, none: tv('plan not issued', 'chưa ban hành kế hoạch')},
        {n: ['FBA storage ÷ Amazon revenue','Phí lưu kho FBA ÷ doanh thu Amazon'], w: 20, t: 3.5, inverse: true, v: A.net > 0 && s.a.amazonStorageAlloc > 0 ? s.a.amazonStorageAlloc / A.net * 100 : null, u: 'pct', src: running ? PART : AUTO, note: running ? tv('estimated until Amazon bills the month', 'ước tính tới khi Amazon chốt phí tháng') : ''},
        {n: ['Amazon gross margin','Gross margin Amazon'], w: 20, t: 62, floor: 55, v: gm, u: 'pct', src: AUTO, note: tv('cost of goods ', 'giá vốn ') + p(A.cogs) + ', FBA ' + p(s.a.fulfillment) + ', referral ' + p(s.a.amazonReferralFeesReal||0)},
        {n: ['Total AMZ ROAS','Total AMZ ROAS'], w: 30, t: 3.8, v: cut && spend > 0 && cut.amzAds > 0 ? cut.ce.amazon.net / spend : null, u: 'x', src: AUTO, note: cut && sl && sl < s.to ? 'Amazon Ads' + tv(' up to ', ' mới đến ') + dLabel(sl) : '', none: 'Amazon Ads' + tv(' up to ', ' mới đến ') + dLabel(sl)} ]); }

    const gr = div(gTotal(qg, false), qrev.all), revShare = planQnow ? qrev.all / planQnow * 100 : null;
    const gross = Object.values(s.a.gross || {}).reduce((x, y) => x + y, 0), disc = Object.values(s.a.discountBy || {}).reduce((x, y) => x + y, 0);
    return {month, running, share, to: s.to, plan, rev, qrev, g, qg, Q, qm, planQtd, planQnow, planQ: planSum(Q.months, tot), gateRatio: gr, gate: gr == null ? null : gate(gr * 100, revShare), revShare, ratio: div(gTotal(g, true), rev.all), disc: gross > 0 ? disc / gross * 100 : null, people, pendTxt, metaTxt, meta: metaAt, check: s.a.marketingTotal};
  }

  // ---------- view ----------
  const CSS = `#kpiRoot{display:grid;gap:14px}#kpiRoot .card{margin:0;min-width:0}
  .kp-top{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center}.kp-top .kp-sp{flex:1}.kp-top .seg{display:flex;width:auto;flex:0 1 auto;overflow-x:auto}.kp-top .seg button{white-space:nowrap;padding:6px 11px}.kp-top .seg button:disabled{opacity:.45;cursor:default}
  .kp-h{font-family:var(--font-head);font-size:14px;font-weight:600;color:var(--ink-primary);margin:0 0 10px}.kp-note{font-size:12px;color:var(--ink-muted);line-height:1.5}
  .kp-tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.kp-tile{background:var(--surface-card);border:1px solid var(--border);border-radius:10px;padding:13px 15px;min-width:0}
  .kp-tile span{display:block;font-size:12px;color:var(--ink-muted)}.kp-tile b{display:block;font-family:var(--font-display);font-size:30px;line-height:1.15;font-weight:500;color:var(--ink-primary);margin:3px 0}.kp-tile small{display:block;font-size:12px;color:var(--ink-secondary);line-height:1.45}
  .kp-bar{height:6px;border-radius:4px;background:var(--surface-card-3);overflow:hidden;margin-top:5px;min-width:52px}.kp-bar i{display:block;height:100%;border-radius:4px;background:var(--status-good)}.kp-bar.warn i{background:var(--status-serious)}.kp-bar.bad i{background:var(--status-critical)}.kp-bar.none i{background:transparent}
  .kp-two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.kp-scroll{overflow-x:auto}
  .kp-t{width:100%;border-collapse:collapse;font-size:13px;color:var(--ink-primary)}.kp-t th{font-size:11.5px;font-weight:600;color:var(--ink-muted);text-align:left;padding:5px 8px 5px 0;border-bottom:1px solid var(--border);white-space:nowrap}.kp-t td{padding:8px 8px 8px 0;border-bottom:1px solid var(--gridline);vertical-align:top}.kp-t tr:last-child td{border-bottom:0}.kp-t .r{text-align:right;font-variant-numeric:tabular-nums}.kp-t td small{display:block;font-size:11.5px;color:var(--ink-muted);line-height:1.4;margin-top:1px}.kp-t td.nw{white-space:nowrap}.kp-sb td:last-child,.kp-sb th:last-child{padding-left:18px}.kp-scroll .kp-t td:first-child{min-width:118px}
  .kp-t tr.go{cursor:pointer}.kp-t tr.go:hover td{background:var(--surface-card-2)}.kp-t a,.kp-note a{color:var(--accent);font-weight:600}.kp-t button.kp-lk{all:unset;cursor:pointer;font-weight:600;color:var(--ink-primary)}.kp-t button.kp-lk:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
  .kp-src{display:inline-block;font-size:11px;font-weight:600;padding:2px 8px;border-radius:999px;white-space:nowrap;border:1px solid transparent}.kp-src.auto{color:var(--success-text);background:color-mix(in srgb,var(--status-good) 14%,transparent)}.kp-src.part{color:var(--ink-secondary);background:color-mix(in srgb,var(--status-warning) 20%,transparent)}.kp-src.hand{color:var(--ink-secondary);background:var(--surface-card-3)}.kp-src.none{color:var(--ink-muted);border:1px dashed var(--baseline)}
  .kp-pill{display:inline-block;font-size:11.5px;font-weight:600;padding:2px 9px;border-radius:999px;white-space:nowrap}.kp-pill.ok{color:var(--success-text);background:color-mix(in srgb,var(--status-good) 15%,transparent)}.kp-pill.warn{color:var(--ink-primary);background:color-mix(in srgb,var(--status-serious) 24%,transparent)}.kp-pill.bad{color:var(--status-critical);background:color-mix(in srgb,var(--status-critical) 13%,transparent)}.kp-pill.none{color:var(--ink-muted);background:var(--surface-card-2)}
  .kp-ph{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin-bottom:8px}.kp-ph h3{margin:0;font-size:15px;color:var(--ink-primary)}.kp-ph .kp-sc{margin-left:auto;font-size:13px;color:var(--ink-secondary)}.kp-ph .kp-sc b{font-size:17px;color:var(--ink-primary)}
  .kp-form{columns:2;column-gap:26px}.kp-form fieldset{border:0;padding:0;margin:0 0 16px;min-width:0;break-inside:avoid}.kp-form legend{font-weight:600;font-size:13px;color:var(--ink-primary);padding:0;margin-bottom:6px}.kp-form label{display:grid;grid-template-columns:minmax(0,1fr) 104px 36px;gap:8px;align-items:center;font-size:12.5px;color:var(--ink-secondary);padding:4px 0}.kp-form input{width:100%;font:inherit;font-size:13px;color:var(--ink-primary);background:var(--surface-card-2);border:1px solid var(--baseline);border-radius:7px;padding:6px 8px;text-align:right}.kp-form input:focus{outline:2px solid var(--accent);outline-offset:1px}.kp-form input.chg{border-color:var(--accent);border-width:2px}.kp-form em{font-style:normal;font-size:11.5px;color:var(--ink-muted)}
  .kp-act{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:14px;position:sticky;bottom:0;background:var(--surface-card);padding:10px 0 2px}.kp-act .btn.ghost{background:var(--surface-card-2);color:var(--ink-secondary);border:1px solid var(--border)}.kp-err{color:var(--status-critical);font-weight:600;font-size:12.5px}
  #kpiRoot details>summary{cursor:pointer;font-weight:600;font-size:13.5px;color:var(--ink-primary)}#kpiRoot details[open]>summary{margin-bottom:10px}
  @media (max-width:1000px){.kp-form{columns:1}.kp-two{grid-template-columns:minmax(0,1fr)}.kp-tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
  @media (max-width:560px){.kp-tiles{gap:8px}.kp-tile{padding:11px 12px}.kp-tile b{font-size:25px}.kp-t.kp-k thead,.kp-t.kp-sb thead{display:none}.kp-t.kp-k tr{display:grid;grid-template-columns:1fr 1.25fr 1fr .7fr;gap:2px 10px;padding:9px 0;border-bottom:1px solid var(--gridline)}.kp-t.kp-k tr:last-child{border-bottom:0}.kp-t.kp-k td{border:0;padding:2px 0;text-align:left!important}.kp-t.kp-k td:first-child{grid-column:1/-1}.kp-t.kp-k td[data-l]::before{content:attr(data-l);display:block;font-size:11px;color:var(--ink-muted)}.kp-t.kp-k td:last-child{grid-column:1/-1}.kp-t.kp-sb .hm{display:none}.kp-top .seg{max-width:100%}.kp-top .seg button{padding:8px 11px}}`;
  const UI = {month: null, edit: false, msg: '', saving: false};
  const cls = c => c == null ? 'none' : c >= .8 ? '' : c >= .65 ? 'warn' : 'bad';
  const bar = c => `<div class="kp-bar ${cls(c)}"><i style="width:${c == null ? 0 : Math.max(2, Math.min(100, c * 100))}%"></i></div>`;
  const srcTag = k => { const S = {auto: tv('Automatic', 'Tự động'), part: tv('Provisional', 'Tạm tính'), hand: tv('Typed in', 'Nhập tay'), rule: tv('By rule', 'Mặc định')};
    if (k.c == null) return `<span class="kp-src none">${tv('No figure yet', 'Chưa có số')}</span>`; return `<span class="kp-src ${k.src === 'rule' ? 'hand' : k.src}">${S[k.src]}</span>`; };
  const gradeOf = (P, D) => { if (!P.have) return `<span class="kp-pill none">${tv('No figure yet', 'Chưa có số')}</span>`;
    if (!P.full) return `<span class="kp-pill none">${tv('Waiting for figures', 'Chờ đủ số')}</span>`;
    const g = grade(P.score); return `<span class="kp-pill ${g[0]}">${D.running ? tv('So far: ', 'Tạm: ') : ''}${g[1]}</span>`; };

  function personCard(P, D){
    const rows = P.kpis.map(k => { const f = fmt[k.u], op = k.inverse ? '≤ ' : k.u === 'usd' ? '' : '≥ ', now = k.now != null ? k.now : k.tNow;
      const notes = [k.c == null && k.none ? k.none : '', k.note, k.src === 'hand' && k.c != null ? lastEdit(D.month, k.ids) : ''].filter(Boolean).map(esc).join('. ');
      return `<tr><td><span>${esc(tv(k.n[0], k.n[1]))}</span>${notes || k.link ? `<small>${notes}${notes && k.link ? '. ' : ''}${k.link ? `<a href="${k.link}" target="_blank" rel="noopener">Base</a>` : ''}</small>` : ''}</td>
        <td class="r nw" data-l="${tv('Actual', 'Thực tế')}">${k.v == null ? '—' : f(k.v)}</td>
        <td class="r nw" data-l="${tv('Target', 'Mục tiêu')}">${k.t == null ? '—' : op + f(k.t)}${now != null ? `<small>${tv('by now ', 'đến nay ')}${f(now)}</small>` : ''}</td>
        <td class="r nw" data-l="${tv('Completion', 'Hoàn thành')}">${k.c == null ? '—' : num(k.c * 100, 0) + '%'}${bar(k.c)}</td>
        <td class="r nw" data-l="${tv('Points', 'Điểm')}">${k.pts == null ? '—' : num(k.pts, 1)}<small>/${k.w}</small></td><td>${srcTag(k)}</td></tr>`; }).join('');
    const kx = P.k ? `<div class="kp-note" style="margin-top:8px">${tv('Factor K', 'Hệ số K')} <b>${num(P.k, 2)}</b> (${esc(P.kNote)})${D.running ? tv(', grows with the month', ', còn thay đổi tới hết tháng') : ''}.</div>` : '';
    return `<section class="card" id="kp-${P.id}"><div class="kp-ph"><h3>${esc(P.name)}</h3><span class="kp-note">${esc(P.role)}${P.tag ? ' · ' + esc(P.tag) : ''}</span><span class="kp-sc">${P.have ? `<b>${num(P.score, 1)}</b> ${tv('points', 'điểm')}` : ''} ${gradeOf(P, D)}</span></div>
      <table class="kp-t kp-k"><thead><tr><th>KPI</th><th class="r">${tv('Actual', 'Thực tế')}</th><th class="r">${tv('Target', 'Mục tiêu')}</th><th class="r">${tv('Completion', 'Hoàn thành')}</th><th class="r">${tv('Points', 'Điểm')}</th><th>${tv('Source', 'Nguồn')}</th></tr></thead><tbody>${rows}</tbody></table>${kx}</section>`;
  }
  const lastEdit = (m, ids) => { const r = (ids || []).map(i => STORE.months[m] && STORE.months[m].values[i]).filter(Boolean).sort((a, b) => a.at < b.at ? 1 : -1)[0]; return r ? r.by + tv(' entered ', ' nhập lúc ') + when(r.at) : ''; };

  function draw(){
    const root = document.getElementById('kpiRoot'); if (!root) return;
    if (!document.getElementById('kpCss')) { const st = document.createElement('style'); st.id = 'kpCss'; st.textContent = CSS; document.head.appendChild(st); }
    const cur = API.today().slice(0, 7); if (!UI.month) UI.month = cur < START ? START : cur;
    const list = []; for (let m = START; m <= (cur > '2027-06' ? cur : '2027-06'); m = addMonth(m, 1)) list.push(m);
    const D = compute(UI.month);
    const top = `<div class="card kp-top"><div class="seg" role="group" aria-label="${tv('Month', 'Tháng')}">${list.map(m => `<button type="button" data-kpm="${m}" class="${m === UI.month ? 'active' : ''}" ${m > cur ? 'disabled' : ''}>${mLabel(m)}</button>`).join('')}</div>
      <span class="kp-note">${D ? (D.running ? tv(`Month in progress, ${num(D.share * 100, 0)}% elapsed. Figures as of `, `Tháng đang chạy, đã qua ${num(D.share * 100, 0)}% thời gian. Số lúc `) : tv('Full month. Figures as of ', 'Đã hết tháng. Số lúc ')) + when(API.loadedAt()) + tv(' Vietnam time', ' giờ Việt Nam') + (D.metaTxt ? ' · ' + D.metaTxt : '') : ''}</span><span class="kp-sp"></span>
      ${STORE.canEdit && !STORE.err ? `<button type="button" class="btn" data-kpedit>${UI.edit ? tv('Close', 'Đóng') : tv('Enter figures', 'Nhập số')}</button>` : ''}</div>`;
    const err = STORE.err ? `<div class="card kp-err">${tv('The typed-in figures could not be read, so those KPIs show as missing. Reload the page to try again.', 'Chưa đọc được các số nhập tay nên những KPI đó đang hiện "Chưa có số". Tải lại trang để thử lại.')}</div>` : '';
    if (!D) { root.innerHTML = top + err + `<div class="card kp-note">${tv('No figures for this month yet.', 'Tháng này chưa có số.')}</div>`; return wire(root); }
    const tile = (l, v, s, c) => `<div class="kp-tile"><span>${l}</span><b>${v}</b><small>${s}</small>${c === undefined ? '' : bar(c)}</div>`;
    const qn = 'Q' + D.Q.n, M = v => API.money(v, {compact: true});
    const tiles = `<div class="kp-tiles">
      ${tile(tv('Net revenue ', 'Doanh thu thuần ') + qn, M(D.qrev.all), D.planQnow == null ? tv('plan not issued', 'chưa ban hành kế hoạch') : `${num(D.revShare, 0)}% ${tv('of plan to date', 'so với kế hoạch đến nay')} (${M(D.planQnow)}). ${tv('Quarter plan ', 'Cả Quý ')}${M(D.planQ)}`, D.revShare == null ? null : D.revShare / 100)}
      ${tile(tv('Marketing cost ÷ net revenue ', 'Chi phí Marketing ÷ doanh thu ') + qn, D.people[0].kpis[1].v == null ? '—' : num(D.people[0].kpis[1].v, 1) + '%', tv('Target ≤ 40%. ', 'Mục tiêu ≤ 40%. ') + esc(D.people[0].kpis[1].note || ''), D.people[0].kpis[1].c)}
      ${tile(tv('Profit gate ', 'Cổng lợi nhuận ') + qn, D.gate ? D.gate.label : '—', D.gate ? `${num(D.gateRatio * 100, 1)}% ${tv('without the quarterly bonus.', 'chưa gồm thưởng Quý.')} ${D.gate.capped ? tv('Revenue is under 85% of plan, so the gate stops here.', 'Doanh thu dưới 85% kế hoạch nên cổng bị chặn ở mức này.') : tv('Meets up to 44.2%.', 'Mức Đạt tối đa 44,2%.')}` : '')}
      ${tile(tv('Discounts ÷ gross sales', 'Giảm giá ÷ doanh thu gộp'), D.disc == null ? '—' : num(D.disc, 1) + '%', tv('Watched only, not scored. Target ≤ 28%.', 'Chỉ theo dõi, không chấm điểm. Mục tiêu ≤ 28%.'))}</div>`;
    const P = D.plan, pr = (l, v, p) => `<tr><td>${l}</td><td class="r nw">${fmt.usd(v)}</td><td class="r nw">${p ? fmt.usd(p * D.share) : '—'}</td><td class="r nw">${p ? num(v / (p * D.share) * 100, 0) + '%' : '—'}</td><td class="r nw">${p ? fmt.usd(p) : '—'}</td></tr>`;
    const revT = `<section class="card"><h3 class="kp-h">${tv('Net revenue vs plan, ', 'Doanh thu thuần so với kế hoạch ')}${mLabel(D.month)}</h3><div class="kp-scroll"><table class="kp-t"><thead><tr><th>${tv('Channel', 'Kênh')}</th><th class="r">${tv('Actual', 'Thực tế')}</th><th class="r">${tv('Plan to date', 'Kế hoạch đến nay')}</th><th class="r">%</th><th class="r">${tv('Month plan', 'Cả tháng')}</th></tr></thead><tbody>${pr('Web (Shopify + TikTok Shop)', D.rev.web, P && P.web)}${pr('Amazon + Walmart', D.rev.amz, P && P.amz)}${pr(`<b>${tv('Total', 'Tổng')}</b>`, D.rev.all, P && P.web + P.amz)}</tbody></table></div></section>`;
    const gl = [['ads', 'Paid ads', 'Quảng cáo trả tiền'], ['creator', 'Creators, affiliates, samples', 'Creator, affiliate, hàng mẫu'], ['agency', 'Agencies, freelancers', 'Agency, thuê ngoài'], ['soft', 'Marketing software', 'Phần mềm marketing'], ['bonus', 'Team bonuses', 'Thưởng của đội'], ['market', 'Marketplace commissions', 'Hoa hồng sàn']];
    const gv = (g, k) => k === 'bonus' ? g.bonus + g.qbonus : g[k];
    const costT = `<section class="card"><h3 class="kp-h">${tv('Marketing cost by group, ', 'Chi phí Marketing theo 6 nhóm ')}${mLabel(D.month)}</h3><div class="kp-scroll"><table class="kp-t"><thead><tr><th>${tv('Group', 'Nhóm')}</th><th class="r">${tv('Month', 'Tháng')}</th><th class="r">${tv('% of net revenue', '% doanh thu thuần')}</th></tr></thead><tbody>${gl.map(([k, en, vi]) => `<tr><td>${tv(en, vi)}${k === 'bonus' && mv(D.month, 'an.bonus') == null ? ` <span class="kp-src none">${tv('No figure yet', 'Chưa có số')}</span>` : ''}</td><td class="r nw">${fmt.usd(gv(D.g, k))}</td><td class="r nw">${D.rev.all > 0 ? num(gv(D.g, k) / D.rev.all * 100, 1) + '%' : '—'}</td></tr>`).join('')}<tr><td><b>${tv('Total', 'Tổng')}</b></td><td class="r nw"><b>${fmt.usd(gTotal(D.g, true))}</b></td><td class="r nw"><b>${D.ratio == null ? '—' : num(D.ratio * 100, 1) + '%'}</b></td></tr></tbody></table></div>${D.pendTxt ? `<div class="kp-note" style="margin-top:8px">${esc(D.pendTxt)}.</div>` : ''}</section>`;
    const board = `<section class="card"><h3 class="kp-h">${tv('Scoreboard, ', 'Bảng điểm ')}${mLabel(D.month)}</h3><table class="kp-t kp-sb"><thead><tr><th>${tv('Person', 'Nhân sự')}</th><th class="hm">${tv('Role', 'Vị trí')}</th><th class="r">${tv('Points', 'Điểm')}</th><th class="r">${tv('Weight with figures', 'Trọng số đã có số')}</th><th>${tv('Grade', 'Xếp loại')}</th></tr></thead><tbody>${D.people.map(p => `<tr class="go" data-go="${p.id}"><td><button type="button" class="kp-lk">${esc(p.name)}</button></td><td class="hm">${esc(p.role)}</td><td class="r nw"><b>${p.have ? num(p.score, 1) : '—'}</b></td><td class="r nw">${p.have}%</td><td>${gradeOf(p, D)}</td></tr>`).join('')}</tbody></table>
      <div class="kp-note" style="margin-top:8px">${tv('The grade appears once every KPI of the person has a figure. ', 'Xếp loại chỉ hiện khi mọi KPI của người đó đã có số. ')}${D.running ? tv('While the month runs, revenue, concepts and insights are compared with the share of the month that has passed; the final score uses the full month.', 'Khi tháng còn chạy, doanh thu, concept và insight được so với phần thời gian đã qua; điểm chính thức tính trên cả tháng.') : ''}</div></section>`;
    const u = D.meta && D.meta.untagged;
    const untag = u && u.ads ? `<section class="card"><details><summary>${tv(`${u.ads} Meta ads miss a tag, ${M(u.spend)} spent that counts for nobody in full`, `${u.ads} quảng cáo Meta thiếu tag, đã chi ${M(u.spend)}, chưa tính đủ cho ai`)}</summary><div class="kp-scroll"><table class="kp-t"><thead><tr><th>${tv('Ad', 'Quảng cáo')}</th><th>${tv('Missing tag', 'Thiếu tag')}</th><th class="r">${tv('Spend', 'Đã chi')}</th></tr></thead><tbody>${u.top.map(x => `<tr><td style="overflow-wrap:anywhere">${esc(x.n)}</td><td class="nw">${esc(x.miss.join(', '))}</td><td class="r nw">${API.money(x.spend)}</td></tr>`).join('')}</tbody></table></div>${u.ads > u.top.length ? `<div class="kp-note">${tv('The biggest ', 'Liệt kê ')}${u.top.length}${tv(' are listed.', ' quảng cáo chi nhiều nhất.')}</div>` : ''}</details></section>` : '';
    const lg = (STORE.months[D.month] && STORE.months[D.month].log || []).slice(-30).reverse(), nameOf = {}; FORM.forEach(f => f.rows.forEach(r => { nameOf[r[0]] = f.who + ': ' + tv(r[1], r[2]); }));
    const hist = lg.length ? `<section class="card"><details><summary>${tv('Change log of typed-in figures', 'Lịch sử nhập tay')}</summary><div class="kp-scroll"><table class="kp-t"><tbody>${lg.map(x => `<tr><td class="nw">${when(x.at)}</td><td>${esc(x.by)}</td><td>${esc(nameOf[x.id] || x.id)}</td><td class="r nw">${x.from == null ? '—' : num(x.from, null)} ${tv('to', 'thành')} ${x.to == null ? tv('blank', 'trống') : num(x.to, null)}</td></tr>`).join('')}</tbody></table></div></details></section>` : '';
    root.innerHTML = top + err + (UI.edit ? form(D.month) : '') + tiles + `<div class="kp-two">${revT}${costT}</div>` + board + `<div class="kp-two">${D.people.map(p => personCard(p, D)).join('')}</div>` + untag + hist + `<div class="kp-note">${tv('Rules: Decision 22/2026/QĐ-TAT. ', 'Cách chấm theo Quyết định 22/2026/QĐ-TAT. ')}<a href="${LINK.score}" target="_blank" rel="noopener">${tv('Official monthly scoring on Base', 'Chấm điểm chính thức hằng tháng trên Base')}</a></div>`;
    wire(root);
  }
  function form(m){
    return `<section class="card" id="kpForm"><h3 class="kp-h">${tv('Typed-in figures, ', 'Số nhập tay ')}${mLabel(m)}</h3><div class="kp-note" style="margin-bottom:12px">${tv('Enter the running total of the month. A blank box means "no figure yet", 0 means zero.', 'Nhập số lũy kế của tháng. Để trống nghĩa là chưa có số, nhập 0 nghĩa là bằng không.')}</div><div class="kp-form">${FORM.map(f => `<fieldset><legend>${esc(f.en ? tv(f.en, f.vi) : f.who)}${f.link ? ` <a href="${f.link}" target="_blank" rel="noopener" style="font-size:12px;color:var(--accent)">Base</a>` : ''}</legend>${f.rows.map(r => { const v = mv(m, r[0]); return `<label><span>${esc(tv(r[1], r[2]))}</span><input type="number" inputmode="decimal" step="any" min="0" ${r[4] ? `max="${r[4]}"` : ''} data-id="${r[0]}" data-old="${v == null ? '' : v}" value="${v == null ? '' : v}"><em>${r[3] === 'n' ? '' : r[3]}</em></label>`; }).join('')}</fieldset>`).join('')}</div>
      <div class="kp-act"><button type="button" class="btn" data-kpsave>${tv('Save', 'Lưu')}</button><button type="button" class="btn ghost" data-kpedit>${tv('Cancel', 'Hủy')}</button><span id="kpMsg" role="status" class="kp-note"></span></div></section>`;
  }
  function wire(root){
    root.querySelectorAll('[data-kpm]').forEach(b => b.onclick = async () => { UI.month = b.dataset.kpm; UI.edit = false; draw(); await loadStore(quarterOf(UI.month).months); draw(); });
    root.querySelectorAll('[data-kpedit]').forEach(b => b.onclick = () => { UI.edit = !UI.edit; draw(); });
    root.querySelectorAll('[data-go]').forEach(r => r.onclick = () => { const e = document.getElementById('kp-' + r.dataset.go); if (e) { e.style.scrollMarginTop = '120px'; e.scrollIntoView({behavior: 'smooth', block: 'start'}); } });
    root.querySelectorAll('#kpForm input').forEach(i => i.oninput = () => i.classList.toggle('chg', i.value !== i.dataset.old));
    const sv = root.querySelector('[data-kpsave]'); if (sv) sv.onclick = save;
  }
  async function save(){
    const msg = document.getElementById('kpMsg'), btn = document.querySelector('[data-kpsave]'), changes = {}; let bad = null;
    const say = (t, e) => { msg.textContent = t; msg.className = e ? 'kp-err' : 'kp-note'; };
    document.querySelectorAll('#kpForm input').forEach(i => { if (!i.validity.valid) bad = bad || i; if (i.value !== i.dataset.old) changes[i.dataset.id] = i.value === '' ? null : Number(i.value); });
    if (bad) { bad.focus(); return say(tv('This value is out of range.', 'Giá trị này ngoài khoảng cho phép.'), true); }
    const val = id => { const i = document.querySelector(`#kpForm input[data-id="${id}"]`); return i && i.value !== '' ? Number(i.value) : null; };
    if (val('tuan.done') != null && val('tuan.total') != null && val('tuan.done') > val('tuan.total')) return say(tv('On-time tasks exceed assigned tasks.', 'Số việc đúng hạn đang lớn hơn số việc được giao.'), true);
    if (!Object.keys(changes).length) return say(tv('Nothing changed.', 'Chưa có gì thay đổi.'));
    btn.disabled = true; say(tv('Saving…', 'Đang lưu…'));
    try { const r = await fetch('/api/mktkpi', {method: 'PUT', credentials: 'same-origin', headers: {'X-Requested-With': 'ctu', 'Content-Type': 'application/json'}, body: JSON.stringify({month: UI.month, changes})});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const j = await r.json(); STORE.months[j.month] = j.doc; UI.edit = false; draw(); }
    catch (e) { btn.disabled = false; say(tv('Not saved, please try again. ', 'Chưa lưu được, hãy thử lại. ') + (e.message || ''), true); }
  }
  let timer = null;
  async function render(api){
    API = api; tv = api.tv;
    if (UI.edit && document.querySelector('#kpForm input.chg')) return;   // never wipe figures being typed
    draw();
    if (Date.now() - STORE.at > 60000) { await loadStore(quarterOf(UI.month).months); draw(); }
    if (!timer) timer = setInterval(async () => {   // keep an open page fresh: typed-in figures every 2 minutes, the whole data set every 30
      const on = document.getElementById('viewMktkpi'); if (!on || on.hidden || document.visibilityState !== 'visible' || UI.edit) return;
      if (Date.now() - API.loadedAt() > 30 * 60000) { location.reload(); return; }
      const open = document.querySelector('#kpiRoot details[open]'); await loadStore(quarterOf(UI.month).months); if (!open && !UI.edit) draw();
    }, 120000);
  }
  window.MKTKPI = {render, compute: (api, m) => { API = api; tv = api.tv; return compute(m); }, kOf, complete, grade, gate};
})();
