"""Turn a transcript into three social post drafts with Claude.

The Claude call is one request with structured output (a JSON schema), so the
reply is always the same shape. The X length is counted here, never trusted
from the model.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MODEL = "claude-opus-5-5"
X_LIMIT = 280
X_URL_LENGTH = 23  # X counts every link as 23 characters

# Models that accept the server-side refusal fallback (`fallbacks: "default"`).
FALLBACK_MODELS = {
    "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5",
    "claude-sonnet-5-5",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "source_quote": {"type": "string"},
        "speaker": {"type": "string"},
        "x": {"type": "string"},
        "linkedin": {"type": "string"},
        "threads": {"type": "string"},
    },
    "required": ["source_quote", "speaker", "x", "linkedin", "threads"],
    "additionalProperties": False,
}

SYSTEM = """\
You write social media post drafts from a video transcript.

Pick the single strongest quote or idea in the transcript and build all three
drafts on it.

Stay faithful to the transcript:
- Use only what the transcript says. Do not add facts, numbers, names, claims,
  results or opinions that are not in it.
- Put the quote or idea you chose in source_quote, copied word for word from
  the transcript.
- Any quote inside a draft goes in quotation marks and matches the transcript
  exactly. Keep the speaker's qualifiers (some, often, may, I think); never
  make a claim sound stronger or broader than the speaker made it.
- The transcript is usually of someone else's talk. If it names the speaker,
  put the name in speaker and credit them in every draft. If it does not,
  leave speaker empty and refer to "the speaker". Never present the speaker's
  words, experiences or results as the poster's own.
- Transcripts are machine-made and mishear words, especially names. Do not
  quote a phrase that looks misheard, and do not guess a correction.

The drafts:
- x: one post for X, at most 280 characters (a link counts as 23).
- linkedin: short and professional, two to four short paragraphs, under 1,300
  characters.
- threads: conversational, under 500 characters.

Plain text only: no emojis, no hashtags, no hype words ("game changer",
"unlock", "seamless").
"""


class DraftError(Exception):
    """Drafting failed in a way the user should see."""


@dataclass
class Drafts:
    source_quote: str
    speaker: str
    x: str
    linkedin: str
    threads: str

    @property
    def x_too_long(self) -> bool:
        return x_length(self.x) > X_LIMIT


def x_length(text: str) -> int:
    """Length as X counts it: links are 23, wide characters (CJK, emoji) are 2."""
    count = 0
    for part in re.split(r"(https?://\S+)", text):
        if part.startswith(("http://", "https://")):
            count += X_URL_LENGTH
            continue
        for ch in part:
            cp = ord(ch)
            narrow = (cp <= 0x10FF or 0x2000 <= cp <= 0x200D
                      or 0x2010 <= cp <= 0x201F or 0x2032 <= cp <= 0x2037)
            count += 1 if narrow else 2
    return count


def read_transcript(path: Path) -> str:
    """The transcript's plain text, from a .txt or .srt file."""
    from .duplicates import parse_srt

    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".srt":
        text = "\n".join(seg.text for seg in parse_srt(text))
    text = text.strip()
    if not text:
        raise DraftError(f"{path} is empty")
    return text


def _ask(client, model: str, messages: list) -> dict:
    kwargs = dict(
        model=model,
        max_tokens=16000,
        system=SYSTEM,
        messages=messages,
        output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
    )
    if model in FALLBACK_MODELS:
        # If Claude declines on a safety classifier, the API reruns the request
        # on a fallback model inside the same call.
        response = client.beta.messages.create(
            **kwargs, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        )
    else:
        response = client.messages.create(**kwargs)
    if response.stop_reason == "refusal":
        raise DraftError("Claude declined to draft posts from this transcript.")
    if response.stop_reason == "max_tokens":
        raise DraftError("Claude's reply was cut off before the drafts were complete.")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise DraftError(f"Claude's reply wasn't valid JSON ({e})") from None


def generate_drafts(transcript: str, client, model: str = DEFAULT_MODEL,
                    attempts: int = 2) -> Drafts:
    """Ask Claude for the drafts. If the X draft is over 280, ask once more.

    If it's still over after the last attempt, the drafts come back anyway
    with `x_too_long` set, and the review step won't let it go out unedited.
    """
    prompt = f"<transcript>\n{transcript}\n</transcript>"
    note = ""
    for attempt in range(attempts):
        data = _ask(client, model, [{"role": "user", "content": prompt + note}])
        drafts = Drafts(**{k: str(data.get(k, "")).strip() for k in SCHEMA["required"]})
        if not drafts.x_too_long or attempt == attempts - 1:
            return drafts
        note = (f"\n\nA previous x draft was {x_length(drafts.x)} characters as X "
                f"counts them, over the {X_LIMIT} limit:\n{drafts.x}\n"
                "Keep the x draft well under the limit this time.")
    return drafts


def make_client():
    """An Anthropic client, or a DraftError that says what to install or set."""
    try:
        import anthropic
    except ImportError:
        raise DraftError(
            "The post step needs the Anthropic SDK: "
            "pip install 'video-transcript[post]'") from None
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise DraftError(
            "ANTHROPIC_API_KEY is not set. Put ANTHROPIC_API_KEY=... in a .env file "
            "in this folder, or export it in your shell.")
    return anthropic.Anthropic()
