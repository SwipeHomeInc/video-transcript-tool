"""Blotato REST client: request bodies, account lookup, posting, polling.

Built from Blotato's API reference for agents
(https://help.blotato.com/start-with-an-ai-agent/llm). Standard library only.
Every post is scheduled at least an hour out; this module has no way to
publish immediately.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

BASE_URL = "https://backend.blotato.com/v2"
MIN_LEAD = timedelta(hours=1)
# The default time gets this much on top of the hour, so a 429 retry after
# waiting up to a minute still lands past it.
DEFAULT_MARGIN = timedelta(minutes=2)
MAX_RETRY_WAIT = 60  # seconds
PLATFORMS = ("twitter", "linkedin", "threads")
ACCOUNTS_PAGE = "https://my.blotato.com/accounts"
POSTS_PAGE = "https://my.blotato.com/posts"
LOGS_PAGE = "https://my.blotato.com/logs"


class BlotatoError(Exception):
    """A Blotato problem with a message the user can act on."""


class UncertainSend(BlotatoError):
    """A create request whose outcome is unknown: it may have gone through."""


class RateLimited(BlotatoError):
    def __init__(self, message: str, retry_after: Optional[float]) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def schedule_time(now: datetime, delay_minutes: Optional[int] = None,
                  at: Optional[datetime] = None) -> datetime:
    """When to publish, in UTC, to the whole second.

    With `at`, that time. Otherwise now + delay (default 60 minutes), cut to
    the minute, plus DEFAULT_MARGIN. Refuses anything under an hour from now.
    """
    if at is not None:
        when = at if at.tzinfo else at.astimezone()  # no offset means local time
    else:
        delay = timedelta(minutes=60 if delay_minutes is None else delay_minutes)
        if delay < MIN_LEAD:
            raise BlotatoError(f"Posts must be scheduled at least 1 hour out; "
                               f"--delay {delay_minutes} is too soon.")
        when = (now + delay).replace(second=0, microsecond=0) + DEFAULT_MARGIN
    when = when.astimezone(timezone.utc).replace(microsecond=0)
    if when - now < MIN_LEAD:
        raise BlotatoError(
            f"Posts must be scheduled at least 1 hour out; "
            f"{when.astimezone():%Y-%m-%d %H:%M %Z} is too soon.")
    return when


def _format(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_lead(payload: dict, now: datetime) -> None:
    """Refuse a body whose scheduledTime is missing or under an hour from `now`."""
    raw = payload.get("scheduledTime")
    if not raw:
        raise BlotatoError("Refusing to send a post without a scheduledTime.")
    when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if when - now < MIN_LEAD:
        platform = payload.get("post", {}).get("content", {}).get("platform", "this")
        raise BlotatoError(
            f"Not sending the {platform} post: its time ({raw}) is now less than an "
            "hour away. Run again, or pick a later time with --delay or --at.")


def build_post_payload(platform: str, account_id: str, text: str,
                       scheduled: datetime, now: Optional[datetime] = None) -> dict:
    """The POST /v2/posts body for one text-only post.

    Per the docs: `content.platform` and `target.targetType` are the same
    value, `mediaUrls` is `[]` for text-only posts, and `scheduledTime` is a
    sibling of `post` (nested inside `post` it's ignored and the post goes
    out immediately).
    """
    if platform not in PLATFORMS:
        raise BlotatoError(f"Unsupported platform: {platform}")
    if not account_id:
        raise BlotatoError(f"No {platform} account ID")
    if scheduled.tzinfo is None:
        raise BlotatoError("The scheduled time needs a timezone.")
    payload = {
        "post": {
            "accountId": account_id,
            "content": {"text": text, "mediaUrls": [], "platform": platform},
            "target": {"targetType": platform},
        },
        "scheduledTime": _format(scheduled),
    }
    check_lead(payload, now or _utc_now())  # checked on the string that will be sent
    return payload


def pick_account(platform: str, accounts: list, wanted: Optional[str] = None,
                 choose: Optional[Callable[[str, list], str]] = None) -> str:
    """The account ID to post to on `platform`.

    `wanted` (from --account) must be one of the user's accounts on that
    platform. With no `wanted`: one match is used, several go to `choose`.
    """
    matches = [a for a in accounts if a.get("platform") == platform]
    if wanted:
        if any(str(a.get("id")) == wanted for a in matches):
            return wanted
        known = ", ".join(f"{a.get('id')} (@{a.get('username')})" for a in matches)
        raise BlotatoError(
            f"{wanted} is not one of your Blotato {platform} accounts. "
            + (f"Your {platform} accounts: {known}" if known
               else f"You have no {platform} account connected; add one at {ACCOUNTS_PAGE}"))
    if not matches:
        raise BlotatoError(
            f"You have no {platform} account connected in Blotato; add one at {ACCOUNTS_PAGE}")
    if len(matches) == 1:
        return str(matches[0]["id"])
    if choose is None:
        raise BlotatoError(
            f"You have {len(matches)} {platform} accounts; pick one with "
            f"--account {platform}=<id>")
    return choose(platform, matches)


class Client:
    def __init__(self, api_key: str, base_url: str = BASE_URL,
                 urlopen=urllib.request.urlopen, sleep=time.sleep,
                 now: Callable[[], datetime] = _utc_now) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self._urlopen = urlopen
        self._sleep = sleep
        self._now = now

    def _request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        """One HTTP request. A create (POST) whose outcome is unknown raises
        UncertainSend, so the caller never retries it blindly."""
        unknown = UncertainSend if method == "POST" else BlotatoError
        req = urllib.request.Request(
            self.base_url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"blotato-api-key": self.api_key, "Content-Type": "application/json",
                     "Accept": "application/json"},
        )
        try:
            with self._urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace").strip()[:500] or "no details"
            if e.code == 429:
                raise RateLimited("Blotato's rate limit was hit (30 posts a minute). "
                                  "Wait a minute and try again.",
                                  _retry_after(e.headers.get("Retry-After"))) from None
            if e.code == 401:
                raise BlotatoError(
                    "Blotato rejected the API key (401). Copy it again from "
                    "https://my.blotato.com/settings/api, including any trailing '='.") from None
            if e.code == 403:
                raise BlotatoError(
                    f"Blotato refused the request (403): {detail}. "
                    "Check your plan at https://my.blotato.com/settings/billing") from None
            error = unknown if e.code >= 500 else BlotatoError
            raise error(f"Blotato returned {e.code} for {method} {path}: {detail}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise unknown(f"Couldn't reach Blotato ({getattr(e, 'reason', e)})") from None
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise unknown(f"Blotato's reply to {method} {path} wasn't JSON: "
                          f"{raw[:200].decode('utf-8', 'replace')!r}") from None

    def list_accounts(self) -> list:
        return self._request("GET", "/users/me/accounts").get("items", [])

    def create_post(self, payload: dict) -> dict:
        """POST /posts. The hour is re-checked right before every attempt.

        On a 429 it waits for Retry-After (up to a minute) and tries once
        more; a 429 is a refusal, so nothing was created by the first try.
        """
        check_lead(payload, self._now())
        try:
            return self._request("POST", "/posts", payload)
        except RateLimited as e:
            if e.retry_after is None or e.retry_after > MAX_RETRY_WAIT:
                raise
            self._sleep(e.retry_after)
        check_lead(payload, self._now())
        return self._request("POST", "/posts", payload)

    def get_post(self, submission_id: str) -> dict:
        return self._request("GET", f"/posts/{submission_id}")

    def wait_for_status(self, submission_id: str, interval: float = 10,
                        attempts: int = 6) -> dict:
        """Poll until scheduled, published or failed; the last status if never.

        The docs ask for at least 10 seconds between status checks.
        """
        status: dict = {}
        for i in range(attempts):
            if i:
                self._sleep(interval)
            status = self.get_post(submission_id)
            if status.get("status") in ("scheduled", "published", "failed"):
                break
        return status


def _retry_after(value: Optional[str]) -> Optional[float]:
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None
