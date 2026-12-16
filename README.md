# Harness viewer

[![CI](https://github.com/budgester/harness-viewer/actions/workflows/ci.yml/badge.svg)](https://github.com/budgester/harness-viewer/actions/workflows/ci.yml)

A small local web app for browsing the Claude Code sessions recorded in
`~/.claude/projects`. For each session it shows:

- every tool call and script Claude ran, with its input and output
- the subagents a session launched, with their own events
- a map of what filled the context window at each API request (system,
  messages, tool results, thinking, images), with token totals

The timeline shows the newest events first (a chip switches to oldest
first). The session list refreshes every 15 seconds and an open session every 3
seconds, so you can watch a session as it runs.

It is two files: `server.py` (Python standard library only, no
dependencies) and `index.html`. On Omarchy it picks up the current theme's
colours.

## Privacy

Transcripts hold everything you and Claude typed, every file read and every
command's output, so they can contain secrets. The server binds to
`127.0.0.1` only and has no login. Don't change it to listen on another
address; to view it from another machine, use an SSH tunnel (below).

## Requirements

- Python 3.10 or later (CI tests 3.10 to 3.14); nothing else to install
- Claude Code transcripts in `~/.claude/projects` (or another folder, see `--root`)

## Run

```sh
git clone https://github.com/budgester/harness-viewer.git
cd harness-viewer
python3 server.py
```

It prints `Harness viewer on http://127.0.0.1:8787/` and opens that page in
your browser. Stop it with Ctrl+C.

Options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--port N` | `8787` | port to listen on |
| `--root DIR` | `~/.claude/projects` | folder of transcripts to read |
| `--no-open` | off | don't open a browser on start |

## Deploy as a service

To keep it running in the background and start it at login, install it as a
systemd user service:

```sh
mkdir -p ~/.local/share ~/.config/systemd/user
git clone https://github.com/budgester/harness-viewer.git ~/.local/share/harness-viewer

cat > ~/.config/systemd/user/harness-viewer.service <<'EOF'
[Unit]
Description=Harness viewer for Claude Code sessions

[Service]
ExecStart=/usr/bin/python3 %h/.local/share/harness-viewer/server.py --no-open
Restart=on-failure

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now harness-viewer
```

Then open http://127.0.0.1:8787/.

- Status and logs: `systemctl --user status harness-viewer`,
  `journalctl --user -u harness-viewer`
- Update: `git -C ~/.local/share/harness-viewer pull && systemctl --user restart harness-viewer`
- Remove: `systemctl --user disable --now harness-viewer`, then delete the
  unit file and the clone

## View sessions on another machine

Run the server on the machine whose sessions you want to see, then forward
the port over SSH from the machine you're sitting at:

```sh
ssh -N -L 8787:127.0.0.1:8787 user@host
```

and open http://127.0.0.1:8787/ locally.

## API

The page uses a small JSON API, handy for scripts:

| Path | Returns |
| --- | --- |
| `/api/sessions` | every session with its project, folder, title and times |
| `/api/session?id=ID` | one session's events, requests and context map |
| `/api/theme` | the current Omarchy theme colours (empty elsewhere) |

## Development

The dev tools are managed with [uv](https://docs.astral.sh/uv/); their
settings are in `pyproject.toml`.

```sh
uv run --group dev ruff check .          # lint (pyflakes, bugbear, security rules, …)
uv run --group dev ruff format .         # format
uv run --group dev mypy                  # type-check
uv run --group dev bandit -c pyproject.toml -r .   # security scan
uv run --group dev pytest                # tests, with coverage
```

GitHub Actions runs all of these on every push and pull request
(`.github/workflows/ci.yml`), with the tests on Python 3.10 to 3.14.
Dependabot keeps the actions and dev tools up to date.
