#!/usr/bin/env python3
"""Harness viewer: browse Claude Code sessions recorded in ~/.claude/projects.

Shows every tool call and script Claude ran, with output, and a map of what
filled the context window at each API request. Standard library only; binds
to localhost because transcripts hold private data.

    python3 server.py [--port 8787] [--root ~/.claude/projects]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import webbrowser
from collections.abc import Iterator
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = Path.home() / ".claude" / "projects"
MAX_TEXT = 60_000  # cap on any single text block sent to the browser
IMAGE_TOKENS = 1_600  # rough per-image token cost for the context map

Json = dict[str, Any]

_list_cache: dict[str, tuple[float, Json]] = {}
_parse_cache: dict[str, tuple[float, Json]] = {}


# ---------------------------------------------------------------- helpers


def clip(s: str, n: int = MAX_TEXT) -> str:
    return s if len(s) <= n else s[:n] + f"\n… [{len(s) - n:,} more chars not shown]"


def records(path: Path) -> Iterator[Json]:
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def block_text(content: Any) -> tuple[str, int]:
    """Flatten message/tool_result content to text; also count images."""
    if content is None:
        return "", 0
    if isinstance(content, str):
        return content, 0
    parts, images = [], 0
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "image":
            images += 1
            parts.append("[image]")
        elif t == "document":
            parts.append("[document]")
        elif t == "tool_reference":
            parts.append(f"[tool loaded: {b.get('tool_name') or b.get('name') or '?'}]")
        elif t == "tool_result":
            txt, im = block_text(b.get("content"))
            parts.append(txt)
            images += im
    return "\n".join(parts), images


def first_line(s: str, n: int = 90) -> str:
    for line in s.splitlines():
        line = line.strip()
        if line and not line.startswith("<system-reminder"):
            return line[:n]
    return s.strip()[:n]


def tool_label(name: str, inp: Json) -> str:
    """One-line summary of what a tool call did."""
    if not isinstance(inp, dict):
        return ""
    for key in (
        "description",
        "command",
        "file_path",
        "pattern",
        "query",
        "url",
        "skill",
        "prompt",
        "path",
        "action",
    ):
        v = inp.get(key)
        if isinstance(v, str) and v:
            return first_line(v, 120)
    return ""


# ---------------------------------------------------------------- session list


def session_summary(path: Path) -> Json:
    st = path.stat()
    key = str(path)
    hit = _list_cache.get(key)
    if hit and hit[0] == st.st_mtime:
        return hit[1]
    title = prompt = cwd = None
    n_tools = 0
    start = end = None
    for d in records(path):
        t = d.get("type")
        ts = d.get("timestamp")
        if ts:
            start = start or ts
            end = ts
        if t == "ai-title":
            title = d.get("aiTitle")
        elif t == "user" and prompt is None and not d.get("isMeta"):
            c = d.get("message", {}).get("content")
            if isinstance(c, str):
                prompt = first_line(c, 100)
            cwd = cwd or d.get("cwd")
        elif t == "assistant":
            for b in d.get("message", {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    n_tools += 1
    info = {
        "id": path.stem,
        "project": path.parent.name,
        "cwd": cwd,
        "title": title or prompt or path.stem,
        "start": start,
        "end": end,
        "mtime": st.st_mtime,
        "size": st.st_size,
        "tools": n_tools,
    }
    _list_cache[key] = (st.st_mtime, info)
    return info


def list_sessions() -> list[Json]:
    out: list[Json] = []
    if not ROOT.is_dir():
        return out
    for proj in ROOT.iterdir():
        if not proj.is_dir():
            continue
        for f in proj.glob("*.jsonl"):
            try:
                out.append(session_summary(f))
            except OSError:
                continue
    out.sort(key=lambda s: s["mtime"], reverse=True)
    return out


def find_session(sid: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", sid or ""):
        return None
    for f in ROOT.glob(f"*/{sid}.jsonl"):
        return f
    return None


# ---------------------------------------------------------------- parser


def parse_session(path: Path, depth: int = 0) -> Json:
    st = path.stat()
    key = str(path)
    hit = _parse_cache.get(key)
    if hit and hit[0] == st.st_mtime:
        return hit[1]

    events: list[Json] = []  # timeline, in file order
    tools: dict[str, Json] = {}  # tool_use id -> event
    usage_rows: dict[str, Json] = {}  # message id -> usage row
    segments: list[Json] = []  # context map pieces, each with seq
    shape = None  # latest system prompt + tools sent
    tool_additions: dict[str, int] = {}
    meta = {
        "id": path.stem,
        "title": None,
        "cwd": None,
        "model": None,
        "version": None,
        "start": None,
        "end": None,
    }
    seq = 0

    def seg(cat: str, label: str, chars: int, images: int = 0, ref: int | None = None) -> None:
        nonlocal seq
        seq += 1
        segments.append({"cat": cat, "label": label, "chars": chars, "images": images, "seq": seq, "ev": ref})

    def event(ev: dict) -> int:
        nonlocal seq
        seq += 1
        ev["seq"] = seq
        ev["i"] = len(events)
        events.append(ev)
        return len(events) - 1

    for d in records(path):
        t = d.get("type")
        ts = d.get("timestamp")
        if ts:
            meta["start"] = meta["start"] or ts
            meta["end"] = ts
        meta["cwd"] = meta["cwd"] or d.get("cwd")
        meta["version"] = d.get("version") or meta["version"]

        if t == "ai-title":
            meta["title"] = d.get("aiTitle")

        elif t == "api-request-shape":
            shape = d.get("shape") or {}

        elif t == "api-request-blob":
            for b in (d.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_addition":
                    defn = (b.get("tool") or {}).get("definition") or {}
                    name = defn.get("name")
                    if name and name not in tool_additions:
                        tool_additions[name] = len(json.dumps(defn))
                        seg("Tool definitions", name, tool_additions[name])

        elif t == "system":
            sub = d.get("subtype")
            if sub == "compact_boundary":
                i = event({"k": "boundary", "ts": ts, "text": "Conversation compacted"})
                seg("__boundary__", "", 0, ref=i)
            elif sub == "turn_duration":
                event({"k": "turn_end", "ts": ts, "ms": d.get("durationMs")})
            elif sub == "local_command":
                event({"k": "note", "ts": ts, "text": clip(str(d.get("content", "")), 4000)})

        elif t == "attachment":
            a = d.get("attachment") or {}
            rendered = "".join(r.get("content", "") for r in d.get("rendered") or [] if isinstance(r, dict))
            if rendered:
                i = event(
                    {
                        "k": "reminder",
                        "ts": ts,
                        "atype": a.get("type"),
                        "role": d.get("renderedRole"),
                        "text": clip(rendered, 20000),
                        "chars": len(rendered),
                    }
                )
                seg("Reminders & attachments", a.get("type") or "attachment", len(rendered), ref=i)

        elif t == "user":
            msg = d.get("message") or {}
            content = msg.get("content")
            if d.get("isCompactSummary"):
                txt, _ = block_text(content)
                i = event({"k": "compact", "ts": ts, "text": clip(txt)})
                seg("User prompts", "Compaction summary", len(txt), ref=i)
                continue
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    txt, imgs = block_text(b.get("content"))
                    ev = tools.get(b.get("tool_use_id") or "")
                    pd = d.get("permissionDecision") or {}
                    if ev is not None:
                        ev["result"] = clip(txt)
                        ev["result_chars"] = len(txt)
                        ev["images"] = imgs
                        ev["error"] = bool(b.get("is_error"))
                        ev["permission"] = pd.get("decision")
                        ev["permission_source"] = pd.get("source")
                        if ev.get("ts") and ts:
                            ev["end_ts"] = ts
                        seg(
                            "Tool results",
                            f"{ev['name']}: {ev['label'] or ''}".strip(": "),
                            len(txt),
                            imgs,
                            ref=ev["i"],
                        )
                    else:
                        seg("Tool results", "orphan result", len(txt), imgs)
                continue
            txt, imgs = block_text(content)
            if d.get("isMeta"):
                label = "Skill instructions" if d.get("sourceToolUseID") else "Injected text"
                m = re.match(r"Base directory for this skill: (\S+)", txt)
                if m:
                    label = "Skill: " + Path(m.group(1)).name
                i = event({"k": "inject", "ts": ts, "label": label, "text": clip(txt), "chars": len(txt)})
                seg("Injected (skills, meta)", label, len(txt), imgs, ref=i)
            else:
                i = event(
                    {
                        "k": "prompt",
                        "ts": ts,
                        "text": clip(txt),
                        "images": imgs,
                        "origin": (d.get("origin") or {}).get("kind"),
                    }
                )
                seg("User prompts", first_line(txt, 60), len(txt), imgs, ref=i)

        elif t == "assistant":
            msg = d.get("message") or {}
            mid = msg.get("id")
            usage = msg.get("usage") or {}
            synthetic = msg.get("model") == "<synthetic>"  # harness-written, never sent to the API
            if not synthetic:
                meta["model"] = msg.get("model") or meta["model"]
            if mid and usage and not synthetic:
                req = usage_rows.get(mid)
                if req is None:
                    seq += 1
                    req = usage_rows[mid] = {"seq": seq, "ts": ts, "ev": len(events)}
                req.update(
                    {
                        "input": usage.get("input_tokens", 0) or 0,
                        "cache_read": usage.get("cache_read_input_tokens", 0) or 0,
                        "cache_write": usage.get("cache_creation_input_tokens", 0) or 0,
                        "output": usage.get("output_tokens", 0) or 0,
                        "thinking": (usage.get("output_tokens_details") or {}).get("thinking_tokens", 0) or 0,
                        "model": msg.get("model"),
                        "effort": d.get("effort"),
                    }
                )
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text", "").strip():
                    i = event({"k": "text", "ts": ts, "text": clip(b["text"])})
                    seg("Assistant output", first_line(b["text"], 60), len(b["text"]), ref=i)
                elif bt == "thinking":
                    i = event(
                        {
                            "k": "thinking",
                            "ts": ts,
                            "text": clip(b.get("thinking", "")),
                            "ms": d.get("thinkingDurationMs"),
                        }
                    )
                elif bt in ("tool_use", "server_tool_use"):
                    name = b.get("name", "?")
                    inp = b.get("input") or {}
                    ev = {
                        "k": "tool",
                        "ts": ts,
                        "id": b.get("id"),
                        "name": name,
                        "input": inp,
                        "label": tool_label(name, inp),
                        "skill": d.get("attributionSkill"),
                    }
                    i = event(ev)
                    tools[b.get("id") or ""] = ev
                    raw = json.dumps(inp)
                    seg("Tool calls", f"{name}: {ev['label']}".strip(": "), len(raw), ref=i)

    # subagents launched from this session
    subdir = path.parent / path.stem / "subagents"
    if subdir.is_dir() and depth < 3:
        for mf in subdir.glob("*.meta.json"):
            try:
                info = json.loads(mf.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            ev = tools.get(info.get("toolUseId"))
            jl = mf.with_name(mf.name.replace(".meta.json", ".jsonl"))
            if ev is not None and jl.exists():
                sub = parse_session(jl, depth + 1)
                ev["subagent"] = {
                    "type": info.get("agentType"),
                    "model": info.get("model"),
                    "description": info.get("description"),
                    "events": sub["events"],
                    "requests": sub["requests"],
                    "stats": sub["stats"],
                }

    # durations

    def parse_ts(s: str | None) -> float | None:
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            return None

    for ev in tools.values():
        a, b = parse_ts(ev.get("ts")), parse_ts(ev.get("end_ts"))
        if a and b:
            ev["ms"] = int((b - a) * 1000)

    # fixed context: system prompt and tool schemas from the request shape
    fixed: list[Json] = []
    if shape:
        for i, s in enumerate(shape.get("system") or []):
            txt = s.get("text", "") if isinstance(s, dict) else str(s)
            fixed.append(
                {
                    "cat": "System prompt",
                    "label": f"block {i + 1}: {first_line(txt, 50)}",
                    "chars": len(txt),
                    "images": 0,
                    "seq": 0,
                    "ev": None,
                }
            )
        for tdef in shape.get("tools") or []:
            fixed.append(
                {
                    "cat": "Tool definitions",
                    "label": tdef.get("name", "?"),
                    "chars": len(json.dumps(tdef)),
                    "images": 0,
                    "seq": 0,
                    "ev": None,
                }
            )

    reqs = sorted(usage_rows.values(), key=lambda r: r["seq"])
    for r in reqs:
        r["context"] = r["input"] + r["cache_read"] + r["cache_write"]
        if r["thinking"]:
            # thinking is kept in context on later turns; we know its token count, not its text
            segments.append(
                {
                    "cat": "Assistant thinking",
                    "label": f"thinking ({r['thinking']:,} tokens)",
                    "chars": r["thinking"] * 4,
                    "images": 0,
                    "seq": r["seq"] + 0.5,
                    "ev": r["ev"] if r["ev"] < len(events) else None,
                }
            )

    by_tool: dict[str, Json] = {}
    for ev in tools.values():
        s = by_tool.setdefault(ev["name"], {"calls": 0, "errors": 0, "result_chars": 0, "ms": 0})
        s["calls"] += 1
        s["errors"] += 1 if ev.get("error") else 0
        s["result_chars"] += ev.get("result_chars", 0)
        s["ms"] += ev.get("ms", 0)

    out = {
        "meta": meta,
        "events": events,
        "requests": reqs,
        "segments": fixed + segments,
        "stats": {
            "tool_calls": len(tools),
            "by_tool": by_tool,
            "requests": len(reqs),
            "output_tokens": sum(r["output"] for r in reqs),
            "peak_context": max((r["context"] for r in reqs), default=0),
            "cache_read": sum(r["cache_read"] for r in reqs),
            "cache_write": sum(r["cache_write"] for r in reqs),
        },
        "mtime": st.st_mtime,
    }
    _parse_cache[key] = (st.st_mtime, out)
    return out


# ---------------------------------------------------------------- theme


def omarchy_theme() -> dict[str, str]:
    p = Path.home() / ".local/state/omarchy/current/theme/colors.toml"
    out: dict[str, str] = {}
    try:
        for line in p.read_text().splitlines():
            m = re.match(r'\s*([a-z_]+)\s*=\s*"([^"]+)"', line)
            if m:
                out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- http


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - base class signature
        pass

    def send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj: Any, code: int = 200) -> None:
        self.send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/sessions":
            self.json(list_sessions())
        elif u.path == "/api/session":
            p = find_session(q.get("id", [""])[0])
            if not p:
                self.json({"error": "not found"}, 404)
                return
            since = float(q.get("since", ["0"])[0] or 0)
            if since and p.stat().st_mtime == since:
                self.json({"unchanged": True})
                return
            self.json(parse_session(p))
        elif u.path == "/api/theme":
            self.json(omarchy_theme())
        else:
            self.send(404, b"not found", "text/plain")


def main() -> None:
    global ROOT
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--no-open", action="store_true", help="don't open a browser")
    a = ap.parse_args()
    ROOT = Path(os.path.expanduser(a.root))
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    url = f"http://127.0.0.1:{a.port}/"
    print(f"Harness viewer on {url}  (reading {ROOT})", file=sys.stderr)
    if not a.no_open:
        webbrowser.open(url)
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()


if __name__ == "__main__":
    main()
