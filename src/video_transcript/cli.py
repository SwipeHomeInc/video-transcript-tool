"""Command-line entry point: `video-transcript <url>`."""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .formats import FORMATTERS
from .transcriber import LOW_LANGUAGE_CONFIDENCE


def parse_formats(value: str) -> list[str]:
    formats = [f.strip().lower() for f in value.split(",") if f.strip()]
    unknown = [f for f in formats if f not in FORMATTERS]
    if unknown or not formats:
        raise argparse.ArgumentTypeError(
            f"unknown format(s): {', '.join(unknown) or '(none)'}; "
            f"choose from {', '.join(FORMATTERS)}"
        )
    return formats


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="video-transcript",
        description="Word-for-word transcript of any video URL (X, YouTube, Vimeo, ...).",
        epilog="To draft social posts from a transcript and schedule them in Blotato: "
               "video-transcript post <transcript> (see video-transcript post --help).",
    )
    p.add_argument("url", help="video URL (anything yt-dlp can download)")
    p.add_argument("-o", "--output-dir", type=Path, default=Path("out"),
                   help="where transcripts and cached audio go (default: out)")
    p.add_argument("-m", "--model", default="small",
                   help="Whisper model: tiny, base, small, medium, large-v3, turbo "
                        "(default: small)")
    p.add_argument("-f", "--format", type=parse_formats, default=["txt", "srt"],
                   dest="formats", metavar="FORMATS",
                   help="comma-separated: txt,srt,vtt (default: txt,srt)")
    p.add_argument("-l", "--language", default=None,
                   help="spoken language code, e.g. en (default: auto-detect)")
    p.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"],
                   help="where to run Whisper (default: auto)")
    p.add_argument("-b", "--batch-size", type=int, default=1, metavar="N",
                   help="speech chunks to transcribe at once. 8 is about 2x faster but can "
                        "occasionally skip a phrase (default: 1, the careful mode)")
    p.add_argument("--fast", dest="batch_size", action="store_const", const=8,
                   help="shortcut for --batch-size 8")
    p.add_argument("--force", action="store_true",
                   help="transcribe again even if transcripts for this video already exist")
    p.add_argument("-q", "--quiet", action="store_true",
                   help="don't print the transcript as it's produced")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="show yt-dlp's full download log")
    p.add_argument("--cookies-from-browser", metavar="BROWSER",
                   help="use your logged-in session from this browser (chrome, firefox, "
                        "safari, edge, ...) for videos that need an account")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def language_warning(
    language_arg: Optional[str], language: str, prob: float,
) -> Optional[str]:
    """A warning when the language was auto-detected with low confidence."""
    if language_arg is not None or prob >= LOW_LANGUAGE_CONFIDENCE:
        return None
    return (f"Not sure the language is {language}. If the transcript looks wrong, "
            "rerun with -l and the spoken language's code, e.g. -l en")


def _use_color() -> bool:
    # https://no-color.org
    return sys.stderr.isatty() and not os.environ.get("NO_COLOR")


def _style(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


class _Progress:
    """One-line download progress on stderr (redrawn in place on a terminal)."""

    WIDTH = 24

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.tty = sys.stderr.isatty()
        self.shown = False

    def __call__(self, done: int, total: Optional[int]) -> None:
        if not self.enabled or not self.tty:
            return
        if total:
            frac = min(done / total, 1.0)
            filled = int(frac * self.WIDTH)
            bar = (_style("\u2588" * filled, "36", _use_color())
                   + _style("\u2591" * (self.WIDTH - filled), "2", _use_color()))
            line = f"  {bar} {frac:4.0%}  {_fmt_bytes(done)}"
        else:
            line = f"  {_fmt_bytes(done)}"
        sys.stderr.write("\r" + line + "\033[K")
        sys.stderr.flush()
        self.shown = True

    def finish(self) -> None:
        if self.shown:
            sys.stderr.write("\n")
            sys.stderr.flush()


def find_duplicate(args: argparse.Namespace, info: dict, stem: str, detail):
    """An earlier transcript in the output folder that is likely this video.

    Check 1 compares length and caption from the metadata. Only when that
    leaves a same-length video undecided does check 2 transcribe the first
    minute and a half and compare openings. Returns a duplicates.Match or None.
    """
    from . import duplicates as dup
    from .download import download_opening
    from .transcriber import transcribe_opening

    # The check is a shortcut, never a reason to fail: any error in it (an
    # index we can't read, a download hiccup, the check's model failing to
    # download) just means a normal run.
    try:
        videos = dup.load_index(args.output_dir)
        match, candidates = dup.check_metadata(info, stem, videos)
    except Exception as e:
        detail(f"Couldn't read the transcript index, so skipping the duplicate check ({e})")
        return None
    if match or not candidates:
        return match

    started = time.monotonic()
    detail(f"Same length as {len(candidates)} earlier transcript(s); "
           "checking the opening")
    cached = args.output_dir / f"{stem}.m4a"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            clip = cached if cached.exists() else download_opening(
                info, Path(tmp), dup.CLIP_SECONDS, verbose=args.verbose,
                cookies_from_browser=args.cookies_from_browser,
            )
            text = transcribe_opening(
                clip, dup.CLIP_SECONDS, model_size=dup.OPENING_MODEL,
                language=args.language, device=args.device,
            )
        match = dup.check_opening(text, info.get("duration"), candidates, videos)
    except Exception as e:
        detail(f"Couldn't check the opening, so transcribing anyway ({e})")
        return None
    detail(f"Opening checked in {_fmt_duration(time.monotonic() - started)}"
           + ("" if match else ": no match"))
    return match


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["post"]:
        from .post import main as post_main
        return post_main(argv[1:])
    args = build_parser().parse_args(argv)
    # Never crash on a transcript character the console encoding can't show
    # (e.g. Windows cp1252 when output is redirected).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    from .download import DownloadFailed, download_audio, resolve_video
    from .duplicates import record
    from .transcriber import transcribe

    color = _use_color()

    def status(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    def step(msg: str) -> None:
        status(_style("\u25b8 ", "1;36", color) + _style(msg, "1", color))

    def detail(msg: str) -> None:
        status(_style(f"  {msg}", "2", color))

    def fail(e: Exception) -> int:
        status(_style("\u2717 ", "1;31", color) + str(e))
        return 1

    started = time.monotonic()
    step("Fetching audio")
    try:
        info, stem = resolve_video(
            args.url, verbose=args.verbose, cookies_from_browser=args.cookies_from_browser,
        )
    except DownloadFailed as e:
        return fail(e)

    # A quick metadata lookup tells us which files this link maps to, so a
    # repeat link costs a second instead of a download plus transcription.
    outputs = [args.output_dir / f"{stem}.{fmt}" for fmt in args.formats]
    if not args.force and all(p.exists() for p in outputs):
        status(_style("\u2713 ", "1;32", color)
               + _style("Already transcribed", "1", color)
               + _style(" (use --force to redo)", "2", color))
        for path in outputs:
            detail(str(path))
        return 0

    if not args.force:
        match = find_duplicate(args, info, stem, detail)
        if match:
            entry = match.entry
            when = f" on {entry['transcribed_at']}" if entry.get("transcribed_at") else ""
            status(_style("! ", "1;33", color)
                   + _style("Likely already transcribed", "1", color)
                   + f" as {match.transcript_path(args.output_dir).name}{when}")
            detail(match.reason)
            detail(str(match.transcript_path(args.output_dir)))
            if entry.get("url"):
                detail(f"from {entry['url']}")
            detail("If this is a different video, rerun with --force to transcribe it anyway.")
            return 0

    progress = _Progress(enabled=not args.verbose)
    try:
        audio_path = download_audio(
            info, stem, args.output_dir, verbose=args.verbose, on_progress=progress,
            cookies_from_browser=args.cookies_from_browser,
        )
    except DownloadFailed as e:
        progress.finish()
        return fail(e)
    progress.finish()
    title = info.get("title")
    # Direct file links have no real title, just the filename (== the ID).
    if title and title != info.get("id"):
        detail(f'"{title}"')

    step(f"Transcribing with Whisper ({args.model})")
    segments_iter, language, prob, audio_seconds = transcribe(
        audio_path, model_size=args.model, language=args.language, device=args.device,
        batch_size=args.batch_size,
    )
    detail(f"{_fmt_duration(audio_seconds)} of audio \u00b7 language: {language} "
           f"({prob:.0%} sure)")
    warning = language_warning(args.language, language, prob)
    if warning:
        status(_style("! ", "1;33", color) + warning)
    status("")

    segments = []
    for seg in segments_iter:
        segments.append(seg)
        if not args.quiet:
            print(seg.text, flush=True)

    for fmt, path in zip(args.formats, outputs):
        path.write_text(FORMATTERS[fmt](segments), encoding="utf-8")
    transcript = outputs[args.formats.index("txt")] if "txt" in args.formats else outputs[0]
    try:
        record(args.output_dir, stem, info, args.url, audio_seconds, segments,
               transcript.name)
    except OSError as e:
        status(_style("! ", "1;33", color)
               + f"Transcripts saved, but the duplicate index wasn't updated ({e})")

    status("")
    status(_style("\u2713 ", "1;32", color)
           + _style(f"Done in {_fmt_duration(time.monotonic() - started)}", "1", color))
    for path in outputs:
        detail(str(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
