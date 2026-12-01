#!/usr/bin/env python3
"""Post new Reddit items from the daily browser scan; each item goes out
24 hours after its Reddit timestamp.

The 5pm ET browser scan publishes the multireddit listing to GitHub Pages
(Reddit's public RSS died 2026-11-13). This job releases an item once
now - published >= 24h. First run baselines (marks existing items seen,
posts nothing). Crossposts/reposts are skipped, mirroring the old Zapier
filter/code step. Links are validated before posting (Nov 13 fix): a link
whose post id or slug does not match the feed entry is never posted — it
is marked seen and surfaced as an error instead.

Staggering (Dec 1 combined posters): at most max_items_per_run new items
per run (config posting.max_items_per_run, default 3); anything beyond
that stays unseen and is picked up on a later run, so a busy day drains
over several 6-hour runs instead of blasting out at once. Oldest ripe
items go first. Within a run, the first item posts immediately; later
items are scheduled stagger_hours apart (Buffer customScheduled for X /
Threads, Facebook scheduled_publish_time) and Discord messages are spaced
by a short in-run gap, since Discord has no scheduling API. Returns a
report dict; run.py aggregates and alerts.
"""
from __future__ import annotations

import datetime
import json
import re
import time
import urllib.error
import urllib.request

from common import load_config, load_state, save_state, log
from destinations import (DestinationError, format_due_at, post_buffer_threads,
                          post_buffer_x, post_discord, post_facebook_page,
                          resolve_buffer_profile_id,
                          resolve_buffer_threads_profile_id)

DESTS = ("discord", "x", "facebook", "threads")

SCAN_UA = "fanedit-reddit-posters/1.0 (by /u/faneditfanclub)"
# Items relay 24h after their Reddit timestamp (the user's spacing rule).
RELAY_DELAY = datetime.timedelta(hours=24)


def fetch_scan_items(scan_url: str) -> list:
    """Read the daily browser-scan JSON from GitHub Pages.

    Returns [{id, title, link, published}] where id is the permalink URL
    (stable, unique) and published is an aware datetime. The scan keeps a
    ~48h lookback so a missed day self-heals.
    """
    req = urllib.request.Request(scan_url, headers={"User-Agent": SCAN_UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    items = []
    for p in data.get("posts", []):
        title = (p.get("title") or "").strip()
        link = (p.get("url") or "").strip()
        try:
            published = datetime.datetime.fromisoformat(
                (p.get("published") or "").strip().replace("Z", "+00:00"))
            if published.tzinfo is None:
                published = published.replace(
                    tzinfo=datetime.timezone.utc)
        except (TypeError, ValueError):
            continue
        if title and link:
            items.append({"id": link, "title": title, "link": link,
                          "description": "", "published": published})
    return items


def is_crosspost(item: dict, patterns: list) -> bool:
    """Port of the old Zapier 'Code by Zapier' crosspost check: title+content."""
    text = (item["title"] + " " +
            re.sub(r"<[^>]+>", " ", item["description"])).lower()
    return any(p in text for p in patterns)


# A genuine Reddit post URL: https://www.reddit.com/r/<sub>/comments/<id>/<slug>/
_REDDIT_POST_URL = re.compile(
    r"^https://(?:www\.|old\.)?reddit\.com/r/[^/]+/comments/([a-z0-9]+)/",
    re.IGNORECASE)


def _slugify_title(title: str) -> str:
    """Reddit's URL slug for a post title: lowercase, spaces become
    underscores, all other non-alphanumeric characters are REMOVED
    (not replaced) — e.g. 'Halloween Noir (2018-2022)' becomes
    'halloween_noir_20182022', not 'halloween_noir_2018_2022'."""
    s = title.lower().replace(" ", "_")
    s = re.sub(r"[^a-z0-9_]+", "", s)
    return re.sub(r"_+", "_", s).strip("_")


def valid_reddit_link(item: dict) -> str:
    """Validate a scan item's link before it is posted anywhere.

    Returns "" when the link is a genuine Reddit post URL whose post id
    matches the feed entry's own id AND whose URL slug matches the entry's
    title; otherwise returns a short reason. A mismatched link means the
    post would point at a different Reddit post (the Nov 12 incident:
    titles were fan-edit posts but links pointed at unrelated posts,
    including porn). A bad link is never posted — it is skipped and
    surfaced as an error instead.
    """
    link = (item.get("link") or "").strip()
    m = _REDDIT_POST_URL.match(link)
    if not m:
        return f"link is not a Reddit post URL: {link[:120]}"
    post_id = m.group(1).lower()
    eid = (item.get("id") or "").strip().lower()
    # Scan ids are the permalink URL itself; RSS-style ids look like
    # "t3_<post_id>". Either way the link's post id must be the entry's own.
    eid_post = eid[3:] if eid.startswith("t3_") else eid
    if post_id != eid_post and post_id not in eid and eid_post not in link.lower():
        return (f"link post id {post_id} does not match entry id "
                f"{item.get('id')}: {link[:120]}")
    # The URL slug must match the title: Reddit builds the slug from the
    # title, so a link whose slug is unrelated to the title is the wrong
    # post even if the id somehow matched.
    slug = link.rstrip("/").rsplit("/", 1)[-1].lower()
    want = _slugify_title(item.get("title") or "")
    if want and slug:
        # Reddit truncates long slugs; accept when either is a prefix of
        # the other (covers truncation from either side).
        if not (slug.startswith(want[:20]) or want.startswith(slug[:20])):
            return (f"link slug '{slug}' does not match title "
                    f"'{item.get('title', '')[:80]}': {link[:120]}")
    return ""


def run(cfg: dict, ctx: dict) -> dict:
    report = {"source": "reddit", "new_posts": 0, "errors": [],
              "handoffs": [], "skipped_crossposts": 0, "queued": 0}
    scan_url = (cfg.get("reddit") or {}).get("scan_url", "")
    if not scan_url:
        report["errors"].append("reddit scan_url not configured")
        return report
    try:
        items = fetch_scan_items(scan_url)
    except urllib.error.HTTPError as e:
        report["errors"].append(f"reddit scan fetch HTTP {e.code}")
        return report
    except Exception as e:  # noqa: BLE001
        report["errors"].append(f"reddit scan fetch: {e}")
        return report

    st = load_state("seen_reddit.json", {"seen_ids": [], "baselined": False})
    seen = set(st["seen_ids"])

    if not st.get("baselined"):
        st["seen_ids"] = sorted({i["id"] for i in items})
        st["baselined"] = True
        save_state("seen_reddit.json", st)
        log(f"BASELINE reddit: marked {len(st['seen_ids'])} existing items seen, posted nothing.")
        return report

    verify = load_state("first_live_verify.json", {})
    # Merge in defaults defensively: a missing or partial verify file must
    # never crash a run (KeyError after posts already went out). Fill only
    # missing flags so an existing true/false is left alone.
    for _job, _flags in ctx["verify_default"].items():
        slot = verify.setdefault(_job, {})
        if not isinstance(slot, dict):
            slot = {}
            verify[_job] = slot
        for _flag, _default in _flags.items():
            slot.setdefault(_flag, _default)

    patterns = cfg["reddit"].get("crosspost_patterns", [])
    now = datetime.datetime.now(datetime.timezone.utc)
    postable = []
    waiting = 0
    for i in items:
        if i["id"] in seen:
            continue
        if is_crosspost(i, patterns):
            seen.add(i["id"])  # filtered like the old filter step: never posted
            report["skipped_crossposts"] += 1
            continue
        bad_link = valid_reddit_link(i)
        if bad_link:
            # Wrong link = never post it. Mark seen so it is not retried,
            # and surface it as an error so a human sees it.
            seen.add(i["id"])
            report["errors"].append(
                f"SKIPPED bad reddit link for '{i['title'][:80]}': {bad_link}")
            continue
        # Relay 24h after the Reddit timestamp; younger items stay unseen
        # and are reconsidered on later ticks.
        if now - i["published"] < RELAY_DELAY:
            waiting += 1
            continue
        postable.append(i)
    if waiting:
        log(f"reddit: {waiting} item(s) seen but younger than 24h, holding.")
    # Oldest ripe items first, so a backlog drains in order.
    postable.sort(key=lambda i: i["published"])
    # Staggering: post at most max_items_per_run now; the rest stay unseen
    # and are picked up on later runs.
    posting = cfg.get("posting") or {}
    cap = int(posting.get("max_items_per_run", 3))
    stagger_hours = float(posting.get("stagger_hours", 1))
    discord_gap = int(posting.get("discord_gap_seconds", 60))
    if len(postable) > cap:
        report["queued"] = len(postable) - cap
        log(f"reddit: {report['queued']} ripe item(s) queued for later runs "
            f"(max {cap} per run).")
        postable = postable[:cap]
    if postable and not ctx.get("buffer_pid"):
        try:
            ctx["buffer_pid"] = resolve_buffer_profile_id(
                ctx["buffer_token"], cfg["buffer"]["channel_name"])
        except DestinationError as e:
            report["errors"].append(f"buffer profile resolve: {e}")
    if postable and not ctx.get("buffer_threads_pid"):
        try:
            ctx["buffer_threads_pid"] = resolve_buffer_threads_profile_id(
                ctx["buffer_token"],
                cfg["buffer"].get("threads_channel_name", ""))
        except DestinationError as e:
            report["errors"].append(f"buffer threads profile resolve: {e}")

    # Discord has no scheduling API, so staggered items are spaced by a
    # short in-run gap; X / Threads / Facebook are scheduled stagger_hours
    # apart via Buffer customScheduled / Facebook scheduled_publish_time.
    need_gap = False
    for k, i in enumerate(postable):
        tpl = cfg["templates"]["reddit"]
        # Threads uses the X template verbatim. Long copies are chained
        # inside post_buffer_threads so each part stays within 500 chars.
        x_text = tpl["x"].format(title=i["title"], url=i["link"])
        texts = {d: tpl[d].format(title=i["title"], url=i["link"])
                 for d in DESTS if d != "threads"}
        texts["threads"] = x_text
        due_at = None
        fb_ts = None
        if k > 0:
            due_dt = now + datetime.timedelta(hours=k * stagger_hours)
            due_at = format_due_at(due_dt)
            fb_ts = int(due_dt.timestamp())
            log(f"reddit: staggering '{i['title'][:60]}' to {due_at} "
                f"(item {k + 1} of {len(postable)}).")
            if need_gap and discord_gap > 0:
                log(f"reddit: spacing discord {discord_gap}s before "
                    f"'{i['title'][:60]}'.")
                time.sleep(discord_gap)
        results: dict = {}
        for d in DESTS:
            try:
                if d == "discord":
                    post_discord(ctx["discord_token"],
                                 ctx["discord_reddit_cid"], texts[d])
                    need_gap = True
                elif d == "x":
                    post_buffer_x(ctx["buffer_token"],
                                  ctx["buffer_pid"], texts[d],
                                  due_at=due_at)
                elif d == "threads":
                    post_buffer_threads(ctx["buffer_token"],
                                        ctx["buffer_threads_pid"], texts[d],
                                        due_at=due_at)
                else:
                    post_facebook_page(ctx["fb_token"], ctx["fb_page_id"],
                                       texts[d], link=i["link"],
                                       scheduled_at=fb_ts)
                results[d] = True
            except Exception as e:  # noqa: BLE001
                results[d] = f"ERROR: {e}"
        if all(v is True for v in results.values()):
            seen.add(i["id"])
            report["new_posts"] += 1
            for dest, flag in (("discord", "discord_notified"),
                               ("x", "x_notified"),
                               ("facebook", "facebook_notified"),
                               ("threads", "threads_notified")):
                if not verify["reddit"].get(flag):
                    verify["reddit"][flag] = True
                    report["handoffs"].append(f"reddit.{dest}")
        else:
            for dest, res in results.items():
                if res is not True:
                    report["errors"].append(f"reddit->{dest}: {res}")

    st["seen_ids"] = sorted(seen)
    save_state("seen_reddit.json", st)
    save_state("first_live_verify.json", verify)
    return report


if __name__ == "__main__":
    print("use run.py as the entrypoint")
