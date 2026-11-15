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


def hour_row(day, hour, spend, clicks=0, form=0, page=0):
    return {"date_start": day, "spend": str(spend), "inline_link_clicks": str(clicks),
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


def check(name, got, want):
    ok = abs(got - want) < 0.005 if isinstance(want, float) else got == want
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: {got}" + ("" if ok else f"  (wanted {want})"))
    if not ok:
        FAILS.append(name)


def at(day, hour):
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour, tzinfo=TZ)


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
    # A: hours 10-20 real = 110, plus 14/24 of the $30 the hourly read dropped = 17.50
    check("boundary day: split by hours", m["spend"], 110 + 30 * 14 / 24 + 240)
    check("boundary day: says it is an estimate", m["estimated_days"], [A])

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
