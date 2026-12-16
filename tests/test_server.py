"""Tests for the harness viewer server, run against a synthetic transcript."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import server

SID = "11111111-2222-3333-4444-555555555555"
TS0 = "2026-12-16T10:00:00.000Z"
TS1 = "2026-12-16T10:00:02.500Z"


def transcript() -> list[dict[str, Any]]:
    """A minimal session: a prompt, one tool call with its result, a reply."""
    return [
        {"type": "ai-title", "aiTitle": "Test session"},
        {
            "type": "user",
            "timestamp": TS0,
            "cwd": "/home/test",
            "version": "9.9.9",
            "message": {"role": "user", "content": "List the files please"},
        },
        {
            "type": "assistant",
            "timestamp": TS0,
            "message": {
                "id": "msg_1",
                "model": "claude-test",
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 200,
                    "output_tokens": 50,
                },
                "content": [
                    {"type": "thinking", "thinking": "I should run ls."},
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "Bash",
                        "input": {"command": "ls -la", "description": "List files"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "timestamp": TS1,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "a.txt\nb.txt"}],
            },
        },
        {
            "type": "assistant",
            "timestamp": TS1,
            "message": {
                "id": "msg_2",
                "model": "claude-test",
                "usage": {"input_tokens": 5, "cache_read_input_tokens": 1300, "output_tokens": 20},
                "content": [{"type": "text", "text": "There are two files."}],
            },
        },
    ]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    proj = tmp_path / "-home-test"
    proj.mkdir()
    lines = [json.dumps(r) for r in transcript()]
    lines.insert(2, "not json, should be skipped")
    (proj / f"{SID}.jsonl").write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(server, "ROOT", tmp_path)
    server._list_cache.clear()
    server._parse_cache.clear()
    return tmp_path


# ---------------------------------------------------------------- helpers


def test_clip() -> None:
    assert server.clip("abc", 10) == "abc"
    out = server.clip("x" * 20, 5)
    assert out.startswith("xxxxx") and "15 more chars" in out


def test_block_text_flattens_and_counts_images() -> None:
    content = [
        {"type": "text", "text": "hello"},
        {"type": "image"},
        {"type": "tool_result", "content": [{"type": "text", "text": "inner"}, {"type": "image"}]},
        "ignored",
    ]
    text, images = server.block_text(content)
    assert text == "hello\n[image]\ninner\n[image]"
    assert images == 2
    assert server.block_text(None) == ("", 0)
    assert server.block_text("plain") == ("plain", 0)


def test_first_line_skips_reminders() -> None:
    assert server.first_line("\n<system-reminder>x\nreal line\n") == "real line"
    assert server.first_line("abcdef", 3) == "abc"


def test_tool_label() -> None:
    assert server.tool_label("Bash", {"command": "ls", "description": "List"}) == "List"
    assert server.tool_label("Read", {"file_path": "/a/b"}) == "/a/b"
    assert server.tool_label("X", {}) == ""


# ---------------------------------------------------------------- sessions


def test_list_sessions(root: Path) -> None:
    sessions = server.list_sessions()
    assert len(sessions) == 1
    s = sessions[0]
    assert s["id"] == SID
    assert s["title"] == "Test session"
    assert s["cwd"] == "/home/test"
    assert s["tools"] == 1
    assert s["start"] == TS0 and s["end"] == TS1


def test_list_sessions_missing_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "ROOT", tmp_path / "nope")
    assert server.list_sessions() == []


@pytest.mark.parametrize("bad", ["", "../etc/passwd", "a/b", "*", "x y"])
def test_find_session_rejects_unsafe_ids(root: Path, bad: str) -> None:
    assert server.find_session(bad) is None


def test_find_session(root: Path) -> None:
    p = server.find_session(SID)
    assert p is not None and p.name == f"{SID}.jsonl"
    assert server.find_session("unknown") is None


def test_parse_session(root: Path) -> None:
    p = server.find_session(SID)
    assert p is not None
    data = server.parse_session(p)

    assert data["meta"]["model"] == "claude-test"
    assert data["meta"]["version"] == "9.9.9"

    kinds = [e["k"] for e in data["events"]]
    assert kinds == ["prompt", "thinking", "tool", "text"]

    tool = data["events"][2]
    assert tool["name"] == "Bash"
    assert tool["label"] == "List files"
    assert tool["result"] == "a.txt\nb.txt"
    assert tool["ms"] == 2500

    stats = data["stats"]
    assert stats["tool_calls"] == 1
    assert stats["requests"] == 2
    assert stats["output_tokens"] == 70
    assert stats["peak_context"] == 1305
    assert stats["by_tool"]["Bash"]["calls"] == 1

    cats = {s["cat"] for s in data["segments"]}
    assert {"User prompts", "Tool calls", "Tool results", "Assistant output"} <= cats

    # second call is served from the cache
    assert server.parse_session(p) is data


# ---------------------------------------------------------------- http


@pytest.fixture
def base_url(root: Path) -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_http_index(base_url: str) -> None:
    code, body = get(base_url + "/")
    assert code == 200 and b"<html" in body.lower()


def test_http_sessions(base_url: str) -> None:
    code, body = get(base_url + "/api/sessions")
    assert code == 200
    assert json.loads(body)[0]["id"] == SID


def test_http_session_and_unchanged(base_url: str) -> None:
    code, body = get(f"{base_url}/api/session?id={SID}")
    assert code == 200
    data = json.loads(body)
    assert data["stats"]["tool_calls"] == 1
    code, body = get(f"{base_url}/api/session?id={SID}&since={data['mtime']}")
    assert json.loads(body) == {"unchanged": True}


def test_http_not_found(base_url: str) -> None:
    assert get(base_url + "/api/session?id=missing")[0] == 404
    assert get(base_url + "/api/session?id=../x")[0] == 404
    assert get(base_url + "/nope")[0] == 404


def test_http_theme(base_url: str) -> None:
    code, body = get(base_url + "/api/theme")
    assert code == 200 and isinstance(json.loads(body), dict)
