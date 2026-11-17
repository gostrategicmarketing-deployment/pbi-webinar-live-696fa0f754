#!/usr/bin/env python3
"""
Pull the webinar-campaign slice of the Joy of Marketing Meta ad account (act_37394393).

Scope is name-based on purpose: every campaign in the account whose name contains
"webinar" is in, everything else is out. That keeps the dashboard correct when PBI
spins up next week's webinar campaign without anyone editing an ID list here.

Two windows are pulled every run and both land in one snapshot:
  launch  since the weekly program started (WINDOW_START), the all-time view
  7d      the trailing seven days, matching the weekly webinar cadence

Reported metrics are fixed at five: leads, cost per lead, link clicks, cost per
link click, and total spent. Nothing else is collected or shown.

Reads the Meta Graph API with the account's ads_read token. Writes one snapshot per
run into data/, stamped to the hour, keeping the most recent KEEP_SNAPSHOTS.

    python3 pull.py                      # both windows
    python3 pull.py 2024-05-01 2024-11-01 # one explicit window instead
"""

import json
import os
import random
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from time import sleep
import urllib.parse
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
TOKEN_FILE = Path("/Users/philglutting/Documents/Claude/Projects/PBI 2/fb_token.txt")
HYROS_KEY_FILE = Path("/Users/philglutting/Documents/Claude/Projects/PBI 2/hyros_key.txt")
HYROS_API = "https://api.hyros.com/v1/api/v1.0"
ACCOUNT = "act_37394393"
ACCOUNT_LABEL = "Joy of Marketing"
API = "https://graph.facebook.com/v21.0"

# Meta buckets every figure by the ad account's own clock, so the dashboard reports
# in that clock too. Reading it in UTC would silently shift the day boundary and make
# "today" wrong for seven hours out of every twenty-four.
ACCOUNT_TZ = ZoneInfo("America/Los_Angeles")

# The current weekly-webinar program launched 2026-08-11. Older webinar campaigns in
# this account stop in Oct 2024, and their creative and CPLs come from a different era,
# so the default window starts at the live program rather than sweeping the archive in.
WINDOW_START = "2026-08-11"

CAMPAIGN_MATCH = "webinar"

# A webinar registration reaches PBI down one of two paths, and Meta reports them as two
# different actions. Both are counted, and both are carried separately so the page can
# show its own arithmetic:
#
#   lead form   on-Meta instant form. The person never leaves Facebook, so no pixel and no
#               funnel page view is involved. This is the exact count Meta itself reports
#               as "Lead (form)" and it is the figure PBI treats as ground truth.
#   page opt-in the ad sends the person to the GoHighLevel funnel and they fill in the
#               "Opt in v2" step. Meta learns about it from the pixel.
#
# Reading only the pixel event, as this file did until 2026-09-07, scored every lead-form
# ad as zero: the lead-form campaigns emit `onsite_conversion.lead_grouped` and never
# `offsite_conversion.fb_pixel_lead`. That silently erased what is now the larger half of
# the program (196 of 358 registrations over 2026-08-28..09-06).
LEAD_FORM_ACTION = "onsite_conversion.lead_grouped"
PAGE_OPTIN_ACTION = "offsite_conversion.fb_pixel_lead"

# Registrations are HYROS, at every level of this page (changed 2026-09-10).
#
# Meta's own count is kept beside it as a cross-check, split into the two actions it
# reports: `onsite_conversion.lead_grouped` for on-Meta instant forms and
# `offsite_conversion.fb_pixel_lead` for opt-ins on the GoHighLevel funnel page. Both are
# carried per ad as meta_lead_form / meta_page_optin. They are not the headline.
#
# Why Hyros rather than Meta: the funnel pixel was repaired on 2026-08-27 (see
# ../2026-08-27 - Pixel Events/), and Meta's series has a step change there that Hyros
# does not. Measured across the programme, Meta against Hyros per day:
#
#   2026-08-11..08-27  (pixel under-firing)   Meta 5-51/day    Hyros 27-83/day
#   2026-09-01..09-10  (pixel repaired)       Meta 20-91/day   Hyros 24-96/day
#
# So Hyros agrees with Meta now and measured the earlier weeks correctly while the pixel
# was short. It is the only continuous series over the whole programme, which is why the
# GoHighLevel restatement this file used to carry for the pre-repair weekly cycles is
# gone: there is no longer an era split to patch over.
#
# Hyros reconciles with itself at ad level, which is what makes it safe to rank creative
# on: summed ad rows against the campaign-level answer measured 332 vs 333 over the last
# seven days and 1605 vs 1564 since launch.
LEAD_FORM_ACTION = "onsite_conversion.lead_grouped"
PAGE_OPTIN_ACTION = "offsite_conversion.fb_pixel_lead"

# The funnel's own opt-in counter, for a by-hand check of the web half. Whole days only,
# no per-ad breakdown, date picker is DD/MM/YYYY.
GHL_STATS_URL = ("https://app.pbiflightcrew.com/v2/location/GmBTEcbq9PN9YY99gncv"
                 "/funnels-websites/funnels/jlPVWxKKFvE67r7hNCb0/stats")

# The HEADLINE registrations in today's box, the weekly cycle and the previous weeks are
# GoHighLevel opt-ins plus Meta's on-Meta instant-form leads (Phil, 2026-09-28). Two
# halves, each read from the system that actually holds it:
#
#   funnel opt-ins   GHL form submissions on the "Weekly Webinar [Facebook]" funnel, its
#                    Opt in v2 step, which runs two forms (Control and Variant, an A/B
#                    split). Counted as PEOPLE: a contact who submits twice in one window
#                    is one registrant.
#   instant forms    `onsite_conversion.lead_grouped` from Meta. These people never load
#                    the funnel page, so GHL cannot see them as funnel opt-ins. (GHL does
#                    receive a synced copy under a "fb-" form id; it is deliberately not
#                    read, so the lead-form half has exactly one source.)
#
# Hyros stays on the page as a labelled cross-check and still ranks the creative, where
# it reconciles at ad level. The funnel's stats screen has no public API, which is why
# this reads form submissions instead; see the pbi-ghl-api memory.
GHL_KEY_FILE = Path("/Users/philglutting/Documents/Claude/Projects/PBI 2/ghl_key.txt")
GHL_API = "https://services.leadconnectorhq.com"
GHL_LOCATION = "GmBTEcbq9PN9YY99gncv"
GHL_WEBINAR_FUNNEL = "jlPVWxKKFvE67r7hNCb0"
GHL_WEBINAR_FORMS = {
    "BU61M3IbD1mFFFw2HXe8": "Weekly Webinar [Facebook] Control",
    "jkt0KlO7oBUI0ZaGyozu": "Weekly Webinar [Facebook] Variant",
}
REG_SOURCE = "GHL funnel opt-ins + Meta instant-form leads"

# Hourly runs would otherwise fill data/ with 24 files a day. Two days of history is
# enough to diff a bad pull against a good one; Meta remains the source of truth.
KEEP_SNAPSHOTS = 48

# Summed ad rows within this much of the account figure count as attribution drift,
# not as a broken pull. Measured at 0.29% on link clicks, 0% on spend and leads.
RECON_TOLERANCE_PCT = 1.0

# Requests in flight, per service (2026-11-15). The pull used to be one thread asking for
# one thing at a time and took 3 to 4 minutes; independent reads now overlap. Meta's cap
# is deliberately low: the token's app is on the development tier, whose per-account
# budget is CPU time, and six heavy insights reads at once is how that budget is tripped.
_META_GATE = threading.BoundedSemaphore(3)
_HYROS_GATE = threading.BoundedSemaphore(6)
HYROS_THREADS = 6

# This week's spend target and cost-per-registration ceiling, for the pace bar in the
# page header. Owned by the budget monitor's config.json; these are only the fallback
# for the deploy checkout, where that folder does not exist.
BUDGET_CONFIG = HERE.parent / "2026-10-07 - Webinar Budget Monitor" / "config.json"
WEEKLY_TARGET_FALLBACK = 4000
CPL_MAX_FALLBACK = 20


def targets():
    """(weekly spend target, cost-per-registration ceiling).

    The budget monitor's config.json owns both. deploy/deploy.sh copies the two values
    into targets.json beside this file on every deploy, which is what the cloud run
    reads, so changing the target is one edit to config.json and one deploy rather than
    a constant here to remember. The constants are the last resort only.
    """
    for f in (BUDGET_CONFIG, HERE / "targets.json"):
        try:
            c = json.loads(f.read_text())
            return float(c["weekly_target"]), float(c["cpl_max"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return float(WEEKLY_TARGET_FALLBACK), float(CPL_MAX_FALLBACK)


def token():
    """Env first so CI can inject a secret; the local file is the developer fallback."""
    env = os.environ.get("FB_TOKEN", "").strip()
    if env:
        return env
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    raise SystemExit(
        "No Meta token. Set FB_TOKEN in the environment, or place the read-only token at\n"
        f"  {TOKEN_FILE}"
    )


TOKEN = None


def redact(text):
    """Never let the access token reach stdout. This repo is public, so an unhandled
    error in CI would otherwise print the token into a world-readable Actions log."""
    return text.replace(TOKEN, "***") if TOKEN else text


# curl exits: couldn't resolve/connect, HTTP/2 framing error, partial transfer, timeout,
# TLS connect error, empty reply, send failure, receive failure, HTTP/2 stream not closed
# cleanly (92: killed the 2026-10-22 18:09Z run on its first attempt, never retried).
TRANSIENT_TRANSPORT = (6, 7, 16, 18, 28, 35, 52, 55, 56, 92)

# Graph answers a request that is fine an hour later with one of these often enough to
# break about one hourly run in twenty. 500/502/503/504 are Meta's own bad minute; 429
# is the plain rate limit.
TRANSIENT_HTTP = (429, 500, 502, 503, 504)

# Graph also hides transient conditions under HTTP 400 with the real cause in the body:
#   1   unknown/temporary   2   service temporarily unavailable
#   4   app rate limit      17  user request limit reached
#   32  page rate limit     341 application limit reached
#   613 calls-per-second limit
# A genuinely bad request (bad field, dead token) carries a different code and must fail
# on the first attempt rather than being retried five times into the same wall.
TRANSIENT_GRAPH_CODES = (1, 2, 4, 17, 32, 341, 613)

# The throttles, as opposed to Meta's bad minute. These do not clear in three seconds:
# the app-level bucket (code 4, subcode 1504022) refills over minutes, so the ordinary
# 3/6/12/24s backoff just spends five attempts inside the same closed window. The
# 2026-08-19 21:36 run died that way. Throttles get their own, much slower schedule.
RATE_LIMIT_CODES = (4, 17, 32, 341, 613)
RATE_LIMIT_WAITS = (60, 150, 300, 300)


def graph_error(body):
    """The `error` object out of a Graph response body, or None if there isn't one."""
    try:
        d = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return None
    return d.get("error") if isinstance(d, dict) else None


def http_retryable(status, body):
    """Retry on a transient status, or on any status carrying a transient Graph code.

    The code is what matters, not the status Meta chose to hang it on: the app rate
    limit arrives as HTTP 400 on one call and HTTP 403 on the next. Gating the body
    check on `status == 400` meant the 403 form skipped every retry and killed the run
    on its first attempt (2026-08-19 21:36). A dead token (code 190) or a bad field
    (code 100) still carries a code outside the list and still fails immediately.
    """
    if status in TRANSIENT_HTTP:
        return True
    err = graph_error(body) or {}
    return err.get("code") in TRANSIENT_GRAPH_CODES


def curl(url, tries=5):
    """A Graph read, retried on anything transient: transport *and* HTTP status.

    The earlier version passed `--fail` and retried only on transport-level curl exits.
    `--fail` collapses every HTTP status into exit 22 and discards the response body, so
    a throttled or hiccuping Graph call was neither retried nor diagnosable: the log read
    "curl: (22) The requested URL returned error: 400" and nothing else. Between
    2026-08-13 and 2026-08-19 that killed the hourly run on a 400 and on a 502, both of
    which succeeded unchanged the following hour.

    So: read the status and the body, retry the transient ones with backoff, and put
    Meta's own error code and message in the log when giving up. Errors are raised with
    the token stripped out; this repo is public and the log is world-readable.
    """
    last, throttled = "", False
    for attempt in range(tries):
        with _META_GATE:      # only the attempt is held; a retry's backoff waits outside
            p = subprocess.run(
                ["curl", "-sS", "--max-time", "90", "-w", "\n%{http_code}", url],
                capture_output=True, text=True)

        if p.returncode == 0:
            body, _, tail = p.stdout.rpartition("\n")
            status = int(tail) if tail.strip().isdigit() else 0
            if status == 200:
                return body
            err = graph_error(body) or {}
            last = ("HTTP {} | code {} subcode {} | {}".format(
                status, err.get("code"), err.get("error_subcode"),
                err.get("message", body)[:200]))
            throttled = err.get("code") in RATE_LIMIT_CODES
            if not http_retryable(status, body):
                break
        else:
            last = (p.stderr or p.stdout or "").strip()
            throttled = False
            if p.returncode not in TRANSIENT_TRANSPORT:
                break

        if attempt == tries - 1:
            break
        if throttled:
            # 60s, 150s, 300s, 300s: a throttled call waits out the bucket instead of
            # burning its attempts inside it. Worst case one call costs about 13 minutes,
            # which the hourly schedule absorbs; the alternative is an hour-stale page.
            base = RATE_LIMIT_WAITS[min(attempt, len(RATE_LIMIT_WAITS) - 1)]
        else:
            # 3s, 6s, 12s, 24s for Meta's ordinary bad minute.
            base = min(45, 3 * 2 ** attempt)
        # Jittered so a retry storm does not resynchronise on Meta.
        wait = base * (0.75 + random.random() * 0.5)
        print("    graph retry {}/{} in {:.0f}s after {}".format(
            attempt + 1, tries - 1, wait, redact(last)[:120]), flush=True)
        sleep(wait)

    raise RuntimeError("Graph request failed after {} attempt{}: {}".format(
        attempt + 1, "" if attempt == 0 else "s", redact(last)[:300]))


def get(path, params):
    params = dict(params)
    params["access_token"] = TOKEN
    url = f"{API}/{path}?" + urllib.parse.urlencode(params)
    d = json.loads(curl(url))
    if "error" in d:
        raise RuntimeError(redact(str(d["error"].get("message", d["error"]))))
    return d


def get_all(path, params):
    """Follow Graph paging to the end."""
    rows, d = [], get(path, params)
    while True:
        rows.extend(d.get("data", []))
        nxt = d.get("paging", {}).get("next")
        if not nxt:
            return rows
        d = json.loads(curl(nxt))
        if "error" in d:
            raise RuntimeError(redact(str(d["error"].get("message", d["error"]))))


def acts(row, key="actions"):
    return {a["action_type"]: float(a["value"]) for a in row.get(key, []) or []}


def reg_parts(row):
    """(lead-form, page-opt-in) registrations for one insights row."""
    return reg_split(acts(row))


def reg_split(a):
    """The same, for an actions dict that has already been built."""
    return int(a.get(LEAD_FORM_ACTION, 0)), int(a.get(PAGE_OPTIN_ACTION, 0))


def num(row, field):
    v = row.get(field)
    return float(v) if v not in (None, "") else 0.0


def webinar_campaigns():
    rows = get_all(f"{ACCOUNT}/campaigns", {
        "fields": "id,name,status,effective_status,objective,created_time,start_time,stop_time,daily_budget",
        "limit": 200,
    })
    return [c for c in rows if CAMPAIGN_MATCH in c["name"].lower()]


# Ad-level insights silently leave out deleted and archived ads unless asked for them by
# status. Measured 2026-11-16: Since launch summed $60,261.98 over the ad rows against
# $65,243.89 at campaign and account level; the 75 deleted/archived ads held exactly the
# missing $4,981.91. (`["DELETED"]` alone returns nothing; the pair returns all 75.)
GONE_STATUSES = ["DELETED", "ARCHIVED"]


def insights(level, since, until, extra_fields="", statuses=None):
    fields = ("campaign_id,campaign_name,spend,impressions,clicks,"
              "actions,inline_link_clicks" + extra_fields)
    filt = [{"field": "campaign.name", "operator": "CONTAIN", "value": CAMPAIGN_MATCH}]
    if statuses:
        filt.append({"field": "ad.effective_status", "operator": "IN", "value": statuses})
    return get_all(f"{ACCOUNT}/insights", {
        "level": level,
        "fields": fields,
        "filtering": json.dumps(filt),
        "time_range": json.dumps({"since": since, "until": until}),
        "limit": 500,
    })


# Two reads of the same days, because Meta has now zeroed each of them once:
#
#   2026-10-21  day-level rows (time_increment=1) returned spend "0" while link clicks
#               stayed right; the hourly buckets still carried the real spend.
#   2026-11-14  the reverse. From the 21:00 bucket on, every hourly row came back with
#               spend 0, impressions 0 and link clicks 0 (its `actions` intact), while
#               the campaign-level day rows were right. The page showed $0.00 spent on
#               a day with $378 of delivery, and the week ran about $480 short.
#
# Neither read fails loudly when it goes wrong: it answers 200 with zeroes. So every
# day is read both ways and each metric takes the larger figure. A zeroed source can only
# under-read, never over-read, and on a healthy day the two agree exactly.
_HOURLY = {}        # (since, until) -> rows
_DAYROWS = {}       # (since, until) -> rows
_CACHE_LOCK = threading.Lock()
DAY_KEYS = ("spend", "clicks", "form", "page")


def _cached(cache, since, until, read):
    """Serve a date range out of any wider range already read, else read it."""
    with _CACHE_LOCK:
        for (s0, u0), rows in cache.items():
            if s0 <= since and until <= u0:
                return [r for r in rows if since <= r["date_start"] <= until]
    rows = read()
    with _CACHE_LOCK:
        cache[(since, until)] = rows
    return rows


def _scope():
    return json.dumps([{"field": "campaign.name", "operator": "CONTAIN", "value": CAMPAIGN_MATCH}])


def _hourly_read(since, until):
    # `clicks` (all clicks) rides along only as a weight: since 2026-11-15 Meta's hourly
    # buckets return inline_link_clicks 0 on every hour even when spend is intact, and
    # all-clicks is the closest hourly proxy for where the day's link clicks fell.
    return get_all(f"{ACCOUNT}/insights", {
        "level": "account",
        "fields": "spend,inline_link_clicks,clicks,actions",
        "breakdowns": "hourly_stats_aggregated_by_advertiser_time_zone",
        "filtering": _scope(),
        "time_range": json.dumps({"since": since, "until": until}),
        "time_increment": 1,
        "limit": 500,
    })


def _repair_hourly(since, until, rows):
    """Re-read, one day at a time, every day the wide hourly read under-reports.

    Measured 2026-11-16: an hourly read spanning several days returned spend 0 on every
    bucket from 21:00 Pacific on 11-14 onward, while the same breakdown asked for ONE day
    (since == until) returned every bucket in full ($432.06 on 11-16, matching the day
    row to the cent). The zeroing depends on the range asked, not on the day. Splitting
    those days by time share instead put Monday's front-loaded spend on the wrong side of
    the noon boundary: the open week read $197.62 for $105 of delivery, the week before
    it $93 short. Only short days are re-read, so a healthy pull costs nothing extra.
    """
    if since == until:
        return rows
    hourly, daylvl = {}, {}
    for r in rows:
        hourly[r["date_start"]] = hourly.get(r["date_start"], 0) + num(r, "spend")
    for r in campaign_day_rows(since, until):
        daylvl[r["date_start"]] = daylvl.get(r["date_start"], 0) + num(r, "spend")
    short = sorted(d for d, v in daylvl.items() if _short("spend", hourly.get(d, 0), v))
    if not short:
        return rows
    with ThreadPoolExecutor(min(3, len(short))) as ex:
        fresh = dict(zip(short, ex.map(lambda d: _hourly_read(d, d), short)))
    fixed = []
    for d in short:
        if sum(num(r, "spend") for r in fresh[d]) > hourly.get(d, 0) + 0.005:
            fixed.append(d)
    if fixed:
        keep = set(fixed)
        rows = [r for r in rows if r["date_start"] not in keep] + \
            [r for d in fixed for r in fresh[d]]
        print(f"        meta: wide hourly read was short on {len(short)} day(s); re-read "
              f"{', '.join(fixed)} one day at a time", flush=True)
    return rows


def hourly_rows(since, until):
    """Account-level hourly buckets for whole days since..until (ISO dates)."""
    return _cached(_HOURLY, since, until,
                   lambda: _repair_hourly(since, until, _hourly_read(since, until)))


def campaign_day_rows(since, until):
    """One row per campaign per day it delivered, with that day's own figures."""
    return _cached(_DAYROWS, since, until, lambda: get_all(f"{ACCOUNT}/insights", {
        "level": "campaign",
        "fields": "campaign_id,spend,inline_link_clicks,actions",
        "filtering": _scope(),
        "time_range": json.dumps({"since": since, "until": until}),
        "time_increment": 1,
        "limit": 500,
    }))


def _row_figures(r):
    form, page = reg_parts(r)
    return {"spend": num(r, "spend"), "clicks": int(num(r, "inline_link_clicks")),
            "form": form, "page": page}


def _zero():
    return {k: 0 for k in DAY_KEYS}


def _short(k, hourly, daylvl):
    """How far the hourly sum sits under the day-level figure, past rounding noise."""
    gap = daylvl - hourly
    floor = max(0.5, daylvl * 0.01) if k == "spend" else 0.5
    return gap if gap > floor else 0


def day_sources(since, until):
    """{date: (hourly sums, day-level sums)} for every day either source has."""
    out = {}
    for r in hourly_rows(since, until):
        h = out.setdefault(r["date_start"], (_zero(), _zero()))[0]
        for k, v in _row_figures(r).items():
            h[k] += v
    for r in campaign_day_rows(since, until):
        d = out.setdefault(r["date_start"], (_zero(), _zero()))[1]
        for k, v in _row_figures(r).items():
            d[k] += v
    return out


def daily(since, until):
    src = day_sources(since, until)
    out, patched = [], []
    for day in sorted(src):
        h, d = src[day]
        if _short("spend", h["spend"], d["spend"]) or _short("clicks", h["clicks"], d["clicks"]):
            patched.append(day)
        out.append({
            "date": day,
            "spend": round(max(h["spend"], d["spend"]), 2),
            "link_clicks": max(h["clicks"], d["clicks"]),
            "meta_lead_form": max(h["form"], d["form"]),
            "meta_page_optin": max(h["page"], d["page"]),
            "leads": 0,
        })
    if patched:
        print(f"        meta: hourly buckets under-read spend or clicks on {len(patched)} day(s) "
              f"({patched[0]}..{patched[-1]}); the day-level rows were used for those",
              flush=True)
    hy = hyros_daily(since, until)
    for r in out:
        r["leads"] = hy.get(r["date"], 0)
    return out


def campaign_ids_by_day(since, until):
    """{date: [campaign_id, ...]} for the range, from the shared day-level read."""
    out = {}
    for r in campaign_day_rows(since, until):
        out.setdefault(r["date_start"], []).append(str(r["campaign_id"]))
    return out


def delivering_campaign_ids(since, until):
    """Every webinar campaign that actually delivered in this range, per Meta.

    Hyros has to be asked about exactly the campaigns whose spend Meta is reporting.
    Selecting by ACTIVE status instead silently drops a campaign that has since been
    paused while its spend still lands in the totals.
    """
    return sorted({str(r["campaign_id"]) for r in campaign_day_rows(since, until)})


def hyros_key():
    key = os.environ.get("HYROS_API_KEY", "").strip()
    if not key and HYROS_KEY_FILE.exists():
        key = HYROS_KEY_FILE.read_text().strip()
    return key


def hyros_call(level, ids, since, until):
    """One /attribution read. Returns [] on any failure so callers degrade rather than die."""
    key = hyros_key()
    if not key or not ids:
        return []
    params = urllib.parse.urlencode({
        "startDate": since, "endDate": until,
        "attributionModel": "last_click",     # not lastClick, not LAST_CLICK
        "level": level,                       # facebook_ad / facebook_campaign
        "fields": "leads,cost,clicks",        # lowercase only
        "ids": ",".join(ids),
    })
    # An empty return here is not neutral: it reads downstream as *zero registrations*,
    # which would quietly understate the hero rather than showing an error. So a
    # transient Hyros failure is retried before being allowed to degrade, and the reason
    # is printed so a run of silent zeroes is traceable in the log.
    reason = "no attempt made"
    for attempt in range(3):
        with _HYROS_GATE:
            out = subprocess.run(
                ["curl", "-sS", "--max-time", "60", "-w", "\n%{http_code}",
                 "-H", f"API-Key: {key}", f"{HYROS_API}/attribution?{params}"],
                capture_output=True, text=True)
        if out.returncode != 0:
            reason = (out.stderr or "").strip()[:120] or f"curl exit {out.returncode}"
        else:
            body, _, tail = out.stdout.rpartition("\n")
            status = tail.strip()
            if status == "200":
                try:
                    return json.loads(body).get("result", []) or []
                except json.JSONDecodeError:
                    reason = f"unparseable body: {body[:120]}"
            else:
                reason = f"HTTP {status}: {body[:120]}"
        if attempt < 2:
            sleep(2 * 2 ** attempt)
    print(f"    hyros {level} read failed, treating as no rows: {reason}", flush=True)
    return []


def hyros_by_id(level, ids, since, until, batch=20):
    """Hyros wants real IDs and rejects `ids=ALL`, so ad reads go in batches."""
    out = {}
    chunks = [ids[i:i + batch] for i in range(0, len(ids), batch)]
    if not chunks:
        return out
    with ThreadPoolExecutor(HYROS_THREADS) as ex:
        for rows in ex.map(lambda c: hyros_call(level, c, since, until), chunks):
            for r in rows:
                out[str(r.get("id"))] = {
                    "leads": int(r.get("leads") or 0),
                    "cost": round(float(r.get("cost") or 0), 2),
                    "clicks": int(r.get("clicks") or 0),
                }
    return out


def hyros_daily(since, until, cap=31):
    """Registrations per day. Hyros has no day grouping on this endpoint, so it is one
    read per day; capped so a long window cannot fan out into hundreds of calls.

    Each day is asked about the campaigns that delivered on THAT day. Passing one fixed
    list for the whole range loses any campaign paused partway through: measured
    2026-09-08, asking about 09-06 with the campaigns running on the 8th returned 11
    leads against the true 43, because `TOF | Weekly Webinar Lead Ads` had stopped
    overnight and took its 34 lead forms with it. Hyros reports no error for this.
    """
    d0, d1 = date.fromisoformat(since), date.fromisoformat(until)
    days = (d1 - d0).days + 1
    if days > cap:
        return {}
    by_day = campaign_ids_by_day(since, until)
    all_days = [(d0 + timedelta(days=i)).isoformat() for i in range(days)]

    def one(day):
        ids = by_day.get(day, [])
        if not ids:
            return 0
        return sum(int(r.get("leads") or 0)
                   for r in hyros_call("facebook_campaign", ids, day, day))

    with ThreadPoolExecutor(HYROS_THREADS) as ex:
        return dict(zip(all_days, ex.map(one, all_days)))


def hyros_range(campaign_ids, since, until):
    """Hyros registrations, cost and clicks for a date range.

    Hyros returns an empty result for any endDate in the future rather than the data so
    far, so a Monday-to-Monday window whose closing Monday has not arrived would read as
    zero registrations on live spend. Callers clamp `until` to today; this guards it too.
    """
    if not hyros_key():
        return None
    rows = hyros_call("facebook_campaign", campaign_ids, since, until)
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return None
    leads = sum(int(r.get("leads") or 0) for r in rows)
    cost = round(sum(float(r.get("cost") or 0) for r in rows), 2)
    clicks = sum(int(r.get("clicks") or 0) for r in rows)
    return {"leads": leads, "cost": cost, "clicks": clicks}


def hyros_today(campaign_ids, day):
    """Today's blended webinar registrations, from Hyros rather than the Meta pixel.

    Hyros credits registrations the Meta pixel never sees: on 2026-08-13 it counted 53
    against the pixel's 22 on the same spend. Its click figure matched Meta's link
    clicks exactly, which is what makes the two safe to put in one box.

    Needs a PBI-scoped Hyros API key. The Lance key in the workspace is scoped to his
    account and returns an empty result for these campaigns, so it is not a fallback.
    Returns None when no key is configured; the caller degrades rather than failing.
    """
    if not hyros_key():
        return None
    rows = hyros_call("facebook_campaign", campaign_ids, day, day)
    if not rows:
        print("  hyros: key returned no rows for these campaigns (wrong account?)")
        return None

    leads = sum(int(r.get("leads") or 0) for r in rows)
    cost = round(sum(float(r.get("cost") or 0) for r in rows), 2)
    clicks = sum(int(r.get("clicks") or 0) for r in rows)
    return {
        "date": day,
        "leads": leads,
        "cost": cost,
        "clicks": clicks,
        "cost_per_lead": round(cost / leads, 2) if leads else None,
        "cost_per_click": round(cost / clicks, 2) if clicks else None,
        "conv_rate": round(leads / clicks * 100, 2) if clicks else None,
        "source": "Hyros REST /attribution, last click",
        "fetched_at": datetime.now(ACCOUNT_TZ).isoformat(timespec="seconds"),
    }


def ghl_key():
    key = os.environ.get("GHL_API_KEY", "").strip()
    if not key and GHL_KEY_FILE.exists():
        key = GHL_KEY_FILE.read_text().strip()
    return key


_GHL_SUBS = None     # [] read and empty; False read failed; None not read yet


def ghl_submissions():
    """Every opt-in on the webinar funnel since launch, as [(instant, person)], read once.

    None when there is no key or any page fails: half a count is worse than none, and a
    failed read must never print as zero registrations. Only the timestamp and an opaque
    contact id are kept; names, emails and phones never leave this function.

    `startAt`/`endAt` are whole dates on GHL's side, so the range is padded a day each way
    and every window is cut on the submission's own UTC timestamp instead.
    """
    global _GHL_SUBS
    if _GHL_SUBS is not None:
        return _GHL_SUBS if _GHL_SUBS is not False else None
    key = ghl_key()
    if not key:
        print("  ghl: no key (GHL_API_KEY or the PBI key file); headline registrations unavailable")
        _GHL_SUBS = False
        return None
    since = (date.fromisoformat(WINDOW_START) - timedelta(days=1)).isoformat()
    until = (datetime.now(ACCOUNT_TZ).date() + timedelta(days=2)).isoformat()
    out = []
    for form in GHL_WEBINAR_FORMS:
        page = 1
        while True:
            url = f"{GHL_API}/forms/submissions?" + urllib.parse.urlencode({
                "locationId": GHL_LOCATION, "formId": form, "startAt": since,
                "endAt": until, "limit": 100, "page": page})
            p = subprocess.run(
                ["curl", "-sS", "--max-time", "60", "--retry", "3", "--retry-all-errors",
                 "-H", f"Authorization: Bearer {key}", "-H", "Version: 2021-07-28",
                 "-w", "\n%{http_code}", url], capture_output=True, text=True)
            body, _, code = p.stdout.rpartition("\n")
            try:
                d = json.loads(body) if code.strip() == "200" else None
            except ValueError:
                d = None
            if not d or not isinstance(d.get("submissions"), list):
                print(f"  ghl: read failed (form {form}, page {page}, HTTP {code.strip()}); "
                      "headline registrations unavailable")
                _GHL_SUBS = False
                return None
            for sub in d["submissions"]:
                ev = (sub.get("others") or {}).get("funneEventData") or {}  # sic: GHL's spelling
                if ev.get("funnel_id") not in (None, GHL_WEBINAR_FUNNEL) or not sub.get("createdAt"):
                    continue
                at = datetime.fromisoformat(sub["createdAt"].replace("Z", "+00:00"))
                out.append((at, sub.get("contactId") or sub.get("id")))
            if not (d.get("meta") or {}).get("nextPage"):
                break
            page += 1
    print(f"  ghl: {len(out)} webinar-funnel submissions since {WINDOW_START}")
    _GHL_SUBS = out
    return out


def ghl_optins(opened, closed):
    """People who opted in on the webinar funnel in [opened, closed), or None if unread."""
    subs = ghl_submissions()
    if subs is None:
        return None
    return len({who for at, who in subs if opened <= at < closed})


def _creative_chunk(chunk):
    out = {}
    d = get("", {
        "ids": ",".join(chunk),
        "fields": "id,name,effective_status,creative{id,image_url,thumbnail_url,"
                  "object_type,video_id,object_story_id,effective_object_story_id,"
                  "object_story_spec,body,title}",
    })
    for ad_id, ad in d.items():
        cr = ad.get("creative", {}) or {}
        oss = cr.get("object_story_spec", {}) or {}
        video_id = cr.get("video_id") or (oss.get("video_data", {}) or {}).get("video_id")
        is_video = bool(video_id) or cr.get("object_type") == "VIDEO"

        story = cr.get("effective_object_story_id") or cr.get("object_story_id") or ""
        permalink = None
        if "_" in story:
            page_id, post_id = story.split("_", 1)
            permalink = f"https://www.facebook.com/{page_id}/posts/{post_id}"

        # A video ad's still is the poster frame Meta already serves for it, so a
        # video card looks like the ad rather than like a blank tile.
        poster = cr.get("image_url") or (oss.get("video_data", {}) or {}).get("image_url") \
            or cr.get("thumbnail_url")

        out[ad_id] = {
            "status": ad.get("effective_status"),
            "format": "VIDEO" if is_video else "IMAGE",
            "video_id": video_id,
            "image_url": poster,
            "permalink": permalink,
            "headline": cr.get("title") or (oss.get("video_data", {}) or {}).get("title"),
            "body": cr.get("body") or (oss.get("video_data", {}) or {}).get("message"),
        }
    return out


def creatives(ad_ids, known=None, refresh=()):
    """Creative image, format, and the live post link, so every ad opens on Facebook.

    Format matters because the dashboard ranks images and videos in separate blocks.
    A creative is VIDEO when Meta gives it a video_id or types it VIDEO; everything
    else is treated as a still. Video engagement is deliberately not collected: video
    ads are judged on the same five metrics as every other ad.

    `known` is the previous snapshot's creative store. Since launch the page lists every
    ad that ever delivered (1,129 by 2026-11-15) and the creative read with its
    `creative{...}` expansion is the most expensive call this pull makes, so asking for
    all of them every run spent most of the app's CPU budget re-reading ads that stopped
    weeks ago. Only ads in `refresh` (the ones that delivered in the trailing week), ads
    never seen before, and ads that came back without an image are read again.
    """
    known = known or {}
    refresh = set(refresh)
    out = {a: known[a] for a in ad_ids
           if a in known and a not in refresh and known[a].get("image_url")
           and known[a].get("format")}
    want = [a for a in ad_ids if a not in out]
    chunks = [want[i:i + 40] for i in range(0, len(want), 40)]
    if chunks:
        with ThreadPoolExecutor(3) as ex:
            for got in ex.map(_creative_chunk, chunks):
                out.update(got)
    print(f"  creatives: {len(want)} read from Meta, {len(ad_ids) - len(want)} carried "
          f"over from the last snapshot", flush=True)
    return out


def last_snapshot():
    """The newest snapshot on disk, or {} when there is none or it will not parse."""
    snaps = sorted((HERE / "data").glob("*_webinar_snapshot.json"))
    if not snaps:
        return {}
    try:
        return json.loads(snaps[-1].read_text())
    except (OSError, ValueError):
        return {}


def metrics(spend, link_clicks, leads, meta_form=0, meta_page=0):
    """The five reported figures, and only those. Costs are None when undefined.

    `leads` is Hyros and is the number this page reports. Meta's own two actions ride
    alongside as meta_lead_form / meta_page_optin so the page can print what Meta and the
    funnel say for the same period without either competing for the headline.
    """
    return {
        "spend": round(spend, 2),
        "leads": leads,
        "meta_lead_form": meta_form,
        "meta_page_optin": meta_page,
        "link_clicks": link_clicks,
        "cost_per_lead": round(spend / leads, 2) if leads else None,
        "cost_per_link_click": round(spend / link_clicks, 2) if link_clicks else None,
    }


def shape_ads(rows):
    """Meta figures only. Hyros leads are joined on in pull_window, per ad."""
    ads = []
    for r in rows:
        form, page = reg_parts(r)
        m = metrics(num(r, "spend"), int(num(r, "inline_link_clicks")), 0, form, page)
        ads.append({
            "ad_id": r["ad_id"],
            "ad_name": r["ad_name"],
            "adset_name": r.get("adset_name"),
            "campaign_name": r["campaign_name"],
            "impressions": int(num(r, "impressions")),
            **m,
        })
    return ads


def totals(ads):
    """Rates are recomputed from the summed components, never averaged across ads."""
    t = metrics(sum(a["spend"] for a in ads),
                sum(a["link_clicks"] for a in ads),
                sum(a["leads"] for a in ads),
                sum(a["meta_lead_form"] for a in ads),
                sum(a["meta_page_optin"] for a in ads))
    t["impressions"] = sum(a["impressions"] for a in ads)
    return t


def pull_window(since, until, label, note):
    """One window. Spend and link clicks are Meta's; registrations are Hyros's.

    Meta's own two actions are carried per ad as meta_lead_form / meta_page_optin, for
    the cross-check line rather than for the headline. Cost per registration pairs Meta's
    spend with Hyros's registrations at every level, so an ad's figure and the day's
    figure are built the same way.
    """
    print(f"  [{label}] {since} -> {until}")

    ad_rows = insights("ad", since, until, ",adset_name,ad_id,ad_name")
    seen_ads = {str(r.get("ad_id")) for r in ad_rows}
    ad_rows += [r for r in insights("ad", since, until, ",adset_name,ad_id,ad_name",
                                    statuses=GONE_STATUSES)
                if str(r.get("ad_id")) not in seen_ads]
    ads = shape_ads(ad_rows)

    hy_ads = hyros_by_id("facebook_ad", [a["ad_id"] for a in ads], since, until)
    matched = 0
    for a in ads:
        h = hy_ads.get(a["ad_id"])
        a["leads"] = h["leads"] if h else 0
        a["hyros_row"] = h is not None
        matched += 1 if h else 0
        a["cost_per_lead"] = round(a["spend"] / a["leads"], 2) if a["leads"] else None
    print(f"        hyros ad rows matched {matched}/{len(ads)}")

    camp_rows = insights("campaign", since, until)
    win_ids = [str(r["campaign_id"]) for r in camp_rows]
    hy_camps = hyros_by_id("facebook_campaign", win_ids, since, until)
    campaigns = []
    for r in camp_rows:
        cid = str(r["campaign_id"])
        form, page = reg_parts(r)
        campaigns.append({
            "campaign_id": cid,
            "campaign_name": r["campaign_name"],
            **metrics(num(r, "spend"), int(num(r, "inline_link_clicks")),
                      hy_camps.get(cid, {}).get("leads", 0), form, page),
        })
    campaigns.sort(key=lambda c: -c["spend"])

    # Independent check: the same filter and window asked for at account level. Ad-level
    # rows are attributed per ad and can round a few cents away from the account figure,
    # so the delta is reported on the page rather than quietly reconciled away.
    acct_rows = insights("account", since, until)
    t = totals(ads)
    if acct_rows:
        acct = acct_rows[0]
        a_form, a_page = reg_parts(acct)
        account = {
            "spend": round(num(acct, "spend"), 2),
            "link_clicks": int(num(acct, "inline_link_clicks")),
            "meta_lead_form": a_form,
            "meta_page_optin": a_page,
        }
    else:
        account = {"spend": 0.0, "link_clicks": 0,
                   "meta_lead_form": 0, "meta_page_optin": 0}

    # Graded per metric rather than a single pass/fail. Summing ad rows never quite
    # equals the account figure: an ad deleted mid-window still counts at account level
    # but returns no ad row, so a strict equality check would fire permanently and train
    # everyone to ignore it. Registrations are now checked here too, because they come
    # from the same Meta read as the spend rather than from a second system.
    recon = {
        "account": account,
        "ad_sum": {k: t[k] for k in ("spend", "link_clicks")},
        "deltas": {},
    }
    for k in ("spend", "link_clicks"):
        a_val, s_val = account[k], recon["ad_sum"][k]
        pct = round(abs(s_val - a_val) / a_val * 100, 3) if a_val else 0.0
        recon["deltas"][k] = {
            "account": a_val, "ad_sum": s_val, "diff": round(s_val - a_val, 2), "pct": pct,
            "grade": "exact" if s_val == a_val else ("drift" if pct <= RECON_TOLERANCE_PCT else "differs"),
        }
    recon["spend_delta_pct"] = recon["deltas"]["spend"]["pct"]
    recon["worst_grade"] = ("differs" if any(d["grade"] == "differs" for d in recon["deltas"].values())
                            else "drift" if any(d["grade"] == "drift" for d in recon["deltas"].values())
                            else "exact")

    # Second cross-check: ad rows summed against the campaign-level answer for the same
    # window. Both come from Meta, so these should agree exactly unless an ad was deleted
    # mid-window.
    camp_leads = sum(c["leads"] for c in campaigns)
    recon["registrations"] = {
        "ad_sum": t["leads"],
        "campaign_sum": camp_leads,
        "pct": round(abs(t["leads"] - camp_leads) / camp_leads * 100, 2) if camp_leads else 0.0,
        "meta_lead_form": t["meta_lead_form"],
        "meta_page_optin": t["meta_page_optin"],
        "meta_total": t["meta_lead_form"] + t["meta_page_optin"],
    }

    flags = " ".join(f"{k}:{d['grade']}" for k, d in recon["deltas"].items() if d["grade"] != "exact")
    print(f"        {len(ads)} ads | spend ${t['spend']:,.2f} | hyros regs {t['leads']} "
          f"(campaign-level {camp_leads}; meta {t['meta_lead_form'] + t['meta_page_optin']} "
          f"= {t['meta_lead_form']} form + {t['meta_page_optin']} funnel) | "
          f"link clicks {t['link_clicks']} | recon {recon['worst_grade']}"
          + (f" ({flags})" if flags else ""))

    return {
        "label": label,
        "note": note,
        "since": since,
        "until": until,
        "days": (date.fromisoformat(until) - date.fromisoformat(since)).days + 1,
        "totals": t,
        "reconciliation": recon,
        "campaigns": campaigns,
        # One source per day means the day strip adds up to the window totals above it,
        # which it could not do while the days and the totals came from two systems.
        "daily": daily(since, until),
        "ads": ads,
    }


# PBI counts a webinar week from noon Central to noon Central on the following Monday:
# seven days, not eight, because it is noon-to-noon. Central is two hours ahead of the ad
# account's Los Angeles clock all year, since both zones change over on the same dates,
# so the boundary always falls on the top of an hour in Meta's hourly buckets.
WEEK_TZ = ZoneInfo("America/Chicago")
WEEK_HOUR = 12
PREV_WEEKS_MAX = 6

# One-off early openings: {the normal Monday-noon boundary: when it actually fell}.
#
# 2026-09-28: Phil started the ads for the 10-05 webinar that morning rather than at noon,
# so that cycle opens at 3:00 AM CDT (the 1:00 AM Los Angeles hour the new ad sets first
# delivered in; they were set to start 1:44 AM PDT) and runs to noon on 10-05. The cycle
# before it closes at the same instant, so no hour is counted twice or dropped. From
# 10-05 noon it is back to plain noon-to-noon. Keep every entry on the top of an hour:
# Meta's hourly buckets cannot be cut any finer. live.js reads this map via LIVE_CFG.
WEEK_EARLY_OPENS = {
    datetime(2026, 9, 28, 12, tzinfo=WEEK_TZ): datetime(2026, 9, 28, 3, tzinfo=WEEK_TZ),
}


def boundary(noon):
    """When the cycle nominally opening at this Monday noon actually opened."""
    return WEEK_EARLY_OPENS.get(noon, noon)


def week_bounds(now):
    """The cycle currently open: the boundary just passed, and the next one."""
    now_c = now.astimezone(WEEK_TZ)
    monday = now_c.date() - timedelta(days=now_c.weekday())
    noon = datetime.combine(monday, time(WEEK_HOUR), WEEK_TZ)
    if now_c < boundary(noon):  # before a Monday's boundary the open cycle is the earlier one
        noon -= timedelta(days=7)
    return boundary(noon), boundary(noon + timedelta(days=7))


def meta_range(opened, closed):
    """Spend, link clicks and both registration halves between two instants.

    Day-level insights cannot answer a noon boundary, so this reads the 24 hourly buckets
    per day and keeps the ones inside the window. The buckets are labelled in the ad
    account's own timezone, which is what `date_start` is keyed to as well.

    Each day is then checked against Meta's day-level figure for the same day (see the
    note above hourly_rows: either read can come back zeroed). Where the hourly buckets
    fall short of the day:

      a day wholly inside the window   takes the shortfall in full, which is exact: the
                                       day's total is known and all of it is in range
      a day the window cuts through    takes the share of the shortfall that
                                       _cut_shares() places inside the window, by that
                                       day's own hourly delivery (2026-11-16: by clock
                                       time it was badly wrong). That is an estimate,
                                       the only one on the page, and the result says so
                                       (`estimated`) so the page can say so too.
    """
    o = opened.astimezone(ACCOUNT_TZ)
    c = closed.astimezone(ACCOUNT_TZ)
    since, until = o.date().isoformat(), c.date().isoformat()
    now = datetime.now(ACCOUNT_TZ)

    inside, whole_day, hours = {}, {}, 0
    per_hour = {}                                  # {day: {hour: figures + all_clicks}}
    for r in hourly_rows(since, until):
        bucket = r.get("hourly_stats_aggregated_by_advertiser_time_zone", "")
        try:
            hour = int(bucket[:2])
        except ValueError:
            continue
        day = r["date_start"]
        fig = _row_figures(r)
        ph = per_hour.setdefault(day, {}).setdefault(hour, {"spend": 0, "all_clicks": 0})
        ph["spend"] += fig["spend"]
        ph["all_clicks"] += num(r, "clicks")
        allday = whole_day.setdefault(day, _zero())
        for k in DAY_KEYS:
            allday[k] += fig[k]
        stamp = datetime.combine(date.fromisoformat(day), time(hour), ACCOUNT_TZ)
        if o <= stamp < c:
            ins = inside.setdefault(day, _zero())
            for k in DAY_KEYS:
                ins[k] += fig[k]
            hours += 1

    day_level = {}
    for r in campaign_day_rows(since, until):
        d = day_level.setdefault(r["date_start"], _zero())
        for k, v in _row_figures(r).items():
            d[k] += v

    tot = _zero()
    patched, estimated = [], []
    for day in sorted(set(inside) | set(day_level)):
        d0 = datetime.combine(date.fromisoformat(day), time(0), ACCOUNT_TZ)
        d1 = d0 + timedelta(days=1)
        ran_to = min(d1, now)                      # how much of this day has happened
        lo, hi = max(o, d0), min(c, ran_to)
        if hi <= lo:
            continue
        # Whole when nothing of the day (so far) falls outside the window. A minute's
        # slack on the close: the caller's "now" is a moment older than this one.
        whole = o <= d0 and c >= ran_to - timedelta(minutes=10)
        ins = inside.get(day, _zero())
        allday = whole_day.get(day, _zero())
        dl = day_level.get(day, _zero())
        gaps = {k: _short(k, allday[k], dl[k]) for k in DAY_KEYS}
        if whole:
            share = {k: 1.0 for k in DAY_KEYS}
        else:
            elapsed = [h for h in range(24) if d0 + timedelta(hours=h) < ran_to]
            inwin = {h for h in elapsed if o <= d0 + timedelta(hours=h) < c}
            share = _cut_shares(per_hour.get(day, {}), elapsed, inwin, gaps["spend"],
                                (hi - lo) / (ran_to - d0))
        for k in DAY_KEYS:
            gap = gaps[k]
            tot[k] += ins[k] + gap * share[k]
            if gap and k in ("spend", "clicks"):
                if day not in patched:
                    patched.append(day)
                if not whole and day not in estimated:
                    estimated.append(day)

    return {
        "spend": round(tot["spend"], 2),
        "clicks": int(round(tot["clicks"])),
        "hours": hours,
        "form": int(round(tot["form"])),
        "page": int(round(tot["page"])),
        "patched_days": patched,
        "estimated_days": estimated,
    }


def _cut_shares(per_hour, elapsed, inwin, spend_gap, time_share):
    """For a day the window cuts through: what fraction of each metric's hourly shortfall
    belongs inside the window. Spread evenly by hours only as the last resort, because
    this account's spend is anything but even (11-16: $363 before noon Central, $13 an
    hour after it).

      spend        the hours that read $0 (missing or zeroed buckets) when there are any,
                   since that is where a shortfall comes from; else in proportion to spend
      link clicks  in proportion to hourly all-clicks (Meta has zeroed hourly link clicks
                   since 2026-11-15 but kept all-clicks), else to the repaired spend
      forms        in proportion to the repaired spend
    """
    def frac(w):
        tot = sum(w.get(h, 0) for h in elapsed)
        return sum(w.get(h, 0) for h in inwin) / tot if tot > 0 else time_share

    spend = {h: per_hour.get(h, {}).get("spend", 0) for h in elapsed}
    dead = [h for h in elapsed if spend[h] <= 0]
    sw = {h: 1.0 for h in dead} if (spend_gap and dead) else spend
    sw_tot = sum(sw.get(h, 0) for h in elapsed)
    fixed = {h: spend[h] + (spend_gap * sw.get(h, 0) / sw_tot if sw_tot else 0)
             for h in elapsed}
    allc = {h: per_hour.get(h, {}).get("all_clicks", 0) for h in elapsed}
    s_share = frac(sw)
    c_share = frac(allc) if sum(allc.values()) > 0 else frac(fixed)
    r_share = frac(fixed)
    return {"spend": s_share, "clicks": c_share, "form": r_share, "page": r_share}


def meta_instant_range(opened, closed):
    """meta_range() as the tuple older callers unpack."""
    m = meta_range(opened, closed)
    return m["spend"], m["clicks"], m["hours"], m["form"], m["page"]


def week_cycle(opened, closed, now, label):
    """One noon-Monday-to-noon-Monday cycle, on the same five metrics as every other box."""
    # Never ask Meta past now: an hour bucket that has not happened yet returns nothing,
    # and counting it as elapsed would understate the cycle's rates on live spend.
    api_close = min(closed, now)
    closing_now = closed > now

    m = meta_range(opened, api_close)
    spend, clicks, hours, form, page = (m["spend"], m["clicks"], m["hours"],
                                        m["form"], m["page"])

    # Registrations are Hyros over the same instants. Hyros takes an offset-bearing
    # timestamp, so the noon boundary is exact on its side too; a naive local time is
    # rejected with a 400. Its campaign list has to be the one that actually delivered in
    # THIS cycle, not the one delivering now, or a campaign since paused drops out
    # silently and takes its leads with it.
    ids = delivering_campaign_ids(opened.astimezone(ACCOUNT_TZ).date().isoformat(),
                                  api_close.astimezone(ACCOUNT_TZ).date().isoformat())
    hy = hyros_range(ids, opened.isoformat(timespec="seconds"),
                     api_close.isoformat(timespec="seconds")) if ids else None

    # The headline is GHL's funnel opt-ins plus Meta's instant forms over the same two
    # instants. A GHL read that failed leaves `leads` as None, never 0.
    ghl = ghl_optins(opened, api_close)
    leads = ghl + form if ghl is not None else None

    return {
        "meta_lead_form": form,
        "meta_page_optin": page,
        "ghl_optins": ghl,
        "hyros_leads": hy["leads"] if hy else None,
        "early_open": opened != opened.replace(hour=WEEK_HOUR, minute=0),
        "label": label,
        "opened": opened.isoformat(timespec="minutes"),
        "closed": closed.isoformat(timespec="minutes"),
        # Rendered under the cycle's own CDT/CST label, so it has to be carried in
        # Central. `now` comes off the account's Los Angeles clock, two hours behind, and
        # shipping it raw made an open week read "through 10:40 AM CDT" at 12:40 CDT:
        # a boundary report that looked like it had stopped before the noon cap.
        "api_closed": api_close.astimezone(WEEK_TZ).isoformat(timespec="minutes"),
        "closing_now": closing_now,
        # Elapsed comes off the clock. `buckets` is how many hourly rows Meta actually
        # returned, which is lower whenever an hour had no delivery, so it is not a
        # measure of progress through the cycle.
        "elapsed_hours": int((api_close - opened).total_seconds() // 3600),
        "total_hours": int((closed - opened).total_seconds() // 3600),
        "buckets": hours,
        # Days where Meta's hourly buckets came back short and the day-level figure was
        # used instead; `estimated` only when one of them sits on the cycle's boundary.
        "patched_days": m["patched_days"],
        "estimated_days": m["estimated_days"],
        "tz_abbrev": opened.strftime("%Z"),
        "spend": spend,
        "link_clicks": clicks,
        "cost_per_link_click": round(spend / clicks, 2) if clicks else None,
        "leads": leads,
        "cost_per_lead": round(spend / leads, 2) if leads else None,
        "conv_rate": round(leads / clicks * 100, 2) if clicks and leads is not None else None,
    }


def previous_weeks(opened, now):
    """Completed cycles before the open one, newest first, back to the program launch."""
    spans = []
    launch = date.fromisoformat(WINDOW_START)
    # Walk the nominal Monday noons, then map each through boundary(), so an early
    # opening shortens the cycle before it instead of shifting every later one.
    cur = opened.replace(hour=WEEK_HOUR, minute=0)
    for _ in range(PREV_WEEKS_MAX):
        cur = cur - timedelta(days=7)
        if boundary(cur + timedelta(days=7)).astimezone(ACCOUNT_TZ).date() <= launch:
            break                       # cycle closed before the program existed
        spans.append((boundary(cur), boundary(cur + timedelta(days=7))))
    if not spans:
        return []
    with ThreadPoolExecutor(len(spans)) as ex:
        weeks = list(ex.map(lambda sp: week_cycle(sp[0], sp[1], now, "Previous week"), spans))
    return [w for w in weeks if w["spend"] or w["leads"]]


def prune(data_dir):
    snaps = sorted(data_dir.glob("*_webinar_snapshot.json"))
    for old in snaps[:-KEEP_SNAPSHOTS]:
        old.unlink()
    return max(0, len(snaps) - KEEP_SNAPSHOTS)


def main():
    global TOKEN
    TOKEN = token()

    now = datetime.now(ACCOUNT_TZ)
    today = now.date()

    print(f"Account {ACCOUNT} ({ACCOUNT_LABEL})   {now:%Y-%m-%d %H:%M %Z}")

    camps = webinar_campaigns()
    live = [c for c in camps if c["effective_status"] == "ACTIVE"]
    print(f"  {len(camps)} campaigns match '{CAMPAIGN_MATCH}' ({len(live)} active)")

    # Nothing downstream takes a campaign id list any more. Every figure on this page
    # comes from ONE Graph filter, `campaign.name CONTAIN "webinar"`, applied at ad,
    # campaign, account and hourly level alike, so every webinar campaign that delivered
    # in a window is in that window by construction. Selecting by ACTIVE status here as
    # well used to be a second, narrower definition of scope sitting beside the filter,
    # and a campaign paused mid-window would fall out of one but not the other.

    if len(sys.argv) >= 3:
        windows = {"launch": pull_window(
            sys.argv[1], sys.argv[2], "Custom window",
            "Explicit window passed on the command line.")}
        default_window = "launch"
    else:
        # Trailing windows never reach back before the program launched: those campaigns
        # stopped in 2024 and would blend a different era into "this week".
        def back(days):
            return max(WINDOW_START, (today - timedelta(days=days - 1)).isoformat())

        # One hourly read and one day-level read over the widest span; every window,
        # the open week and the previous weeks are then cut from those two answers
        # instead of each asking Meta for its own overlapping slice (ten hourly reads
        # and nine campaign reads a run, before 2026-11-15).
        hourly_rows(WINDOW_START, today.isoformat())
        campaign_day_rows(WINDOW_START, today.isoformat())
        ghl_submissions()

        specs = {
            "3d": (back(3), today.isoformat(), "Last 3 days",
                   "The trailing three days: what the account is doing right now."),
            "7d": (back(7), today.isoformat(), "Last 7 days",
                   "The trailing seven days, matching the weekly webinar cadence."),
            "launch": (WINDOW_START, today.isoformat(), "Since launch",
                       "Everything since the weekly webinar program went live."),
        }
        with ThreadPoolExecutor(len(specs)) as ex:
            futs = {k: ex.submit(pull_window, *v) for k, v in specs.items()}
            windows = {k: f.result() for k, f in futs.items()}
        # The funnel runs on a weekly cycle, so the week is the honest default: three days
        # is a spot check and since-launch flattens this week into the average of all of
        # them. It also sits between the other two, one click from either.
        default_window = "7d"

    # One creative store shared by every window: the same ad appears in both, and
    # inlining its image twice would double the page for nothing.
    ad_ids = sorted({a["ad_id"] for w in windows.values() for a in w["ads"]})
    recent = {a["ad_id"] for a in windows.get("7d", {}).get("ads", [])}
    cr = creatives(ad_ids, last_snapshot().get("creatives"), recent)
    fmt = {}
    for aid in ad_ids:
        fmt[aid] = cr.get(aid, {}).get("format", "IMAGE")
    for w in windows.values():
        for a in w["ads"]:
            a["format"] = fmt.get(a["ad_id"], "IMAGE")
    n_video = sum(1 for v in cr.values() if v["format"] == "VIDEO")
    print(f"  {len(cr)} creatives resolved ({n_video} video, {len(cr) - n_video} image)")

    # Today's box. Spend and link clicks come from Meta's own daily row for today so they
    # agree with the day strip below; registrations are Hyros, like every other
    # registration figure on this page. Meta's own two actions ride along for the
    # cross-check line.
    today_iso = today.isoformat()
    day_row = next((d for d in windows[default_window]["daily"] if d["date"] == today_iso), None)

    spend = day_row["spend"] if day_row else 0.0
    clicks = day_row["link_clicks"] if day_row else 0
    form = day_row["meta_lead_form"] if day_row else 0
    page = day_row["meta_page_optin"] if day_row else 0
    hy_leads = day_row["leads"] if day_row else 0
    # Today on the account's own clock, the same day Meta's lead-form count covers.
    day_open = datetime.combine(today, time(0), ACCOUNT_TZ)
    ghl = ghl_optins(day_open, day_open + timedelta(days=1))
    leads = ghl + form if ghl is not None else None
    print(f"  today: {leads} registrations = {ghl} GHL funnel opt-ins + {form} instant forms "
          f"(hyros {hy_leads}, meta pixel {page}), ${spend:,.2f}, {clicks} link clicks")
    todays = {
        "date": today_iso,
        "spend": spend,
        "link_clicks": clicks,
        "cost_per_link_click": round(spend / clicks, 2) if clicks else None,
        "leads": leads,
        "ghl_optins": ghl,
        "hyros_leads": hy_leads,
        "meta_lead_form": form,
        "meta_page_optin": page,
        "cost_per_lead": round(spend / leads, 2) if leads else None,
        "conv_rate": round(leads / clicks * 100, 2) if clicks and leads is not None else None,
        "source": REG_SOURCE,
        "fetched_at": datetime.now(ACCOUNT_TZ).isoformat(timespec="seconds"),
    }

    # Yesterday, whole, on the same definition: what today is read against.
    yday = today - timedelta(days=1)
    y_row = next((d for d in windows[default_window]["daily"]
                  if d["date"] == yday.isoformat()), None)
    yesterday = None
    if y_row:
        y_open = datetime.combine(yday, time(0), ACCOUNT_TZ)
        y_ghl = ghl_optins(y_open, day_open)
        y_leads = y_ghl + y_row["meta_lead_form"] if y_ghl is not None else None
        yesterday = {
            "date": yday.isoformat(),
            "spend": y_row["spend"],
            "link_clicks": y_row["link_clicks"],
            "cost_per_link_click": (round(y_row["spend"] / y_row["link_clicks"], 2)
                                    if y_row["link_clicks"] else None),
            "leads": y_leads,
            "cost_per_lead": round(y_row["spend"] / y_leads, 2) if y_leads else None,
            "conv_rate": (round(y_leads / y_row["link_clicks"] * 100, 2)
                          if y_row["link_clicks"] and y_leads is not None else None),
        }

    opened, closed = week_bounds(now)
    wk = week_cycle(opened, closed, now, "This week")
    prev = previous_weeks(opened, now)
    if wk:
        print(f"  week {wk['opened']} -> {wk['closed']} "
              f"({'open' if wk['closing_now'] else 'complete'}, "
              f"{wk['elapsed_hours']}/{wk['total_hours']}h): "
              f"{wk['leads']} registrations, ${wk['spend']:,.2f}, {wk['link_clicks']} clicks")
    for w in prev:
        print(f"    prev {w['opened'][:16]} -> {w['closed'][:16]}: "
              f"{w['leads']} registrations, ${w['spend']:,.2f}")
    if not prev:
        print("    no completed cycle before this one yet")

    snap = {
        "meta": {
            "client": "Photography Business Institute",
            "short_name": "Joy of Marketing",
            "account_id": ACCOUNT.replace("act_", ""),
            "account_label": ACCOUNT_LABEL,
            "currency": "USD",
            "timezone": str(ACCOUNT_TZ),
            "timezone_abbrev": now.strftime("%Z"),
            "scope": f"Campaigns whose name contains '{CAMPAIGN_MATCH}'",
            # Carried literally as well as in prose: the page's live-refresh layer has to
            # send Meta the same filter this pull used, and parsing it back out of `scope`
            # would be a second definition waiting to drift.
            "campaign_match": CAMPAIGN_MATCH,
            "window_start": WINDOW_START,
            "week_tz": str(WEEK_TZ),
            "lead_form_action": LEAD_FORM_ACTION,
            "page_optin_action": PAGE_OPTIN_ACTION,
            "ghl_stats_url": GHL_STATS_URL,
            "ghl_location": GHL_LOCATION,
            "ghl_funnel": GHL_WEBINAR_FUNNEL,
            "ghl_forms": list(GHL_WEBINAR_FORMS),
            "week_early_opens": {k.isoformat(timespec="minutes"): v.isoformat(timespec="minutes")
                                 for k, v in WEEK_EARLY_OPENS.items()},
            "headline_source": REG_SOURCE,
            "lead_source": "Hyros REST /attribution, last click",
            "source": "Meta Graph API v21.0 (ads_read)",
            "pulled_at": now.isoformat(timespec="seconds"),
            "pulled_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "default_window": default_window,
            "weekly_target": targets()[0],
            "cpl_max": targets()[1],
            "campaigns_matched": [
                {"id": c["id"], "name": c["name"], "status": c["effective_status"],
                 "created": c["created_time"][:10]}
                for c in sorted(camps, key=lambda x: x["created_time"], reverse=True)
            ],
        },
        "today": todays,
        "yesterday": yesterday,
        "week": wk,
        "prev_weeks": prev,
        "creatives": cr,
        "windows": windows,
    }

    data_dir = HERE / "data"
    data_dir.mkdir(exist_ok=True)
    out = data_dir / f"{now:%Y-%m-%dT%H}_webinar_snapshot.json"
    out.write_text(json.dumps(snap, separators=(",", ":")))
    dropped = prune(data_dir)
    print(f"  wrote {out.relative_to(HERE)}" + (f"  (pruned {dropped} old)" if dropped else ""))


if __name__ == "__main__":
    main()
