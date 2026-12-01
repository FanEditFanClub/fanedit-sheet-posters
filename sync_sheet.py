#!/usr/bin/env python3
"""Poll the Fan Edit Central Database 'Newest Additions' tab; post new rows.

Reads the sheet through its public CSV export (the sheet is shared
"anyone with the link"), so no Google credentials are needed.

First run baselines (marks existing rows seen, posts nothing) so history is
never blasted out. Staggering (Dec 1 combined posters): at most
max_items_per_run new rows per run; the rest stay unseen for later runs.
Returns a report dict; run.py aggregates and alerts.
"""
from __future__ import annotations

import csv
import datetime
import io
import time
import urllib.parse
import urllib.request

from common import env, load_config, load_state, save_state, log
from destinations import (DestinationError, format_due_at, post_buffer_threads,
                          post_buffer_x, post_discord, post_facebook_page,
                          resolve_buffer_profile_id,
                          resolve_buffer_threads_profile_id,
                          resolve_discord_channel_id)

DESTS = ("discord", "x", "facebook")
FB_LINK = "https://faneditcentral.wixsite.com/home"


def fetch_rows(sheet_id: str, tab: str) -> list:
    params = urllib.parse.urlencode({"tqx": "out:csv", "sheet": tab})
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?{params}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read().decode("utf-8", errors="replace")
    rows = list(csv.reader(io.StringIO(raw)))
    # Row 1 is the header row; data starts at row 2 (matches old A2:L range).
    # Columns: A=date, B=fan editor, C=fan edit title, D=original title.
    return rows[1:] if rows else []


def row_key(row: list) -> str:
    title = row[2].strip().lower() if len(row) > 2 else ""
    editor = row[1].strip().lower() if len(row) > 1 else ""
    return f"{title}||{editor}"


def run(cfg: dict, ctx: dict) -> dict:
    report = {"source": "sheet", "new_posts": 0, "errors": [], "handoffs": [],
              "queued": 0}
    try:
        rows = [r for r in fetch_rows(cfg["sheet"]["id"], cfg["sheet"]["tab"])
                if len(r) > 2 and r[2].strip()
                and not r[2].strip().lower().startswith("testing")]
    except Exception as e:  # noqa: BLE001
        report["errors"].append(f"sheet read: {e}")
        return report

    st = load_state("seen_sheet.json", {"seen_keys": [], "baselined": False})
    seen = set(st["seen_keys"])

    if not st.get("baselined"):
        st["seen_keys"] = sorted({row_key(r) for r in rows})
        st["baselined"] = True
        save_state("seen_sheet.json", st)
        log(f"BASELINE sheet: marked {len(st['seen_keys'])} existing rows seen, posted nothing.")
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
    new_rows = [r for r in rows if row_key(r) not in seen]
    # Staggering (Dec 1 combined posters): post at most max_items_per_run
    # new rows now; the rest stay unseen and are picked up on later runs,
    # so a busy day drains over several 6-hour runs instead of blasting
    # out at once. Rows are in sheet order (oldest first).
    posting = cfg.get("posting") or {}
    stagger_hours = float(posting.get("stagger_hours", 1))
    discord_gap = int(posting.get("discord_gap_seconds", 60))
    run_start = datetime.datetime.now(datetime.timezone.utc)
    cap = int(posting.get("max_items_per_run", 3))
    if len(new_rows) > cap:
        report["queued"] = len(new_rows) - cap
        log(f"sheet: {report['queued']} new row(s) queued for later runs "
            f"(max {cap} per run).")
        new_rows = new_rows[:cap]
    if new_rows and not ctx.get("buffer_pid"):
        try:
            ctx["buffer_pid"] = resolve_buffer_profile_id(
                ctx["buffer_token"], cfg["buffer"]["channel_name"])
        except DestinationError as e:
            report["errors"].append(f"buffer profile resolve: {e}")
    if new_rows and not ctx.get("buffer_threads_pid"):
        try:
            ctx["buffer_threads_pid"] = resolve_buffer_threads_profile_id(
                ctx["buffer_token"],
                cfg["buffer"].get("threads_channel_name", "faneditfanclub"))
        except DestinationError as e:
            report["errors"].append(f"buffer threads profile resolve: {e}")

    # Keys whose Discord / X / Facebook posts already succeeded. Threads is
    # retried alone so a Threads failure does not post those channels again.
    pending = set(st.get("threads_pending") or [])

    # Discord has no scheduling API, so staggered items are spaced by a
    # short in-run gap; X / Threads / Facebook are scheduled stagger_hours
    # apart via Buffer customScheduled / Facebook scheduled_publish_time.
    need_gap = False
    for k, r in enumerate(new_rows):
        key = row_key(r)
        norm = lambda v: " ".join(v.split())
        editor = norm(r[1]) if len(r) > 1 else ""
        title = norm(r[2])
        original = norm(r[3]) if len(r) > 3 else ""
        tpl = cfg["templates"]["sheet"]
        texts = {d: tpl[d].format(editor=editor, title=title, original=original)
                 for d in DESTS}
        # Threads uses the X copy verbatim (same template, same fields).
        threads_text = texts["x"]
        already = key in pending
        due_at = None
        fb_ts = None
        if k > 0:
            due_dt = run_start + datetime.timedelta(
                hours=k * stagger_hours)
            due_at = format_due_at(due_dt)
            fb_ts = int(due_dt.timestamp())
            log(f"sheet: staggering '{title[:60]}' to {due_at} "
                f"(item {k + 1} of {len(new_rows)}).")
        results: dict = {}
        if not already:
            if k > 0 and need_gap and discord_gap > 0:
                log(f"sheet: spacing discord {discord_gap}s before "
                    f"'{title[:60]}'.")
                time.sleep(discord_gap)
            for d in DESTS:
                try:
                    if d == "discord":
                        post_discord(ctx["discord_token"],
                                     ctx["discord_sheet_cid"], texts[d])
                        need_gap = True
                    elif d == "x":
                        post_buffer_x(ctx["buffer_token"],
                                      ctx["buffer_pid"], texts[d],
                                      due_at=due_at)
                    else:
                        post_facebook_page(ctx["fb_token"], ctx["fb_page_id"],
                                           texts[d], link=FB_LINK,
                                           scheduled_at=fb_ts)
                    results[d] = True
                except Exception as e:  # noqa: BLE001
                    results[d] = f"ERROR: {e}"
            if not all(v is True for v in results.values()):
                for dest, res in results.items():
                    if res is not True:
                        report["errors"].append(f"sheet->{dest}: {res}")
                continue
        try:
            post_buffer_threads(ctx["buffer_token"],
                                ctx.get("buffer_threads_pid", ""),
                                threads_text, due_at=due_at)
        except Exception as e:  # noqa: BLE001
            pending.add(key)
            report["errors"].append(f"sheet->threads: ERROR: {e}")
            continue
        pending.discard(key)
        seen.add(key)
        report["new_posts"] += 1
        for dest, flag in (("discord", "discord_notified"),
                           ("x", "x_notified"),
                           ("facebook", "facebook_notified"),
                           ("threads", "threads_notified")):
            if not verify["sheet"].get(flag):
                verify["sheet"][flag] = True
                report["handoffs"].append(f"sheet.{dest}")

    st["seen_keys"] = sorted(seen)
    # Drop markers for rows that are already seen or no longer in the sheet.
    live = {row_key(r) for r in rows}
    pending = {k for k in pending if k in live and k not in seen}
    if pending:
        st["threads_pending"] = sorted(pending)
    else:
        st.pop("threads_pending", None)
    save_state("seen_sheet.json", st)
    save_state("first_live_verify.json", verify)
    return report


if __name__ == "__main__":
    import json
    import sys
    sys.path.insert(0, ".")
    print("use run.py as the entrypoint")
