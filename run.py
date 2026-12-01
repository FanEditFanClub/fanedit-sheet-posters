#!/usr/bin/env python3
"""fanedit-social-posters entrypoint (GitHub Actions, every 6 hours).

Combined poster: runs the sheet sync (new Central Database rows) and the
reddit sync (new multireddit items from the daily browser scan) in one run,
then commits the updated state/ back to the GitHub repo (Actions runners
have an ephemeral filesystem, so seen-ids must be pushed or every run
would re-baseline).

Staggering (Dec 1): each source posts at most max_items_per_run new items
per run (config posting.max_items_per_run, default 1); anything beyond
that stays unseen and is picked up on a later run, so a busy day drains
over several 6-hour runs instead of blasting out at once. The two sources
are also spaced by gap_between_jobs_seconds when the first one posted.

Contract: stays quiet when there is nothing new and no errors. Any error is
posted to the Discord error channel (DISCORD_ERROR_CHANNEL) so it gets seen.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from common import env, req_env, load_config, load_state, log
from destinations import (DestinationError, post_discord,
                          resolve_discord_channel_id)

VERIFY_DEFAULT = {
    "reddit": {"discord_notified": True, "x_notified": True,
               "facebook_notified": True, "threads_notified": False},
    "sheet": {"discord_notified": False, "x_notified": False,
              "facebook_notified": False, "threads_notified": False},
}


def build_ctx(cfg: dict) -> dict:
    discord_token = req_env("DISCORD_BOT_TOKEN")
    ctx = {
        "verify_default": VERIFY_DEFAULT,
        "discord_token": discord_token,
        "buffer_token": req_env("BUFFER_TOKEN"),
        "fb_token": req_env("FACEBOOK_PAGE_TOKEN"),
        "fb_page_id": env("FACEBOOK_PAGE_ID",
                          cfg["facebook"]["page_id"]),
        "buffer_pid": "",
    }
    d = cfg["discord"]
    ctx["discord_sheet_cid"] = resolve_discord_channel_id(
        discord_token, env("DISCORD_SHEET_CHANNEL", d["sheet_channel"]))
    ctx["discord_reddit_cid"] = resolve_discord_channel_id(
        discord_token, env("DISCORD_REDDIT_CHANNEL", d["reddit_channel"]))
    return ctx


def alert(ctx: dict, text: str) -> None:
    """Surface an error where the user will see it: the Discord error channel."""
    channel = env("DISCORD_ERROR_CHANNEL")
    if not channel:
        log("ERROR (no DISCORD_ERROR_CHANNEL set): " + text)
        return
    try:
        cid = resolve_discord_channel_id(ctx["discord_token"], channel)
        post_discord(ctx["discord_token"], cid,
                     f":warning: fanedit-social-posters error\n{text[:1500]}")
    except Exception as e:  # noqa: BLE001
        log(f"ERROR alert failed ({e}): {text}")


def push_state(job: str) -> None:
    """Commit state/ back to GitHub so the next ephemeral run keeps history."""
    pat = env("GITHUB_PAT")
    repo = env("GITHUB_REPO")  # e.g. "octocat/fanedit-social-posters"
    branch = env("GITHUB_BRANCH", "main")
    if not pat or not repo:
        log("GITHUB_PAT/GITHUB_REPO not set; state will not persist "
            "between runs (each run would re-baseline).")
        return
    base = os.path.dirname(os.path.abspath(__file__))
    authed = f"https://x-access-token:{pat}@github.com/{repo}.git"
    cmds = [
        ["git", "config", "user.email", "posters@faneditfanclub.local"],
        ["git", "config", "user.name", "fanedit-social-posters"],
        ["git", "add", "state"],
        ["git", "commit", "-m", f"poster state update ({job})",
         "--allow-empty"],
        # The sibling job may have pushed since this run started; rebase first.
        ["git", "pull", "--rebase", authed, branch],
        ["git", "push", authed, f"HEAD:{branch}"],
    ]
    for c in cmds:
        r = subprocess.run(c, cwd=base, capture_output=True, text=True,
                           timeout=90)
        if r.returncode != 0 and "nothing to commit" not in (
                r.stdout + r.stderr):
            # push failing shouldn't fail the whole run; log loudly instead
            log(f"git state push issue ({' '.join(c[:3])}): "
                f"{(r.stdout + r.stderr)[:300]}")
            if c[1] in ("pull", "push"):
                return
    log("state pushed to GitHub")


def _run_job(job: str, cfg: dict, ctx: dict) -> dict:
    if job == "sheet":
        import sync_sheet as mod
    else:
        import sync_reddit as mod
    try:
        return mod.run(cfg, ctx)
    except Exception as e:  # noqa: BLE001
        return {"source": mod.__name__, "new_posts": 0,
                "errors": [f"unhandled: {e}"], "handoffs": []}


def main() -> int:
    jobs = sys.argv[1:]
    if jobs and (len(jobs) != 1 or jobs[0] not in ("reddit", "sheet")):
        print("usage: run.py [reddit|sheet]", flush=True)
        return 2
    if not jobs:
        jobs = ["sheet", "reddit"]
    cfg = load_config()
    try:
        ctx = build_ctx(cfg)
    except Exception as e:  # noqa: BLE001
        log(f"FATAL building context: {e}")
        return 1

    gap = int((cfg.get("posting") or {}).get("gap_between_jobs_seconds", 60))
    reports = []
    for idx, job in enumerate(jobs):
        if idx > 0 and reports[-1].get("new_posts", 0) > 0 and gap > 0:
            # The previous job posted: give its posts a minute of air
            # before the next source posts, so the two sources never land
            # in the same minute.
            log(f"spacing: waiting {gap}s before the {job} job "
                f"(previous job posted).")
            time.sleep(gap)
        reports.append(_run_job(job, cfg, ctx))

    push_state("+".join(jobs) if len(jobs) > 1 else jobs[0])

    errors = [e for r in reports for e in r.get("errors", [])]
    new_posts = sum(r.get("new_posts", 0) for r in reports)
    handoffs = [h for r in reports for h in r.get("handoffs", [])]
    queued = sum(r.get("queued", 0) for r in reports)
    summary = {"jobs": jobs, "reports": reports, "new_posts": new_posts,
               "errors": errors, "handoffs": handoffs, "queued": queued}
    print("REPORT:" + json.dumps(summary), flush=True)

    if errors:
        alert(ctx, "\n".join(f"- {e}" for e in errors))
    if handoffs:
        # First live posts per destination: flag for manual verification.
        alert(ctx, "First live posts went out, please verify manually: "
                   + ", ".join(handoffs))
    if not errors and new_posts == 0:
        log("quiet: nothing new, no errors")
    if queued:
        log(f"stagger: {queued} item(s) queued for later runs.")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
