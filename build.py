#!/usr/bin/env python3
"""
Render the PBI webinar dashboard from the newest snapshot in data/.

Output is index.html plus a creatives/ folder beside it. Each ad creative is downloaded
once, downscaled, and kept as its own small JPEG, so the page survives Meta's signed-CDN
links expiring; the page refers to them by relative path and the browser fetches only
the ones on screen.

Until 2026-11-15 every creative was inlined into the HTML as base64. That was 2.7 MB
when the program had 80 ads; "Since launch" now lists 1,129, and the page had grown to
37 MB, all of it parsed before the first number could paint.

    python3 build.py                 # newest snapshot
    python3 build.py data/2026-08-13T14_webinar_snapshot.json
"""

import base64
import hashlib
import html
import json
import shutil
import subprocess
from time import sleep
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
CACHE = HERE / "creative-cache"
# What the page actually links to: only the creatives this build references, copied out
# of the cache, so the published folder does not carry every image ever downloaded.
CREATIVES = HERE / "creatives"

# Rows of "Every ad" shown before the fold. The rest stay in the page, hidden, one click
# away; their thumbnails are not fetched until then.
ROWS_SHOWN = 50

# A local fonts/ wins so the deploy checkout is self-contained; in the workspace the
# shared folder is used instead and there is nothing to keep in sync. Missing fonts
# degrade to the CSS stack rather than failing the build.
_LOCAL_FONTS = HERE / "fonts"
FONTS = _LOCAL_FONTS if _LOCAL_FONTS.is_dir() else HERE.parent.parent / "ad-reporting-platform" / "fonts"

IMG_PX = 560
IMG_Q = 74

# How many ads get the featured treatment, per format. The rest live in the table.
FEATURED = 5

# An ad thinner than this is reported but flagged: a 1-lead ad on $2 of spend has a
# spectacular cost per lead and no evidence behind it.
THIN_SPEND = 25.0
THIN_LINK_CLICKS = 20

# PBI Brand Standards v1.0 (2023), read from the brand sheet rather than sampled off a
# page: Pantone pairings included so the palette is auditable. Onyx + Orange + White is
# the core logomark colorway; approved background colorways are Onyx, Orange, Burgundy,
# Slate and Livid Grey.
#
# Each colour has one job here, so the page reads as a system rather than as decoration:
#   Orange     the Lead metric and every primary accent
#   Burgundy   the blended Today box, the one panel that mixes two sources
#   Slate      the video block, so format is legible before you read a word
#   Citron     thin-data warnings only, never as a general accent
#   Livid Grey surfaces and rules
BRAND = {
    "onyx": "#212121",       # Pantone 419 C
    "burgundy": "#720C3A",   # Pantone 4074 C
    "orchid": "#B065C0",     # Pantone 2067 C
    "slate": "#38C5BA",      # Pantone 3262 C
    "citron": "#E4E439",     # Pantone 396 C
    "orange": "#FF522B",     # Pantone 172 C
    "livid": "#EAECEF",      # Pantone 649 C
}

# PBI's own lockup, taken from their site: the reversed (white type) cut for the dark
# masthead and the dark cut for print. Both are trimmed to their ink. If these files are
# missing the masthead falls back to type alone rather than shipping a stand-in mark.
LOGO_REVERSED = HERE / "brand" / "pbi-logo-reversed.png"
LOGO_DARK = HERE / "brand" / "pbi-logo.png"


def logo_uri(path):
    if not path.exists():
        return None
    return ("data:image/png;base64,"
            + base64.b64encode(path.read_bytes()).decode("ascii"))


def lockup():
    rev, dark = logo_uri(LOGO_REVERSED), logo_uri(LOGO_DARK)
    if not rev:
        return ('<span class="wordmark"><b>Photography Business Institute</b>'
                '<i>Joy of Marketing</i></span>')
    dark_img = (f'<img class="logo logo-print" src="{dark}" alt="">' if dark else "")
    return (f'<img class="logo logo-screen" src="{rev}" '
            f'alt="Photography Business Institute">{dark_img}')


def short_name(name):
    """Everything after the third pipe.

    Ad names run `Video 06 | AC 2 | H1 | Ad #5`, and the first three segments are the
    same on nearly every ad, so they cost two clamped lines and say nothing. Anything
    with fewer than four segments is left alone rather than truncated to nothing, and a
    trailing segment that is itself empty falls back to the full name.
    """
    parts = (name or "").split("|")
    if len(parts) < 4:
        return (name or "").strip()
    tail = "|".join(parts[3:]).strip()
    return tail or (name or "").strip()


def rank_key(ad):
    """Volume first, then efficiency. A lucky 1-lead ad must not outrank a 7-lead ad."""
    return (-ad["leads"], ad["cost_per_lead"] if ad["cost_per_lead"] is not None else 9e9,
            -ad["spend"])


def thin(ad):
    return ad["spend"] < THIN_SPEND or ad["link_clicks"] < THIN_LINK_CLICKS


def cache_key(url):
    """Identity of a creative, stable across pulls.

    Meta serves the two kinds of asset in opposite shapes:

      scontent-*.fbcdn.net/v/t45.../abc123.png?_nc_sig=...   identity in the PATH,
                                                             rotating signature in the query
      www.facebook.com/ads/image/?d=AQIGr64AC4Ud...          identity in the QUERY,
                                                             path identical for every asset

    Keying on the path alone is right for the first and catastrophic for the second: every
    video poster collapses to one key, so all 23 video ads reused whichever poster was
    downloaded first. Key on whichever part actually identifies the asset.
    """
    p = urllib.parse.urlparse(url)
    if "/ads/image" in p.path:
        d = urllib.parse.parse_qs(p.query).get("d", [""])[0]
        if d:
            return "adsimage:" + d
    return f"{p.scheme}://{p.netloc}{p.path}"


def creative_file(url):
    """The cached, downscaled JPEG for one creative URL, or None. Downloads on a miss."""
    if not url:
        return None
    CACHE.mkdir(exist_ok=True)
    dst = CACHE / (hashlib.sha1(cache_key(url).encode()).hexdigest()[:16] + ".jpg")
    if not dst.exists():
        raw = dst.with_suffix(f".{hashlib.sha1(url.encode()).hexdigest()[:8]}.raw")
        try:
            # -L matters: a video ad's poster is served from facebook.com/ads/image/?d=...,
            # which 302s to the CDN. Without it every video silently lost its still and
            # the whole Best videos block rendered as empty tiles.
            # --retry: on 2026-11-16 five video posters failed once and showed "creative
            # unavailable" although the same URLs downloaded fine a minute later.
            subprocess.run(["curl", "-sSL", "--fail", "--max-time", "25", "--retry", "3",
                            "--retry-all-errors", "-o", str(raw), url],
                           check=True, capture_output=True)
            with Image.open(raw) as im:
                im = im.convert("RGB")
                im.thumbnail((IMG_PX, IMG_PX))
                im.save(dst, "JPEG", quality=IMG_Q, optimize=True)
        except (subprocess.CalledProcessError, OSError):
            # A missing creative is cosmetic; the row still carries its numbers.
            return None
        finally:
            raw.unlink(missing_ok=True)
    return dst


def creative_paths(cr_raw):
    """{ad_id: "creatives/<hash>.jpg"} for every ad whose creative could be had.

    Downloads run eight at a time (a first build of 1,100 ads one by one took minutes),
    then the referenced files are copied beside the page and anything left over from an
    earlier build is removed.
    """
    urls = {ad_id: c.get("image_url") for ad_id, c in cr_raw.items()}
    with ThreadPoolExecutor(8) as ex:
        files = dict(zip(urls, ex.map(creative_file, urls.values())))
    # Second pass, one at a time, for what failed. facebook.com/ads/image answers some of
    # eight parallel poster requests with something that is not an image (2026-11-16:
    # three to five video ads showed "creative unavailable" each build, every one of
    # which downloaded fine on its own a minute later).
    for ad_id in [a for a, f in files.items() if not f and urls[a]]:
        sleep(0.5)
        files[ad_id] = creative_file(urls[ad_id])

    CREATIVES.mkdir(exist_ok=True)
    wanted, out = set(), {}
    for ad_id, f in files.items():
        if not f:
            continue
        wanted.add(f.name)
        dst = CREATIVES / f.name
        if not dst.exists():
            shutil.copyfile(f, dst)
        out[ad_id] = f"creatives/{f.name}"
    for old in CREATIVES.glob("*.jpg"):
        if old.name not in wanted:
            old.unlink()
    return out


def money(v, dp=2):
    return "—" if v is None else f"${v:,.{dp}f}"


def n(v):
    return "—" if v is None else f"{v:,.0f}"


def pct(v, dp=2):
    return "—" if v is None else f"{v:.{dp}f}%"


def e(s):
    return html.escape(str(s if s is not None else ""))


def fmt_day(iso):
    y, mo, d = iso.split("-")
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return f"{months[int(mo) - 1]} {int(d)}, {y}"


def day_list(days):
    """'Nov 14 and Nov 15' from ISO dates."""
    names = [fmt_day(d).split(",")[0] for d in days]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def fmt_stamp(iso, abbrev=""):
    """'Aug 13, 2026 at 2:29 PM PDT' from the snapshot's tz-aware timestamp.

    The abbreviation is carried in the snapshot: parsing an ISO string yields a plain
    fixed offset, so tzname() here would render the useless 'UTC-07:00'.
    """
    dt = datetime.fromisoformat(iso)
    hour = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{fmt_day(dt.date().isoformat())} at {hour}:{dt.minute:02d} {ampm} {abbrev}".strip()


# ---------------------------------------------------------------- components

def stat_block(a, big=False):
    """The five reported metrics, in the order they are argued: what it produced,
    what that cost, what drove it, what that cost, what was spent to get it."""
    cells = [
        (n(a["leads"]), "registrations"),
        (money(a["cost_per_lead"], 0), "per registration"),
        (n(a["link_clicks"]), "link clicks"),
        (money(a["cost_per_link_click"]), "per link click"),
        (money(a["spend"], 0), "spent"),
    ]
    return "".join(f'<span class="stat"><b>{v}</b><i>{lab}</i></span>' for v, lab in cells)


def featured_card(a, i, cr):
    fmt = a.get("format", "IMAGE")
    has = bool(cr.get(a["ad_id"], {}).get("thumb"))
    img = (f'<img data-cr="{e(a["ad_id"])}" alt="" loading="lazy" decoding="async">' if has
           else '<span class="card-missing">creative unavailable</span>')
    play = '<span class="play" aria-hidden="true"></span>' if fmt == "VIDEO" else ""
    chips = '<span class="chip chip-thin">thin data</span>' if a["thin"] else ""
    # The name rides at the top of the card, not under the image. These creatives are
    # 9:16, so a name below a lead card sits a thousand pixels from the thing it names.
    return f"""
      <button class="card" data-ad="{e(a['ad_id'])}"
              aria-label="Open creative and full numbers for {e(a['ad_name'])}">
        <span class="card-head" title="{e(a['ad_name'])}">
          <span class="card-rank">{i + 1:02d}</span>
          <span class="card-name">{e(short_name(a['ad_name']))}</span>
        </span>
        <span class="card-img">{img}{play}</span>
        <span class="card-body">
          <span class="card-set">{e(a['adset_name'])}{chips}</span>
          <span class="card-stats">{stat_block(a)}</span>
        </span>
      </button>"""


def thumb_button(a, cr):
    if cr.get(a["ad_id"], {}).get("thumb"):
        v = ' data-video="1"' if a.get("format") == "VIDEO" else ""
        return (f'<button class="thumb" data-ad="{e(a["ad_id"])}"{v} '
                f'aria-label="Open creative for {e(a["ad_name"])}">'
                f'<img data-cr="{e(a["ad_id"])}" alt="" loading="lazy" decoding="async">'
                f'</button>')
    return '<span class="thumb thumb-missing" aria-hidden="true"></span>'


def featured_block(ads, fmt, cr):
    """Top ads of one format. Backfills on link clicks when too few have led yet."""
    pool = [a for a in ads if a.get("format") == fmt]
    if not pool:
        return None, 0, []
    picked = [a for a in pool if a["leads"] > 0][:FEATURED]
    if len(picked) < FEATURED:
        rest = [a for a in pool if a not in picked]
        picked += sorted(rest, key=lambda x: -x["link_clicks"])[:FEATURED - len(picked)]
    return "".join(featured_card(a, i, cr) for i, a in enumerate(picked)), len(pool), picked


def recon_line(r):
    d = r["deltas"]
    if r["worst_grade"] == "exact":
        meta_part = ("Spend and link clicks summed from the ad rows equal the figures Meta "
                     "reports at account level for the same filter and window, exactly.")
    else:
        parts = []
        for k, label in (("spend", "Spend"), ("link_clicks", "Link clicks")):
            x = d[k]
            if x["grade"] == "exact":
                parts.append(f"{label} match exactly.")
            else:
                val = money(x['ad_sum']) if k == "spend" else n(x['ad_sum'])
                acct = money(x['account']) if k == "spend" else n(x['account'])
                parts.append(f"{label} sum to {val} against {acct} at account level "
                             f"({x['pct']}%{', within tolerance' if x['grade'] == 'drift' else ', OUT OF TOLERANCE'}).")
        tail = ("" if r["worst_grade"] == "drift" else
                " A gap this size is not attribution rounding; treat this pull as suspect.")
        meta_part = (" ".join(parts) + " Ad rows and account totals differ slightly because an "
                     "ad deleted mid-window still counts at account level while returning no "
                     "ad row." + tail)

    h = r.get("registrations")
    if not h:
        return meta_part
    return (meta_part + f" Registrations are checked the same way: the ad rows sum to "
            f"{n(h['ad_sum'])} against {n(h['campaign_sum'])} at campaign level for the same "
            f"window, a {h['pct']}% gap. Meta counted {n(h['meta_total'])} over the same "
            f"period, {n(h['meta_lead_form'])} on-Meta lead forms and "
            f"{n(h['meta_page_optin'])} opt-ins on the funnel page.")


def bar_path(x, y, w, h, r=4):
    """A bar with only its top corners rounded, so the data end reads as a cap and the
    baseline stays a hard edge. A fully rounded rect would lift the bar off the axis."""
    r = max(0, min(r, w / 2, h))
    return (f"M{x:.2f},{y + h:.2f} L{x:.2f},{y + r:.2f} Q{x:.2f},{y:.2f} {x + r:.2f},{y:.2f} "
            f"L{x + w - r:.2f},{y:.2f} Q{x + w:.2f},{y:.2f} {x + w:.2f},{y + r:.2f} "
            f"L{x + w:.2f},{y + h:.2f} Z")


def daily_chart(daily, key, label, unit, series_class):
    """One measure over time, as bars.

    Two measures on one pair of axes would need two scales, so registrations and spend
    get a chart each rather than a dual axis. One series per chart means no legend is
    needed: the heading names it. Only the latest bar is labelled, with the rest on
    hover, so the axis stays readable as the window grows past a handful of days.
    """
    if not daily:
        return ""
    vals = [d[key] for d in daily]
    top = max(vals) or 1
    n = len(daily)

    W, H = 760.0, 190.0
    PAD_L, PAD_R, PAD_T, PAD_B = 4.0, 4.0, 26.0, 30.0
    plot_w = W - PAD_L - PAD_R
    plot_h = H - PAD_T - PAD_B
    slot = plot_w / n
    bw = min(46.0, slot - 8.0)          # 8px of surface between bars, never fatter than 46

    grid = "".join(
        f'<line class="cgrid" x1="0" x2="{W:.0f}" y1="{PAD_T + plot_h * f:.1f}" '
        f'y2="{PAD_T + plot_h * f:.1f}"/>' for f in (0, .5, 1))

    # Label every date when there is room, otherwise first, last and a middle sample.
    show_every = 1 if n <= 10 else max(2, round(n / 8))

    bars = []
    for i, d in enumerate(daily):
        v = d[key]
        h = (v / top) * plot_h if top else 0
        x = PAD_L + i * slot + (slot - bw) / 2
        y = PAD_T + plot_h - h
        last = i == n - 1
        day = fmt_day(d["date"])
        bars.append(
            f'<g class="cbar{" is-last" if last else ""}" tabindex="0" role="listitem">'
            f'<title>{e(day)}: {e(unit(v))}</title>'
            f'<rect class="chit" x="{PAD_L + i * slot:.2f}" y="{PAD_T:.1f}" '
            f'width="{slot:.2f}" height="{plot_h:.1f}"/>'
            f'<path class="cmark" d="{bar_path(x, y, bw, max(h, 2))}"/>'
            f'<text class="cval" x="{x + bw / 2:.2f}" y="{max(y - 8, 12):.1f}">{e(unit(v))}</text>'
            f'</g>')
        if i % show_every == 0 or last:
            bars.append(
                f'<text class="cday" x="{x + bw / 2:.2f}" y="{H - 10:.1f}">'
                f'{e(day.rsplit(",", 1)[0])}</text>')

    return f"""
      <figure class="chart {series_class}">
        <figcaption>
          <span class="chart-label">{e(label)}</span>
          <span class="chart-peak">peak {e(unit(top))}</span>
        </figcaption>
        <svg viewBox="0 0 {W:.0f} {H:.0f}" role="list" aria-label="{e(label)}">
          {grid}{''.join(bars)}
        </svg>
      </figure>"""


def summary_box(flag, title, blurb, cells, note, extra_class="", box_id="", prev=None):
    """One scoreboard: the headline count and the five figures it is read against.
    Today and the weekly summary are the same object with different bounds, so they share
    this renderer rather than drifting apart.

    `prev` is (label, [six values]): the same six figures for the period before, printed
    under each card so the number has something to be read against.
    """
    def under(i):
        if not prev or prev[1][i] is None:
            return ""
        return f'<p class="prevline">{e(prev[0])}: <b>{e(prev[1][i])}</b></p>'

    hero = cells[0]
    rest = "".join(f"""
        <div class="tcell">
          <p class="tcell-label">{e(label)}</p>
          <p class="tcell-value">{e(value)}</p>
          <p class="tcell-def">{e(defn)}</p>{under(i + 1)}
        </div>""" for i, (label, value, defn) in enumerate(cells[1:]))

    return f"""
  <section class="today {extra_class}" id="{box_id}">
    <div class="today-head">
      <h2>{e(title)}</h2>
      <span class="today-flag">{flag}</span>
      <p>{blurb}</p>
    </div>
    <div class="today-body">
      <div class="thero">
        <p class="thero-value">{hero[1]}</p>
        <p class="thero-label">{e(hero[0])}</p>
        <p class="thero-def">{e(hero[2])}</p>{under(0)}
      </div>
      <div class="tgrid">{rest}</div>
    </div>
    <p class="tnote">{note}</p>
  </section>"""


def six(b):
    """The six scoreboard figures of a period, formatted, for a comparison line."""
    if not b:
        return None
    return [
        n(b["leads"]) if b.get("leads") is not None else None,
        money(b["cost_per_lead"]) if b.get("cost_per_lead") else None,
        n(b["link_clicks"]),
        money(b["cost_per_link_click"]) if b.get("cost_per_link_click") else None,
        money(b["spend"]),
        pct(b["conv_rate"]) if b.get("conv_rate") else None,
    ]


def reg_sub(ghl, form):
    """The line under a headline registration count: its own arithmetic, so the client
    can check each half against the system that holds it (live.js writes the same)."""
    if ghl is None:
        return "GoHighLevel could not be read, so no count is shown"
    return f"{n(ghl)} funnel opt-ins (GoHighLevel) + {n(form or 0)} Meta instant forms"


def blended_cells(leads, cost_per_lead, link_clicks, cost_per_click, spend, conv,
                  spend_def, have, meta_form=None, meta_page=None, ghl=None):
    """The six figures, in the order they are argued. Identical for every window.

    Since 2026-09-28 the headline is GoHighLevel's funnel opt-ins plus Meta's instant
    forms, and the line under it prints those two halves: a real sum, so the client can
    check each half where it lives.
    """
    sub = reg_sub(ghl, meta_form)
    return [
        ("Webinar registrations", n(leads) if have else "—", sub),
        ("Cost per registration", money(cost_per_lead) if cost_per_lead else "—", "Spend ÷ registrations"),
        ("Link clicks", n(link_clicks), "Outbound to the page"),
        ("Cost per link click", money(cost_per_click), "Spend ÷ link clicks"),
        ("Total ad spend", money(spend, 2), spend_def),
        ("Conversion rate", pct(conv) if conv else "—", "Registrations ÷ link clicks"),
    ]


def today_html(t, yesterday=None):
    """Today's box. Outside the window tabs because it is always today, whichever tab is
    showing, and set apart because it is the figure the day is steered on."""
    if not t:
        return ""
    have = t.get("leads") is not None

    cells = blended_cells(t.get("leads"), t.get("cost_per_lead"),
                          t["link_clicks"], t["cost_per_link_click"], t["spend"],
                          t.get("conv_rate"), "Amount spent today", have,
                          t.get("meta_lead_form", 0), t.get("meta_page_optin", 0),
                          t.get("ghl_optins"))

    mp, hy = t.get("meta_page_optin", 0), t.get("hyros_leads")
    note = (f'<b>Cross-checks for today.</b> <span id="today-meta">Hyros counts '
            f'{"—" if hy is None else n(hy)}; Meta\'s pixel counts {n(mp)} funnel opt-ins.'
            '</span> Neither is the headline. Meta\'s pixel conversions arrive over the '
            'following hours, so it reads low early in the day. The day runs on the ad '
            'account\'s own clock, Pacific time, and today is still running, so the costs '
            'move through the day.')

    y = six(yesterday)
    return summary_box(f'Today · {fmt_day(t["date"])}',
                       "Today so far",
                       "Everyone who registered today, from the ads, against today\'s ad "
                       "spend. This is the number to steer on. Yesterday is the full day.",
                       cells, note, "", "box-today",
                       ("Yesterday", y) if y else None)


def fmt_dt(iso, abbrev=""):
    """'Mon Aug 10, 12:00 PM CDT' from a tz-aware ISO stamp."""
    dt = datetime.fromisoformat(iso)
    hour = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][dt.month - 1]
    return f"{dt.strftime('%a')} {mon} {dt.day}, {hour}:{dt.minute:02d} {ampm} {abbrev}".strip()


def week_html(w, last=None):
    """The noon-Central Monday cycle, in the same format as today."""
    if not w:
        return ""
    have = w.get("leads") is not None
    tz = w.get("tz_abbrev", "")
    span = f'{fmt_dt(w["opened"], tz)} – {fmt_dt(w["closed"], tz)}'
    cells = blended_cells(w["leads"], w.get("cost_per_lead"), w["link_clicks"],
                          w.get("cost_per_link_click"), w["spend"], w.get("conv_rate"),
                          "Amount spent this week", have,
                          w.get("meta_lead_form"), w.get("meta_page_optin"),
                          w.get("ghl_optins"))

    if w.get("early_open"):
        blurb = (f'Registrations for the upcoming webinar. This cycle opened early, at '
                 f'{fmt_dt(w["opened"], tz)}, when the ads for this webinar started, and '
                 f'closes at {fmt_dt(w["closed"], tz)}. After that it is back to the usual '
                 f'week: noon Central Monday to noon Central the following Monday.')
    else:
        blurb = ('Registrations for the upcoming webinar. PBI\'s webinar week runs noon '
                 'Central on Monday through noon Central the following Monday, seven days '
                 'end to end.')

    # Spend, link clicks and instant forms come off Meta's hourly buckets; GoHighLevel's
    # opt-ins are cut on their own timestamps, so both sides of the boundary are exact.
    src = ('Spend, link clicks and instant forms are sliced from Meta\'s hourly buckets and '
           'GoHighLevel\'s opt-ins are cut on their own timestamps, so the boundary is exact '
           'on both sides.')

    if w["closing_now"]:
        note = (f'<span class="tflag">Open</span> {w["elapsed_hours"]} of '
                f'{w["total_hours"]} hours counted, through '
                f'{fmt_dt(w["api_closed"], tz)}. It closes at '
                f'{fmt_dt(w["closed"], tz)} and will keep climbing until then. ' + src)
    else:
        note = (f'A complete cycle: {w["total_hours"]} hours, '
                f'{fmt_dt(w["opened"], tz)} to {fmt_dt(w["closed"], tz)}. ' + src)

    if w.get("estimated_days"):
        note += (' <span class="tflag tflag-warn">Estimate</span> Meta\'s hourly figures '
                 f'came back short for {day_list(w["estimated_days"])}, '
                 'a day this cycle starts or ends partway through, so what they dropped '
                 '(usually link clicks, which Meta stopped reporting by the hour on 15 November) '
                 'is placed by that day\'s own hour-by-hour delivery, not by clock time.')
    elif w.get("patched_days"):
        note += (' Meta\'s hourly figures came back short for '
                 f'{day_list(w["patched_days"])}; those days sit wholly '
                 'inside this cycle, so their day totals from Meta are used and nothing is '
                 'estimated.')

    lw = six(last)
    return summary_box(f'Weekly summary · {span}',
                       "This week", blurb, cells, note,
                       "week" + (" week-open" if w["closing_now"] else ""), "box-week",
                       ("Last week, full", lw) if lw else None)


def pace_html(w, target):
    """Spend against the weekly target, with how much of the week has gone: the bar in
    the header. Absent when the snapshot carries no target or no open cycle."""
    if not w or not target:
        return ""
    spend = w.get("spend") or 0
    share = spend / target * 100
    gone = (w["elapsed_hours"] / w["total_hours"] * 100) if w.get("total_hours") else 0
    return f"""
      <div class="pace" id="pace" data-target="{target:.0f}">
        <div class="pace-top">
          <span class="pace-big" id="pace-spend">{money(spend, 0)}</span>
          <span class="pace-of">spent of {money(target, 0)} this week</span>
        </div>
        <div class="pace-bar" aria-hidden="true">
          <span class="pace-fill" id="pace-fill" style="width:{min(share, 100):.1f}%"></span>
          <span class="pace-tick" id="pace-tick" style="left:{min(gone, 100):.1f}%"></span>
        </div>
        <p class="pace-note">
          <span><i style="background:var(--orange)"></i><span id="pace-pct">{share:.0f}% of the weekly budget</span></span>
          <span><i style="background:var(--teal)"></i><span id="pace-time">{gone:.0f}% of the week gone</span></span>
        </p>
      </div>"""


def prev_weeks_html(weeks):
    """Completed cycles before the open one: the same five figures, one compact row each,
    so the current week has something to be judged against."""
    if weeks is None:
        return ""
    if not weeks:
        return """
  <section class="prevweeks">
    <h3>Previous weeks</h3>
    <p class="prev-empty">No completed noon-to-noon cycle before this one yet. The first
       one closes at noon Central on Monday, and each week will land here as it closes.</p>
  </section>"""

    rows = "".join(f"""
      <tr>
        <td class="name">{e(fmt_dt(w["opened"], w.get("tz_abbrev", "")))}
            <span class="prev-to">to {e(fmt_dt(w["closed"], w.get("tz_abbrev", "")))}</span></td>
        <td class="num strong">{"—" if w["leads"] is None else n(w["leads"])}</td>
        <td class="num">{money(w["cost_per_lead"])}</td>
        <td class="num">{n(w["link_clicks"])}</td>
        <td class="num">{money(w["cost_per_link_click"])}</td>
        <td class="num">{money(w["spend"])}</td>
      </tr>""" for w in weeks)

    return f"""
  <section class="prevweeks">
    <h3>Previous weeks</h3>
    <p class="prev-sub">Each completed noon-Central Monday cycle, newest first, on the same
       five figures as the box above: registrations are GoHighLevel funnel opt-ins plus Meta
       instant forms. A cycle cut short by an early start to the next one shows its real
       closing time.</p>
    <div class="tablewrap">
      <table>
        <thead><tr>
          <th class="l">Cycle</th><th>Registrations</th><th>Cost / reg.</th>
          <th>Link clicks</th><th>Cost / link click</th><th>Spent</th>
        </tr></thead>
        <tbody>{rows}</tbody>
      </table>
    </div>
  </section>"""


def window_html(key, w, cr, active):
    ads = sorted(w["ads"], key=rank_key)
    for a in ads:
        a["thin"] = thin(a)

    # No window-level KPI row. Today's blended box is the one headline on this page:
    # a second row of totals on a different window, counting leads a different way,
    # reads as a contradiction of it rather than as context. The window's totals still
    # appear per campaign and per day below, where their scope is unambiguous.
    t = w["totals"]

    blocks = ""
    thin_flagged = False
    for fmt, title, blurb in (
        ("IMAGE", "Best images", "The strongest still creatives, ranked on the same "
                                 "registrations reported at the top of this page, then by cost "
                                 "per registration."),
        ("VIDEO", "Best videos", "The strongest video creatives, ranked on exactly the same five "
                                 "metrics as the images, so the two formats are "
                                 "directly comparable."),
    ):
        cards, pool_n, picked = featured_block(ads, fmt, cr)
        if cards is None:
            blocks += f"""
    <section>
      <div class="sec-head"><h2>{title}</h2>
      <p>No {fmt.lower()} ads delivered in this window.</p></div>
    </section>"""
            continue
        thin_flagged = thin_flagged or any(a["thin"] for a in picked)
        blocks += f"""
    <section class="{'sec-video' if fmt == 'VIDEO' else 'sec-image'}">
      <div class="sec-head">
        <h2>{title}</h2>
        <p>{blurb} <span id="pool-{key}-{fmt.lower()}">{pool_n}</span> {fmt.lower()}
           ad{'s' if pool_n != 1 else ''} delivered in this window.
           Click any ad to see the full creative, its copy, and its numbers.</p>
      </div>
      <div class="cards" id="cards-{key}-{fmt.lower()}">{cards}</div>
    </section>"""

    thin_note = ""
    if thin_flagged:
        thin_note = (f'<p class="note">Cards marked <span class="chip chip-thin">thin data</span> '
                     f'have under {money(THIN_SPEND, 0)} spent or under {THIN_LINK_CLICKS} link clicks '
                     f'behind them. Their cost per registration is a single event, not a rate. Read them as '
                     f'candidates to fund, not as winners to scale.</p>')

    camp_rows = "".join(f"""
      <tr data-key="{e(c['campaign_id'])}">
        <td class="name">{e(c['campaign_name'])}</td>
        <td class="num strong">{n(c['leads'])}</td>
        <td class="num">{money(c['cost_per_lead'])}</td>
        <td class="num">{n(c['link_clicks'])}</td>
        <td class="num">{money(c['cost_per_link_click'])}</td>
        <td class="num">{money(c['spend'])}</td>
      </tr>""" for c in w["campaigns"])

    days = (daily_chart(w["daily"], "leads", "Registrations per day", n, "s-reg")
            + daily_chart(w["daily"], "spend", "Ad spend per day",
                          lambda v: money(v, 0), "s-spend"))

    # A proportion bar behind the registration count: the column is the one thing being
    # ranked on, and 64 rows of bare numerals hide where the mass actually sits.
    top_leads = max((a["leads"] for a in ads), default=0) or 1
    table_rows = "".join(f"""
      <tr data-key="{e(a['ad_id'])}"{' class="zero"' if not a['leads'] else ''}{' hidden' if i >= ROWS_SHOWN else ''}>
        <td class="cell-thumb">{thumb_button(a, cr)}</td>
        <td class="name" title="{e(a['ad_name'])}">
          <span class="ad-name">{e(short_name(a['ad_name']))}<span class="fmt fmt-{a.get('format','IMAGE').lower()}">{'Video' if a.get('format') == 'VIDEO' else 'Image'}</span></span>
          <span class="ad-set">{e(a['adset_name'])}</span>
        </td>
        <td class="num strong bar-cell">
          <span class="rbar" style="--w:{a['leads'] / top_leads * 100:.1f}%"></span>
          <span class="rval">{n(a['leads'])}</span>
        </td>
        <td class="num">{money(a['cost_per_lead'])}</td>
        <td class="num">{n(a['link_clicks'])}</td>
        <td class="num">{money(a['cost_per_link_click'])}</td>
        <td class="num">{money(a['spend'])}</td>
      </tr>""" for i, a in enumerate(ads))

    lead_ads = sum(1 for a in ads if a["leads"])
    zero_spend = money(sum(a["spend"] for a in ads if not a["leads"]))

    return f"""
  <div class="win" id="win-{key}" data-label="{e(w['label'])}"{'' if active else ' hidden'}>
    {blocks}
    {thin_note}

    <section>
      <div class="sec-head">
        <h2>Day by day</h2>
        <p>Spend and registrations per day. The final day is partial: it runs to the
           moment of the pull, on the ad account's Los Angeles clock.</p>
      </div>
      <div class="days" id="days-{key}">{days}</div>
    </section>

    <section>
      <div class="sec-head"><h2>By campaign</h2></div>
      <div class="tablewrap">
        <table>
          <thead><tr>
            <th class="l">Campaign</th><th>Registrations</th><th>Cost / reg.</th>
            <th>Link clicks</th><th>Cost / link click</th><th>Spent</th>
          </tr></thead>
          <tbody id="camp-{key}">{camp_rows}</tbody>
        </table>
      </div>
    </section>

    <section>
      <div class="sec-head">
        <h2>Every ad</h2>
        <p>All <span id="ads-n-{key}">{len(ads)}</span> ads that delivered in this window,
           ranked the same way. <span id="lead-n-{key}">{lead_ads}</span> have produced a
           registration so far; <span id="zero-spend-{key}">{zero_spend}</span> of spend sits
           on ads that have not. Click a thumbnail to open the creative.</p>
      </div>
      <div class="tablewrap">
        <table>
          <thead><tr>
            <th class="l"></th><th class="l">Ad</th><th>Registrations</th><th>Cost / reg.</th>
            <th>Link clicks</th><th>Cost / link click</th><th>Spent</th>
          </tr></thead>
          <tbody id="ads-{key}" class="foldable">{table_rows}</tbody>
        </table>
        <div class="more-rows" hidden><button type="button" data-more="ads-{key}"></button></div>
      </div>
    </section>

    <details class="fold method">
      <summary>Method for this window</summary>
      <ul>
        <li><b>Window.</b> {e(w['note'])} {fmt_day(w['since'])} to {fmt_day(w['until'])},
            {w['days']} days.</li>
        <li><b>Reconciliation.</b> {recon_line(w['reconciliation'])}</li>
      </ul>
    </details>
  </div>"""


def live_js():
    """The live-refresh layer, injected verbatim.

    Kept as its own file rather than inlined into PAGE so it stays editable JavaScript
    instead of a brace-doubled string, and so `node --check live.js` can vet it without
    building the page first.
    """
    f = HERE / "live.js"
    return f.read_text() if f.exists() else "/* live.js missing: Refresh stays static */"


def build(snap):
    m = snap["meta"]
    cr_raw = snap["creatives"]

    # Download and downscale each creative once, keyed by ad, shared by every window.
    paths = creative_paths(cr_raw)
    cr = {ad_id: {**c, "thumb": paths.get(ad_id)} for ad_id, c in cr_raw.items()}

    # Shortest first, so the tabs read as a widening lens rather than an arbitrary set.
    order = [k for k in ("3d", "7d", "launch") if k in snap["windows"]] \
        or list(snap["windows"])
    default = m.get("default_window", order[0])

    tabs = "".join(
        f'<button class="tab{" on" if k == default else ""}" data-win="{k}" type="button">'
        f'{e(snap["windows"][k]["label"])}</button>' for k in order)
    wins = "".join(window_html(k, snap["windows"][k], cr, k == default) for k in order)

    # Every ad across every window, for the lightbox.
    seen = {}
    for k in order:
        for a in snap["windows"][k]["ads"]:
            seen.setdefault(a["ad_id"], {})[k] = a

    # Ad copy is stored once and referenced by index: a few dozen distinct texts run
    # under a thousand ads, and repeating each per ad was 1.5 MB of the page.
    copy_ix, copy = {}, []

    def intern(text):
        if not text:
            return None
        if text not in copy_ix:
            copy_ix[text] = len(copy)
            copy.append(text)
        return copy_ix[text]

    payload = {}
    for ad_id, per_win in seen.items():
        c = cr.get(ad_id, {})
        any_ad = next(iter(per_win.values()))
        payload[ad_id] = {
            "name": any_ad["ad_name"], "adset": any_ad["adset_name"],
            "campaign": any_ad["campaign_name"],
            "format": any_ad.get("format", "IMAGE"),
            "permalink": c.get("permalink"),
            "h": intern(c.get("headline")), "b": intern(c.get("body")),
            "stats": {k: [
                ["Registrations", n(a["leads"])],
                ["Cost per registration", money(a["cost_per_lead"])],
                ["Link clicks", n(a["link_clicks"])],
                ["Cost per link click", money(a["cost_per_link_click"])],
                ["Total spent", money(a["spend"])],
            ] for k, a in per_win.items()},
            "thin": {k: thin(a) for k, a in per_win.items()},
        }

    thumbs = {ad_id: c["thumb"] for ad_id, c in cr.items() if c.get("thumb")}

    live = [c for c in m["campaigns_matched"] if c["status"] == "ACTIVE"]

    prev = snap.get("prev_weeks") or []
    return PAGE.format(
        css=(HERE / "theme.css").read_text(),
        pace=pace_html(snap.get("week"), m.get("weekly_target")),
        rows_shown=ROWS_SHOWN,
        copy=json.dumps(copy, separators=(",", ":")),
        title=f"Weekly Webinar Performance — {m['short_name']}",
        client=e(m["client"]), account=e(m["account_label"]), account_id=e(m["account_id"]),
        stamp=e(fmt_stamp(m["pulled_at"], m.get("timezone_abbrev", ""))),
        live_count=len(live), matched=len(m["campaigns_matched"]),
        tabs=tabs, windows=wins,
        today=(today_html(snap.get("today"), snap.get("yesterday"))
               + week_html(snap.get("week"), prev[0] if prev else None)
               + prev_weeks_html(snap.get("prev_weeks"))),
        logomark=lockup(),
        thin_spend=money(THIN_SPEND, 0), thin_clicks=THIN_LINK_CLICKS,
        featured_n=FEATURED,
        payload=json.dumps(payload, separators=(",", ":")),
        thumbs=json.dumps(thumbs, separators=(",", ":")),
        livejs=live_js(),
        # Everything the in-browser pull needs to reproduce pull.py's filter and windows.
        # Read off the snapshot rather than restated here, so the live numbers and the
        # built numbers cannot come from two different definitions of the same scope.
        live_cfg=json.dumps({
            "account_id": m["account_id"],
            "campaign_match": m.get("campaign_match", "webinar"),
            "lead_form_action": m["lead_form_action"],
            "page_optin_action": m["page_optin_action"],
            "account_tz": m.get("timezone", "America/Los_Angeles"),
            "week_tz": m.get("week_tz", "America/Chicago"),
            "launch": m.get("window_start")
                      or snap["windows"].get("launch", {}).get("since"),
            "default_window": default,
            "window_labels": {k: snap["windows"][k]["label"] for k in order},
            "thin_spend": THIN_SPEND,
            "thin_clicks": THIN_LINK_CLICKS,
            "featured_n": FEATURED,
            "ghl_location": m.get("ghl_location"),
            "ghl_funnel": m.get("ghl_funnel"),
            "ghl_forms": m.get("ghl_forms", []),
            "week_early_opens": m.get("week_early_opens", {}),
        }, separators=(",", ":")),
        default=default,
        build_stamp=e(fmt_stamp(m["pulled_at"], m.get("timezone_abbrev", ""))),
    )


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow, noarchive, noimageindex">
<title>{title}</title>
<style>
{css}
</style>
</head>
<body>

<header class="band">
  <div class="wrap">
    <div class="brand">
      {logomark}
      <div>
        <p class="eyebrow">Joy of Marketing · Weekly Webinar Ads</p>
        <h1>Weekly Webinar</h1>
        <p class="band-meta">
          Account {account} · {account_id} · {matched} webinar campaigns,
          <b id="band-campaigns">{live_count} delivering now</b> ·
          Updated <b id="stamp">{stamp}</b>
        </p>
      </div>
    </div>
    <div class="band-side">{pace}
      <div class="controls">
        <button class="refresh" id="refresh" type="button">
          <span class="refresh-ico" aria-hidden="true"></span>
          <span id="refresh-text">Refresh</span>
        </button>
        <button class="ghost" id="livebtn" type="button" hidden>Live data keys</button>
      </div>
    </div>
    <p class="refresh-msg" id="refresh-msg" hidden></p>
  </div>
</header>

<div class="wrap">
{today}

  <!-- Below the hero on purpose: these tabs change the creative and tables underneath,
       never today's blended box, and sitting in the masthead made them look global. -->
  <div class="winbar">
    <span class="winbar-label">Creative performance over</span>
    <div class="tabs">{tabs}</div>
  </div>

{windows}

  <details class="fold">
    <summary>How to read this</summary>
    <ul>
      <li><b>Five metrics, everywhere.</b> Registrations, cost per registration, link clicks,
          cost per link click, and total spent. Every ranking on this page uses them and
          nothing else, so a video and a still are judged on the same terms.</li>
      <li><b>The headline registrations</b> in today's box, the weekly cycle and the previous
          weeks are two halves added together: opt-ins on the webinar funnel page, read
          straight from <b>GoHighLevel</b> (Control and Variant forms, each person counted
          once), plus Meta <b>instant-form</b> leads, whose registrants never reach the
          funnel page. Each half is printed under the total.</li>
      <li><b>Creative rankings and the tables below use Hyros</b>, last click, because Hyros
          credits each registration to the ad that drove it and reconciles at ad level. Its
          totals will not match the headline exactly; the headline is the registration
          count.</li>
      <li><b>Why Hyros rather than Meta for the creative.</b> The pixel on the funnel page was under-firing
          until it was repaired on 27 August 2026, and Meta's series has a step change there
          that Hyros does not: over 11-27 August Meta recorded 5-51 registrations a day
          against Hyros's 27-83, while over 1-10 September, with the pixel working, the two
          run together at 20-91 against 24-96. Hyros both agrees with Meta now and measured
          the earlier weeks correctly, which makes it the only continuous series across the
          whole programme and the only one that can compare August with September.</li>
      <li><b>Cross-checks.</b> Hyros's count and Meta's pixel opt-ins appear under today's
          box. Meta's same-day pixel conversions arrive over the following hours, so it reads
          low in the morning.</li>
      <li><b>Scope.</b> Every campaign in Meta ad account {account_id} whose name contains
          "webinar", matched by name rather than by a fixed ID list so next week's campaign is
          picked up without editing anything. All {matched} matching campaigns are included
          in every figure, at ad, campaign and account level alike; {live_count} of them are
          delivering right now, and a campaign paused mid-window keeps the spend and the
          registrations it earned while it ran.</li>
      <li><b>Spend and link clicks are Meta's.</b> Cost per registration pairs Meta's spend
          with the registrations shown beside it. Link clicks are
          the clicks that actually left for the landing page: all-clicks runs about 2.4x
          higher on this account and would flatter both the count and the cost.</li>
      <li><b>Ranking.</b> Registrations first, then cost per registration, then spend. Volume
          outranks efficiency on purpose: a single registration on a few dollars produces a
          spectacular cost and proves nothing. Images and videos are ranked in separate blocks
          so the top {featured_n} of each format is always visible, even when one format
          dominates.</li>
      <li><b>Rates are recomputed from summed components</b>, never averaged across ads, so a
          two-dollar ad cannot weigh as much as a two-hundred-dollar one.</li>
      <li><b>Thin data.</b> Ads under {thin_spend} spent or under {thin_clicks} link clicks are
          flagged. Their cost per registration is one event, not a rate.</li>
      <li><b>Source.</b> Meta Graph API v21.0, GoHighLevel form submissions and the Hyros
          attribution API, all read-only.
          All Meta figures are on the ad account's own clock, America/Los_Angeles. Creatives
          are downloaded and kept with the page because Meta's image links are signed and expire.
          Nothing on this page is estimated or inferred, with one stated exception: when
          Meta's hourly figures come back short on a day a weekly cycle starts or ends
          partway through, what they dropped is placed by that day's hour-by-hour delivery
          and the cycle says so.</li>
      <li><b>Spend is read two ways.</b> Meta has returned zeroes for day-level spend
          (21 October 2026) and for hourly spend (from 9 PM Pacific on 14 November 2026)
          while answering normally, so every day is read from both and the larger figure
          is used. A zeroed read can only under-count.</li>
    </ul>
  </details>

  <p class="foot">Photography Business Institute® · Joy of Marketing · built from the
     {build_stamp} pull</p>
</div>

<div class="lb" id="lb" hidden role="dialog" aria-modal="true" aria-labelledby="lb-title">
  <div class="lb-panel">
    <div class="lb-img" id="lb-img"></div>
    <div class="lb-side">
      <h3 id="lb-title"></h3>
      <p class="lb-sub" id="lb-sub"></p>
      <div class="lb-grid" id="lb-grid"></div>
      <div class="lb-copy" id="lb-copy" hidden></div>
      <div class="lb-actions">
        <a class="btn btn-primary" id="lb-link" href="#" target="_blank" rel="noopener">View live post</a>
        <button class="btn" id="lb-close" type="button">Close</button>
      </div>
    </div>
  </div>
</div>

<div class="keyveil" id="keyveil" hidden role="dialog" aria-modal="true" aria-labelledby="key-title">
  <div class="keybox">
    <h3 id="key-title">Live data keys</h3>
    <p>This page is a static file: it holds no credentials, because the repository that
       publishes it is public. Enter your own read-only keys and Refresh will call Meta and
       Hyros <b>directly from this browser</b> instead of waiting for the next scheduled
       build. They are stored on this device only, are sent to nobody but Meta, Hyros and GoHighLevel,
       and never reach the repository or the published page.</p>
    <label for="key-meta">Meta access token</label>
    <input id="key-meta" type="password" autocomplete="off" spellcheck="false" placeholder="EAA…">
    <label for="key-hyros">Hyros API key</label>
    <input id="key-hyros" type="password" autocomplete="off" spellcheck="false" placeholder="Hyros API key">
    <label for="key-ghl">GoHighLevel private integration token</label>
    <input id="key-ghl" type="password" autocomplete="off" spellcheck="false" placeholder="pit-…">
    <div class="keyrow">
      <button class="btn-forget" id="key-forget" type="button">Forget these keys</button>
      <span class="spacer"></span>
      <button class="btn" id="key-cancel" type="button">Cancel</button>
      <button class="btn btn-primary" id="key-save" type="button">Save and refresh</button>
    </div>
    <small>Meta: the same read-only system-user token with <code>ads_read</code> the build
       uses. Hyros: Settings → API, scoped to the PBI account; it ranks the creative.
       GoHighLevel: the PBI location's read-only private integration token; without it the
       headline registrations in today's box and this week keep their build-time values.
       Clearing this browser's site data clears all three.</small>
  </div>
</div>

<script>
const LIVE_CFG = {live_cfg};
const ADS = {payload};
const THUMBS = {thumbs};
const COPY = {copy};
const ROWS_SHOWN = {rows_shown};
let WIN = "{default}";
const BUILD_STAMP = "{build_stamp}";

// A `const` at the top of a classic script lands in the global lexical scope, not on
// `window`. live.js is a separate script and reads these off `window`, so they are
// published there deliberately instead of relying on that distinction.
window.LIVE_CFG = LIVE_CFG;
window.ADS = ADS;
window.THUMBS = THUMBS;
window.BUILD_STAMP = BUILD_STAMP;

// The Refresh button has three jobs because the page has three homes.
//
// Served by serve.py, POST /refresh re-pulls Meta, rebuilds and publishes: one click,
// a few seconds, done.
//
// On the published copy the page is a static file and cannot hold a credential, because
// the repository is public. So it asks the *reader* for one: with keys saved in this
// browser (live.js, localStorage, this device only) Refresh calls Meta itself
// and repaints in place, which is the only path that is never stale.
//
// Without keys it falls back to its original job of checking whether a newer scheduled
// build has been published, which is what a client reading the link gets.
const btn = document.getElementById('refresh');
const btnText = document.getElementById('refresh-text');
const msgEl = document.getElementById('refresh-msg');
let polling = null;

function msg(text, bad) {{
  msgEl.innerHTML = text;
  msgEl.hidden = !text;
  msgEl.classList.toggle('bad', !!bad);
}}
function busy(on, label) {{
  btn.classList.toggle('busy', on);
  btn.disabled = on;
  btnText.textContent = label || 'Refresh';
}}

async function refresh() {{
  if (location.protocol === 'file:') {{
    msg('This is a saved copy of the page, so the button has nothing to talk to. ' +
        'Run <code>python3 serve.py</code> in the dashboard folder for a working ' +
        'Refresh, or open the published page.', true);
    return;
  }}

  busy(true, 'Refreshing');
  msg('Pulling Meta, GoHighLevel and Hyros, then rebuilding. About a minute; '
    + 'the numbers below stay up until it lands.');

  let res;
  try {{
    res = await fetch('refresh', {{ method: 'POST' }});
  }} catch (err) {{
    published();
    return;
  }}

  if (res.status === 404 || res.status === 405 || res.status === 501) {{
    published();
    return;
  }}
  // serve.py answers at once and works in the background; 409 means a refresh was
  // already running (the automatic one, usually), which is as good as having started it.
  if (res.status !== 202 && res.status !== 409) {{
    busy(false);
    msg('Refresh failed: HTTP ' + res.status + '. The numbers below are unchanged, from '
        + BUILD_STAMP + '.', true);
    return;
  }}
  watchRefresh();
}}

// Follow a refresh serve.py is running, then reload onto the new build.
async function watchRefresh() {{
  busy(true, 'Refreshing');
  const started = Date.now();
  for (;;) {{
    await new Promise(function (r) {{ setTimeout(r, 2000); }});
    let st;
    try {{
      st = await (await fetch('status', {{ cache: 'no-store' }})).json();
    }} catch (err) {{ continue; }}
    if (st.running) {{
      const secs = Math.round((Date.now() - started) / 1000);
      msg((st.step || 'Refreshing') + '… ' + secs + 's. The numbers below stay up until it lands.');
      continue;
    }}
    if (st.error) {{
      busy(false);
      msg('Refresh failed: ' + st.error + '. The numbers below are unchanged, from '
          + BUILD_STAMP + '.', true);
    }} else {{
      busy(true, 'Reloading');
      location.reload();
    }}
    return;
  }}
}}

// Under serve.py only: a page opened onto an old build refreshes itself, so the first
// thing on screen is never an eight-hour-old number presented as today's.
(async function () {{
  if (location.protocol === 'file:') return;
  let st;
  try {{
    const r = await fetch('status', {{ cache: 'no-store' }});
    if (!r.ok) return;
    st = await r.json();
  }} catch (err) {{ return; }}
  if (st.running) {{ msg('A refresh is already running.'); watchRefresh(); return; }}
  if (st.stale) {{
    msg('This build is ' + st.age_min + ' minutes old, so a refresh has started on its own.');
    try {{ await fetch('refresh?auto=1', {{ method: 'POST' }}); }} catch (err) {{ return; }}
    watchRefresh();
  }}
}})();

// The header's pace bar, repainted by live.js after a live pull.
window.paintPace = function (spend, share) {{
  const box = document.getElementById('pace');
  if (!box) return;
  const target = parseFloat(box.dataset.target) || 0;
  if (!target) return;
  const pct = spend / target * 100;
  document.getElementById('pace-spend').textContent =
    '$' + Math.round(spend).toLocaleString('en-US');
  document.getElementById('pace-fill').style.width = Math.min(pct, 100).toFixed(1) + '%';
  document.getElementById('pace-tick').style.left = Math.min(share * 100, 100).toFixed(1) + '%';
  document.getElementById('pace-pct').textContent = Math.round(pct) + '% of the weekly budget';
  document.getElementById('pace-time').textContent = Math.round(share * 100) + '% of the week gone';
}};

// "Every ad" shows its first rows and folds the rest behind one button. live.js calls
// this again after it repaints a table, since it adds and reorders rows.
window.foldRows = function () {{
  document.querySelectorAll('tbody.foldable').forEach(function (tb) {{
    const rows = tb.children;
    const open = tb.dataset.open === '1';
    for (let i = 0; i < rows.length; i++) rows[i].hidden = !open && i >= ROWS_SHOWN;
    const btn = document.querySelector('[data-more="' + tb.id + '"]');
    if (!btn) return;
    btn.parentNode.hidden = rows.length <= ROWS_SHOWN;
    btn.textContent = open ? 'Show the top ' + ROWS_SHOWN + ' only'
                           : 'Show all ' + rows.length + ' ads';
  }});
}};
document.addEventListener('click', function (e) {{
  const b = e.target.closest('[data-more]');
  if (!b) return;
  const tb = document.getElementById(b.dataset.more);
  tb.dataset.open = tb.dataset.open === '1' ? '' : '1';
  window.foldRows();
}});
window.foldRows();

// Published copy: ask GitHub for this same page again, bypassing the cache, and reload
// if a newer pull has been published since. Pages can lag a push by up to a minute, so
// "no change yet" is a real answer and is reported as one rather than as a failure.
async function checkForNewer() {{
  busy(true, 'Checking');
  try {{
    const r = await fetch(location.pathname + '?v=' + Date.now(), {{ cache: 'no-store' }});
    const html = await r.text();
    const m = html.match(/const BUILD_STAMP = "([^"]*)"/);
    if (m && m[1] && m[1] !== BUILD_STAMP) {{
      busy(true, 'Reloading');
      location.reload();
      return;
    }}
  }} catch (err) {{ /* offline or mid-deploy; fall through to the message */ }}

  busy(false);
  msg('You are seeing the newest published pull, from <b>' + BUILD_STAMP + '</b>. ' +
      'The page rebuilds itself on a schedule, and GitHub sometimes runs that schedule ' +
      'late, so a published build can be a couple of hours old.<br><br>' +
      'This page ships with no credentials: the repository is public, so a key in the ' +
      'HTML would be a key on the open internet. For a pull that is never stale, press ' +
      '<b>Turn on live data</b> and enter your own read-only Meta, Hyros and GoHighLevel keys. They ' +
      'stay in this browser, on this device, and Refresh then calls both APIs directly ' +
      'and repaints the page in seconds.');
}}

// No serve.py behind this copy. Pull live if this browser holds keys; otherwise check
// for a newer scheduled build, exactly as before.
function published() {{
  if (window.PBILive && window.PBILive.armed()) {{
    return window.PBILive.refresh({{ busy: busy, msg: msg }});
  }}
  return checkForNewer();
}}

btn.addEventListener('click', refresh);

// ---- live-data controls -------------------------------------------------------
const liveBtn = document.getElementById('livebtn');
const keyveil = document.getElementById('keyveil');

function syncLiveBtn() {{
  if (!liveBtn || !window.PBILive) return;
  // Only offered where it can work: a file:// copy has no origin Meta will answer, and
  // serve.py already does the real thing server-side.
  liveBtn.hidden = location.protocol === 'file:';
  liveBtn.textContent = window.PBILive.armed() ? 'Live data on' : 'Turn on live data';
}}

if (liveBtn) {{
  liveBtn.addEventListener('click', function () {{
    window.PBILive.openKeyDialog(function () {{ published(); }});
  }});
}}
if (keyveil) {{
  document.getElementById('key-save').addEventListener('click', function () {{
    const m = document.getElementById('key-meta').value;
    const h = document.getElementById('key-hyros').value;
    const g = document.getElementById('key-ghl').value;
    if (!m.trim() || !h.trim()) {{
      msg('Both keys are needed: registrations come from Hyros and spend comes from Meta, '
          + 'and a missing Hyros key would read as zero registrations rather than as an error.',
          true);
      return;
    }}
    window.PBILive.saveKeys(m, h, g);
    const then = keyveil.__then;
    window.PBILive.closeKeyDialog();
    syncLiveBtn();
    if (then) then();
  }});
  document.getElementById('key-cancel').addEventListener('click', function () {{
    window.PBILive.closeKeyDialog();
  }});
  document.getElementById('key-forget').addEventListener('click', function () {{
    window.PBILive.clearKeys();
    window.PBILive.closeKeyDialog();
    syncLiveBtn();
    msg('Keys cleared from this browser. Refresh now checks for a newer scheduled build '
        + 'instead of pulling live.');
  }});
  keyveil.addEventListener('click', function (e) {{
    if (e.target === keyveil) window.PBILive.closeKeyDialog();
  }});
  document.addEventListener('keydown', function (e) {{
    if (e.key === 'Escape' && !keyveil.hidden) window.PBILive.closeKeyDialog();
  }});
}}

// live.js is injected after this script, so PBILive does not exist yet at parse time.
if (document.readyState === 'loading') {{
  window.addEventListener('DOMContentLoaded', syncLiveBtn);
}} else {{
  syncLiveBtn();
}}

// Each creative is stored once and painted into every element that references it.
for (const img of document.querySelectorAll('img[data-cr]')) {{
  const src = THUMBS[img.dataset.cr];
  if (src) img.src = src; else img.remove();
}}

document.querySelectorAll('.tab').forEach(function (tab) {{
  tab.addEventListener('click', function () {{
    WIN = tab.dataset.win;
    document.querySelectorAll('.tab').forEach(function (t) {{ t.classList.toggle('on', t === tab); }});
    document.querySelectorAll('.win').forEach(function (w) {{ w.hidden = w.id !== 'win-' + WIN; }});
    window.scrollTo({{ top: 0, behavior: 'smooth' }});
  }});
}});

const lb = document.getElementById('lb');
let lastFocus = null;

function openAd(id) {{
  const a = ADS[id];
  if (!a) return;
  lastFocus = document.activeElement;
  const src = THUMBS[id];
  document.getElementById('lb-img').innerHTML = src
    ? '<img src="' + src + '" alt="Creative for ' + a.name.replace(/"/g, '&quot;') + '">'
    : '';
  document.getElementById('lb-title').textContent = a.name;
  // An ad can be in one window and not the other; fall back to whichever it has.
  const stats = a.stats[WIN] || a.stats[Object.keys(a.stats)[0]];
  const isThin = a.thin[WIN] !== undefined ? a.thin[WIN] : false;
  document.getElementById('lb-sub').textContent =
    (a.format === 'VIDEO' ? 'Video' : 'Image') + ' · ' + a.adset + ' · ' + a.campaign
    + (isThin ? ' · thin data' : '');
  document.getElementById('lb-grid').innerHTML =
    stats.map(function (s) {{ return '<div><b>' + s[1] + '</b><i>' + s[0] + '</i></div>'; }}).join('');
  const copy = document.getElementById('lb-copy');
  const text = [COPY[a.h], COPY[a.b]].filter(Boolean).join('\\n\\n');
  copy.textContent = text;
  copy.hidden = !text;
  const link = document.getElementById('lb-link');
  if (a.permalink) {{
    link.href = a.permalink;
    link.hidden = false;
    link.textContent = a.format === 'VIDEO' ? 'Watch on Facebook' : 'View live post';
  }} else {{ link.hidden = true; }}
  lb.hidden = false;
  document.body.style.overflow = 'hidden';
  document.getElementById('lb-close').focus();
}}

function closeAd() {{
  lb.hidden = true;
  document.body.style.overflow = '';
  if (lastFocus) lastFocus.focus();
}}

document.addEventListener('click', function (e) {{
  const t = e.target.closest('[data-ad]');
  if (t) {{ openAd(t.dataset.ad); return; }}
  if (e.target === lb) closeAd();
}});
document.getElementById('lb-close').addEventListener('click', closeAd);
document.addEventListener('keydown', function (e) {{ if (e.key === 'Escape' && !lb.hidden) closeAd(); }});
</script>

<script>
{livejs}
</script>
</body>
</html>
"""


def main():
    if len(sys.argv) > 1:
        snap_path = Path(sys.argv[1])
    else:
        snaps = sorted((HERE / "data").glob("*_webinar_snapshot.json"))
        if not snaps:
            print("No snapshot in data/. Run pull.py first.", file=sys.stderr)
            return 1
        snap_path = snaps[-1]

    snap = json.loads(snap_path.read_text())
    out = HERE / "index.html"
    out.write_text(build(snap))
    print(f"  {snap_path.name} -> {out.name}  ({out.stat().st_size / 1024:,.0f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
