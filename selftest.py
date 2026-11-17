#!/usr/bin/env python3
"""
Offline check of the spend reconciliation in pull.py. No network, no keys.

Meta has zeroed spend twice while answering 200: day-level rows on 2026-10-21 and
hourly rows from 21:00 Pacific on 2026-11-14. The second one put $0.00 on the client
page for most of a day. pull.py now reads every day both ways and takes the larger;
this feeds it each failure as a fixture and checks the answer, so a later edit cannot
quietly undo that. deploy/deploy.sh runs it and refuses to publish if it fails.

    python3 selftest.py
"""
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pull

HERE = Path(__file__).resolve().parent
TZ = pull.ACCOUNT_TZ
FORM, PAGE = pull.LEAD_FORM_ACTION, pull.PAGE_OPTIN_ACTION


def hour_row(day, hour, spend, clicks=0, form=0, page=0, all_clicks=0):
    return {"date_start": day, "spend": str(spend), "inline_link_clicks": str(clicks),
            "clicks": str(all_clicks),
            "hourly_stats_aggregated_by_advertiser_time_zone": f"{hour:02d}:00:00 - {hour:02d}:59:59",
            "actions": [{"action_type": FORM, "value": str(form)},
                        {"action_type": PAGE, "value": str(page)}]}


def day_row(day, spend, clicks=0, form=0, page=0, cid="1"):
    return {"date_start": day, "campaign_id": cid, "spend": str(spend),
            "inline_link_clicks": str(clicks),
            "actions": [{"action_type": FORM, "value": str(form)},
                        {"action_type": PAGE, "value": str(page)}]}


def healthy_hours(day, zero_from=24):
    """24 buckets of $10 / 5 clicks / 1 form; spend and clicks zeroed from `zero_from`
    on, forms left intact, which is exactly what Meta did on 2026-11-14."""
    return [hour_row(day, h, 0 if h >= zero_from else 10, 0 if h >= zero_from else 5, 1)
            for h in range(24)]


def use(hourly, days):
    pull._HOURLY.clear()
    pull._DAYROWS.clear()
    pull.hourly_rows = lambda s, u: [r for r in hourly if s <= r["date_start"] <= u]
    pull.campaign_day_rows = lambda s, u: [r for r in days if s <= r["date_start"] <= u]
    pull.hyros_daily = lambda s, u, cap=31: {}


FAILS = []
HOURLY_ROWS = pull.hourly_rows      # the real one, before use() swaps in fixtures


def check(name, got, want):
    ok = abs(got - want) < 0.005 if isinstance(want, float) else got == want
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: {got}" + ("" if ok else f"  (wanted {want})"))
    if not ok:
        FAILS.append(name)


def at(day, hour):
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour, tzinfo=TZ)


NODE_HARNESS = r"""
const fs = require('fs');
const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
global.window = { LIVE_CFG: job.cfg };
global.document = { readyState: 'complete', addEventListener() {}, getElementById() { return null; },
                    querySelector() { return null; }, querySelectorAll() { return []; } };
global.localStorage = { getItem() { return ''; }, setItem() {}, removeItem() {} };
(0, eval)(fs.readFileSync(process.argv[3], 'utf8'));
const T = window.PBILive._test;
const out = job.cases.map(function (c) {
  const dl = {};
  c.days.forEach(function (r) {
    const d = dl[r.date_start] = dl[r.date_start] || { spend: 0, clicks: 0, form: 0, page: 0, ids: [] };
    const a = {}; (r.actions || []).forEach(function (x) { a[x.action_type] = parseFloat(x.value); });
    d.spend += parseFloat(r.spend); d.clicks += parseInt(r.inline_link_clicks, 10);
    d.form += a[job.cfg.lead_form_action] || 0; d.page += a[job.cfg.page_optin_action] || 0;
  });
  return {
    daily: T.metaDaily(c.hourly, dl, c.since, c.until),
    ranges: c.ranges.map(function (r) {
      return T.metaInstantRange(c.hourly, dl, new Date(r[0]), new Date(r[1]));
    })
  };
});
console.log(JSON.stringify(out));
"""


def parity(A, B, C):
    """live.js mirrors pull.py by hand, and its README says the two "will quietly
    disagree" if one changes without the other. This runs both on the same fixtures."""
    import json
    import tempfile
    cases = [
        ("healthy", healthy_hours(A) + healthy_hours(B),
         [day_row(A, 240, 120, 24), day_row(B, 240, 120, 24)]),
        ("hourly zeroed", healthy_hours(A, zero_from=21) + healthy_hours(B, zero_from=0),
         [day_row(A, 240, 120, 24), day_row(B, 240, 120, 24)]),
        ("day-level zeroed", healthy_hours(A) + healthy_hours(B),
         [day_row(A, 0, 120, 24), day_row(B, 0, 0, 0)]),
    ]
    spans = [(at(A, 0), at(C, 0)), (at(A, 10), at(C, 0)), (at(A, 10), at(B, 10))]
    job = {"cfg": {"account_id": "1", "account_tz": str(TZ), "lead_form_action": FORM,
                   "page_optin_action": PAGE, "campaign_match": "webinar"},
           "cases": [{"hourly": h, "days": d, "since": A, "until": B,
                      "ranges": [[o.isoformat(), c.isoformat()] for o, c in spans]}
                     for _, h, d in cases]}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "job.json").write_text(json.dumps(job))
            (Path(tmp) / "harness.js").write_text(NODE_HARNESS)
            r = subprocess.run(["node", str(Path(tmp) / "harness.js"), str(Path(tmp) / "job.json"),
                                str(HERE / "live.js")], capture_output=True, text=True)
    except FileNotFoundError:
        print("  skip (no node on this machine)")
        return
    if r.returncode != 0:
        check("live.js ran in node", (r.stderr or "").strip()[-200:], "")
        return
    js = json.loads(r.stdout)
    for (name, h, d), got in zip(cases, js):
        use(h, d)
        py_daily = [(x["date"], x["spend"], x["link_clicks"], x["meta_lead_form"], x["meta_page_optin"])
                    for x in pull.daily(A, B)]
        js_daily = [(x["date"], x["spend"], x["link_clicks"], x["meta_lead_form"], x["meta_page_optin"])
                    for x in got["daily"]]
        check(f"{name}: daily", js_daily, py_daily)
        for (o, c), jr in zip(spans, got["ranges"]):
            m = pull.meta_range(o, c)
            check(f"{name}: range from {o:%a %H}:00",
                  (jr["spend"], jr["clicks"], jr["form"], jr["estimated"]),
                  (m["spend"], m["clicks"], m["form"], bool(m["estimated_days"])))


def main():
    A, B, C = "2026-03-02", "2026-03-03", "2026-03-04"     # a Monday, Tuesday, Wednesday

    print("healthy: both reads agree")
    use(healthy_hours(A) + healthy_hours(B), [day_row(A, 240, 120, 24), day_row(B, 240, 120, 24)])
    d = pull.daily(A, B)
    check("day A spend", d[0]["spend"], 240.0)
    check("day B clicks", d[1]["link_clicks"], 120)
    m = pull.meta_range(at(A, 10), at(B, 10))               # noon Central = 10:00 Pacific
    check("range spend", m["spend"], 240.0)
    check("nothing patched", m["patched_days"], [])

    print("hourly zeroed from 21:00 (2026-11-14): day rows carry it")
    use(healthy_hours(A, zero_from=21) + healthy_hours(B, zero_from=0),
        [day_row(A, 240, 120, 24), day_row(B, 240, 120, 24)])
    d = pull.daily(A, B)
    check("day A spend", d[0]["spend"], 240.0)
    check("day B spend (hourly all zero)", d[1]["spend"], 240.0)
    check("day B forms not doubled", d[1]["meta_lead_form"], 24)
    m = pull.meta_range(at(A, 0), at(C, 0))                 # both days wholly inside
    check("whole days: exact", m["spend"], 480.0)
    check("whole days: not an estimate", m["estimated_days"], [])
    check("whole days: flagged as patched", m["patched_days"], [A, B])
    m = pull.meta_range(at(A, 10), at(C, 0))                # A is cut at 10:00
    # A: hours 10-20 real = 110, and the $30 the hourly read dropped belongs to the three
    # zeroed hours 21-23, all inside the window (was split 14/24 by time before 11-16)
    check("boundary day: shortfall goes to the zeroed hours", m["spend"], 110 + 30 + 240)
    check("boundary day: says it is an estimate", m["estimated_days"], [A])

    print("front-loaded cut day, hourly link clicks zeroed (2026-11-16)")
    # $40/h with 20 all-clicks for 00-09, $5/h with 2 all-clicks for 10-23; link clicks
    # 0 on every bucket, day row 120 link clicks. The week opens at 10:00 Pacific.
    hrs = [hour_row(A, h, 40 if h < 10 else 5, 0, 0, 0, 20 if h < 10 else 2) for h in range(24)]
    use(hrs, [day_row(A, 470, 120, 0)])
    m = pull.meta_range(at(A, 10), at(B, 0))
    check("cut day: spend is the hourly buckets, exact", m["spend"], 70.0)
    check("cut day: link clicks follow all-clicks", m["clicks"], round(120 * 28 / 228))
    m = pull.meta_range(at(A, 0), at(A, 10))
    check("cut day, other side: spend", m["spend"], 400.0)

    print("wide hourly read zeroed, one-day read complete: re-read that day")
    wide = healthy_hours(A) + healthy_hours(B, zero_from=0)
    reads = []
    pull._HOURLY.clear()
    pull._DAYROWS.clear()
    real_read, real_days, real_hourly = pull._hourly_read, pull.campaign_day_rows, pull.hourly_rows
    pull._hourly_read = lambda s, u: (reads.append((s, u)) or
                                      (wide if s != u else healthy_hours(s)))
    pull.campaign_day_rows = lambda s, u: [r for r in [day_row(A, 240, 120, 24),
                                                       day_row(B, 240, 120, 24)]
                                           if s <= r["date_start"] <= u]
    pull.hourly_rows = HOURLY_ROWS
    rows = pull.hourly_rows(A, B)
    check("re-read only the short day", reads, [(A, B), (B, B)])
    check("repaired day B hourly spend", sum(pull.num(r, "spend") for r in rows
                                             if r["date_start"] == B), 240.0)
    pull._hourly_read, pull.campaign_day_rows = real_read, real_days

    print("day-level zeroed (2026-10-21): hourly carries it")
    use(healthy_hours(A), [day_row(A, 0, 120, 24)])
    d = pull.daily(A, A)
    check("day A spend", d[0]["spend"], 240.0)
    m = pull.meta_range(at(A, 0), at(B, 0))
    check("range spend", m["spend"], 240.0)

    print("a campaign with no delivery")
    use([], [])
    check("no rows, no days", pull.daily(A, B), [])
    check("empty range is zero", pull.meta_range(at(A, 0), at(B, 0))["spend"], 0.0)

    print("live.js gives the same answers as pull.py")
    parity(A, B, C)

    print("the other files parse")
    for f in ("pull.py", "build.py", "serve.py", "refresh.py"):
        r = subprocess.run([sys.executable, "-m", "py_compile", str(HERE / f)], capture_output=True)
        check(f, r.returncode, 0)
    try:
        r = subprocess.run(["node", "--check", str(HERE / "live.js")], capture_output=True)
        check("live.js", r.returncode, 0)
    except FileNotFoundError:
        print("  skip live.js (no node on this machine)")

    if FAILS:
        print(f"\nFAILED: {len(FAILS)} check(s): {', '.join(FAILS)}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
