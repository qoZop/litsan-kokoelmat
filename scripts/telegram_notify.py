#!/usr/bin/env python3
"""
Post new Marketplace listings, Open Tables and weekly refresh summaries to Telegram.
Run every few minutes by .github/workflows/telegram.yml. Standard library only.

  python3 scripts/telegram_notify.py --dry-run   # print the last week's posts, send nothing
  python3 scripts/telegram_notify.py --test      # send one test message
  python3 scripts/telegram_notify.py             # post whatever is new

Already-handled items are remembered in state.json on the `telegram-state` branch (never on
main, where every push redeploys the site). The first run only records what exists.
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

FIRESTORE = "https://firestore.googleapis.com/v1/projects/litsan-kokoelmat/databases/(default)/documents"
SITE = "https://qozop.github.io/litsan-kokoelmat/"
CHANGELOG = Path(__file__).resolve().parent.parent / "data" / "changelog.json"
STATE_REF = "refs/heads/telegram-state"
LOCAL_TZ = ZoneInfo("Europe/Helsinki")

WINDOW = timedelta(days=7)  # older items are never posted; also keeps Firestore reads low
MAX_POSTS = 10              # per run; the rest go out on the next one
MAX_TEXT = 3800             # Telegram's limit is 4096


# ── Reading ──────────────────────────────────────────────────────────────────

def post_json(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def plain(value):
    """Firestore REST value → Python value."""
    kind, v = next(iter(value.items()))
    if kind == "integerValue":
        return int(v)
    if kind == "timestampValue":
        return datetime.fromisoformat(v)
    if kind == "arrayValue":
        return [plain(x) for x in v.get("values", [])]
    return v


def fetch_recent(collection, since):
    rows = post_json(f"{FIRESTORE}:runQuery", {"structuredQuery": {
        "from": [{"collectionId": collection}],
        "where": {"fieldFilter": {
            "field": {"fieldPath": "created_at"},
            "op": "GREATER_THAN_OR_EQUAL",
            "value": {"timestampValue": since.strftime("%Y-%m-%dT%H:%M:%SZ")},
        }},
        "orderBy": [{"field": {"fieldPath": "created_at"}}],
    }})
    docs = [r["document"] for r in rows if "document" in r]
    return [
        {"key": f"{collection}/{d['name'].rsplit('/', 1)[1]}",
         **{k: plain(v) for k, v in d["fields"].items() if k != "history"}}
        for d in docs
    ]


def recent_refreshes(since):
    entries = json.loads(CHANGELOG.read_text(encoding="utf-8"))["entries"]
    return [
        {"key": f"refresh/{e['id']}", **e} for e in reversed(entries)
        if e["source"] == "refresh" and datetime.fromisoformat(e["date"]) >= since
    ]


# ── Formatting (Telegram HTML) ───────────────────────────────────────────────

def game_link(item):
    name = escape(item["game_name"])
    if not item["objectid"]:
        return f"<b>{name}</b>"
    return f'<b><a href="https://boardgamegeek.com/boardgame/{item["objectid"]}">{name}</a></b>'


def notes_line(item):
    notes = " ".join(item["notes"].split())
    if len(notes) > 200:
        notes = notes[:200].rstrip() + "…"
    return [f"<i>{escape(notes)}</i>"] if notes else []


def join_lines(lines, footer):
    """Join whole lines up to Telegram's length limit (cutting mid-line could break a tag)."""
    out, size = [], 0
    for line in lines:
        size += len(line) + 1
        if size > MAX_TEXT:
            out.append("…")
            break
        out.append(line)
    return "\n".join(out + ["", footer])


def market_text(items):
    lines = [f"🏷 <b>{escape(items[0]['seller'])}</b> is selling:"]
    for m in items:
        price = m["price"] if m["price"] == int(m["price"]) else f"{m['price']:.2f}"
        lines += ["", f"{game_link(m)} – {price} €", *notes_line(m)]
    return join_lines(lines, f'<a href="{SITE}">See the Marketplace</a>')


def table_text(t):
    when = t["starts_at"].astimezone(LOCAL_TZ)
    free = t["max_players"] - 1 - len(t["players"])
    players = f"{t['min_players']}–{t['max_players']}" if t["min_players"] < t["max_players"] else t["max_players"]
    seats = "full" if free <= 0 else f"{free} seat{'s' if free > 1 else ''} left"
    return join_lines([
        f"🎲 New open table: {game_link(t)}",
        f"{when:%a} {when.day} {when:%b %H:%M} · host {escape(t['host'])}",
        f"{players} players · {seats}",
        *notes_line(t),
    ], f'<a href="{SITE}">Join in Open Tables</a>')


def refresh_text(entry):
    def names(games):
        shown = ", ".join(escape(g["name"]) for g in games[:10])
        return shown + (f" and {len(games) - 10} more" if len(games) > 10 else "")

    stats = entry["stats"]
    lines = [f"📚 <b>{escape(entry['label'])}</b>",
             f"{stats['games_added']} added, {stats['games_removed']} removed"]
    for c in entry["changes"]:
        lines += ["", f"<b>{escape(c['collector'])}</b>"]
        if c["added"]:
            lines.append(f"➕ {names(c['added'])}")
        if c["removed"]:
            lines.append(f"➖ {names(c['removed'])}")
    return join_lines(lines, f'<a href="{SITE}">See all changes</a>')


def build_posts(items, now):
    """Unposted items → [(keys, text)]. One seller's listings share a post."""
    posts, sellers = [], {}
    for it in items:
        kind = it["key"].split("/")[0]
        if kind == "refresh":
            posts.append(([it["key"]], refresh_text(it)))
        elif it["deleted"]:
            continue
        elif kind == "tables":
            if it["starts_at"] > now:
                posts.append(([it["key"]], table_text(it)))
        else:
            sellers.setdefault(it["seller"], []).append(it)
    for group in sellers.values():
        posts.append(([m["key"] for m in group], market_text(group)))
    return posts


# ── State: one parentless commit on its own branch ───────────────────────────

def git(*args, stdin=None):
    ident = {f"GIT_{role}_{k}": v for role in ("AUTHOR", "COMMITTER") for k, v in
             (("NAME", "github-actions[bot]"), ("EMAIL", "github-actions[bot]@users.noreply.github.com"))}
    return subprocess.run(["git", *args], input=stdin, text=True, check=True,
                          stdout=subprocess.PIPE, env={**os.environ, **ident}).stdout.strip()


def load_state():
    """(seen keys, commit), or (None, "") when the branch doesn't exist yet. Raises if git fails."""
    if not git("ls-remote", "origin", STATE_REF):
        return None, ""
    git("fetch", "--quiet", "origin", STATE_REF)
    return set(json.loads(git("show", "FETCH_HEAD:state.json"))["seen"]), git("rev-parse", "FETCH_HEAD")


def save_state(seen, previous):
    blob = git("hash-object", "-w", "--stdin", stdin=json.dumps({"seen": sorted(seen)}, indent=1))
    tree = git("mktree", stdin=f"100644 blob {blob}\tstate.json\n")
    commit = git("commit-tree", tree, "-m", "Telegram bot state")
    # The lease makes the push fail if another run saved in between.
    git("push", "--quiet", f"--force-with-lease={STATE_REF}:{previous}", "origin", f"{commit}:{STATE_REF}")
    return commit


# ── Sending ──────────────────────────────────────────────────────────────────

def send(text):
    """False if the message was not delivered. Errors never include the URL: it holds the token."""
    try:
        post_json(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage", {
            "chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
            "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
        })
        return True
    except urllib.error.HTTPError as e:
        print(f"Telegram refused the message: HTTP {e.code} {e.read().decode(errors='replace')[:300]}")
        return False
    except urllib.error.URLError as e:
        print(f"Could not reach Telegram: {e.reason}")
        return False
    except OSError as e:
        # Timeout or dropped connection: it may have been delivered, so don't risk a repeat.
        print(f"No answer from Telegram ({type(e).__name__}); not retrying this message.")
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print the last week's posts, send nothing")
    ap.add_argument("--test", action="store_true", help="send one test message")
    args = ap.parse_args()

    if not args.dry_run and not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set, nothing to do.")
        return 0
    if args.test:
        return 0 if send(f'👋 The <a href="{SITE}">Litsa Collection</a> bot is connected.') else 1

    now = datetime.now(timezone.utc)
    since = now - WINDOW
    items = recent_refreshes(since) + fetch_recent("tables", since) + fetch_recent("market", since)

    if args.dry_run:
        for keys, text in build_posts(items, now):
            print(f"── {', '.join(keys)}\n{text}\n")
        return 0

    seen, commit = load_state()
    if seen is None:
        save_state({it["key"] for it in items}, commit)
        print(f"First run: {len(items)} existing items recorded, nothing posted.")
        return 0

    posts = build_posts([it for it in items if it["key"] not in seen], now)[:MAX_POSTS]
    if not posts:
        print("Nothing new.")
        return 0

    # Save before sending: if the run dies halfway, a post is lost rather than repeated.
    seen = {it["key"] for it in items if it["key"] in seen} | {k for keys, _ in posts for k in keys}
    commit = save_state(seen, commit)
    failed = {k for keys, text in posts if not send(text) for k in keys}
    print(f"{len(posts)} posts, {len(failed)} items not delivered.")
    if failed:
        save_state(seen - failed, commit)  # try these again on the next run
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
