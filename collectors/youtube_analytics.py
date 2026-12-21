"""YouTube Analytics API v2 collector (OAuth).

Collects, per UTC day for the trailing window:
- Audience: views, watch minutes, avg duration, avg percentage viewed,
  subscribers gained/lost, likes, comments, shares
- Engaged views (`engaged_views`), the pre-2026-08-24 view definition, kept
  alongside `views` so trailing-window comparisons that straddle YouTube's
  counting change stay on one basis. Best effort: absent before the change,
  and never allowed to fail a run. See VIEW_METHODOLOGY_CHANGE in common.py.
- Revenue: estimated revenue, CPM, playback-based CPM, monetized playbacks
- Traffic mix per day (historized, so mix *shifts* are trendable)
- Subscribed vs non-subscribed viewing per day
- 30-day detail: top videos by views, top search terms, top suggested-by
  videos, top earning videos, revenue by ad type
- Long-window detail (365 days): search terms, country breakdown, and viewer
  demographics. Snapshot only, written to latest/ and never historized,
  because rolling-window snapshots are not summable across dates. These are
  optional extras for the media kit: each is individually guarded and degrades
  to an empty list rather than failing the run.
- Launch curves (daily views since publish) for videos younger than
  CURVE_DAYS, keeping launch_curves.json current after the one-time backfill.
  Curves spanning the counting change also carry `daily_engaged_views`, the
  series comparable to the older videos they are benchmarked against.

Writes:
- data/latest/analytics.json
- data/latest/monetization.json
- data/history/analytics_daily.jsonl
- data/history/monetization_daily.jsonl
- data/history/traffic_daily.jsonl        (date + source composite key)
- data/history/subscribed_daily.jsonl
- data/history/search_terms_daily.jsonl   (date + term composite key)
- data/history/suggested_daily.jsonl      (date + video id composite key)
- data/history/videos/launch_curves.json  (young-video entries refreshed)

Revenue lag note: YouTube finalizes revenue 2-3 days behind. We re-fetch a
trailing window every run and UPSERT each day's row, so provisional numbers
converge to final automatically. Same for the tail of any launch curve.

Auth: refresh-token flow (YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN).
Optional: YT_API_KEY, used only to resolve titles of suggested-by videos.
"""

import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from common import (
    HISTORY, LATEST, VIEW_METHODOLOGY_CHANGE, YT_CHANNEL_ID,
    ensure_dirs, read_json, require_env, upsert_daily_rows,
    utc_now_iso, write_json,
)

API = "https://youtubeanalytics.googleapis.com/v2/reports"
DATA_API = "https://www.googleapis.com/youtube/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TIMEOUT = 30
WINDOW_DAYS = 35        # trailing fetch window; covers revenue lag
BOARD_DAYS = 30         # what "rolling 30 days" means on the boards
CURVE_DAYS = 40         # keep launch curves fresh for videos younger than this
RUN_RATE_DAYS = 7       # projection basis: recent complete days
REVENUE_LAG = 3         # days considered not-yet-final for projections
DETAIL_MAX = 10         # rows kept for search terms / suggested videos
DETAIL_CAP = 25         # API HARD LIMIT: traffic-source-detail reports reject
                        # maxResults > 25 (returns HTTP 500, not 400)
GEO_MAX = 25            # country rows kept. 200 (the documented ceiling) 500s
                        # on a 365-day range; we only ever display ~8.
YEAR_DAYS = 365         # long-window detail queries for the media kit


def get_access_token() -> str:
    r = requests.post(TOKEN_URL, data={
        "client_id": require_env("YT_CLIENT_ID"),
        "client_secret": require_env("YT_CLIENT_SECRET"),
        "refresh_token": require_env("YT_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }, timeout=TIMEOUT)
    if r.status_code != 200:
        print(f"ERROR: token refresh failed: {r.status_code} {r.text}", file=sys.stderr)
        sys.exit(1)
    return r.json()["access_token"]


RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAYS = (5, 15, 45)  # seconds between attempts on transient errors


def query(token: str, **params) -> dict:
    """Run one Analytics report, retrying transient server-side failures.

    The Analytics API intermittently returns 5xx for valid requests (seen on
    traffic-source-detail reports). Retry those with backoff so one flaky
    response does not fail the whole run; anything still failing after the
    last attempt (or any 4xx) raises as before.
    """
    params.setdefault("ids", f"channel=={YT_CHANNEL_ID}")
    for attempt, delay in enumerate((*RETRY_DELAYS, None), start=1):
        r = requests.get(API, params=params,
                         headers={"Authorization": f"Bearer {token}"},
                         timeout=TIMEOUT)
        if r.status_code in RETRY_STATUSES and delay is not None:
            print(f"WARN: Analytics API {r.status_code} on "
                  f"{params.get('dimensions', '?')} (attempt {attempt}); "
                  f"retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)
            continue
        r.raise_for_status()
        return r.json()


def rows_as_dicts(resp: dict) -> list[dict]:
    headers = [h["name"] for h in resp.get("columnHeaders", [])]
    return [dict(zip(headers, row)) for row in resp.get("rows", []) or []]


def optional_query(token: str, label: str, **params) -> list[dict]:
    """Query for a non-essential extra; never let it fail the run.

    Used only for the media-kit long-window reports. Core collection stays
    unguarded so real breakage still fails loudly.
    """
    try:
        return rows_as_dicts(query(token, **params))
    except Exception as exc:
        print(f"WARN: optional report '{label}' unavailable: {exc}",
              file=sys.stderr)
        return []


def resolve_video_titles(video_ids: list[str]) -> dict:
    """Best-effort title lookup for suggested-by videos (other channels)."""
    key = os.environ.get("YT_API_KEY", "").strip()
    if not key or not video_ids:
        return {}
    try:
        r = requests.get(f"{DATA_API}/videos", params={
            "part": "snippet", "id": ",".join(video_ids[:50]), "key": key,
        }, timeout=TIMEOUT)
        r.raise_for_status()
        return {v["id"]: v["snippet"]["title"] for v in r.json().get("items", [])}
    except Exception as exc:
        print(f"WARN: title resolution skipped: {exc}", file=sys.stderr)
        return {}


def engaged_total(rows: list[dict]) -> int | None:
    """Window total on the pre-change view definition, or None if mixed.

    Rows before the change need no translation; rows after it must carry
    engaged_views. A window missing one is reported as unavailable rather
    than summed across two definitions.
    """
    total = 0
    for r in rows:
        if r["date"] < VIEW_METHODOLOGY_CHANGE:
            total += r.get("views", 0)
        elif "engaged_views" in r:
            total += r["engaged_views"]
        else:
            return None
    return total


def fetch_engaged_views(token: str, start: str, end: str) -> dict:
    """Daily engagedViews by date: views on the pre-change definition.

    Only dates from VIEW_METHODOLOGY_CHANGE onward need this column. Before
    that date `views` already IS the engaged definition, so the start is
    clamped and consumers fall back to `views` for older rows.

    Best effort: the metric does not exist before the change, and losing it
    must never cost us a collection run, so it is guarded like the media-kit
    extras. Losing it only costs comparability across the change.
    """
    if end < VIEW_METHODOLOGY_CHANGE:
        return {}
    rows = optional_query(
        token, "engaged_views",
        startDate=max(start, VIEW_METHODOLOGY_CHANGE), endDate=end,
        dimensions="day", metrics="engagedViews", sort="day",
    )
    return {r["day"]: int(r.get("engagedViews", 0)) for r in rows}


def fetch_video_engaged_views(token: str, video_id: str,
                              start: str, end: str) -> dict:
    """Per-video daily engagedViews by date. Best effort; see above."""
    if end < VIEW_METHODOLOGY_CHANGE:
        return {}
    rows = optional_query(
        token, f"engaged_views {video_id}",
        startDate=max(start, VIEW_METHODOLOGY_CHANGE), endDate=end,
        dimensions="day", metrics="engagedViews",
        filters=f"video=={video_id}", sort="day",
    )
    return {r["day"]: int(r.get("engagedViews", 0)) for r in rows}


def update_launch_curves(token: str) -> int:
    """Refresh launch_curves.json entries for recently published videos."""
    yt = read_json(LATEST / "youtube.json")
    if not yt:
        return 0
    path = HISTORY / "videos" / "launch_curves.json"
    store = read_json(path, default={"videos": {}}) or {"videos": {}}
    curves = store.get("videos", {})

    today = datetime.now(timezone.utc).date()
    updated = 0
    for v in yt.get("videos", []):
        pub = datetime.fromisoformat(
            v["published_at"].replace("Z", "+00:00")).date()
        age = (today - pub).days
        if age < 1 or age > CURVE_DAYS:
            continue
        resp = query(
            token,
            startDate=pub.isoformat(), endDate=today.isoformat(),
            metrics="views", dimensions="day",
            filters=f"video=={v['id']}", sort="day",
        )
        by_date = {r["day"]: int(r["views"]) for r in rows_as_dicts(resp)}
        days = [(pub + timedelta(days=i)).isoformat() for i in range(age)]
        curve = {
            "published": pub.isoformat(),
            "daily_views": [by_date.get(d, 0) for d in days],
        }
        # A curve that spans the counting change is half old basis, half new,
        # and cannot be compared against the older videos it is benchmarked
        # against. Carry the engaged series alongside it: post-change days
        # from the API, earlier days straight from views, which was the same
        # definition at the time.
        engaged = fetch_video_engaged_views(
            token, v["id"], pub.isoformat(), today.isoformat())
        if engaged:
            curve["daily_engaged_views"] = [
                engaged.get(d, by_date.get(d, 0)
                            if d < VIEW_METHODOLOGY_CHANGE else 0)
                for d in days
            ]
        curves[v["id"]] = curve
        updated += 1

    if updated:
        write_json(path, {"updated_at": utc_now_iso(), "videos": curves})
    return updated


def main() -> None:
    ensure_dirs()
    token = get_access_token()

    today = datetime.now(timezone.utc).date()
    start = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    end = today.isoformat()
    board_start = (today - timedelta(days=BOARD_DAYS)).isoformat()
    year_start = (today - timedelta(days=YEAR_DAYS)).isoformat()

    # ---- Daily audience metrics ----
    audience = rows_as_dicts(query(
        token,
        startDate=start, endDate=end, dimensions="day",
        metrics=("views,estimatedMinutesWatched,averageViewDuration,"
                 "averageViewPercentage,subscribersGained,subscribersLost,"
                 "likes,comments,shares"),
        sort="day",
    ))
    audience_rows = [{
        "date": r["day"],
        "views": int(r.get("views", 0)),
        "watch_minutes": int(r.get("estimatedMinutesWatched", 0)),
        "avg_view_duration_sec": int(r.get("averageViewDuration", 0)),
        "avg_view_pct": round(float(r.get("averageViewPercentage", 0)), 1),
        "subs_gained": int(r.get("subscribersGained", 0)),
        "subs_lost": int(r.get("subscribersLost", 0)),
        "likes": int(r.get("likes", 0)),
        "comments": int(r.get("comments", 0)),
        "shares": int(r.get("shares", 0)),
    } for r in audience]

    # Pre-change rows need no engaged column (views was that definition then),
    # so only dates the API reports one for get the field.
    engaged_by_date = fetch_engaged_views(token, start, end)
    for row in audience_rows:
        if row["date"] in engaged_by_date:
            row["engaged_views"] = engaged_by_date[row["date"]]
    upsert_daily_rows(HISTORY / "analytics_daily.jsonl", audience_rows)

    # ---- Daily revenue metrics ----
    revenue = rows_as_dicts(query(
        token,
        startDate=start, endDate=end, dimensions="day",
        metrics="estimatedRevenue,cpm,playbackBasedCpm,monetizedPlaybacks",
        sort="day",
    ))
    revenue_rows = [{
        "date": r["day"],
        "revenue": round(float(r.get("estimatedRevenue", 0)), 2),
        "cpm": round(float(r.get("cpm", 0)), 2),
        "playback_cpm": round(float(r.get("playbackBasedCpm", 0)), 2),
        "monetized_plays": int(r.get("monetizedPlaybacks", 0)),
    } for r in revenue]
    upsert_daily_rows(HISTORY / "monetization_daily.jsonl", revenue_rows)

    # ---- Traffic mix per day (historized) ----
    traffic_day = rows_as_dicts(query(
        token,
        startDate=start, endDate=end,
        dimensions="day,insightTrafficSourceType",
        metrics="views", sort="day",
    ))
    upsert_daily_rows(
        HISTORY / "traffic_daily.jsonl",
        [{"date": r["day"], "source": r["insightTrafficSourceType"],
          "views": int(r["views"])} for r in traffic_day],
        key_fields=("date", "source"),
    )

    # ---- Subscribed vs non-subscribed viewing per day ----
    sub_split = rows_as_dicts(query(
        token,
        startDate=start, endDate=end,
        dimensions="day,subscribedStatus",
        metrics="views", sort="day",
    ))
    split_by_date = {}
    for r in sub_split:
        d = split_by_date.setdefault(r["day"], {"date": r["day"],
                                                "subscribed": 0, "not_subscribed": 0})
        if r["subscribedStatus"] == "SUBSCRIBED":
            d["subscribed"] = int(r["views"])
        else:
            d["not_subscribed"] = int(r["views"])
    upsert_daily_rows(HISTORY / "subscribed_daily.jsonl",
                      sorted(split_by_date.values(), key=lambda x: x["date"]))

    # ---- 30-day details ----
    traffic_30 = rows_as_dicts(query(
        token, startDate=board_start, endDate=end,
        dimensions="insightTrafficSourceType", metrics="views", sort="-views",
    ))

    top_videos = rows_as_dicts(query(
        token, startDate=board_start, endDate=end,
        dimensions="video", metrics="views,estimatedMinutesWatched,likes",
        sort="-views", maxResults=5,
    ))

    search_terms = rows_as_dicts(query(
        token, startDate=board_start, endDate=end,
        dimensions="insightTrafficSourceDetail",
        filters="insightTrafficSourceType==YT_SEARCH",
        metrics="views", sort="-views", maxResults=DETAIL_MAX,
    ))
    upsert_daily_rows(
        HISTORY / "search_terms_daily.jsonl",
        [{"date": end, "term": r["insightTrafficSourceDetail"],
          "views": int(r["views"])} for r in search_terms],
        key_fields=("date", "term"),
    )

    suggested = rows_as_dicts(query(
        token, startDate=board_start, endDate=end,
        dimensions="insightTrafficSourceDetail",
        filters="insightTrafficSourceType==RELATED_VIDEO",
        metrics="views", sort="-views", maxResults=DETAIL_MAX,
    ))
    sug_titles = resolve_video_titles(
        [r["insightTrafficSourceDetail"] for r in suggested])
    upsert_daily_rows(
        HISTORY / "suggested_daily.jsonl",
        [{"date": end, "video_id": r["insightTrafficSourceDetail"],
          "views": int(r["views"])} for r in suggested],
        key_fields=("date", "video_id"),
    )

    # ---- Long-window (365d) extras for the media kit ----
    # Rolling snapshots: written to latest/ ONLY, never historized, because
    # snapshot rows cannot be summed by date.
    # All guarded: a media-kit nicety must never fail a collection run.
    search_terms_year = optional_query(
        token, "search_terms_365",
        startDate=year_start, endDate=end,
        dimensions="insightTrafficSourceDetail",
        filters="insightTrafficSourceType==YT_SEARCH",
        metrics="views", sort="-views", maxResults=DETAIL_CAP,
    )

    geo_30 = optional_query(
        token, "geography_30",
        startDate=board_start, endDate=end,
        dimensions="country", metrics="views,estimatedMinutesWatched",
        sort="-views", maxResults=GEO_MAX,
    )

    geo_year = optional_query(
        token, "geography_365",
        startDate=year_start, endDate=end,
        dimensions="country", metrics="views",
        sort="-views", maxResults=GEO_MAX,
    )

    # ageGroup/gender REQUIRE the viewerPercentage metric; "views" is not valid
    # with these dimensions, and sorting is by dimension, not by the metric.
    # Never add subscribedStatus here: viewerPercentage is not normalized across
    # it, so the percentages would sum to 200%. Use filters= instead.
    demographics = optional_query(
        token, "demographics_365",
        startDate=year_start, endDate=end,
        dimensions="ageGroup,gender", metrics="viewerPercentage",
        sort="gender,ageGroup",
    )

    top_earning = rows_as_dicts(query(
        token, startDate=board_start, endDate=end,
        dimensions="video", metrics="estimatedRevenue,views",
        sort="-estimatedRevenue", maxResults=5,
    ))

    ad_types = rows_as_dicts(query(
        token, startDate=board_start, endDate=end,
        dimensions="adType", metrics="grossRevenue", sort="-grossRevenue",
    ))

    # ---- Launch curves for young videos ----
    curve_count = update_launch_curves(token)

    # ---- Board-facing summaries ----
    a30 = [r for r in audience_rows if r["date"] >= board_start]
    r30 = [r for r in revenue_rows if r["date"] >= board_start]
    views_30 = sum(r["views"] for r in a30)
    engaged_30 = engaged_total(a30)
    revenue_30 = round(sum(r["revenue"] for r in r30), 2)

    # Views-weighted average percentage viewed
    wsum = sum(r["avg_view_pct"] * r["views"] for r in a30)
    avg_view_pct = round(wsum / views_30, 1) if views_30 else 0

    sub30 = [r for r in sorted(split_by_date.values(), key=lambda x: x["date"])
             if r["date"] >= board_start]

    write_json(LATEST / "analytics.json", {
        "fetched_at": utc_now_iso(),
        "window_days": BOARD_DAYS,
        "view_methodology_change": VIEW_METHODOLOGY_CHANGE,
        "totals": {
            "views": views_30,
            # Same window on the pre-change definition; null once the window
            # is mixed and cannot be stated on one basis.
            "engaged_views": engaged_30,
            "watch_hours": round(sum(r["watch_minutes"] for r in a30) / 60, 1),
            "avg_view_pct": avg_view_pct,
            "subs_gained": sum(r["subs_gained"] for r in a30),
            "subs_lost": sum(r["subs_lost"] for r in a30),
            "subs_net": sum(r["subs_gained"] - r["subs_lost"] for r in a30),
            "likes": sum(r["likes"] for r in a30),
            "comments": sum(r["comments"] for r in a30),
            "shares": sum(r["shares"] for r in a30),
            "subscribed_views": sum(r["subscribed"] for r in sub30),
            "not_subscribed_views": sum(r["not_subscribed"] for r in sub30),
        },
        "daily": a30,
        "traffic_sources": [
            {"source": t["insightTrafficSourceType"], "views": int(t["views"])}
            for t in traffic_30
        ],
        "top_videos": [
            {"video_id": t["video"], "views": int(t["views"]),
             "watch_hours": round(int(t["estimatedMinutesWatched"]) / 60, 1),
             "likes": int(t["likes"])}
            for t in top_videos
        ],
        "search_terms": [
            {"term": r["insightTrafficSourceDetail"], "views": int(r["views"])}
            for r in search_terms
        ],
        "suggested_by": [
            {"video_id": r["insightTrafficSourceDetail"],
             "title": sug_titles.get(r["insightTrafficSourceDetail"]),
             "views": int(r["views"])}
            for r in suggested
        ],
        "search_terms_365": [
            {"term": r["insightTrafficSourceDetail"], "views": int(r["views"])}
            for r in search_terms_year
        ],
        "geography_30": [
            {"country": r["country"], "views": int(r["views"]),
             "watch_hours": round(int(r["estimatedMinutesWatched"]) / 60, 1)}
            for r in geo_30
        ],
        "geography_365": [
            {"country": r["country"], "views": int(r["views"])}
            for r in geo_year
        ],
        # viewerPercentage covers LOGGED-IN viewers only: a sample, not a census.
        "demographics_365": [
            {"age_group": r["ageGroup"], "gender": r["gender"],
             "viewer_pct": float(r["viewerPercentage"])}
            for r in demographics
        ],
    })

    # Run-rate projection from recent complete (finalized) days
    final_rows = [r for r in revenue_rows
                  if r["date"] <= (today - timedelta(days=REVENUE_LAG)).isoformat()]
    basis = final_rows[-RUN_RATE_DAYS:]
    run_rate = (sum(r["revenue"] for r in basis) / len(basis)) if basis else 0
    best = max(r30, key=lambda r: r["revenue"], default=None)

    write_json(LATEST / "monetization.json", {
        "fetched_at": utc_now_iso(),
        "window_days": BOARD_DAYS,
        "totals": {
            "revenue": revenue_30,
            "monetized_plays": sum(r["monetized_plays"] for r in r30),
            "rpm": round(revenue_30 / views_30 * 1000, 2) if views_30 else 0,
            # RPM on the pre-change view definition, so the counting change
            # does not read as a drop in what ads pay.
            "rpm_engaged": (round(revenue_30 / engaged_30 * 1000, 2)
                            if engaged_30 else None),
            "daily_avg": round(revenue_30 / BOARD_DAYS, 2),
            "projected_monthly": round(run_rate * 30.44, 2),
            "projection_basis_days": len(basis),
        },
        "best_day": best,
        "daily": r30,
        "ad_types": [
            {"type": a["adType"],
             "gross_revenue": round(float(a["grossRevenue"]), 2)}
            for a in ad_types
        ],
        "top_earning_videos": [
            {"video_id": t["video"],
             "revenue": round(float(t["estimatedRevenue"]), 2),
             "views": int(t["views"])}
            for t in top_earning
        ],
    })

    print(f"youtube_analytics OK: {len(audience_rows)} audience rows, "
          f"{len(revenue_rows)} revenue rows, {len(traffic_day)} traffic rows, "
          f"{len(search_terms)} search terms, {len(suggested)} suggested, "
          f"{curve_count} launch curves updated")


if __name__ == "__main__":
    main()
