#!/usr/bin/env python3
"""Audit the Telegram channels listed in sources.json and expire dead ones.

A channel is kept only if its public preview page (https://t.me/s/<channel>)
is reachable and its newest post is younger than --max-age-days (default 30).

Usage:
    python check_sources.py                    # report only, nothing written
    python check_sources.py --prune            # drop dead/stale channels
    python check_sources.py --prune --add candidates.json
                                               # drop dead/stale, then promote
                                               # active candidates
"""
import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

from extract import extract_configs

SOURCES_FILE = "sources.json"
EXPIRED_FILE = "expired_sources.json"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120 Safari/537.36"
)
URL_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{4,})")


def iso_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def channel_name(value):
    """Accept a bare handle, an @handle or a t.me URL and return the handle."""
    value = str(value).strip()
    match = URL_RE.search(value)
    if match:
        return match.group(1)
    return value.lstrip("@")


def probe(channel, timeout):
    """Return {'channel', 'state', 'last_post', 'configs', 'error'}.

    state is one of: ok, stale, dead, error.
    'error' means we could not reach Telegram at all, so the channel is
    never pruned on a single network hiccup.
    """
    url = f"https://t.me/s/{channel}"
    try:
        response = requests.get(
            url, headers={"User-Agent": USER_AGENT}, timeout=(10, timeout)
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        return {
            "channel": channel,
            "state": "error",
            "last_post": None,
            "configs": 0,
            "error": str(exc)[:100],
        }

    html = response.text
    # A missing preview redirects to https://t.me/<channel> (no /s/ segment):
    # the channel is deleted, private, banned or has previews disabled.
    if not response.url.rstrip("/").casefold().endswith("/s/" + channel.casefold()):
        return {
            "channel": channel,
            "state": "dead",
            "last_post": None,
            "configs": 0,
            "error": "no public preview",
        }

    stamps = re.findall(r'datetime="([^"]+)"', html)
    configs = len(extract_configs(html))
    last_post = max(stamps) if stamps else None
    return {
        "channel": channel,
        "state": "ok" if last_post else "dead",
        "last_post": last_post,
        "configs": configs,
        "error": None if last_post else "no posts in preview",
    }


def age_days(last_post, now):
    if not last_post:
        return None
    try:
        stamp = datetime.fromisoformat(last_post)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (now - stamp).days


def load_sources(path):
    with open(path, encoding="utf-8") as file:
        data = json.load(file)
    entries = data["channels"] if isinstance(data, dict) else data
    cleaned = []
    for entry in entries:
        if isinstance(entry, str):
            entry = {"channel": channel_name(entry)}
        cleaned.append(entry)
    return data if isinstance(data, dict) else {"channels": cleaned}, cleaned


def load_candidates(path):
    with open(path, encoding="utf-8") as file:
        data = json.load(file)
    entries = data["channels"] if isinstance(data, dict) else data
    return [channel_name(entry.get("channel") if isinstance(entry, dict) else entry) for entry in entries]


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)
        file.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", default=SOURCES_FILE)
    parser.add_argument("--prune", action="store_true", help="write the pruned sources.json")
    parser.add_argument("--add", metavar="FILE", help="JSON list of candidate channels to promote when active")
    parser.add_argument("--max-age-days", type=int, default=30)
    parser.add_argument(
        "--max-add",
        type=int,
        default=40,
        help="promote at most this many candidates per run (most productive first)",
    )
    parser.add_argument("--timeout", type=float, default=25)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument(
        "--force",
        action="store_true",
        help="allow pruning when more than half of the known channels look dead",
    )
    args = parser.parse_args()

    raw, entries = load_sources(args.sources)
    known = {entry["channel"].casefold() for entry in entries}
    channels = [entry["channel"] for entry in entries]
    candidates = []
    if args.add:
        seen_candidates = set(known)
        for candidate in load_candidates(args.add):
            key = candidate.casefold()
            if key not in seen_candidates:
                seen_candidates.add(key)
                candidates.append(candidate)
    channels = list(dict.fromkeys(channels + candidates))

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda c: probe(c, args.timeout), channels))

    now = datetime.now(timezone.utc)
    for result in results:
        result["age_days"] = age_days(result["last_post"], now)
        if result["state"] == "ok":
            age = result["age_days"]
            if age is None or age > args.max_age_days:
                result["state"] = "stale"

    results.sort(key=lambda r: (r["state"], -(r["age_days"] or 0), r["channel"].casefold()))
    print(f"{'STATE':7} {'CHANNEL':32} {'AGE(d)':>6} {'CONFIGS':>7}  NOTE")
    for result in results:
        print(
            f"{result['state']:7} {result['channel']:32} "
            f"{result['age_days'] if result['age_days'] is not None else '-':>6} "
            f"{result['configs']:>7}  {result.get('error') or ''}"
        )

    kept = [r for r in results if r["state"] in ("ok", "error")]
    dropped = [r for r in results if r["state"] in ("dead", "stale")]
    errors = [r for r in results if r["state"] == "error"]
    # Only channels that were already in sources.json can be expired; a dead
    # candidate is simply not added. Unreachable channels are never dropped.
    dropped_known = [r for r in dropped if r["channel"].casefold() in known]
    promotable = []
    seen = set(known)
    for result in sorted(
        # Only promote channels that actually publish configs we can parse.
        (r for r in kept if r["state"] == "ok" and r["configs"] > 0),
        key=lambda r: (-r["configs"], r["age_days"] if r["age_days"] is not None else 0),
    ):
        key = result["channel"].casefold()
        if key in seen:
            continue
        seen.add(key)
        promotable.append(result)
    added = promotable[: args.max_add]
    skipped = len(promotable) - len(added)
    counts = {state: sum(1 for r in results if r["state"] == state) for state in ("ok", "stale", "dead", "error")}
    print(
        f"\n{len(results)} channels probed: {counts['ok']} ok, {counts['stale']} stale, "
        f"{counts['dead']} dead, {counts['error']} unreachable (kept, not judged)."
    )

    if not kept:
        sys.exit(
            "no channel passed the check; keeping sources.json untouched "
            "(this is what a Telegram block looks like - inspect the report above)"
        )

    if args.prune:
        # A Telegram block or DNS failure makes most channels look dead at once.
        # Refuse to wipe the list on that basis.
        if len(dropped_known) > len(known) / 2 and not args.force:
            sys.exit(
                f"refusing to prune {len(dropped_known)} of {len(known)} known channels "
                "at once; rerun with --force if this is genuine"
            )

        previous = {entry["channel"]: entry for entry in entries}
        today = now.date().isoformat()
        channels_out = []
        keepable = [
            r
            for r in kept
            if r["channel"].casefold() in known or any(r is a for a in added)
        ]
        for result in sorted(keepable, key=lambda r: r["channel"].casefold()):
            entry = dict(previous.get(result["channel"], {}))
            entry.update(
                channel=result["channel"],
                added=entry.get("added", today),
                last_post=result["last_post"],
                last_checked=today,
                configs=result["configs"],
            )
            channels_out.append(entry)
        raw["channels"] = channels_out
        raw["updated"] = iso_now()
        write_json(args.sources, raw)
        print(
            f"kept {len(channels_out)} channels ({len(added)} added, "
            f"{len(errors)} unreachable kept), dropped {len(dropped_known)}"
            f"{f', {skipped} active candidates left for later runs' if skipped else ''} "
            f"-> {args.sources}"
        )

        if dropped_known:
            try:
                with open(EXPIRED_FILE, encoding="utf-8") as file:
                    log = json.load(file)
            except (OSError, ValueError):
                log = {"channels": []}
            expired = {entry["channel"]: entry for entry in log.get("channels", [])}
            for result in dropped_known:
                expired[result["channel"]] = {
                    "channel": result["channel"],
                    "expired": today,
                    "reason": result["state"],
                    "last_post": result["last_post"],
                }
            log["channels"] = sorted(expired.values(), key=lambda e: e["channel"].casefold())
            log["updated"] = iso_now()
            write_json(EXPIRED_FILE, log)
            print(f"expired {len(dropped_known)} channels -> {EXPIRED_FILE}")
    else:
        print("dry run: pass --prune to write changes")
    if errors:
        print(f"note: {len(errors)} channels could not be probed and were not judged")


if __name__ == "__main__":
    main()
