import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from video_transcript import blotato, post
from video_transcript.drafts import DraftError, generate_drafts, read_transcript, x_length

NOW = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)


class FakeClaude:
    """Returns canned JSON replies in order and records each request."""

    def __init__(self, *replies, stop_reason="end_turn"):
        self.replies = list(replies)
        self.requests = []
        self.stop_reason = stop_reason
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        text = json.dumps(self.replies.pop(0))
        return SimpleNamespace(stop_reason=self.stop_reason,
                               content=[SimpleNamespace(type="text", text=text)])


def reply(x="Short and true.", **extra):
    return {"source_quote": "we need to find the right people", "speaker": "Adam Salman",
            "x": x, "linkedin": "LinkedIn draft.", "threads": "Threads draft.", **extra}


# --- drafts -----------------------------------------------------------------

def test_generate_drafts_parses_structured_reply():
    claude = FakeClaude(reply())
    d = generate_drafts("transcript text", claude, model="claude-opus-5-5")
    assert (d.x, d.linkedin, d.threads) == ("Short and true.", "LinkedIn draft.",
                                             "Threads draft.")
    assert d.speaker == "Adam Salman" and not d.x_too_long
    req = claude.requests[0]
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert "transcript text" in req["messages"][0]["content"]
    assert "Never present the speaker's" in req["system"]


def test_generate_drafts_retries_once_when_x_is_too_long():
    claude = FakeClaude(reply(x="a" * 300), reply(x="a" * 200))
    d = generate_drafts("t", claude)
    assert len(claude.requests) == 2 and d.x == "a" * 200
    assert "300 characters" in claude.requests[1]["messages"][0]["content"]


def test_generate_drafts_flags_x_still_too_long():
    claude = FakeClaude(reply(x="a" * 300), reply(x="b" * 281))
    d = generate_drafts("t", claude)
    assert d.x_too_long


def test_generate_drafts_refusal_is_an_error():
    with pytest.raises(DraftError, match="declined"):
        generate_drafts("t", FakeClaude(reply(), stop_reason="refusal"))


def test_x_length_counts_links_and_wide_characters():
    assert x_length("hello") == 5
    assert x_length("see https://example.com/a/very/long/path/indeed") == 4 + 23
    assert x_length("你好") == 4  # CJK counts double


def test_read_transcript_strips_srt_timing(tmp_path):
    srt = tmp_path / "a.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello there\n\n"
                   "2\n00:00:02,000 --> 00:00:04,000\nGeneral\n\n", encoding="utf-8")
    assert read_transcript(srt) == "Hello there\nGeneral"


# --- payload and schedule ---------------------------------------------------

@pytest.mark.parametrize("platform", ["twitter", "linkedin", "threads"])
def test_payload_matches_documented_schema(platform):
    body = blotato.build_post_payload(platform, "98432", "Hi", NOW + timedelta(hours=1),
                                      now=NOW)
    assert body == {
        "post": {
            "accountId": "98432",
            "content": {"text": "Hi", "mediaUrls": [], "platform": platform},
            "target": {"targetType": platform},
        },
        "scheduledTime": "2026-12-04T18:00:00Z",
    }


def test_payload_refuses_less_than_an_hour_out():
    with pytest.raises(blotato.BlotatoError, match="less than an hour"):
        blotato.build_post_payload("twitter", "1", "Hi", NOW + timedelta(minutes=59),
                                   now=NOW)
    # Sub-second parts are cut when formatted, so the check runs on the string.
    with pytest.raises(blotato.BlotatoError, match="less than an hour"):
        blotato.build_post_payload("twitter", "1", "Hi",
                                   NOW + timedelta(hours=1, microseconds=500_000),
                                   now=NOW + timedelta(microseconds=900_000))


def test_default_schedule_lands_safely_past_the_hour():
    late = NOW + timedelta(seconds=59, microseconds=999_999)
    when = blotato.schedule_time(late)
    assert when == NOW + timedelta(hours=1, minutes=2) and when.second == 0
    sent = blotato.build_post_payload("twitter", "1", "Hi", when, now=late)["scheduledTime"]
    lead = datetime.fromisoformat(sent.replace("Z", "+00:00")) - late
    assert lead > timedelta(hours=1, minutes=1)  # room for a 60 s 429 wait


def test_schedule_time_rules():
    assert blotato.schedule_time(NOW, delay_minutes=90) == NOW + timedelta(minutes=92)
    at = NOW + timedelta(hours=3, seconds=5)
    assert blotato.schedule_time(NOW, at=at) == at
    with pytest.raises(blotato.BlotatoError, match="at least 1 hour"):
        blotato.schedule_time(NOW, delay_minutes=30)
    with pytest.raises(blotato.BlotatoError):
        blotato.schedule_time(NOW, at=NOW + timedelta(minutes=10))


# --- accounts and errors ----------------------------------------------------

ACCOUNTS = [{"id": "1", "platform": "twitter", "username": "a"},
            {"id": "2", "platform": "linkedin", "username": "b"},
            {"id": "3", "platform": "linkedin", "username": "c"}]


def test_pick_account():
    assert blotato.pick_account("twitter", ACCOUNTS) == "1"
    assert blotato.pick_account("linkedin", ACCOUNTS, "3") == "3"
    assert blotato.pick_account("linkedin", ACCOUNTS, choose=lambda p, m: m[1]["id"]) == "3"
    with pytest.raises(blotato.BlotatoError, match="not one of your Blotato twitter"):
        blotato.pick_account("twitter", ACCOUNTS, "2")
    with pytest.raises(blotato.BlotatoError, match="no threads account"):
        blotato.pick_account("threads", ACCOUNTS)


def _http_error(code, headers=None, body=b"{}"):
    return urllib.error.HTTPError("u", code, "x", headers or {}, io.BytesIO(body))


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_429_waits_for_retry_after_then_retries_once():
    calls, slept = [], []

    def urlopen(req, timeout):
        calls.append(req)
        if len(calls) == 1:
            raise _http_error(429, {"Retry-After": "2"})
        return FakeResponse(b'{"postSubmissionId": "s1", "scheduledTime": "x"}')

    client = blotato.Client("key", urlopen=urlopen, sleep=slept.append,
                            now=lambda: NOW)
    body = blotato.build_post_payload("twitter", "1", "Hi", NOW + timedelta(hours=2), now=NOW)
    assert client.create_post(body)["postSubmissionId"] == "s1"
    assert slept == [2.0] and len(calls) == 2
    assert calls[0].get_header("Blotato-api-key") == "key"
    assert json.loads(calls[0].data)["scheduledTime"] == "2026-12-04T19:00:00Z"


def test_429_without_retry_after_and_401_explain_themselves():
    client = blotato.Client("k", urlopen=lambda r, timeout: (_ for _ in ()).throw(
        _http_error(429)), sleep=lambda s: None)
    with pytest.raises(blotato.BlotatoError, match="rate limit"):
        client.list_accounts()
    client = blotato.Client("k", urlopen=lambda r, timeout: (_ for _ in ()).throw(
        _http_error(401)))
    with pytest.raises(blotato.BlotatoError, match="rejected the API key"):
        client.list_accounts()


def test_create_post_refuses_payload_without_schedule():
    with pytest.raises(blotato.BlotatoError, match="scheduledTime"):
        blotato.Client("k").create_post({"post": {}})


def no_network(req, timeout):
    raise AssertionError("must not reach the network")


def test_create_post_refuses_a_time_under_the_hour_before_any_request():
    body = blotato.build_post_payload("twitter", "1", "Hi", NOW + timedelta(hours=1, minutes=5),
                                      now=NOW)
    later = blotato.Client("k", urlopen=no_network, now=lambda: NOW + timedelta(minutes=6))
    with pytest.raises(blotato.BlotatoError, match="less than an hour away"):
        later.create_post(body)
    past = dict(body, scheduledTime="2026-12-04T16:00:00Z")
    with pytest.raises(blotato.BlotatoError, match="less than an hour away"):
        blotato.Client("k", urlopen=no_network, now=lambda: NOW).create_post(past)


def test_429_retry_is_refused_if_the_wait_brings_it_under_the_hour():
    clock, calls = [NOW], []

    def urlopen(req, timeout):
        calls.append(req)
        raise _http_error(429, {"Retry-After": "60"})

    client = blotato.Client("k", urlopen=urlopen, now=lambda: clock[0],
                            sleep=lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)))
    body = blotato.build_post_payload("twitter", "1", "Hi", NOW + timedelta(hours=1, seconds=30),
                                      now=NOW)
    with pytest.raises(blotato.BlotatoError, match="less than an hour away"):
        client.create_post(body)
    assert len(calls) == 1


def test_default_time_survives_a_60_second_429_wait():
    clock, calls = [NOW], []

    def urlopen(req, timeout):
        calls.append(req)
        if len(calls) == 1:
            raise _http_error(429, {"Retry-After": "60"})
        return FakeResponse(b'{"postSubmissionId": "s1"}')

    client = blotato.Client("k", urlopen=urlopen, now=lambda: clock[0],
                            sleep=lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)))
    body = blotato.build_post_payload("twitter", "1", "Hi", blotato.schedule_time(NOW), now=NOW)
    assert client.create_post(body)["postSubmissionId"] == "s1" and len(calls) == 2


@pytest.mark.parametrize("failure", [
    lambda: _http_error(502),
    lambda: urllib.error.URLError("timed out"),
    lambda: TimeoutError("read timed out"),
])
def test_unknown_outcome_of_a_create_is_uncertain(failure):
    def urlopen(req, timeout):
        raise failure()

    body = blotato.build_post_payload("twitter", "1", "Hi", NOW + timedelta(hours=2), now=NOW)
    with pytest.raises(blotato.UncertainSend):
        blotato.Client("k", urlopen=urlopen, now=lambda: NOW).create_post(body)


def test_non_json_reply_is_an_error_not_a_traceback():
    client = blotato.Client("k", urlopen=lambda r, timeout: FakeResponse(b"<html>oops"))
    with pytest.raises(blotato.BlotatoError, match="wasn't JSON"):
        client.list_accounts()


# --- the command ------------------------------------------------------------

def test_dry_run_prints_payloads_without_blotato(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    transcript = tmp_path / "t.txt"
    transcript.write_text("We need to find the right people.\n", encoding="utf-8")
    answers = iter(["a", "s", "a"])

    def no_blotato(key):
        raise AssertionError("dry run must not create a Blotato client")

    code = post.main([str(transcript), "--dry-run", "--account", "x=98432",
                      "--env-file", str(tmp_path / "none")],
                     ask=lambda prompt: next(answers),
                     make_claude=lambda: FakeClaude(reply()), make_blotato=no_blotato)
    assert code == 0
    out, bodies, pos = capsys.readouterr().out.strip(), [], 0
    while pos < len(out):
        body, pos = json.JSONDecoder().raw_decode(out, pos)
        bodies.append(body)
        pos = len(out) - len(out[pos:].lstrip())
    assert [b["post"]["target"]["targetType"] for b in bodies] == ["twitter", "threads"]
    assert bodies[0]["post"]["accountId"] == "98432"
    assert bodies[1]["post"]["accountId"] == "<threads-account-id>"


def test_missing_blotato_key_stops_before_claude(tmp_path, monkeypatch):
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    transcript = tmp_path / "t.txt"
    transcript.write_text("text", encoding="utf-8")

    def no_claude():
        raise AssertionError("should stop before calling Claude")

    assert post.main([str(transcript), "--env-file", str(tmp_path / "none")],
                     make_claude=no_claude) == 1


def test_load_env_does_not_override(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# c\nVT_TEST_A='one'\nexport VT_TEST_B=two\n", encoding="utf-8")
    monkeypatch.setenv("VT_TEST_A", "kept")
    monkeypatch.delenv("VT_TEST_B", raising=False)
    post.load_env(env)
    import os
    assert os.environ["VT_TEST_A"] == "kept" and os.environ["VT_TEST_B"] == "two"


def test_post_subcommand_leaves_url_parsing_alone():
    from video_transcript.cli import build_parser
    assert build_parser().parse_args(["https://x.com/a/status/1"]).url.startswith("https")
    with pytest.raises(SystemExit):
        post.main(["--help"])


class FakeBlotato:
    """Accepts the first create, then the network drops on the second."""

    def __init__(self, key):
        self.creates = 0

    def list_accounts(self):
        return [{"id": "1", "platform": "twitter"}, {"id": "2", "platform": "linkedin"},
                {"id": "3", "platform": "threads"}]

    def create_post(self, payload):
        self.creates += 1
        if self.creates == 2:
            raise blotato.UncertainSend("Couldn't reach Blotato (timed out)")
        return {"postSubmissionId": "s1", "scheduledTime": payload["scheduledTime"]}

    def wait_for_status(self, sub_id):
        return {"status": "scheduled", "scheduledTime": "t"}


def test_network_drop_after_a_create_says_what_went_through(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("BLOTATO_API_KEY", "k")
    transcript = tmp_path / "t.txt"
    transcript.write_text("text", encoding="utf-8")
    answers = iter(["a", "a", "a"])
    code = post.main([str(transcript), "--env-file", str(tmp_path / "none")],
                     ask=lambda prompt: next(answers),
                     make_claude=lambda: FakeClaude(reply()), make_blotato=FakeBlotato)
    err = capsys.readouterr().err
    assert code == 1
    assert "linkedin: Couldn't reach Blotato" in err
    assert "Already submitted: twitter." in err
    assert "https://my.blotato.com/posts" in err and "posted twice" in err


def test_dry_run_stdout_is_only_json(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("a\ns\na\n"))
    transcript = tmp_path / "t.txt"
    transcript.write_text("text", encoding="utf-8")
    code = post.main([str(transcript), "--dry-run", "--env-file", str(tmp_path / "none")],
                     make_claude=lambda: FakeClaude(reply()))
    assert code == 0
    out = capsys.readouterr().out
    first, end = json.JSONDecoder().raw_decode(out)
    assert first["post"]["content"]["platform"] == "twitter"
    assert "approve" not in out
