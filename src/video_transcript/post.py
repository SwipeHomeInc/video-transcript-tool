"""`video-transcript post <transcript>`: draft, review, and schedule posts.

1. Read the transcript (.txt or .srt).
2. Ask Claude for an X, a LinkedIn and a Threads draft (drafts.py).
3. Show each draft to approve, edit or skip.
4. Send the approved ones to Blotato, scheduled at least an hour out
   (blotato.py), and report each one's status. --dry-run prints the request
   bodies instead and makes no Blotato calls.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import blotato, drafts as drafting
from .cli import _style, _use_color

# Draft field -> Blotato platform name, in review order.
DRAFTS = (("x", "twitter", "X"), ("linkedin", "linkedin", "LinkedIn"),
          ("threads", "threads", "Threads"))


def load_env(path: Path) -> None:
    """Read KEY=VALUE lines from a .env file. Variables already set win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def parse_account(value: str) -> tuple[str, str]:
    platform, sep, account_id = value.partition("=")
    platform = {"x": "twitter"}.get(platform.strip().lower(), platform.strip().lower())
    if not sep or not account_id.strip() or platform not in blotato.PLATFORMS:
        raise argparse.ArgumentTypeError(
            f"expected PLATFORM=ID with PLATFORM one of x, linkedin, threads; got {value!r}")
    return platform, account_id.strip()


def parse_at(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an ISO 8601 time like 2026-12-05T09:30 or "
            f"2026-12-05T15:30:00Z; got {value!r}") from None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="video-transcript post",
        description="Draft X, LinkedIn and Threads posts from a transcript with Claude, "
                    "review them, and schedule the approved ones in Blotato.",
    )
    p.add_argument("transcript", type=Path, help="a .txt or .srt transcript")
    when = p.add_mutually_exclusive_group()
    when.add_argument("--delay", type=int, metavar="MINUTES",
                      help="publish this many minutes from now (default 60, minimum 60)")
    when.add_argument("--at", type=parse_at, metavar="TIME",
                      help="publish at this ISO 8601 time; no offset means local time")
    p.add_argument("--account", type=parse_account, action="append", default=[],
                   metavar="PLATFORM=ID",
                   help="Blotato account ID to use, e.g. x=98432 (repeatable)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the exact JSON Blotato would get; no Blotato calls")
    p.add_argument("--env-file", type=Path, default=Path(".env"),
                   help="file to read API keys from (default: .env)")
    return p


def review(drafts: drafting.Drafts, ask: Callable[[str], str], show: Callable[[str], None]
           ) -> list[tuple[str, str]]:
    """Walk through the drafts. Returns (platform, text) for each approved one."""
    approved = []
    for field, platform, label in DRAFTS:
        text = getattr(drafts, field)
        while True:
            over = field == "x" and drafting.x_length(text) > drafting.X_LIMIT
            count = (f"{drafting.x_length(text)}/{drafting.X_LIMIT} as X counts"
                     if field == "x" else f"{len(text)} characters")
            show(f"\n--- {label} ({count}) ---\n{text}\n")
            if over:
                show(f"Over X's {drafting.X_LIMIT}-character limit: edit or skip it.")
            choice = ask("[a]pprove, [e]dit, [s]kip? " if not over
                         else "[e]dit, [s]kip? ").strip().lower()[:1]
            if choice == "a" and not over:
                approved.append((platform, text))
                break
            if choice == "s":
                break
            if choice == "e":
                show("Type the new text. Finish with an empty line.")
                lines = []
                while (line := ask("")) != "":
                    lines.append(line)
                if lines:
                    text = "\n".join(lines).strip()
    return approved


def _choose_account(ask: Callable[[str], str], show: Callable[[str], None]):
    def choose(platform: str, matches: list) -> str:
        show(f"You have several {platform} accounts in Blotato:")
        for i, a in enumerate(matches, 1):
            show(f"  {i}. {a.get('fullname') or ''} @{a.get('username')} (ID {a.get('id')})")
        while True:
            pick = ask(f"Which one (1-{len(matches)})? ").strip()
            if pick.isdigit() and 1 <= int(pick) <= len(matches):
                return str(matches[int(pick) - 1]["id"])
    return choose


def ask_stderr(prompt: str) -> str:
    """input(), with the prompt on stderr so stdout stays the JSON in --dry-run."""
    sys.stderr.write(prompt)
    sys.stderr.flush()
    return input()


def main(argv: Optional[Sequence[str]] = None, ask: Callable[[str], str] = ask_stderr,
         make_claude=drafting.make_client, make_blotato=blotato.Client) -> int:
    args = build_parser().parse_args(argv)
    color = _use_color()

    def show(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    def step(msg: str) -> None:
        show(_style("▸ ", "1;36", color) + _style(msg, "1", color))

    def fail(msg: str) -> int:
        show(_style("✗ ", "1;31", color) + msg)
        return 1

    load_env(args.env_file)
    accounts_given = dict(args.account)
    now = datetime.now(timezone.utc)
    sent: list[str] = []
    try:
        # Check the time and keys before spending a Claude call.
        blotato.schedule_time(now, args.delay, args.at)
        blotato_key = os.environ.get("BLOTATO_API_KEY")
        if not args.dry_run and not blotato_key:
            return fail("BLOTATO_API_KEY is not set. Put BLOTATO_API_KEY=... in a .env file "
                        "in this folder (key from https://my.blotato.com/settings/api), "
                        "or use --dry-run.")
        claude = make_claude()

        step("1. Reading the transcript")
        transcript = drafting.read_transcript(args.transcript)
        show(f"  {len(transcript.split())} words from {args.transcript}")

        model = os.environ.get("ANTHROPIC_MODEL") or drafting.DEFAULT_MODEL
        step(f"2. Asking Claude ({model}) for an X, a LinkedIn and a Threads draft")
        drafts = drafting.generate_drafts(transcript, claude, model)
        show(f'  Built on: "{drafts.source_quote}"'
             + (f" ({drafts.speaker})" if drafts.speaker else ""))

        step("3. Review each draft")
        approved = review(drafts, ask, show)
        if not approved:
            show("Nothing approved, nothing sent.")
            return 0

        step("4. Dry run: the request bodies for POST /v2/posts" if args.dry_run
             else "4. Scheduling the approved posts in Blotato")
        client = None if args.dry_run else make_blotato(blotato_key)
        accounts = None
        all_ok = True
        for platform, text in approved:
            if args.dry_run:
                account_id = accounts_given.get(platform, f"<{platform}-account-id>")
            else:
                if accounts is None:
                    accounts = client.list_accounts()
                account_id = blotato.pick_account(
                    platform, accounts, accounts_given.get(platform),
                    _choose_account(ask, show))
            # The time is worked out per post, right before sending, so time
            # spent reviewing doesn't eat into the hour. The client checks the
            # hour again right before each request.
            send_now = datetime.now(timezone.utc)
            when = blotato.schedule_time(send_now, args.delay, args.at)
            payload = blotato.build_post_payload(platform, account_id, text, when, send_now)
            if args.dry_run:
                print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)
                continue
            try:
                all_ok = _send(client, platform, payload, show) and all_ok
            except blotato.UncertainSend as e:
                return fail(
                    f"{platform}: {e}. The post may or may not have gone through. "
                    f"{_sent_line(sent)} Check {blotato.POSTS_PAGE} (or {blotato.LOGS_PAGE}) "
                    "before running again, or it could be posted twice.")
            except blotato.BlotatoError as e:
                return fail(f"{platform}: {e} {_sent_line(sent)}")
            sent.append(platform)
    except (drafting.DraftError, blotato.BlotatoError) as e:
        return fail(f"{e} {_sent_line(sent)}" if sent else str(e))
    except (EOFError, KeyboardInterrupt):
        return fail("Stopped.")
    return 0 if all_ok else 1


def _sent_line(sent: list[str]) -> str:
    return (f"Already submitted: {', '.join(sent)}." if sent
            else "No other posts were submitted.")


def _send(client: blotato.Client, platform: str, payload: dict,
          show: Callable[[str], None]) -> bool:
    """Create one post and report where it landed. False if it failed."""
    created = client.create_post(payload)
    sub_id = created.get("postSubmissionId")
    show(f"  {platform}: submitted ({sub_id}), asked for {payload['scheduledTime']}")
    if not created.get("scheduledTime"):
        show(f"  {platform}: ! Blotato's reply has no scheduledTime. Check "
             "https://my.blotato.com/posts right away.")
    try:
        status = client.wait_for_status(sub_id)
    except blotato.BlotatoError as e:
        show(f"  {platform}: submitted, but checking its status failed ({e}). Look up "
             f"submission ID {sub_id} at {blotato.POSTS_PAGE} before posting again.")
        return True
    state = status.get("status")
    if state == "scheduled":
        show(f"  {platform}: scheduled for {status.get('scheduledTime')}")
    elif state == "published":
        show(f"  {platform}: published {status.get('publicUrl') or ''}".rstrip())
    elif state == "failed":
        show(f"  {platform}: failed: {status.get('errorMessage') or 'no reason given'}")
        return False
    else:
        show(f"  {platform}: still {state or 'unknown'} after a minute. Check it in "
             f"Blotato with submission ID {sub_id} before posting again.")
    return True
