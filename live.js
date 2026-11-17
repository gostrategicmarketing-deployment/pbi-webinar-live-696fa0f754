/* ============================================================================
   live.js — the Refresh button, run entirely in the reader's browser.

   The published page is a static file on GitHub Pages. It cannot hold the Meta
   or Hyros credentials, because the repo is public and a key in the HTML is a
   key on the open internet. So the credentials live in the *reader's* browser:
   entered once, kept in localStorage on that device, sent only to Meta and to
   Hyros. Nothing is transmitted anywhere else, and nothing is written back to
   the repo.

   A reader who has not entered keys (the client, on any device) sees exactly the
   page they saw before: the newest hourly build, with the button falling back to
   its old job of checking whether a newer build has been published.

   WHAT A LIVE REFRESH COVERS
     today's blended box, the open weekly cycle, and all three windows: totals,
     campaigns, day-by-day, every ad, and the featured creative cards.

   WHAT IT DOES NOT
     previous (closed) weekly cycles, and the reconciliation lines in Method.
     Closed cycles do not move, and reconciliation is an audit of the Python
     pull rather than a figure. Both keep their build-time values and the page
     says so after a live refresh rather than implying they were re-read.

   FIDELITY
     Every call here mirrors pull.py: the same Graph fields, the same filter,
     the same lowercase Hyros parameters (`last_click`, `facebook_ad`, not the
     camel- or upper-case forms, which this endpoint rejects), the same
     Hyros-over-pixel rule, and the same ranking. If pull.py changes, this
     changes with it or the two will quietly disagree.
   ========================================================================== */
(function () {
  'use strict';

  var CFG = window.LIVE_CFG || {};
  var GRAPH = 'https://graph.facebook.com/v21.0';
  var HYROS = 'https://api.hyros.com/v1/api/v1.0';
  var LS_META = 'pbi_meta_token';
  var LS_HYROS = 'pbi_hyros_key';
  var LS_GHL = 'pbi_ghl_key';
  var GHL = 'https://services.leadconnectorhq.com';
  var THIN_SPEND = CFG.thin_spend || 25;
  var THIN_CLICKS = CFG.thin_clicks || 20;
  var FEATURED = CFG.featured_n || 5;
  var WEEK_HOUR = 12;

  /* ---------------------------------------------------------- credentials */

  function creds() {
    return {
      meta: (localStorage.getItem(LS_META) || '').trim(),
      hyros: (localStorage.getItem(LS_HYROS) || '').trim(),
      ghl: (localStorage.getItem(LS_GHL) || '').trim()
    };
  }
  function armed() { var c = creds(); return !!(c.meta && c.hyros); }

  /* ------------------------------------------- formatting, as in build.py */

  function money(v, dp) {
    if (v === null || v === undefined || v === '') return '—';
    dp = (dp === undefined) ? 2 : dp;
    return '$' + Number(v).toLocaleString('en-US',
      { minimumFractionDigits: dp, maximumFractionDigits: dp });
  }
  function num(v) {
    if (v === null || v === undefined || v === '') return '—';
    return Number(v).toLocaleString('en-US', { maximumFractionDigits: 0 });
  }
  function pctf(v, dp) {
    if (v === null || v === undefined) return '—';
    return Number(v).toFixed(dp === undefined ? 2 : dp) + '%';
  }
  function r2(v) { return Math.round(v * 100) / 100; }
  var MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
             'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  var DOW = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  function fmtDay(iso) {
    var p = iso.split('-');
    return MON[+p[1] - 1] + ' ' + (+p[2]) + ', ' + p[0];
  }
  function pad(x) { return String(x).padStart(2, '0'); }

  /** build.py's short_name: everything after the third pipe. */
  function shortName(name) {
    var parts = String(name || '').split('|');
    if (parts.length < 4) return String(name || '').trim();
    return parts.slice(3).join('|').trim() || String(name || '').trim();
  }

  /* ------------------------------------------------------ timezone helpers */

  function partsIn(tz, d) {
    var f = new Intl.DateTimeFormat('en-US', {
      timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
    });
    var o = {};
    f.formatToParts(d).forEach(function (p) { if (p.type !== 'literal') o[p.type] = p.value; });
    return { y: +o.year, m: +o.month, d: +o.day,
             H: +(o.hour === '24' ? '0' : o.hour), M: +o.minute, S: +o.second };
  }
  function tzOffsetMs(tz, d) {
    var p = partsIn(tz, d);
    return Date.UTC(p.y, p.m - 1, p.d, p.H, p.M, p.S) - (d.getTime() - d.getMilliseconds());
  }
  /** The instant at a given wall-clock time in a given zone. DST-safe by iteration. */
  function zoned(tz, y, m, d, H, M) {
    var t = Date.UTC(y, m - 1, d, H || 0, M || 0, 0);
    for (var i = 0; i < 3; i++) {
      t = Date.UTC(y, m - 1, d, H || 0, M || 0, 0) - tzOffsetMs(tz, new Date(t));
    }
    return new Date(t);
  }
  function ymd(tz, d) { var p = partsIn(tz, d); return p.y + '-' + pad(p.m) + '-' + pad(p.d); }
  function addDays(iso, k) {
    var p = iso.split('-').map(Number);
    return new Date(Date.UTC(p[0], p[1] - 1, p[2] + k)).toISOString().slice(0, 10);
  }
  function dayDiff(a, b) {
    var x = a.split('-').map(Number), y = b.split('-').map(Number);
    return Math.round((Date.UTC(y[0], y[1] - 1, y[2]) - Date.UTC(x[0], x[1] - 1, x[2])) / 864e5);
  }
  function tzAbbrev(tz, d) {
    var p = new Intl.DateTimeFormat('en-US', { timeZone: tz, timeZoneName: 'short' })
      .formatToParts(d).filter(function (x) { return x.type === 'timeZoneName'; });
    return p.length ? p[0].value : '';
  }
  /** '2026-08-24T12:00:00-05:00' — the shape Hyros and pull.py both use. */
  function isoOffset(tz, d, withSeconds) {
    var p = partsIn(tz, d);
    var off = Math.round(tzOffsetMs(tz, d) / 60000);
    var sign = off >= 0 ? '+' : '-', a = Math.abs(off);
    return p.y + '-' + pad(p.m) + '-' + pad(p.d) + 'T' + pad(p.H) + ':' + pad(p.M)
      + (withSeconds ? ':' + pad(p.S) : '')
      + sign + pad(Math.floor(a / 60)) + ':' + pad(a % 60);
  }
  /** build.py's fmt_dt: 'Mon Aug 10, 12:00 PM CDT'. */
  function fmtDT(tz, d) {
    var p = partsIn(tz, d);
    var dow = DOW[new Date(Date.UTC(p.y, p.m - 1, p.d)).getUTCDay()];
    var h = p.H % 12 || 12, ampm = p.H < 12 ? 'AM' : 'PM';
    return dow + ' ' + MON[p.m - 1] + ' ' + p.d + ', ' + h + ':' + pad(p.M) + ' '
      + ampm + ' ' + tzAbbrev(tz, d);
  }
  /** build.py's fmt_stamp: 'Aug 13, 2026 at 2:29 PM PDT'. */
  function fmtStamp(tz, d) {
    var p = partsIn(tz, d);
    var h = p.H % 12 || 12, ampm = p.H < 12 ? 'AM' : 'PM';
    return fmtDay(p.y + '-' + pad(p.m) + '-' + pad(p.d)) + ' at ' + h + ':' + pad(p.M)
      + ' ' + ampm + ' ' + tzAbbrev(tz, d);
  }

  /* ---------------------------------------------------------- fetch layer */

  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  function qs(params) {
    var u = new URLSearchParams();
    Object.keys(params).forEach(function (k) { u.set(k, params[k]); });
    return u.toString();
  }

  /** Transient Graph codes, same list pull.py retries on. */
  var GRAPH_TRANSIENT = [1, 2, 4, 17, 32, 341, 613];

  async function graph(path, params) {
    var p = Object.assign({}, params, { access_token: creds().meta });
    var url = GRAPH + path + '?' + qs(p);
    var lastErr = 'no attempt made';
    for (var attempt = 0; attempt < 4; attempt++) {
      var r, j;
      try {
        r = await fetch(url, { cache: 'no-store' });
        j = await r.json().catch(function () { return {}; });
      } catch (e) {
        lastErr = 'network error';
        await sleep(1500 * Math.pow(2, attempt));
        continue;
      }
      if (r.ok && !j.error) return j;
      var code = j.error && j.error.code;
      lastErr = (j.error && j.error.message) || ('HTTP ' + r.status);
      // A real fault (100 bad field, 190 dead token) fails at once; a throttle waits.
      if (GRAPH_TRANSIENT.indexOf(code) === -1 && r.status < 500) break;
      await sleep((code === 4 || code === 17 || code === 32 ? 20000 : 2000) * (attempt + 1));
    }
    throw new Error('Meta: ' + lastErr);
  }

  async function graphAll(path, params) {
    var j = await graph(path, params);
    var out = (j.data || []).slice(), guard = 0;
    while (j.paging && j.paging.next && guard++ < 40) {
      var r = await fetch(j.paging.next, { cache: 'no-store' });
      j = await r.json();
      if (j.error) throw new Error('Meta: ' + j.error.message);
      out = out.concat(j.data || []);
    }
    return out;
  }

  /**
   * One Hyros /attribution read, in pull.py's parameter casing.
   *
   * A failure here is NOT neutral: an empty result reads downstream as *zero
   * registrations*, which would silently understate every figure on the page.
   * So this throws after its retries rather than degrading, and the whole
   * refresh aborts with the numbers left as they were.
   */
  async function hyrosCall(level, ids, since, until) {
    if (!ids || !ids.length) return [];
    var url = HYROS + '/attribution?' + qs({
      startDate: since, endDate: until,
      attributionModel: 'last_click',
      level: level,
      fields: 'leads,cost,clicks',
      ids: ids.join(',')
    });
    var lastErr = 'no attempt made';
    for (var attempt = 0; attempt < 3; attempt++) {
      try {
        var r = await fetch(url, { cache: 'no-store', headers: { 'API-Key': creds().hyros } });
        if (r.ok) {
          var j = await r.json();
          return j.result || [];
        }
        lastErr = 'HTTP ' + r.status;
        if (r.status === 401 || r.status === 403) break;   // a wrong key will not fix itself
      } catch (e) {
        lastErr = 'network error';
      }
      if (attempt < 2) await sleep(1200 * Math.pow(2, attempt));
    }
    throw new Error('Hyros: ' + lastErr);
  }

  /** Hyros rejects ids=ALL, so ad reads go in batches, as in pull.py. */
  async function hyrosById(level, ids, since, until, batch) {
    batch = batch || 20;
    var out = {};
    for (var i = 0; i < ids.length; i += batch) {
      var rows = await hyrosCall(level, ids.slice(i, i + batch), since, until);
      rows.forEach(function (r) {
        if (!r || typeof r !== 'object') return;
        out[String(r.id)] = {
          leads: parseInt(r.leads || 0, 10),
          cost: r2(parseFloat(r.cost || 0)),
          clicks: parseInt(r.clicks || 0, 10)
        };
      });
    }
    return out;
  }

  async function hyrosRange(campaignIds, since, until) {
    var rows = (await hyrosCall('facebook_campaign', campaignIds, since, until))
      .filter(function (r) { return r && typeof r === 'object'; });
    if (!rows.length) return null;
    return {
      leads: rows.reduce(function (a, r) { return a + parseInt(r.leads || 0, 10); }, 0),
      cost: r2(rows.reduce(function (a, r) { return a + parseFloat(r.cost || 0); }, 0)),
      clicks: rows.reduce(function (a, r) { return a + parseInt(r.clicks || 0, 10); }, 0)
    };
  }

  /* --------------------------------------------------------- Meta reading */

  var ACT = 'act_' + String(CFG.account_id || '').replace(/^act_/, '');
  /* ------------------------------------------------------------ GoHighLevel */

  /**
   * Every opt-in on the webinar funnel's forms over a date span, as {at, who}.
   * Mirrors pull.py's ghl_submissions(): dates padded a day each way because GHL's
   * startAt/endAt are whole dates, then cut on each submission's own timestamp. Only a
   * timestamp and an opaque contact id are kept. A failed page throws: a GoHighLevel
   * read that fails must never paint as zero registrations.
   */
  async function ghlSubs(sinceIso, untilIso) {
    var out = [];
    for (var form of (CFG.ghl_forms || [])) {
      for (var page = 1; page < 200; page++) {
        var url = GHL + '/forms/submissions?' + qs({
          locationId: CFG.ghl_location, formId: form, startAt: sinceIso,
          endAt: untilIso, limit: 100, page: page });
        var d = null, lastErr = '';
        for (var attempt = 0; attempt < 3 && !d; attempt++) {
          try {
            var r = await fetch(url, { cache: 'no-store', headers: {
              Authorization: 'Bearer ' + creds().ghl, Version: '2021-07-28' } });
            if (r.ok) d = await r.json();
            else {
              lastErr = 'HTTP ' + r.status;
              if (r.status === 401 || r.status === 403) break;
            }
          } catch (e) { lastErr = e.message; }
          if (!d) await sleep(1500 * (attempt + 1));
        }
        if (!d || !Array.isArray(d.submissions)) {
          throw new Error('GoHighLevel read failed (' + lastErr + ')');
        }
        d.submissions.forEach(function (s) {
          var ev = (s.others || {}).funneEventData || {};   // sic: GHL's spelling
          if ((ev.funnel_id && ev.funnel_id !== CFG.ghl_funnel) || !s.createdAt) return;
          out.push({ at: new Date(s.createdAt), who: s.contactId || s.id });
        });
        if (!(d.meta || {}).nextPage) break;
      }
    }
    return out;
  }

  /** People who opted in within [opened, closed). */
  function ghlCount(subs, opened, closed) {
    var who = {};
    subs.forEach(function (s) { if (s.at >= opened && s.at < closed) who[s.who] = 1; });
    return Object.keys(who).length;
  }

  function regSub(ghl, form) {
    return ghl === null || ghl === undefined
      ? 'GoHighLevel could not be read, so no count is shown'
      : num(ghl) + ' funnel opt-ins (GoHighLevel) + ' + num(form || 0) + ' Meta instant forms';
  }

  function filterJSON() {
    return JSON.stringify([{ field: 'campaign.name', operator: 'CONTAIN', value: CFG.campaign_match }]);
  }
  function acts(row) {
    var o = {};
    (row.actions || []).forEach(function (a) { o[a.action_type] = parseFloat(a.value || 0); });
    return o;
  }
  function fnum(row, field) { return parseFloat(row[field] || 0) || 0; }

  /** [lead-form, page-opt-in] from Meta's actions, matching pull.py's reg_parts(). */
  function regParts(row) {
    var a = acts(row);
    return [parseInt(a[CFG.lead_form_action] || 0, 10),
            parseInt(a[CFG.page_optin_action] || 0, 10)];
  }

  /** pull.py's insights(): `statuses` adds an ad.effective_status filter. Ad rows leave
   *  out deleted and archived ads unless asked for them ($4,981.91 since launch, 11-16). */
  function insights(level, since, until, extra, statuses) {
    var filt = JSON.parse(filterJSON());
    if (statuses) filt.push({ field: 'ad.effective_status', operator: 'IN', value: statuses });
    return graphAll('/' + ACT + '/insights', {
      level: level,
      fields: 'campaign_id,campaign_name,spend,impressions,clicks,actions,inline_link_clicks'
        + (extra || ''),
      filtering: JSON.stringify(filt),
      time_range: JSON.stringify({ since: since, until: until }),
      limit: 500
    });
  }

  /**
   * Meta's day-level figures, one read: {date: {spend, clicks, form, page, ids[]}}.
   *
   * Mirrors pull.py's campaign_day_rows(). It does two jobs. `ids` is the campaigns that
   * delivered on each DAY, which Hyros has to be asked about day by day (one list for the
   * whole range silently loses any campaign paused partway through). The figures are the
   * cross-check on the hourly buckets: Meta zeroed day-level spend on 2026-10-21 and then
   * zeroed HOURLY spend, impressions and link clicks from 21:00 on 2026-11-14, each time
   * answering 200. So every day is read both ways and each metric takes the larger.
   */
  async function metaDayLevel(since, until) {
    var rows = await graphAll('/' + ACT + '/insights', {
      level: 'campaign',
      fields: 'campaign_id,spend,inline_link_clicks,actions',
      filtering: filterJSON(),
      time_range: JSON.stringify({ since: since, until: until }),
      time_increment: 1,
      limit: 500
    });
    var out = {};
    rows.forEach(function (r) {
      var d = out[r.date_start] = out[r.date_start] ||
        { spend: 0, clicks: 0, form: 0, page: 0, ids: [] };
      var parts = regParts(r);
      d.spend += fnum(r, 'spend');
      d.clicks += parseInt(fnum(r, 'inline_link_clicks'), 10);
      d.form += parts[0];
      d.page += parts[1];
      d.ids.push(String(r.campaign_id));
    });
    return out;
  }

  function hourlyRows(since, until) {
    return graphAll('/' + ACT + '/insights', {
      level: 'account',
      fields: 'spend,inline_link_clicks,clicks,actions',
      breakdowns: 'hourly_stats_aggregated_by_advertiser_time_zone',
      filtering: filterJSON(),
      time_range: JSON.stringify({ since: since, until: until }),
      time_increment: 1,
      limit: 500
    });
  }

  /**
   * pull.py's _repair_hourly(): a wide hourly read zeroes spend on recent days (measured
   * 2026-11-16, every bucket from 21:00 on 11-14) while a one-day read of the same
   * breakdown is complete. So each day the wide read under-reports is read again alone.
   */
  async function repairHourly(hourly, dayLevel, since, until) {
    if (since === until) return hourly;
    var hs = {};
    hourly.forEach(function (r) { hs[r.date_start] = (hs[r.date_start] || 0) + fnum(r, 'spend'); });
    var short = Object.keys(dayLevel).filter(function (d) {
      return d >= since && d <= until && shortBy('spend', hs[d] || 0, dayLevel[d].spend);
    }).sort();
    if (!short.length) return hourly;
    var fresh = await Promise.all(short.map(function (d) { return hourlyRows(d, d); }));
    var fixed = {};
    short.forEach(function (d, i) {
      var t = fresh[i].reduce(function (a, r) { return a + fnum(r, 'spend'); }, 0);
      if (t > (hs[d] || 0) + 0.005) fixed[d] = fresh[i];
    });
    var out = hourly.filter(function (r) { return !fixed[r.date_start]; });
    Object.keys(fixed).sort().forEach(function (d) { out = out.concat(fixed[d]); });
    return out;
  }

  /** pull.py's _cut_shares(): where a cut day's hourly shortfall most likely fell. */
  function cutShares(perHour, elapsed, inwin, spendGap, timeShare) {
    function frac(w) {
      var tot = 0, ins = 0;
      elapsed.forEach(function (h) { tot += w[h] || 0; if (inwin[h]) ins += w[h] || 0; });
      return tot > 0 ? ins / tot : timeShare;
    }
    var spend = {}, dead = [], allc = {}, allcTot = 0;
    elapsed.forEach(function (h) {
      spend[h] = (perHour[h] || {}).spend || 0;
      if (spend[h] <= 0) dead.push(h);
      allc[h] = (perHour[h] || {}).all_clicks || 0;
      allcTot += allc[h];
    });
    var sw = spend;
    if (spendGap && dead.length) { sw = {}; dead.forEach(function (h) { sw[h] = 1; }); }
    var swTot = 0;
    elapsed.forEach(function (h) { swTot += sw[h] || 0; });
    var fixedW = {};
    elapsed.forEach(function (h) { fixedW[h] = spend[h] + (swTot ? spendGap * (sw[h] || 0) / swTot : 0); });
    var r = frac(fixedW);
    return { spend: frac(sw), clicks: allcTot > 0 ? frac(allc) : r, form: r, page: r };
  }

  var DAY_KEYS = ['spend', 'clicks', 'form', 'page'];
  function zeroDay() { return { spend: 0, clicks: 0, form: 0, page: 0 }; }
  function rowFigures(r) {
    var parts = regParts(r);
    return { spend: fnum(r, 'spend'), clicks: parseInt(fnum(r, 'inline_link_clicks'), 10),
             form: parts[0], page: parts[1] };
  }
  /** How far the hourly sum sits under the day-level figure, past rounding noise. */
  function shortBy(k, hourly, dayLvl) {
    var gap = dayLvl - hourly;
    var floor = k === 'spend' ? Math.max(0.5, dayLvl * 0.01) : 0.5;
    return gap > floor ? gap : 0;
  }

  function metaDaily(hourly, dayLevel, since, until) {
    var days = {};
    hourly.forEach(function (r) {
      if (r.date_start < since || r.date_start > until) return;
      var d = days[r.date_start] = days[r.date_start] || zeroDay();
      var f = rowFigures(r);
      DAY_KEYS.forEach(function (k) { d[k] += f[k]; });
    });
    Object.keys(dayLevel).forEach(function (k) {
      if (k >= since && k <= until && !days[k]) days[k] = zeroDay();
    });
    return Object.keys(days).sort().map(function (k) {
      var h = days[k], d = dayLevel[k] || zeroDay();
      return {
        date: k,
        spend: r2(Math.max(h.spend, d.spend)),
        link_clicks: Math.max(h.clicks, d.clicks),
        meta_lead_form: Math.max(h.form, d.form),
        meta_page_optin: Math.max(h.page, d.page)
      };
    });
  }

  /**
   * Spend, link clicks and instant forms between two instants: pull.py's meta_range().
   * Hourly buckets inside the window, plus whatever the day-level figure says the hourly
   * read dropped: in full for a day wholly inside the window, by cutShares() for a day
   * the window cuts through (`estimated`).
   */
  function metaInstantRange(hourly, dayLevel, opened, closed) {
    var tz = CFG.account_tz, now = new Date();
    var since = ymd(tz, opened), until = ymd(tz, closed);
    var inside = {}, whole = {}, hours = 0, perHour = {};
    hourly.forEach(function (r) {
      if (r.date_start < since || r.date_start > until) return;
      var bucket = r.hourly_stats_aggregated_by_advertiser_time_zone || '';
      var hour = parseInt(bucket.slice(0, 2), 10);
      if (isNaN(hour)) return;
      var f = rowFigures(r);
      var pd = perHour[r.date_start] = perHour[r.date_start] || {};
      var ph = pd[hour] = pd[hour] || { spend: 0, all_clicks: 0 };
      ph.spend += f.spend;
      ph.all_clicks += fnum(r, 'clicks');
      var all = whole[r.date_start] = whole[r.date_start] || zeroDay();
      DAY_KEYS.forEach(function (k) { all[k] += f[k]; });
      var p = r.date_start.split('-').map(Number);
      var stamp = zoned(tz, p[0], p[1], p[2], hour, 0);
      if (stamp >= opened && stamp < closed) {
        var ins = inside[r.date_start] = inside[r.date_start] || zeroDay();
        DAY_KEYS.forEach(function (k) { ins[k] += f[k]; });
        hours += 1;
      }
    });
    var tot = zeroDay(), estimated = false, seen = {};
    Object.keys(inside).concat(Object.keys(dayLevel)).forEach(function (day) {
      if (seen[day] || day < since || day > until) return;
      seen[day] = 1;
      var p = day.split('-').map(Number);
      var d0 = zoned(tz, p[0], p[1], p[2], 0, 0);
      var n = addDays(day, 1).split('-').map(Number);
      var d1 = zoned(tz, n[0], n[1], n[2], 0, 0);
      var ranTo = d1 < now ? d1 : now;
      var lo = opened > d0 ? opened : d0, hi = closed < ranTo ? closed : ranTo;
      if (hi <= lo) return;
      var isWhole = opened <= d0 && closed.getTime() >= ranTo.getTime() - 6e5;
      var ins = inside[day] || zeroDay(), all = whole[day] || zeroDay();
      var dl = dayLevel[day] || zeroDay();
      var gaps = {};
      DAY_KEYS.forEach(function (k) { gaps[k] = shortBy(k, all[k], dl[k]); });
      var share = { spend: 1, clicks: 1, form: 1, page: 1 };
      if (!isWhole) {
        var elapsed = [], inwin = {};
        for (var h = 0; h < 24; h++) {
          var st = zoned(tz, p[0], p[1], p[2], h, 0);
          if (st >= ranTo) continue;
          elapsed.push(h);
          if (st >= opened && st < closed) inwin[h] = 1;
        }
        share = cutShares(perHour[day] || {}, elapsed, inwin, gaps.spend, (hi - lo) / (ranTo - d0));
      }
      DAY_KEYS.forEach(function (k) {
        var gap = gaps[k];
        tot[k] += ins[k] + gap * share[k];
        if (gap && !isWhole && (k === 'spend' || k === 'clicks')) estimated = true;
      });
    });
    return { spend: r2(tot.spend), clicks: Math.round(tot.clicks), hours: hours,
             form: Math.round(tot.form), estimated: estimated };
  }

  async function creativeMap(adIds) {
    var out = {};
    for (var i = 0; i < adIds.length; i += 40) {
      var chunk = adIds.slice(i, i + 40);
      try {
        var d = await graph('/', {
          ids: chunk.join(','),
          fields: 'id,creative{image_url,thumbnail_url,object_type,video_id}'
        });
        Object.keys(d).forEach(function (adId) {
          var c = (d[adId] && d[adId].creative) || {};
          out[adId] = {
            format: (c.video_id || c.object_type === 'VIDEO') ? 'VIDEO' : 'IMAGE',
            thumb: c.image_url || c.thumbnail_url || ''
          };
        });
      } catch (e) { /* thumbnails are cosmetic: never fail the report over them */ }
    }
    return out;
  }

  /* -------------------------------------------------------------- shaping */

  function metrics(spend, leads, clicks) {
    return {
      spend: r2(spend),
      leads: leads,
      link_clicks: clicks,
      cost_per_lead: leads ? r2(spend / leads) : null,
      cost_per_link_click: clicks ? r2(spend / clicks) : null
    };
  }
  function rankSort(ads) {
    return ads.slice().sort(function (a, b) {
      if (b.leads !== a.leads) return b.leads - a.leads;
      var ac = a.cost_per_lead === null ? 9e9 : a.cost_per_lead;
      var bc = b.cost_per_lead === null ? 9e9 : b.cost_per_lead;
      if (ac !== bc) return ac - bc;
      return b.spend - a.spend;
    });
  }
  function isThin(a) { return a.spend < THIN_SPEND || a.link_clicks < THIN_CLICKS; }

  /** build.py's featured_block: top of one format, backfilled on link clicks. */
  function featuredPick(ads, fmt) {
    var pool = ads.filter(function (a) { return (a.format || 'IMAGE') === fmt; });
    if (!pool.length) return { picked: [], pool: 0 };
    var picked = pool.filter(function (a) { return a.leads > 0; }).slice(0, FEATURED);
    if (picked.length < FEATURED) {
      var rest = pool.filter(function (a) { return picked.indexOf(a) === -1; })
        .sort(function (x, y) { return y.link_clicks - x.link_clicks; });
      picked = picked.concat(rest.slice(0, FEATURED - picked.length));
    }
    return { picked: picked, pool: pool.length };
  }

  /* ------------------------------------------------------- the whole pull */

  async function pullWindow(key, since, until, campaignIds, dailyAll, hyDailyAll, say) {
    say('Reading ' + CFG.window_labels[key].toLowerCase() + ' from Meta');

    var adReads = await Promise.all([
      insights('ad', since, until, ',adset_name,ad_id,ad_name'),
      insights('ad', since, until, ',adset_name,ad_id,ad_name', ['DELETED', 'ARCHIVED'])]);
    var seenAd = {};
    adReads[0].forEach(function (r) { seenAd[r.ad_id] = 1; });
    var adRows = adReads[0].concat(adReads[1].filter(function (r) { return !seenAd[r.ad_id]; }));
    var ads = adRows.map(function (r) {
      var p = regParts(r);
      return Object.assign({
        ad_id: r.ad_id,
        ad_name: r.ad_name,
        adset_name: r.adset_name,
        campaign_name: r.campaign_name,
        impressions: parseInt(fnum(r, 'impressions'), 10),
        meta_lead_form: p[0],
        meta_page_optin: p[1]
      }, metrics(fnum(r, 'spend'), 0, parseInt(fnum(r, 'inline_link_clicks'), 10)));
    });

    say('Reading ' + CFG.window_labels[key].toLowerCase() + ' registrations from Hyros');
    var hyAds = await hyrosById('facebook_ad', ads.map(function (a) { return a.ad_id; }),
                                since, until);
    ads.forEach(function (a) {
      var h = hyAds[a.ad_id];
      a.leads = h ? h.leads : 0;
      a.cost_per_lead = a.leads ? r2(a.spend / a.leads) : null;
      a.thin = isThin(a);
    });

    var campRows = await insights('campaign', since, until);
    var winIds = campRows.map(function (r) { return String(r.campaign_id); });
    if (!winIds.length) winIds = campaignIds;
    var hyCamps = await hyrosById('facebook_campaign', winIds, since, until);
    var campaigns = campRows.map(function (r) {
      var cid = String(r.campaign_id);
      var leads = (hyCamps[cid] || {}).leads || 0;
      return Object.assign({ campaign_id: cid, campaign_name: r.campaign_name },
        metrics(fnum(r, 'spend'), leads, parseInt(fnum(r, 'inline_link_clicks'), 10)));
    }).sort(function (a, b) { return b.spend - a.spend; });

    var totals = metrics(
      ads.reduce(function (s, a) { return s + a.spend; }, 0),
      ads.reduce(function (s, a) { return s + a.leads; }, 0),
      ads.reduce(function (s, a) { return s + a.link_clicks; }, 0));

    var daily = dailyAll.filter(function (d) { return d.date >= since && d.date <= until; })
      .map(function (d) {
        return Object.assign({}, d, {
          leads: hyDailyAll ? (hyDailyAll[d.date] || 0) : 0,
          hyros: !!hyDailyAll
        });
      });

    return {
      key: key, since: since, until: until,
      days: dayDiff(since, until) + 1,
      totals: totals, campaigns: campaigns, daily: daily, ads: rankSort(ads)
    };
  }

  async function weekCycle(campaignIds, opened, closed, now, subs, hourly, dayLevel) {
    var apiClose = closed > now ? now : closed;
    var m = metaInstantRange(hourly, dayLevel, opened, apiClose);
    var o = ymd(CFG.account_tz, opened), c = ymd(CFG.account_tz, apiClose), idSet = {};
    Object.keys(dayLevel).forEach(function (day) {
      if (day >= o && day <= c) dayLevel[day].ids.forEach(function (id) { idSet[id] = 1; });
    });
    var dayIds = Object.keys(idSet);
    var ids = dayIds.length ? dayIds : campaignIds;
    var hy = await hyrosRange(ids, isoOffset(CFG.week_tz, opened, true),
                              isoOffset(CFG.week_tz, apiClose, true));
    var ghl = subs ? ghlCount(subs, opened, apiClose) : null;
    var leads = ghl === null ? null : ghl + m.form;
    return {
      ghl_optins: ghl,
      meta_lead_form: m.form,
      hyros_leads: hy ? hy.leads : null,
      early_open: partsIn(CFG.week_tz, opened).H !== WEEK_HOUR,
      opened: opened, closed: closed, api_closed: apiClose,
      closing_now: closed > now,
      elapsed_hours: Math.floor((apiClose - opened) / 36e5),
      total_hours: Math.round((closed - opened) / 36e5),
      buckets: m.hours,
      tz_abbrev: tzAbbrev(CFG.week_tz, opened),
      spend: m.spend,
      spend_estimated: m.estimated,
      link_clicks: m.clicks,
      cost_per_link_click: m.clicks ? r2(m.spend / m.clicks) : null,
      leads: leads,
      have: leads !== null,
      cost_per_lead: leads ? r2(m.spend / leads) : null,
      conv_rate: m.clicks && leads !== null ? r2(leads / m.clicks * 100) : null
    };
  }

  /**
   * When the cycle nominally opening at this Monday noon actually opened. pull.py's
   * WEEK_EARLY_OPENS, carried in LIVE_CFG as ISO stamps with offsets.
   */
  function boundary(noon) {
    var early = CFG.week_early_opens || {};
    for (var k in early) {
      if (new Date(k).getTime() === noon.getTime()) return new Date(early[k]);
    }
    return noon;
  }

  /** The noon-Central Monday cycle currently open, early openings applied. */
  function weekBounds(now) {
    var p = partsIn(CFG.week_tz, now);
    var dow = new Date(Date.UTC(p.y, p.m - 1, p.d)).getUTCDay();
    var backToMonday = (dow + 6) % 7;                 // Monday = 0
    var mon = addDays(p.y + '-' + pad(p.m) + '-' + pad(p.d), -backToMonday).split('-').map(Number);
    var noon = zoned(CFG.week_tz, mon[0], mon[1], mon[2], WEEK_HOUR, 0);
    // Before a Monday's boundary the open cycle is still the earlier one. Re-anchor off
    // the instant rather than off arithmetic on the date string, so a DST changeover
    // inside the week cannot shift the boundary by an hour.
    if (now < boundary(noon)) {
      var b = partsIn(CFG.week_tz, new Date(noon.getTime() - 7 * 864e5));
      noon = zoned(CFG.week_tz, b.y, b.m, b.d, WEEK_HOUR, 0);
    }
    var cp = partsIn(CFG.week_tz, new Date(noon.getTime() + 7 * 864e5));
    return { opened: boundary(noon),
             closed: boundary(zoned(CFG.week_tz, cp.y, cp.m, cp.d, WEEK_HOUR, 0)) };
  }

  async function pullSnapshot(say) {
    var now = new Date();
    var tz = CFG.account_tz;
    var today = ymd(tz, now);

    say('Listing webinar campaigns');
    var camps = (await graphAll('/' + ACT + '/campaigns',
      { fields: 'id,name,effective_status', limit: 200 }))
      .filter(function (c) {
        return (c.name || '').toLowerCase().indexOf(CFG.campaign_match) !== -1;
      });
    var live = camps.filter(function (c) { return c.effective_status === 'ACTIVE'; });
    var liveIds = (live.length ? live : camps.slice(0, 2)).map(function (c) { return c.id; });

    // Trailing windows never reach back before the program launched.
    function back(days) {
      var d = addDays(today, -(days - 1));
      return d > CFG.launch ? d : CFG.launch;
    }
    var spans = { '3d': [back(3), today], '7d': [back(7), today], launch: [CFG.launch, today] };
    var widest = spans.launch[0];

    // The daily strip and Hyros-per-day are pulled once over the widest span and
    // sliced per window: three separate sweeps would be the same data three times,
    // and Hyros has no day grouping, so each day is its own call.
    say('Reading the daily strip from Meta');
    var both = await Promise.all([hourlyRows(widest, today), metaDayLevel(widest, today)]);
    var dayLevel = both[1];
    var hourly = await repairHourly(both[0], dayLevel, widest, today);
    var dailyAll = metaDaily(hourly, dayLevel, widest, today);

    var dayCount = dayDiff(widest, today) + 1;
    var hyDailyAll = null;
    if (dayCount <= 31) {
      hyDailyAll = {};
      for (var i = 0; i < dayCount; i++) {
        var d = addDays(widest, i);
        var dayIds = (dayLevel[d] || {}).ids || [];
        if (!dayIds.length) { hyDailyAll[d] = 0; continue; }
        say('Reading registrations day by day from Hyros (' + (i + 1) + ' of ' + dayCount + ')');
        var rows = await hyrosCall('facebook_campaign', dayIds, d, d);
        hyDailyAll[d] = rows.reduce(function (a, r) { return a + parseInt((r && r.leads) || 0, 10); }, 0);
      }
    }

    var windows = {};
    for (var k of ['3d', '7d', 'launch']) {
      windows[k] = await pullWindow(k, spans[k][0], spans[k][1], liveIds, dailyAll, hyDailyAll, say);
    }

    say('Resolving creatives');
    var adIds = {};
    Object.keys(windows).forEach(function (k) {
      windows[k].ads.forEach(function (a) { adIds[a.ad_id] = 1; });
    });
    var cr = await creativeMap(Object.keys(adIds));
    Object.keys(windows).forEach(function (k) {
      windows[k].ads.forEach(function (a) {
        a.format = (cr[a.ad_id] || {}).format || 'IMAGE';
        a.thumb = (cr[a.ad_id] || {}).thumb || '';
      });
    });

    say('Reading today from Hyros');
    var dayRow = windows[CFG.default_window].daily.filter(function (d) { return d.date === today; })[0];
    var todayIds = (await insights('campaign', today, today))
      .map(function (r) { return String(r.campaign_id); });
    if (!todayIds.length) todayIds = liveIds;
    var hyToday = await hyrosRange(todayIds, today, today);
    var wb = weekBounds(now);

    // The headline: GoHighLevel's funnel opt-ins plus Meta's instant forms. Read once,
    // from the earlier of today's midnight and the week's opening, and sliced for both.
    var subs = null;
    var dayOpen = zoned(tz, +today.slice(0, 4), +today.slice(5, 7), +today.slice(8, 10), 0, 0);
    if (creds().ghl) {
      say('Reading funnel opt-ins from GoHighLevel');
      var from = wb.opened < dayOpen ? wb.opened : dayOpen;
      subs = await ghlSubs(addDays(ymd(tz, from), -1), addDays(today, 2));
    }
    var tSpend = dayRow ? dayRow.spend : 0;
    var tClicks = dayRow ? dayRow.link_clicks : 0;
    var tForm = dayRow ? dayRow.meta_lead_form : 0;
    var tGhl = subs ? ghlCount(subs, dayOpen, new Date(dayOpen.getTime() + 864e5)) : null;
    var tLeads = tGhl === null ? null : tGhl + tForm;
    var todayBox = {
      date: today,
      spend: tSpend,
      link_clicks: tClicks,
      cost_per_link_click: tClicks ? r2(tSpend / tClicks) : null,
      leads: tLeads,
      ghl_optins: tGhl,
      hyros_leads: hyToday ? hyToday.leads : null,
      cost_per_lead: tLeads ? r2(tSpend / tLeads) : null,
      conv_rate: tClicks && tLeads !== null ? r2(tLeads / tClicks * 100) : null,
      meta_lead_form: tForm,
      meta_page_optin: dayRow ? dayRow.meta_page_optin : 0,
      have: tLeads !== null
    };

    say('Reading the open week');
    var week = await weekCycle(liveIds, wb.opened, wb.closed, now, subs, hourly, dayLevel);

    return {
      now: now, today: todayBox, week: week, windows: windows, ghl_ok: !!subs,
      live_count: live.length, matched: camps.length
    };
  }

  /* ------------------------------------------------------------- painting */

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  /** The six blended figures, in build.py's order. */
  function blendedValues(b) {
    return [
      b.have ? num(b.leads) : '—',
      b.cost_per_lead ? money(b.cost_per_lead) : '—',
      num(b.link_clicks),
      money(b.cost_per_link_click),
      money(b.spend, 2),
      b.conv_rate ? pctf(b.conv_rate) : '—'
    ];
  }

  function paintBox(box, b) {
    if (!box) return;
    var vals = blendedValues(b);
    var hero = $('.thero-value', box);
    if (hero) hero.textContent = vals[0];
    var cells = $$('.tgrid .tcell-value', box);
    cells.forEach(function (el, i) { if (vals[i + 1] !== undefined) el.textContent = vals[i + 1]; });
  }

  function paintTodayMeta(t) {
    var el = document.getElementById('today-meta');
    if (!el) return;
    el.textContent = 'Hyros counts ' + (t.hyros_leads === null ? '—' : num(t.hyros_leads))
      + '; Meta’s pixel counts ' + num(t.meta_page_optin || 0) + ' funnel opt-ins.';
  }

  function paintSub(box, b) {
    var el = $('.thero-def', box);
    if (el) el.textContent = regSub(b.ghl_optins, b.meta_lead_form);
  }

  // Without a GoHighLevel key the headline cannot be rebuilt, so today and the week
  // keep their build-time values whole rather than mixing live spend with old counts.
  function paintToday(snap) {
    var box = $('#box-today');
    if (!box || !snap.ghl_ok) return;
    paintBox(box, snap.today);
    paintSub(box, snap.today);
    paintTodayMeta(snap.today);
    var flag = $('.today-flag', box);
    if (flag) flag.textContent = 'Today · ' + fmtDay(snap.today.date);
  }

  function paintWeek(snap) {
    var box = $('#box-week');
    if (!box || !snap.ghl_ok) return;
    var w = snap.week;
    paintBox(box, w);
    paintSub(box, w);
    var flag = $('.today-flag', box);
    if (flag) {
      flag.textContent = 'Weekly summary · ' + fmtDT(CFG.week_tz, w.opened)
        + ' – ' + fmtDT(CFG.week_tz, w.closed);
    }
    var note = $('.tnote', box);
    if (note) {
      note.innerHTML = w.closing_now
        ? '<span class="tflag">Open</span> ' + w.elapsed_hours + ' of ' + w.total_hours
          + ' hours counted, through ' + fmtDT(CFG.week_tz, w.api_closed) + '. It closes at '
          + fmtDT(CFG.week_tz, w.closed) + ' and will keep climbing until then. Spend and link '
          + 'clicks and instant forms are sliced from Meta’s hourly figures and GoHighLevel’s '
          + 'opt-ins are cut on their own timestamps, so the boundary is exact on both sides.'
        : 'A complete cycle: ' + w.total_hours + ' hours, ' + fmtDT(CFG.week_tz, w.opened)
          + ' to ' + fmtDT(CFG.week_tz, w.closed) + '. Spend, link clicks and instant forms '
          + 'are sliced from Meta’s hourly figures and GoHighLevel’s opt-ins are cut on their '
          + 'own timestamps, so the boundary is exact on both sides.';
    }
    box.classList.toggle('week-open', !!w.closing_now);
    if (window.paintPace) {
      window.paintPace(w.spend, w.total_hours ? w.elapsed_hours / w.total_hours : 0);
    }
  }

  /** Set the five stat spans inside a featured card. */
  function cardStats(a) {
    var cells = [
      [num(a.leads), 'registrations'],
      [money(a.cost_per_lead, 0), 'per registration'],
      [num(a.link_clicks), 'link clicks'],
      [money(a.cost_per_link_click), 'per link click'],
      [money(a.spend, 0), 'spent']
    ];
    return cells.map(function (c) {
      return '<span class="stat"><b>' + esc(c[0]) + '</b><i>' + c[1] + '</i></span>';
    }).join('');
  }
  function esc(s) {
    return String(s === null || s === undefined ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  /**
   * Repaint one grid of featured cards.
   *
   * Cards are cloned from a card already on the page rather than written out
   * here, so build.py stays the only place this markup exists.
   */
  function paintCards(grid, picked, thumbs) {
    if (!grid) return;
    var template = grid.querySelector('.card') || document.querySelector('.card');
    if (!template) return;
    var existing = {};
    $$('.card', grid).forEach(function (c) { existing[c.dataset.ad] = c; });

    var out = picked.map(function (a, i) {
      var el = existing[a.ad_id] || template.cloneNode(true);
      el.dataset.ad = a.ad_id;
      el.setAttribute('aria-label',
        'Open creative and full numbers for ' + a.ad_name);
      var head = $('.card-head', el);
      if (head) head.title = a.ad_name;
      var rank = $('.card-rank', el);
      if (rank) rank.textContent = pad(i + 1);
      var nm = $('.card-name', el);
      if (nm) nm.textContent = shortName(a.ad_name);

      var imgWrap = $('.card-img', el);
      if (imgWrap) {
        var src = thumbs[a.ad_id] || a.thumb || '';
        imgWrap.innerHTML = src
          ? '<img data-cr="' + esc(a.ad_id) + '" alt="" src="' + esc(src) + '">'
          : '<span class="card-missing">creative unavailable</span>';
        if (a.format === 'VIDEO') {
          imgWrap.insertAdjacentHTML('beforeend', '<span class="play" aria-hidden="true"></span>');
        }
      }
      var set = $('.card-set', el);
      if (set) {
        set.innerHTML = esc(a.adset_name)
          + (a.thin ? '<span class="chip chip-thin">thin data</span>' : '');
      }
      var stats = $('.card-stats', el);
      if (stats) stats.innerHTML = cardStats(a);
      return el;
    });

    grid.innerHTML = '';
    out.forEach(function (el) { grid.appendChild(el); });
  }

  /** Rows are cloned and patched, never authored here. */
  function paintRows(tbody, items, fill) {
    if (!tbody) return;
    var template = tbody.querySelector('tr');
    if (!template) return;
    var existing = {};
    $$('tr', tbody).forEach(function (tr) {
      if (tr.dataset.key) existing[tr.dataset.key] = tr;
    });
    var out = items.map(function (item) {
      var key = item.__key;
      var tr = existing[key] || template.cloneNode(true);
      tr.dataset.key = key;
      fill(tr, item);
      return tr;
    });
    tbody.innerHTML = '';
    out.forEach(function (tr) { tbody.appendChild(tr); });
  }

  function numCells(tr) {
    return $$('td.num', tr);
  }

  /**
   * The thumbnail cell. A creative that has one gets a real <button>; one that does not
   * gets an inert <span>, as in build.py's thumb_button. A row cloned from the wrong
   * kind has its element swapped rather than just restyled, so nothing ends up looking
   * clickable while doing nothing.
   */
  function setThumb(td, a, src) {
    if (!td) return;
    var cur = td.querySelector('.thumb');
    var want = src ? 'BUTTON' : 'SPAN';
    if (!cur || cur.tagName !== want) {
      var el = document.createElement(want.toLowerCase());
      if (cur) td.replaceChild(el, cur); else td.appendChild(el);
      cur = el;
    }
    if (src) {
      cur.className = 'thumb';
      cur.type = 'button';
      cur.dataset.ad = a.ad_id;
      cur.setAttribute('aria-label', 'Open creative for ' + a.ad_name);
      if (a.format === 'VIDEO') cur.dataset.video = '1';
      else delete cur.dataset.video;
      cur.innerHTML = '<img data-cr="' + esc(a.ad_id) + '" alt="" src="' + esc(src) + '">';
    } else {
      cur.className = 'thumb thumb-missing';
      cur.setAttribute('aria-hidden', 'true');
      delete cur.dataset.ad;
      cur.innerHTML = '';
    }
  }

  function paintWindow(key, w, thumbs) {
    var root = $('#win-' + key);
    if (!root) return;

    var imgs = featuredPick(w.ads, 'IMAGE');
    var vids = featuredPick(w.ads, 'VIDEO');
    paintCards($('#cards-' + key + '-image'), imgs.picked, thumbs);
    paintCards($('#cards-' + key + '-video'), vids.picked, thumbs);
    var poolImg = $('#pool-' + key + '-image');
    if (poolImg) poolImg.textContent = imgs.pool;
    var poolVid = $('#pool-' + key + '-video');
    if (poolVid) poolVid.textContent = vids.pool;

    // Campaigns
    paintRows($('#camp-' + key), w.campaigns.map(function (c) {
      c.__key = c.campaign_id; return c;
    }), function (tr, c) {
      var nameCell = $('td.name', tr);
      if (nameCell) nameCell.textContent = c.campaign_name;
      var cells = numCells(tr);
      var vals = [num(c.leads), money(c.cost_per_lead), num(c.link_clicks),
                  money(c.cost_per_link_click), money(c.spend)];
      cells.forEach(function (td, i) { if (vals[i] !== undefined) td.textContent = vals[i]; });
    });

    // Every ad
    var topLeads = Math.max.apply(null, w.ads.map(function (a) { return a.leads; }).concat([0])) || 1;
    paintRows($('#ads-' + key), w.ads.map(function (a) { a.__key = a.ad_id; return a; }),
      function (tr, a) {
        tr.classList.toggle('zero', !a.leads);
        var src = thumbs[a.ad_id] || a.thumb || '';
        setThumb($('td.cell-thumb', tr), a, src);
        var nameCell = $('td.name', tr);
        if (nameCell) {
          nameCell.title = a.ad_name;
          var an = $('.ad-name', nameCell);
          if (an) {
            an.innerHTML = esc(shortName(a.ad_name))
              + '<span class="fmt fmt-' + (a.format === 'VIDEO' ? 'video' : 'image') + '">'
              + (a.format === 'VIDEO' ? 'Video' : 'Image') + '</span>';
          }
          var as = $('.ad-set', nameCell);
          if (as) as.textContent = a.adset_name || '';
        }
        var bar = $('.rbar', tr);
        if (bar) bar.style.setProperty('--w', (a.leads / topLeads * 100).toFixed(1) + '%');
        var rval = $('.rval', tr);
        if (rval) rval.textContent = num(a.leads);
        var cells = numCells(tr);
        // The registrations cell is .num.strong.bar-cell and is painted above;
        // the remaining four are cost/reg, clicks, cost/click, spent.
        var rest = cells.filter(function (td) { return !td.classList.contains('bar-cell'); });
        var vals = [money(a.cost_per_lead), num(a.link_clicks),
                    money(a.cost_per_link_click), money(a.spend)];
        rest.forEach(function (td, i) { if (vals[i] !== undefined) td.textContent = vals[i]; });

        // Keep the lightbox in step with what the table now says.
        if (window.ADS) {
          if (!window.ADS[a.ad_id]) {
            window.ADS[a.ad_id] = {
              name: a.ad_name, adset: a.adset_name, campaign: a.campaign_name,
              format: a.format, stats: {}, thin: {}
            };
          }
          window.ADS[a.ad_id].stats[key] = [
            ['Registrations', num(a.leads)],
            ['Cost per registration', money(a.cost_per_lead)],
            ['Link clicks', num(a.link_clicks)],
            ['Cost per link click', money(a.cost_per_link_click)],
            ['Total spent', money(a.spend)]
          ];
          window.ADS[a.ad_id].thin[key] = a.thin;
        }
        if (src && window.THUMBS && !window.THUMBS[a.ad_id]) window.THUMBS[a.ad_id] = src;
      });

    var adsN = $('#ads-n-' + key);
    if (adsN) adsN.textContent = w.ads.length;
    var leadN = $('#lead-n-' + key);
    if (leadN) leadN.textContent = w.ads.filter(function (a) { return a.leads; }).length;
    var zeroSpend = $('#zero-spend-' + key);
    if (zeroSpend) {
      zeroSpend.textContent = money(w.ads.filter(function (a) { return !a.leads; })
        .reduce(function (s, a) { return s + a.spend; }, 0));
    }

    paintCharts(key, w.daily);
    if (window.foldRows) window.foldRows();
  }

  /* ------------------------------------------------------------- the bars */

  function barPath(x, y, w, h, r) {
    r = Math.max(0, Math.min(r === undefined ? 4 : r, w / 2, h));
    return 'M' + x.toFixed(2) + ',' + (y + h).toFixed(2)
      + ' L' + x.toFixed(2) + ',' + (y + r).toFixed(2)
      + ' Q' + x.toFixed(2) + ',' + y.toFixed(2) + ' ' + (x + r).toFixed(2) + ',' + y.toFixed(2)
      + ' L' + (x + w - r).toFixed(2) + ',' + y.toFixed(2)
      + ' Q' + (x + w).toFixed(2) + ',' + y.toFixed(2) + ' ' + (x + w).toFixed(2) + ',' + (y + r).toFixed(2)
      + ' L' + (x + w).toFixed(2) + ',' + (y + h).toFixed(2) + ' Z';
  }

  function paintChart(fig, daily, field, unit) {
    if (!fig || !daily.length) return;
    var vals = daily.map(function (d) { return d[field]; });
    var top = Math.max.apply(null, vals) || 1;
    var count = daily.length;
    var W = 760, H = 190, PAD_L = 4, PAD_R = 4, PAD_T = 26, PAD_B = 30;
    var plotW = W - PAD_L - PAD_R, plotH = H - PAD_T - PAD_B;
    var slot = plotW / count;
    var bw = Math.min(46, slot - 8);
    var showEvery = count <= 10 ? 1 : Math.max(2, Math.round(count / 8));

    var out = [0, .5, 1].map(function (f) {
      var y = (PAD_T + plotH * f).toFixed(1);
      return '<line class="cgrid" x1="0" x2="' + W + '" y1="' + y + '" y2="' + y + '"/>';
    }).join('');

    daily.forEach(function (d, i) {
      var v = d[field];
      var h = top ? (v / top) * plotH : 0;
      var x = PAD_L + i * slot + (slot - bw) / 2;
      var y = PAD_T + plotH - h;
      var last = i === count - 1;
      var day = fmtDay(d.date);
      out += '<g class="cbar' + (last ? ' is-last' : '') + '" tabindex="0" role="listitem">'
        + '<title>' + esc(day) + ': ' + esc(unit(v)) + '</title>'
        + '<rect class="chit" x="' + (PAD_L + i * slot).toFixed(2) + '" y="' + PAD_T.toFixed(1)
        + '" width="' + slot.toFixed(2) + '" height="' + plotH.toFixed(1) + '"/>'
        + '<path class="cmark" d="' + barPath(x, y, bw, Math.max(h, 2)) + '"/>'
        + '<text class="cval" x="' + (x + bw / 2).toFixed(2) + '" y="'
        + Math.max(y - 8, 12).toFixed(1) + '">' + esc(unit(v)) + '</text></g>';
      if (i % showEvery === 0 || last) {
        out += '<text class="cday" x="' + (x + bw / 2).toFixed(2) + '" y="' + (H - 10).toFixed(1)
          + '">' + esc(day.split(',')[0]) + '</text>';
      }
    });

    var svg = fig.querySelector('svg');
    if (svg) svg.innerHTML = out;
    var peak = fig.querySelector('.chart-peak');
    if (peak) peak.textContent = 'peak ' + unit(top);
  }

  function paintCharts(key, daily) {
    var days = $('#days-' + key);
    if (!days) return;
    paintChart($('.chart.s-reg', days), daily, 'leads', num);
    paintChart($('.chart.s-spend', days), daily, 'spend', function (v) { return money(v, 0); });
  }

  function paint(snap) {
    var thumbs = window.THUMBS || {};
    paintToday(snap);
    paintWeek(snap);
    ['3d', '7d', 'launch'].forEach(function (k) {
      if (snap.windows[k]) paintWindow(k, snap.windows[k], thumbs);
    });
    var stamp = $('#stamp');
    if (stamp) stamp.textContent = fmtStamp(CFG.account_tz, snap.now);
    var band = $('#band-campaigns');
    if (band) band.textContent = snap.live_count + ' delivering now';
    document.body.classList.add('is-live');
  }

  /* ------------------------------------------------------------ the dialog */

  function openKeyDialog(onSaved) {
    var veil = $('#keyveil');
    if (!veil) return;
    var c = creds();
    $('#key-meta').value = c.meta;
    $('#key-hyros').value = c.hyros;
    var g = $('#key-ghl');
    if (g) g.value = c.ghl;
    veil.hidden = false;
    $('#key-meta').focus();
    veil.__then = onSaved || null;
  }
  function closeKeyDialog() {
    var veil = $('#keyveil');
    if (veil) { veil.hidden = true; veil.__then = null; }
  }

  /* ------------------------------------------------------------- the button */

  var running = false;

  async function liveRefresh(ui) {
    if (running) return;
    running = true;
    var started = Date.now();
    ui.busy(true, 'Refreshing');
    try {
      var snap = await pullSnapshot(function (label) {
        ui.msg(esc(label) + '… <span class="live-note">reading Meta and Hyros directly '
          + 'from this browser</span>');
      });
      paint(snap);
      var secs = Math.round((Date.now() - started) / 1000);
      ui.msg('<b>Live</b> — pulled just now, in ' + secs + ' second'
        + (secs === 1 ? '' : 's') + ', straight from Meta, Hyros'
        + (snap.ghl_ok ? ' and GoHighLevel' : '') + ', into this browser. '
        + (snap.ghl_ok ? '' : '<b>Today’s box and this week were not repainted</b>: their '
          + 'registrations come from GoHighLevel and this browser holds no GoHighLevel key. ')
        + 'Two things below are still from the <b>' + esc(window.BUILD_STAMP || 'last')
        + '</b> build and say so rather than being repainted: <b>previous weeks</b>, which '
        + 'are closed cycles and do not move, and the <b>Method</b> notes, whose '
        + 'reconciliation audits that Python pull rather than these numbers.');
      ui.busy(false, 'Refresh');
    } catch (err) {
      ui.busy(false, 'Refresh');
      ui.msg('Live refresh failed — ' + esc(err.message) + '. The numbers below are '
        + 'unchanged, from the <b>' + esc(window.BUILD_STAMP || 'last') + '</b> build. '
        + (/Hyros/.test(err.message)
          ? 'A Hyros read that fails is not treated as zero registrations, so nothing was '
            + 'repainted. '
          : '')
        + '<a href="#" id="relink">Check the keys</a>.', true);
      var relink = $('#relink');
      if (relink) {
        relink.addEventListener('click', function (e) {
          e.preventDefault();
          openKeyDialog(function () { liveRefresh(ui); });
        });
      }
    } finally {
      running = false;
    }
  }

  /* Exposed so build.py's own refresh() can hand off without duplicating any of this. */
  window.PBILive = {
    armed: armed,
    refresh: liveRefresh,
    // Exposed so a repaint can be exercised, and inspected, without spending a pull.
    paint: paint,
    pull: pullSnapshot,
    // The two pure functions that must match pull.py's daily() and meta_range().
    // selftest.py runs them in node against the same fixtures and compares.
    _test: { metaDaily: metaDaily, metaInstantRange: metaInstantRange, cutShares: cutShares },
    openKeyDialog: openKeyDialog,
    closeKeyDialog: closeKeyDialog,
    saveKeys: function (meta, hyros, ghl) {
      localStorage.setItem(LS_META, meta.trim());
      localStorage.setItem(LS_HYROS, hyros.trim());
      if (ghl && ghl.trim()) localStorage.setItem(LS_GHL, ghl.trim());
      else localStorage.removeItem(LS_GHL);
    },
    clearKeys: function () {
      localStorage.removeItem(LS_META);
      localStorage.removeItem(LS_HYROS);
      localStorage.removeItem(LS_GHL);
    }
  };
}());
