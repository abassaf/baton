#!/usr/bin/env python3
"""
baton - hand off agent work between sessions, models, and machines.

Zero dependencies (Python standard library only). Provider-agnostic.

baton does the plumbing for a clean handoff:
  - finds the current agent's session state (Claude Code, Codex, Copilot, or a
    file you point it at),
  - reconstructs a readable transcript,
  - scaffolds a portable handoff package (STATE.md + CONTINUE.md) in handoff/,
  - keeps handoff/ out of git.

It deliberately does NOT write the contents of STATE.md / CONTINUE.md for you.
Those hold judgement (what was decided, what is left, what the next agent must
know) and should be filled in by the agent that did the work. baton gives you
the folder, the templates, and the transcript; you supply the thinking.

Usage:
  python3 baton.py new "short-slug" [--output PATH | --dir PATH] [--source PATH] [--no-transcript]
  python3 baton.py detect [--output PATH]   # print the session log it would use
  python3 baton.py list            # list existing handoffs

--output/--dir points baton at the handoff/ folder to write into (defaults to
./handoff relative to wherever baton.py is invoked from). Pass it explicitly
so the package lands in the target repo, e.g.:
  python3 baton.py new "my-slug" --output /path/to/repo/handoff

Auto-detection uses the id Claude Code or Codex exports for the running session.
If that log is missing, or both ids are set because one agent runs inside the
other, no transcript is written. Without an id it takes the newest Claude Code
or Codex log started in the target repo's root, then Copilot CLI's latest. For
anything else, point it at the log with --source or the BATON_SOURCE env var.
"""

import glob
import itertools
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DEFAULT_HANDOFF_DIR = Path("handoff")


# --------------------------------------------------------------------------- #
# Session-state detection (provider-agnostic, best-effort)
# --------------------------------------------------------------------------- #
def _files(root, pattern: str):
    """Files under root matching pattern. glob skips folders it cannot read."""
    found = glob.glob(os.path.join(glob.escape(str(root)), pattern), recursive=True)
    return [Path(f) for f in found if os.path.isfile(f)]


def _newest(files):
    return max(files, key=lambda p: p.stat().st_mtime, default=None)


def _claude_logs(project: str, session: str = "*"):
    """Claude Code stores transcripts at ~/.claude/projects/<encoded-cwd>/<id>.jsonl"""
    return _files(Path.home() / ".claude" / "projects", f"{project}/{session}.jsonl")


def _codex_logs(session: str = ""):
    """Codex stores rollouts at <codex home>/sessions/<Y>/<M>/<D>/rollout-<time>-<id>.jsonl.
    Homes are $CODEX_HOME, ~/.codex and any sibling such as ~/.codex-work."""
    pattern = f"sessions/**/rollout-*{session}.jsonl"
    logs = _files(Path.home(), f".codex*/{pattern}")
    if os.environ.get("CODEX_HOME"):
        logs += _files(os.environ["CODEX_HOME"], pattern)
    return logs


def _codex_started_in(log: Path, repo: str) -> bool:
    """Whether a rollout's first (session_meta) line records repo as its cwd."""
    try:
        with log.open(errors="ignore") as fh:
            meta = json.loads(fh.readline())
        return meta["type"] == "session_meta" and os.path.realpath(meta["payload"]["cwd"]) == repo
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def detect_source(repo: Optional[Path] = None) -> Optional[Path]:
    """Return the session-state file to use, or None.

    Order: BATON_SOURCE, then the session running baton, by the id its agent
    exports. Without an id, the newest Claude Code or Codex log started in the
    repo's root, then Copilot's latest (its log location does not name a repo).
    """
    env = os.environ.get("BATON_SOURCE")
    if env and Path(env).is_file():
        return Path(env)

    claude_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    codex_id = os.environ.get("CODEX_THREAD_ID")
    if claude_id and codex_id:
        return None  # one agent runs inside the other; the ids do not say which
    if claude_id:
        return _newest(_claude_logs("*", claude_id))
    if codex_id:
        return _newest(_codex_logs(codex_id))

    root = os.path.realpath(repo or Path.cwd())
    codex = sorted(_codex_logs(), key=lambda p: p.stat().st_mtime, reverse=True)
    # Claude Code turns every character that is not a letter or digit into '-'.
    logs = _claude_logs(re.sub(r"[^A-Za-z0-9]", "-", root))
    logs += itertools.islice((f for f in codex if _codex_started_in(f, root)), 1)
    return _newest(logs) or _newest(
        _files(Path.home() / ".copilot" / "session-state", "*/events.jsonl"))


# --------------------------------------------------------------------------- #
# Transcript reconstruction
# --------------------------------------------------------------------------- #
_TEXT_BLOCK_TYPES = {"text", "input_text", "output_text"}


def _text_from_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in _TEXT_BLOCK_TYPES:
                parts.append(block.get("text", ""))
        return "\n".join(p for p in parts if p)
    return ""


def _is_noise(text: str) -> bool:
    t = text.strip().lower()
    if not t:
        return True
    markers = (
        "<local-command", "<command-name", "<command-message", "caveat:",
        "<system-reminder", "tool_result", "<bash-", "do not respond",
        "[request interrupted",
    )
    return any(m in t for m in markers)


def reconstruct_transcript(source: Path) -> str:
    """Pull user/assistant text turns out of a .jsonl session file."""
    turns = []
    for line in source.read_text(errors="ignore").splitlines():
        try:
            o = json.loads(line)
        except json.JSONDecodeError:
            continue
        if o.get("isMeta"):
            continue
        typ = o.get("type")
        # Claude Code: o.message; Copilot: o.data; Codex: o.payload (a nested
        # response item). Take whichever carries the role + content.
        msg = o.get("message") or o.get("data") or o.get("payload") or {}
        if not isinstance(msg, dict):
            continue
        role = msg.get("role") or (typ if typ in ("user", "assistant") else None)
        if role not in ("user", "assistant"):
            continue
        text = _text_from_content(msg.get("content"))
        if not text or _is_noise(text):
            continue
        turns.append((role, text.strip()))

    out = [f"# Transcript (reconstructed)\n", f"Source: `{source}`\n"]
    for role, text in turns:
        who = "User" if role == "user" else "Assistant"
        out.append(f"\n**{who}:** {text}\n")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Templates (the agent fills these in)
# --------------------------------------------------------------------------- #
STATE_TEMPLATE = """# Handoff state: {slug}

> Written for a fresh agent with no memory of this session. Be specific. Assume
> nothing carried over except this file and the repo.

## Objective
<!-- One or two sentences: what is this work trying to achieve? -->

## Decisions locked (do not relitigate)
<!-- The forks already settled, and why. The next agent must respect these. -->
-

## Done
<!-- What is finished and verified. Reference commits/branches/files. -->
-

## Outstanding (in priority order)
<!-- What is left. Each item concrete enough to act on without asking. -->
1.

## Landmines / gotchas
<!-- Non-obvious things that will bite the next agent. Failures already hit. -->
-

## Environment
- Branch / worktree:
- How to run / test:
- Required env vars or services:
- Anything already running that must not be killed:
"""

CONTINUE_TEMPLATE = """# Continuation prompt: {slug}

> Paste the block below into a fresh agent session. Pick ONE target and delete
> the others. Keep STATE.md alongside it so the agent can read full context.

## Target: pick one
- [ ] VERIFY  - a different, more capable model double-checks the plan/work
- [ ] IMPLEMENT - a cheaper, faster model builds the approved outstanding items
- [ ] RESUME  - same task, new session/machine, continue where this left off

---

You are picking up work in progress. Read `STATE.md` in this folder in full
before doing anything; it is the source of truth for what was decided and what
is left.

Repository: <repo + branch/worktree>
Your role: <VERIFY | IMPLEMENT | RESUME - keep one, match the box above>

Rules:
- Respect every item under "Decisions locked". Do not redesign settled choices.
- Work only on the "Outstanding" items, top of the list first.
- If something in STATE.md is ambiguous, ask before acting - do not guess.
- <add task-specific constraints here>

First action: restate the objective and the outstanding list back to me in your
own words so I can confirm you have the right picture before you start.
"""


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def _next_number(handoff_dir: Path) -> str:
    handoff_dir.mkdir(parents=True, exist_ok=True)
    nums = []
    for child in handoff_dir.iterdir():
        m = re.match(r"(\d{3})-", child.name)
        if m:
            nums.append(int(m.group(1)))
    return f"{(max(nums) + 1) if nums else 1:03d}"


def _ensure_gitignored(handoff_dir: Path):
    """Keep the handoff folder out of whichever repo it lives in."""
    gi = handoff_dir.parent / ".gitignore"
    entry = f"{handoff_dir.name}/"
    existing = gi.read_text() if gi.is_file() else ""
    if entry not in existing:
        with gi.open("a") as fh:
            fh.write(f"\n# baton handoffs (local only)\n{entry}\n")


def cmd_new(slug: str, source_override: Optional[str], want_transcript: bool,
            output_dir: Optional[str] = None):
    slug = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-") or "handoff"
    handoff_dir = Path(output_dir) if output_dir else DEFAULT_HANDOFF_DIR
    number = _next_number(handoff_dir)
    folder = handoff_dir / f"{number}-{slug}"
    folder.mkdir(parents=True)

    (folder / "STATE.md").write_text(STATE_TEMPLATE.format(slug=slug))
    (folder / "CONTINUE.md").write_text(CONTINUE_TEMPLATE.format(slug=slug))

    transcript_note = "skipped"
    if want_transcript:
        source = Path(source_override) if source_override else detect_source(handoff_dir.resolve().parent)
        if source and source.is_file():
            try:
                (folder / "transcript.md").write_text(reconstruct_transcript(source))
                transcript_note = f"from {source}"
            except Exception as exc:  # noqa: BLE001
                transcript_note = f"failed ({exc})"
        else:
            transcript_note = "this session's log was not identified (pass --source, or fill STATE.md by hand)"

    _ensure_gitignored(handoff_dir)

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"baton: created {folder}/  ({stamp})")
    print(f"  STATE.md      - fill in: decisions, done, outstanding, gotchas")
    print(f"  CONTINUE.md   - pick a target, set repo/branch")
    print(f"  transcript.md - {transcript_note}")
    print(f"  {handoff_dir.name}/ is gitignored (in {handoff_dir.parent / '.gitignore'})")


def cmd_detect(output_dir: Optional[str] = None):
    source = detect_source(Path(output_dir or DEFAULT_HANDOFF_DIR).resolve().parent)
    print(source if source else "baton: no session state detected "
          "(set BATON_SOURCE=/path/to/session.jsonl)")


def cmd_list(output_dir: Optional[str] = None):
    handoff_dir = Path(output_dir) if output_dir else DEFAULT_HANDOFF_DIR
    if not handoff_dir.is_dir():
        print("baton: no handoffs yet")
        return
    for child in sorted(handoff_dir.iterdir()):
        if child.is_dir():
            print(child.name)


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]

    def _flag(name: str) -> Optional[str]:
        return rest[rest.index(name) + 1] if name in rest else None

    output_dir = _flag("--output") or _flag("--dir")

    if cmd == "new":
        if not rest:
            print("usage: baton.py new \"short-slug\" [--output PATH | --dir PATH] "
                  "[--source PATH] [--no-transcript]")
            return 2
        slug = rest[0]
        source = _flag("--source")
        cmd_new(slug, source, want_transcript="--no-transcript" not in rest,
                output_dir=output_dir)
    elif cmd == "detect":
        cmd_detect(output_dir)
    elif cmd == "list":
        cmd_list(output_dir)
    else:
        print(f"baton: unknown command '{cmd}'")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
