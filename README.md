# video-transcript

Word-for-word transcripts from any video URL: X, YouTube, Vimeo, and anything
else [yt-dlp](https://github.com/yt-dlp/yt-dlp) can download.

X has no transcript button. This downloads the video's audio and transcribes
it on your own machine with Whisper
([faster-whisper](https://github.com/SYSTRAN/faster-whisper)). You don't need
an API key or a subscription, and nothing gets uploaded.

<p align="center">
  <img src="docs/demo.gif" width="860"
       alt="Terminal demo: video-transcript turns a 58-second NASA clip into a transcript plus .txt and .srt files in 16 seconds">
</p>
<p align="center"><sub>A real, unedited run on a 4-core machine with no GPU (long waits trimmed to
1.4s). The clip is NASA's public-domain
<a href="https://images.nasa.gov/details/jsc2026m000070-Artemis_II_Receive_Special_Message_from_Apollo_16_Astronaut_Charlie_Duke">message from Apollo 16 astronaut Charlie Duke to the Artemis II crew</a>.</sub></p>

## Install

Needs Python 3.10+ and [ffmpeg](https://ffmpeg.org/download.html) on your PATH
(`brew install ffmpeg`, `sudo apt install ffmpeg`, or `winget install ffmpeg`).

```bash
pipx install git+https://github.com/SwipeHomeInc/video-transcript-tool
```

Or from a clone:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
```

## Usage

```bash
video-transcript "https://x.com/poteto/status/2102050467505430555"
```

The transcript prints as it's produced. When it's done, `out/` contains:

- `twitter-<video id>.txt`: plain text
- `twitter-<video id>.srt`: timestamped subtitles
- `twitter-<video id>.m4a`: the audio, kept so a re-run (say, with a bigger
  model) skips the download

Files are named after the video's ID, so you can transcribe many videos into
the same folder. On X the video ID is not the same as the post ID in the URL.

Running the same link again is instant: the tool looks up the video's ID
(about a second, no download), sees the transcripts are already there, and
prints `✓ Already transcribed` with their paths. Add `--force` to transcribe
it again, for example with a bigger `--model`.

### Re-uploads of a video you already have

The same video posted by another account gets a new ID, so the check above
misses it. Before downloading, the tool also compares the link with what's
already in the output folder:

1. **Length and caption** (from the metadata lookup, no download). Same
   length within 3% or 30 seconds, whichever is larger, plus a caption that's
   at least 80% similar, counts as a match. On X the caption is the post's
   text; elsewhere it's the title, since channels reuse the same description
   on every video. Captions under 5 words and 30 characters never decide.
2. **The opening.** If a transcript of about the same length exists but the
   caption doesn't settle it (old transcripts have none), the tool downloads
   just the first 90 seconds, transcribes them with the `base` model, and
   compares them with the first two minutes of that transcript. On a 4-core
   CPU this takes about 15 seconds. The first time, it also downloads the
   `base` model (about 140 MB). Videos with no same-length transcript skip
   this step.

On a match it stops and prints `! Likely already transcribed as <file>`, with
the date and why it matched. Add `--force` to transcribe it anyway. A
download error during the check never stops the run; it just transcribes.

The details live in `.index.json` in the output folder: for each transcript,
the URL, site, video ID, caption, length, opening text and date. It's updated
after every run (including `--force` runs). The first time it's needed, it's
built from the `.srt` files already in the folder, with the length taken
from the cached audio if it's still there. Delete it and it's rebuilt the
same way, without the URLs and captions.

### Options

| Flag | Default | What it does |
|---|---|---|
| `-o, --output-dir` | `out` | Where files go |
| `-m, --model` | `small` | `tiny`, `base`, `small`, `medium`, `large-v3`, `turbo`. Bigger models are more accurate but slower. |
| `-f, --format` | `txt,srt` | Any of `txt,srt,vtt` |
| `-l, --language` | auto | Spoken language code, e.g. `en`. Set it if auto-detect guesses wrong. |
| `--device` | `auto` | `cpu` or `cuda`. `auto` uses an NVIDIA GPU if there is one. |
| `-q, --quiet` | off | Don't print the transcript while it runs |
| `--fast` | off | About 2× faster, but can occasionally skip a phrase. Same as `-b 8`. |
| `-b, --batch-size` | `1` | Speech chunks to transcribe at once (`--fast` uses 8) |
| `--force` | off | Transcribe again even if this video's transcripts already exist, or it looks like a re-upload of one |
| `-v, --verbose` | off | Show yt-dlp's full download log (useful when a download fails) |
| `--cookies-from-browser` | off | Use your logged-in session from `chrome`, `firefox`, `safari`, `edge`, ... for videos that need an account |

Colors turn off automatically when output isn't a terminal, or when
[`NO_COLOR`](https://no-color.org) is set.

`python -m video_transcript ...` works too.

## Turn a transcript into social posts

`video-transcript post` reads a transcript, asks Claude for three drafts built
on its strongest quote or idea (X, LinkedIn, Threads), lets you approve, edit
or skip each one, and schedules the approved ones in
[Blotato](https://blotato.com). This sends the transcript to Anthropic's API,
so unlike transcribing, it isn't local.

Setup:

```bash
pip install 'video-transcript[post] @ git+https://github.com/SwipeHomeInc/video-transcript-tool'
cp .env.example .env   # then fill in ANTHROPIC_API_KEY and BLOTATO_API_KEY
```

Keys are read from `.env` in the current folder, or from your shell's
environment (which wins). `.env` is gitignored. `ANTHROPIC_MODEL` picks the
Claude model (default `claude-opus-5-5`).

Run it:

```bash
video-transcript post out/twitter-2128292125091520512.txt
```

The drafts stick to what the transcript says and credit the speaker when the
transcript names them. The X draft's length is counted the way X counts it
(links are 23); if it's over 280 you have to edit or skip it. Read every
draft before approving: machine transcripts mishear names.

**The one-hour rule.** Every post is scheduled at least an hour out, never
published on the spot, so you have time to change your mind in Blotato. The
default is a minute or two past the hour from when each post is sent;
`--delay 120` (minutes) or `--at 2026-12-05T09:30` (local time, or add `Z`
or an offset) sets a later time. The hour is checked again right before
every request to Blotato, and a post whose time has come within the hour is
not sent.

**Dry run.** `--dry-run` prints the exact JSON each post would send to
Blotato's `POST /v2/posts` and makes no Blotato calls at all (Claude still
writes the drafts). Account IDs show as placeholders unless you pass them.

| Flag | What it does |
|---|---|
| `--delay MINUTES` | Publish about this many minutes after sending (default and minimum 60) |
| `--at TIME` | Publish at this time instead |
| `--account x=ID` | The Blotato account to post to, per platform (`x`, `linkedin`, `threads`). Without it, the tool uses your one connected account on that platform, or asks which one if you have several. |
| `--dry-run` | Print the request bodies; send nothing |
| `--env-file PATH` | Read keys from another file |

After sending, it checks each post's status and prints when it's scheduled
for, or Blotato's error if it failed. If a status doesn't settle within about
a minute, it prints the submission ID so you can look it up in Blotato before
trying again. If the connection drops while a post is being sent, it stops,
says which posts already went through, and asks you to check
[your posts in Blotato](https://my.blotato.com/posts) before running it
again, so you can see what went through before posting again.

## Use it from Claude Code

This repo is also a [Claude Code plugin](https://code.claude.com/docs/en/plugins).
Install it once and you can paste a video link into Claude Code and say
"transcribe this". Claude installs the tool if needed, runs it, and gives you
a summary, quotes or answers about the video.

In a Claude Code session (2.1.275 or later):

```
/plugin install video-transcript --marketplace SwipeHomeInc/video-transcript-tool
```

On older versions, add the marketplace first:

```
/plugin marketplace add SwipeHomeInc/video-transcript-tool
/plugin install video-transcript@video-transcript-tool
```

Then just ask, or call the skill directly:

```
/video-transcript:transcribe https://x.com/…/status/…
```

The command-line tool still does the work on your machine, so the
requirements above (Python and ffmpeg) apply. The plugin is in
[`plugins/video-transcript`](plugins/video-transcript).

## Speed

Measured on one machine: a 4-core cloud container with no GPU, default
settings (`small`, careful mode, batch size 1), real X videos:

| Audio length | Time to transcribe | Speed |
|---|---|---|
| 11:52 | 5:39 | about 2.1× realtime |
| 1:11:24 | 30:42 | about 2.3× |
| 2:07:30 | 40:32 | about 3.1× |
| 3:46:21 | 1:29:32 | about 2.5× |

So on that kind of machine, expect roughly a third to half the video's
length. Whisper is much faster on a GPU. Rough estimates for a 38-minute
talk with `small` on other machines (not from these measurements):

| Machine | Time |
|---|---|
| Modern 8-core laptop | 3–6 min |
| NVIDIA GPU | 1–2 min |

Two ways to go faster, each with a cost:

- `--fast` transcribes several chunks at once. On a 4-core CPU with `small`
  it ran 5.6× realtime vs 2.9× (3-minute sample: 32s instead of 62s). In
  that test it also dropped a couple of phrases the default mode caught,
  so it's off by default.
- `--model base` is about 2–3× faster than `small` but mishears more words.

## Notes

- Whisper sometimes mishears names (it heard "Potato" for "poteto"). Skim the
  output for proper nouns.
- Silence and music are skipped (voice-activity filter), which stops Whisper
  from inventing text during long pauses.
- Some X videos need a logged-in account. Log in to X in your browser, then
  add `--cookies-from-browser chrome` (or your browser's name).
- The link has to point at a post with a video attached. A post that only
  links somewhere, or has just images, gets a "No video found" message.
- yt-dlp's X support breaks now and then when X changes things. If downloads
  that used to work start failing, update with `pipx upgrade video-transcript`
  or `pip install -U yt-dlp`.
- Audio is decoded with ffmpeg rather than PyAV. faster-whisper 1.2.1's
  built-in decoder calls `av.open(..., metadata_errors=...)`, which PyAV 13+
  removed.
- If `NO_PROXY` contains IPv6 entries like `[::1]`, they're removed at startup
  because httpx (used to download Whisper models) can't parse them.
- Respect the rights of whoever made the video and the platform's terms.

## Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
```

To regenerate `docs/demo.gif` from a real run:

```bash
.venv/bin/pip install -e '.[demo]'
.venv/bin/python scripts/record_demo.py rec.json -- <url>
head -n 7 out/*.srt > srt.txt
.venv/bin/python scripts/render_demo.py rec.json "video-transcript <url>" docs/demo.gif \
    --after-cmd "head -n 7 out/*.srt" --after-output srt.txt
```

## License

MIT. See [LICENSE](LICENSE).
