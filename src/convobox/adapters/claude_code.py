"""Adapter for Claude Code's bidirectional stream-json CLI interface.

Everything here is grounded in live probes of a real installed CLI
(claude 2.1.207 on Windows, 2026-07-11) driven over
``--input-format stream-json --output-format stream-json`` -- the same
"verify against the real thing before writing the adapter" discipline
OPENCODE_API_NOTES.md documents, applied from the start this time
instead of after shipping a wrong adapter. Key empirical findings:

- The transport is a long-lived subprocess speaking NDJSON on
  stdin/stdout (this is the same interface the official Agent SDK wraps;
  spoken directly here to keep ConvoBox dependency-light).
- Multi-turn on one process works: send a user message, read events
  until a ``result`` message, send the next.
- A user message written mid-run is QUEUED as its own next turn, not
  steered into the current one (confirmed live: a "skip the rest"
  interjection sent mid-response did not shorten the running turn; it
  was answered as a separate turn afterwards). send_interject therefore
  has honest queue semantics on this backend, unlike OpenCode's true
  ``delivery="steer"``.
- ``{"type": "control_request", "request": {"subtype": "interrupt"}}``
  cancels the in-flight turn for real: the CLI answers with a
  ``control_response`` (success) and the interrupted turn still emits a
  terminal ``result`` message (subtype ``error_during_execution``), and
  the process remains usable for further turns afterwards (confirmed
  live). Its response's ``still_queued: []`` showed queued-but-unstarted
  messages do not survive the interrupt.
- Output NDJSON lines can exceed asyncio's 64KB default stream limit
  (the ``system/init`` line listing every tool/MCP server did, on the
  first probe) -- hence _STREAM_LIMIT.
- **Permission gate (confirmed live, 2026-07-13): headless ``--print``
  mode has NO runtime-answerable permission channel.** When Claude
  requests a tool that needs approval (e.g. Bash), the process emits the
  ``assistant`` tool_use block and then goes **completely silent** --
  no ``control_request``, no ``result``, nothing -- for as long as the
  process lives (confirmed: 25s+ of dead air on a real installed CLI
  before the probe was killed). This is not a ConvoBox bug to catch and
  answer; Anthropic's own docs confirm headless mode has no interactive
  prompt to answer and expects the permission decision to be made via a
  startup flag (``--permission-mode`` / ``--allowedTools``), not at
  runtime -- unlike Codex's app-server, which sends a real per-call
  JSON-RPC approval request this adapter COULD answer (see codex.py).
  Without a startup flag, every gated tool call hangs the voice session
  forever with zero signal -- exactly the ~50-90s silent stalls seen in
  live UAT before this was diagnosed.

  Fix: default to ``--permission-mode plan`` (backend.permission_mode's
  own default) unless the caller's own ``command`` already sets
  ``--permission-mode`` (a user override always wins). Confirmed live:
  plan mode never hangs -- every turn ends with a real, speakable
  ``result`` -- and it never executes a write/exec action; a gated
  request comes back as explanatory text instead ("I can't run that
  without approval..."). This is the safe universal default;
  ``backend.permission_mode="approve"`` now has a REAL per-call channel
  of its own -- see "Voice-gated tool approval" below, which replaces
  what used to be a documented gap here.

- **`--disallowedTools` (confirmed live, 2026-07-14): removes tools
  entirely, doesn't reproduce the hang above.** A real spawned
  ``claude --print ... --disallowedTools Bash Write Edit`` asked to run
  a shell command never emitted a ``Bash`` tool_use at all -- it
  searched for an available shell tool, found none, and reported back
  in plain text that it couldn't do that. Terminal ``result``:
  ``is_error=False, subtype=success`` -- a normal, clean turn end, not
  a stall. Read-only tools (Read/Glob) kept working normally under the
  same flags. This is a more granular sibling to the
  ``--permission-mode plan`` fix above (name specific tools/patterns to
  remove vs. plan mode's blanket no-writes stance).

  **No dedicated config field for this (resolved, 2026-07-14) -- use
  ``command:`` directly, it already supports it with zero new code.**
  ``_resolve_flags()`` only appends its own required protocol flags
  after whatever the caller's ``command`` already contains; it doesn't
  inspect or reject anything else. So::

      backend:
        name: claude-code
        command: ["claude", "--disallowedTools", "Bash", "Write", "Edit"]

  already works today. A dedicated config field or a hardcoded default
  deny-list were both considered and rejected: ``--permission-mode
  plan`` is already the universally-safe zero-config default (nothing
  executes, full stop), so there's no safe default deny-list to pick
  for the more-permissive case a user opts into by overriding
  ``--permission-mode`` themselves -- the right tool list is inherently
  workflow-specific, which is exactly what ``command:`` is already for.
  See ``docs/DESIGN-0.3.0-interaction-and-safety.md``'s phase 3 for the
  full reasoning.

- **Voice-gated tool approval (``permission_mode="approve"``), live-built
  and live-verified 2026-07-2x.** ``--permission-mode plan`` above solves
  the hang, but at the cost of never executing anything -- there was no
  real per-call channel to answer, the way codex.py's app-server has.
  This adapter now builds one, using Claude Code's PreToolUse hook
  mechanism, confirmed live over several probes:

  1. **A PreToolUse hook genuinely blocks the tool call on the hook
     subprocess's own wall-clock duration** (confirmed at 3s and 8s
     delays, exact timestamps matched). ``deny`` cleanly ends the turn
     with an explanatory assistant message and ``stop_reason: end_turn``
     (no hang, no crash); ``allow`` lets the tool actually execute.
  2. **``--permission-mode plan`` suppresses tool ATTEMPTS entirely**
     (confirmed live: under ``plan``, Claude drafted a plan and tried
     ``ExitPlanMode`` -- disabled headless -- and never attempted the
     real tool call, so the hook never fired at all). This rules out
     "keep plan as a safety net, hook gates on top of it" -- the hook can
     only gate a call Claude actually attempts, so interactive approval
     pairs with ``acceptEdits`` instead (the hook itself becomes the sole
     gate, not a second layer on plan mode).
  3. **``--settings <path>`` accepts an arbitrary external JSON file**,
     not just a project's own ``.claude/settings.json`` (confirmed live)
     -- so this adapter's hook config never touches the user's own
     working directory or its real settings file.
  4. **Omitting "matcher" in the hook config gates ALL tools**, not a
     named subset (confirmed live) -- the deliberate MVP scope per
     product decision: block/approve every tool call, selective
     per-tool-type gating is future work.

  Mechanism: before spawning, this adapter starts a loopback-only
  (127.0.0.1) asyncio TCP server and writes a temp ``--settings`` file
  wiring Claude Code's PreToolUse hook to
  ``convobox.approval.hook_script`` (stdlib-only, spawned via
  ``-m`` so it works regardless of install layout -- see that module's
  own docstring). The spawned ``claude`` process gets the server's
  host/port and a random per-session auth token via environment
  variables (inherited by the hook script, since Claude Code spawns it as
  a child) -- the token stops another local process from spoofing an
  approval decision over the same loopback port. When the hook connects,
  this adapter emits ``BackendEventType.APPROVAL_REQUEST`` (the same
  event queue TEXT/TOOL_CALL/DONE already flow through -- see the queue
  refactor below) and holds the connection open until
  ``resolve_pending_approval()`` answers it. Only one approval is ever
  pending at a time by construction (this adapter's one-subprocess-at-a-
  time turn model), unlike codex.py's per-request-id JSON-RPC answering --
  a second concurrent hook connection while one is pending is refused
  with an immediate deny rather than queued.

  Refactored ``events()`` from "read stdout directly" to "drain an
  internal queue fed by a background reader task" (matching codex.py's
  existing shape) -- required because there are now TWO independent
  async event sources (the subprocess's stdout AND the approval TCP
  server), and a single ``await proc.stdout.readline()`` can't also learn
  about a hook connection arriving while the subprocess is silently
  blocked inside that very hook (which is exactly what a gated tool call
  looks like: stdout goes quiet, that's the point).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shlex
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from typing import Any

from convobox.adapters.base import (
    ARTIFACT_MEDIA_TYPES,
    BackendAdapter,
    BackendEvent,
    BackendEventType,
    BackgroundJob,
    JobState,
    readline_with_stall_diagnostic,
)
from convobox.approval import hook_script

# The hook runs by file path under `python -I -S` (see hook_script's docstring).
_HOOK_SCRIPT_PATH = Path(hook_script.__file__).resolve()
# Claude Code kills a hook at its timeout and treats that as a non-blocking
# error (the tool would run), so it must outlast the hook's own connect and
# decision waits. Seconds.
_HOOK_TIMEOUT_S = 150


def hook_command() -> str:
    """The shell command Claude Code runs as the PreToolUse hook.

    ``-I`` ignores the working directory, PYTHON* variables and the user site;
    ``-S`` also skips site-packages ``.pth`` files and ``sitecustomize``, which
    ``-I`` alone still runs (an editable install puts the source tree on the
    path). The hook is stdlib-only, so it needs neither.
    """
    argv = [sys.executable, "-I", "-S", str(_HOOK_SCRIPT_PATH)]
    if sys.platform == "win32":
        return _win32_hook_command(argv)
    return shlex.join(argv)


def _win32_hook_command(argv: list[str]) -> str:
    """Quote for Git Bash, which is what Claude Code runs hooks through on Windows.

    ``subprocess.list2cmdline`` only suits cmd.exe: it leaves a space-free
    ``C:\\x\\python.exe`` bare, and bash eats the backslashes (``C:xpython.exe``,
    exit 127). Claude Code treats that as a non-blocking error, so the tool ran
    with no approval at all. Double-quote every path and use forward slashes
    (python and cmd.exe accept both), escaping what bash expands inside quotes.
    """
    parts = []
    for arg in argv:
        text = arg.replace("\\", "/")  # no backslashes left to escape afterwards
        for ch in ('"', "$", "`"):
            text = text.replace(ch, "\\" + ch)
        parts.append(text if text.startswith("-") else f'"{text}"')  # flags stay bare
    return " ".join(parts)


def _hook_shell_argv() -> list[str] | None:
    """The shell Claude Code runs hook commands through, or None if not found.

    Windows: Git Bash (never System32's bash.exe, which is WSL).
    """
    if sys.platform != "win32":
        return ["/bin/sh", "-c"]
    candidates = [
        os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", ""),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    git = shutil.which("git")
    if git:
        candidates.append(str(Path(git).resolve().parent.parent / "bin" / "bash.exe"))
    found = next((c for c in candidates if c and Path(c).is_file()), None)
    return [found, "-c"] if found else None


def verify_hook_denies() -> str | None:
    """Run the hook command the way Claude Code does, with no approval
    channel configured; return a problem description, or None if it fails
    closed as it must.

    A hook that cannot even start (exit 127, bad quoting) is a *non-blocking*
    error to Claude Code: the tool runs unguarded. approve mode must never
    start on that, so ConvoBox proves the hook answers before trusting it.
    """
    shell = _hook_shell_argv()
    if shell is None:
        logger.warning("approval hook self-check skipped: no hook shell found")
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONVOBOX_APPROVAL_")}
    try:
        proc = subprocess.run(  # nosec B603 -- fixed argv; command is our own
            [*shell, hook_command()],
            input=json.dumps({"tool_name": "Bash", "tool_input": {}}),
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run the hook command: {exc}"
    try:
        decision = json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]
    except (ValueError, KeyError, TypeError):
        decision = None
    if proc.returncode == 0 and decision == "deny":
        return None
    return (
        f"hook command returned exit {proc.returncode}, decision {decision!r}; "
        f"stderr: {proc.stderr.strip()[:200]}"
    )


logger = logging.getLogger(__name__)

# system/init alone blew past asyncio's 64KB default readline limit on a
# real CLI (it inventories every tool and MCP server); tool results can
# be bigger still.
_STREAM_LIMIT = 10 * 1024 * 1024

_EOF = object()

# 127.0.0.1 only -- this channel answers "should a tool call run", so it
# must never be reachable from anything but this adapter's own machine.
_APPROVAL_HOST = "127.0.0.1"
# A gated tool call is a real decision, not a quick reflex reply -- long
# enough that a genuinely slow voice decision doesn't trip it, short
# enough that a ConvoBox crash mid-approval doesn't wedge Claude Code
# forever. ApprovalPromptGate's own (shorter, config-driven) timeout is
# what normally resolves first; this is the hook script's own last-resort
# fail-closed backstop if ConvoBox itself goes silent.
_APPROVAL_DECISION_TIMEOUT_S = 120.0
# The permission mode interactive approval pairs with -- NOT plan (see
# module docstring, finding 2: plan suppresses tool attempts, so the hook
# never fires). The hook itself is the real gate here, not this flag.
_INTERACTIVE_APPROVAL_PERMISSION_MODE = "acceptEdits"

# Claude's own built-in tool names (Anthropic's public tool-use format,
# not something this project invented or had to guess at) whose `input`
# always carries a `file_path` key -- the only two tools whose output is
# "a file that changed", the signal docs/ARTIFACT-PANE-SCOPE.md's
# BackendEventType.ARTIFACT exists for.
_ARTIFACT_TOOL_NAMES = frozenset({"Write", "Edit"})

# How long to wait, after a result that leaves _pending > 0, for any turn
# activity before concluding the leftover sends were folded into an earlier
# turn and will never get a result of their own. Deliberately generous: when
# the CLI really does run queued messages as separate turns, the next turn's
# first assistant/user message can lag by a model-latency's worth, and a
# false idle would let a queued interjection flush mid-turn.
_IDLE_GRACE_S = 10.0

# Flags this adapter's protocol handling depends on; appended to whatever
# base command the config supplies, so a user command like
# ["claude", "--model", "..."] composes cleanly with them.
# --verbose is required for stream-json output under --print;
# --no-session-persistence keeps voice turns from piling up in the
# user's `claude --resume` picker.
_REQUIRED_FLAGS = [
    "--print",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
    "--no-session-persistence",
]

# The safe default permission mode: never hangs (every turn ends with a
# speakable result) and never executes a write/exec action without the
# user opting into something more permissive themselves. See module
# docstring "Permission gate" for why this exists and what it replaces
# (there is no per-call channel to answer in headless mode, unlike
# codex.py's runtime decline).
_DEFAULT_PERMISSION_MODE = "plan"

# backend.permission_mode -> Claude Code's --permission-mode.
#
# BUG, live-confirmed 2026-07-30 (cross-referenced against an independent
# sandboxed UAT session's findings-20260729030010.md #16): "permissive"
# used to resolve to the SAME "acceptEdits" flag as "approve". acceptEdits
# only auto-approves file-EDIT tools (Write/Edit/NotebookEdit); it still
# generates a real approval request for every other tool type (Bash,
# WebFetch, WebSearch, Read, ...), which headless mode has no channel to
# answer (see module docstring's "Permission gate" finding) -- so under
# the old mapping, "permissive" (documented in config.py as "the agent
# acts without asking") silently failed to act on exactly the tool
# categories most likely to matter: three unrelated tools (WebFetch,
# Read, a Bash python invocation) all hit "requested permissions...
# haven't granted it yet" in the same session, the tell that acceptEdits'
# edit-only scope, not a per-tool bug, was the real cause. This had been
# flagged as an untested assumption in this exact comment before the fix
# ("both SHOULD... but only 'approve' has been driven through a real
# spawned process end-to-end") -- today's live evidence resolved it: they
# don't behave the same, and "permissive" was the one falling short of
# its own documented contract.
#
# Fix: "permissive" now maps to "bypassPermissions", which skips Claude
# Code's permission system entirely (all tool types, not just edits) --
# the mode that actually matches "acts without asking. Opt-in,
# dangerous." "approve" is unaffected: it still pairs acceptEdits with
# the PreToolUse hook below, which is the real gate for that mode either
# way (see _INTERACTIVE_APPROVAL_PERMISSION_MODE).
_PERMISSION_CLAUDE_MODE: dict[str, str] = {
    "plan": "plan",
    "approve": "acceptEdits",
    "permissive": "bypassPermissions",
}


def _resolve_flags(command: Sequence[str], permission_mode: str = "plan") -> list[str]:
    """The flags to append after the caller's own command (pure, tested).

    Skips injecting --permission-mode if the caller's own command already
    sets one (an explicit user choice always wins over this adapter's
    default, the same "respect an explicit override" principle used for
    AEC delay and audio device resolution elsewhere). Otherwise translates
    permission_mode via _PERMISSION_CLAUDE_MODE; an unrecognized value
    falls back to the safe "plan" default rather than raising --
    BackendConfig's own field validator is the actual gate against typos,
    this is just defense in depth.
    """
    if "--permission-mode" in command:
        return list(_REQUIRED_FLAGS)
    mode = _PERMISSION_CLAUDE_MODE.get(permission_mode, _DEFAULT_PERMISSION_MODE)
    return [*_REQUIRED_FLAGS, "--permission-mode", mode]


def _parse_mcp_list_output(text: str) -> list[str]:
    """Extract MCP server names from `claude mcp list`'s human-readable
    output (pure, tested -- no documented --json/structured mode exists,
    confirmed live 2026-07-22: `claude mcp list --json` errors as an
    unknown option).

    Each real server line is ``<name>: <url-or-detail> ...`` -- splitting
    on the FIRST ": " correctly isolates the name even when the name
    itself contains periods/hyphens/spaces (confirmed against a real
    multi-server account whose connector names include exactly that kind
    of punctuation, e.g. "claude.ai Some Connector - Demo - 2026.01.07").
    Lines with no ": " (the "Checking MCP server health..." header, blank
    lines) are skipped rather than erroring -- this must degrade
    gracefully on any future CLI output-format change, not raise.
    """
    names: list[str] = []
    for line in text.splitlines():
        if ": " not in line:
            continue
        name = line.split(": ", 1)[0].strip()
        if name:
            names.append(name)
    return names


class ClaudeCodeAdapter(BackendAdapter):
    def __init__(
        self,
        command: Sequence[str] | None = None,
        permission_mode: str = "plan",
        working_dir: str | None = None,
        mcp_url: str | None = None,
        mcp_token: str | None = None,
    ) -> None:
        self._command = list(command) if command else ["claude"]
        self._permission_mode = permission_mode
        # Where the spawned agent reads/writes files. None -> inherit
        # ConvoBox's cwd; an explicit path isolates edits. See BackendConfig.
        self._working_dir = working_dir
        # ConvoBox's own "show_document" MCP server (web/mcp_server.py),
        # mounted on the web UI's FastAPI app -- both None unless
        # config.web.enabled AND working_dir are set (run_convobox.py's
        # own condition; there's no pane to show anything in otherwise).
        # mcp_token is the bearer credential the server checks (see that
        # module's docstring for why this can't just reuse the browser
        # UI's own CSRF header -- the claude CLI's MCP client can't send
        # it and isn't a browser the CSRF check's threat model covers).
        self._mcp_url = mcp_url
        self._mcp_token = mcp_token
        self._proc: asyncio.subprocess.Process | None = None
        self._proc_lock = asyncio.Lock()
        self._stderr_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        # A counter, not a bool: user messages queue (see module
        # docstring), so N sends produce N result messages and busy must
        # hold until the last one lands.
        self._pending = 0
        # Set when a result arrives but _pending is still > 0, cleared by
        # any turn activity (see _IDLE_GRACE_S): the N-sends-N-results
        # assumption above does NOT hold when sends land mid-turn and the
        # CLI folds them into the running turn (live-probed 2026-10-18: 3
        # sends -> 1 result), which would latch is_busy() True forever.
        self._idle_deadline: float | None = None
        self._request_seq = 0
        # BackendEvent queue fed by _read_loop (stdout) AND
        # _handle_approval_connection (the hook TCP server) -- see module
        # docstring's "Refactored events()" paragraph for why one source
        # (stdout) can't cover both.
        self._events: asyncio.Queue[BackendEvent | object] = asyncio.Queue()

        # Voice-gated tool approval (see module docstring). Derived from
        # permission_mode, not a separate constructor argument -- "approve"
        # is the only mode that wires the hook/TCP server; "plan" and
        # "permissive" both leave this off (see _PERMISSION_CLAUDE_MODE's
        # own comment for why "permissive" doesn't need it: nothing gates
        # those attempts either way, so there's no approval to hold).
        self._interactive_approval = permission_mode == "approve"
        self._approval_token = secrets.token_hex(16)
        self._approval_server: asyncio.Server | None = None
        self._approval_port: int | None = None
        self._settings_path: Path | None = None
        # The hook connection currently awaiting a decision -- at most one
        # at a time (see module docstring, point 4 of the mechanism
        # paragraph).
        self._pending_approval_writer: asyncio.StreamWriter | None = None
        # The task watching that connection for EOF (see
        # _watch_approval_connection_eof) -- kept so aclose() can cancel
        # it cleanly rather than leaving it dangling at shutdown.
        self._pending_approval_watcher_task: asyncio.Task[None] | None = None
        # tool_use id -> file_path, staged when a Write/Edit tool_use block
        # names a renderable file, consumed when the MATCHING tool_result
        # arrives (see _to_backend_events) -- an ARTIFACT event only fires
        # once the write is confirmed to have actually succeeded, not
        # optimistically on the call itself.
        self._pending_artifact_writes: dict[str, str] = {}
        # task_id -> BackgroundJob. Wire shape live-verified 2026-08-23
        # against a real claude subprocess (claude 2.1.238): a
        # backgrounded local_bash tool call emits, in order,
        # background_tasks_changed (full current list on every change),
        # task_started ({task_id, tool_use_id, description, is_backgrounded,
        # task_type}), then eventually task_updated ({task_id, patch:
        # {status, end_time}}) and task_notification ({task_id,
        # tool_use_id, status, output_file, summary}) once it ends -- see
        # _to_backend_events' "system" branch below for the exact handling.
        self._background_jobs: dict[str, BackgroundJob] = {}

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        # Locked for the same reason OpenCodeAdapter._ensure_session is:
        # Orchestrator starts the event-consumer task and the first send
        # concurrently, and without the lock both saw _proc None and each
        # spawned its own claude process -- events attached to one, the
        # prompt went to the other, and the loser's _pending reset made
        # is_busy() lie. Found live (again): the mock-CLI tests drive send
        # and consume sequentially, so only a real Orchestrator run
        # interleaves them.
        async with self._proc_lock:
            if self._proc is None or self._proc.returncode is not None:
                env = None
                if self._interactive_approval:
                    problem = await asyncio.to_thread(verify_hook_denies)
                    if problem is not None:
                        raise RuntimeError(
                            "approve mode refused: the approval hook is not working "
                            f"({problem}). Claude Code would run tools with no approval."
                        )
                    port = await self._ensure_approval_server()
                    env = dict(os.environ)
                    env["CONVOBOX_APPROVAL_HOST"] = _APPROVAL_HOST
                    env["CONVOBOX_APPROVAL_PORT"] = str(port)
                    env["CONVOBOX_APPROVAL_TOKEN"] = self._approval_token
                    env["CONVOBOX_APPROVAL_TIMEOUT_S"] = str(_APPROVAL_DECISION_TIMEOUT_S)
                extra_flags = await self._ensure_extra_cli_flags()
                self._proc = await asyncio.create_subprocess_exec(
                    *self._command,
                    *_resolve_flags(self._command, self._permission_mode),
                    *extra_flags,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=_STREAM_LIMIT,
                    cwd=self._working_dir,
                    env=env,
                )
                # stderr must be drained somewhere or a chatty CLI can fill
                # the pipe and deadlock; drained to debug logs rather than
                # DEVNULL so real failures stay diagnosable.
                self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
                self._reader_task = asyncio.create_task(self._read_loop(self._proc))
                self._pending = 0
                # A respawn means the OLD process (and whatever hook
                # connection it may have had open) is gone -- any writer
                # left over from it can never be answered. Same reasoning
                # as codex.py's own respawn reset of _pending_approval
                # (:276); found via autonomous codebase review, 2026-08-08
                # (GitHub issue #235, finding A2) -- claude-code was
                # missing this while codex already had it.
                self._pending_approval_writer = None
            return self._proc

    async def _ensure_approval_server(self) -> int:
        """Start the loopback TCP server the hook script connects to, once
        per adapter lifetime (a respawned subprocess reuses the same
        server/token -- only the claude process itself dies and restarts,
        not ConvoBox's own approval channel)."""
        if self._approval_server is None:
            self._approval_server = await asyncio.start_server(
                self._handle_approval_connection, host=_APPROVAL_HOST, port=0
            )
            self._approval_port = self._approval_server.sockets[0].getsockname()[1]
        assert self._approval_port is not None  # nosec B101 -- set immediately above
        return self._approval_port

    async def _ensure_extra_cli_flags(self) -> list[str]:
        """Builds every extra CLI flag this session needs beyond
        _resolve_flags()'s own required protocol flags: the approval
        hook's PreToolUse wiring (permission_mode == "approve"), the
        enumerated pre-existing-MCP-server grants (permission_mode ==
        "permissive", see _enumerate_mcp_server_names), and convobox's
        own "show_document" MCP server (self._mcp_url) -- unlike the
        other two, granted UNCONDITIONALLY across every permission_mode,
        not just "permissive" (see the inline comment below for why).

        These used to be two separate, mutually-exclusive --settings
        files (one per branch in _ensure_proc); merged into one here
        because Claude Code only accepts a single --settings flag, and
        the "show_document" grant now needs to coexist with whichever of
        the other two is active (or neither, under the "plan" default,
        which previously passed no --settings at all).
        """
        settings: dict[str, Any] = {}
        if self._interactive_approval:
            settings["hooks"] = {
                "PreToolUse": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": hook_command(),
                                "timeout": _HOOK_TIMEOUT_S,
                            }
                        ]
                    }
                ]
            }
        allow: list[str] = []
        if self._permission_mode == "permissive":
            # MCP tool calls hit a SEPARATE permission gate that
            # --permission-mode doesn't cover at all (see
            # _enumerate_mcp_server_names's docstring) -- without this,
            # "permissive" (acts without asking) silently doesn't hold
            # for any MCP server the user has configured, live-confirmed
            # 2026-07-22 against acceptEdits. "permissive" now maps to
            # bypassPermissions (see _PERMISSION_CLAUDE_MODE), which
            # likely makes this explicit grant redundant --
            # bypassPermissions should skip the MCP gate too -- but that
            # has NOT been live-reverified, so this stays in as a
            # harmless belt-and-suspenders grant rather than being
            # removed on an untested assumption.
            allow.extend(f"mcp__{name}" for name in await self._enumerate_mcp_server_names())
        if self._mcp_url is not None:
            # Granted regardless of permission_mode, unlike every other
            # MCP server: show_document/get_shown_artifact are safe-by-
            # construction (fenced to the exact same working_dir +
            # extension allowlist the browser-facing GET /api/artifacts
            # route already enforces, see web/mcp_server.py -- neither
            # can do anything a human already looking at this session's
            # own web UI couldn't do via Browse Files).
            #
            # CORRECTED, live-diagnosed 2026-08-17: this grant does NOT
            # make either tool reliably usable under permission_mode:
            # "plan", despite the original intent below. The grant only
            # affects the CLI harness's own allow/deny gate -- it's real
            # and does make "permissive"/"approve" work -- but plan
            # mode's model-level behavior is a DIFFERENT layer this
            # module's own docstring already documented before either
            # tool existed: under plan, Claude drafts a plan and
            # attempts ExitPlanMode instead of executing a tool, and
            # ExitPlanMode is disabled headless, so there's no way to
            # grant the approval it's asking for. JP's real voice UAT
            # confirmed this reliably blocks both artifact-pane tools
            # under plan (docs/ARTIFACT-PANE-SCOPE.md has the full
            # writeup) -- the original reasoning ("an agent that can
            # only PLAN writes should still be able to show a file it
            # already read") was a reasonable INTENT, but this
            # mechanism can't deliver it for plan mode specifically.
            # Left in anyway: harmless where it doesn't help, and does
            # help permissive/approve, so removing it would only lose
            # ground.
            allow.append("mcp__convobox")
        if allow:
            settings.setdefault("permissions", {})["allow"] = allow

        extra_flags: list[str] = []
        if settings:
            if self._settings_path is None:
                fd, path = tempfile.mkstemp(
                    prefix="convobox-claude-settings-", suffix=".json"
                )
                with os.fdopen(fd, "w") as f:
                    json.dump(settings, f)
                self._settings_path = Path(path)
            extra_flags = ["--settings", str(self._settings_path)]
        if self._mcp_url is not None:
            mcp_config = {
                "mcpServers": {
                    "convobox": {
                        "type": "http",
                        "url": self._mcp_url,
                        "headers": {"Authorization": f"Bearer {self._mcp_token}"},
                    }
                }
            }
            extra_flags += ["--mcp-config", json.dumps(mcp_config)]
        return extra_flags

    async def _enumerate_mcp_server_names(self) -> list[str]:
        """Every MCP server this machine's Claude Code install knows
        about, by name -- live-confirmed source of a SEPARATE permission
        gate from --permission-mode.

        Live-confirmed, 2026-07-22: an MCP tool call fails with "Claude
        requested permissions to use mcp__<server>__<tool>, but you
        haven't granted it yet" even under --permission-mode acceptEdits
        -- NOT a hang (the turn ends cleanly, is_error=False, the model
        just reports it can't proceed), but permissive mode's whole point
        ("acts without asking") doesn't hold for MCP tools without an
        explicit grant. --allowedTools does NOT grant this (tried, still
        rejected); a bare "mcp__*" wildcard in --settings permissions.allow
        does NOT work either (tried, still rejected) -- only the exact
        "mcp__<server-name>" (no tool suffix -- confirmed this grants
        every tool on that server, not just one) works.

        `claude mcp list` is the only complete enumeration (confirmed live:
        it includes claude.ai-account-level connectors -- Gmail, Drive,
        Calendar, an ERP connector -- that live outside any local config
        file this adapter could read directly, alongside locally-configured
        servers like a personal Obsidian bridge). OAuth-gated connectors
        ("Needs authentication" in the listing) can't actually be unblocked
        by this grant regardless -- their real gate is a one-time OAuth
        flow this adapter cannot run headless -- but including their names
        anyway is harmless (a no-op grant for a server that's separately
        blocked), so every name found is included rather than trying to
        pre-filter by connection status.

        Best-effort: `claude mcp list` health-checks every server (~3s on
        a real 7-server account, confirmed live) and returns [] on any
        failure (missing CLI, timeout, unexpected output) rather than
        ever blocking startup or crashing over a diagnostic listing.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                self._command[0] if self._command else "claude",
                "mcp",
                "list",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except (OSError, TimeoutError):
            logger.warning("claude mcp list failed; permissive mode will not grant MCP tools", exc_info=True)
            return []
        return _parse_mcp_list_output(stdout.decode(errors="replace"))

    async def _handle_approval_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
        except TimeoutError:
            with contextlib.suppress(OSError):
                writer.close()
            return
        request = _safe_json_loads(line.decode(errors="replace"))
        if request is None:
            # Not a legitimate hook connection (either a bug or another
            # local process probing the port). Deny and drop rather than
            # trust it. Split out from the token check below (rather than
            # one combined `request is None or ...` condition) so mypy can
            # narrow `request` to non-None for every use after this point.
            await self._reject_connection(writer, "unauthorized")
            return
        token = request.get("token")
        # secrets.compare_digest, not `!=` -- this token gates who may
        # answer a pending tool-call approval, so the comparison should be
        # timing-safe on principle even though the realistic exposure is
        # low (a random 128-bit token, loopback-only). compare_digest
        # requires both operands to be str/bytes of a fixed type; the
        # isinstance guard covers a missing/malformed "token" field
        # (None, an int, ...) without raising.
        if not isinstance(token, str) or not secrets.compare_digest(
            token, self._approval_token
        ):
            await self._reject_connection(writer, "unauthorized")
            return
        if self._pending_approval_writer is not None:
            # This adapter's turn model only ever has one tool call in
            # flight at a time, so this should not happen -- answered
            # defensively rather than silently dropped or queued.
            await self._reject_connection(writer, "another approval already pending")
            return
        self._pending_approval_writer = writer
        # Watch for the hook connection dying before a decision arrives
        # (the claude subprocess crashing, the hook script being killed,
        # a network-level reset) -- without this, nothing ever noticed,
        # and _pending_approval_writer stayed set forever, silently
        # auto-denying every later tool call for the rest of the session
        # (see the "another approval already pending" rejection above).
        # Reference kept (not asyncio.ensure_future-and-forget) with a
        # done-callback that surfaces an unexpected exception instead of
        # letting it vanish until GC -- same fix shape as this review's
        # own B1 finding, applied here too. Found via autonomous codebase
        # review, 2026-08-08 (GitHub issue #235, finding A2).
        watcher = asyncio.create_task(
            self._watch_approval_connection_eof(reader, writer)
        )
        watcher.add_done_callback(self._on_approval_watcher_done)
        self._pending_approval_watcher_task = watcher
        tool_name = request.get("tool_name")
        tool_input = request.get("tool_input")
        self._events.put_nowait(
            BackendEvent(
                type=BackendEventType.APPROVAL_REQUEST,
                tool=tool_name if isinstance(tool_name, str) else None,
                tool_input=json.dumps(tool_input) if tool_input is not None else None,
            )
        )

    async def _watch_approval_connection_eof(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(OSError, ConnectionError):
            await reader.read()  # blocks until EOF (b"") or an unexpected send
        # Only clear/deny if THIS connection is still the pending one --
        # by the time EOF fires, a real resolve_pending_approval() call
        # may already have cleared it (the normal case: it closes the
        # writer itself, which is exactly what wakes this read()), or a
        # newer approval may have taken its place. Never touch either.
        if self._pending_approval_writer is writer:
            await self.resolve_pending_approval(False)

    def _on_approval_watcher_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "approval-connection EOF watcher failed unexpectedly",
                exc_info=exc,
            )

    async def _reject_connection(self, writer: asyncio.StreamWriter, reason: str) -> None:
        with contextlib.suppress(OSError):
            writer.write(json.dumps({"decision": "deny", "reason": reason}).encode() + b"\n")
            await writer.drain()
        with contextlib.suppress(OSError):
            writer.close()

    async def resolve_pending_approval(self, approved: bool) -> bool:
        writer = self._pending_approval_writer
        if writer is None:
            return False
        self._pending_approval_writer = None
        # No "reason" on deny: the hook script's own fallback ("denied by
        # voice") already covers it -- a reason here would just double up
        # as "denied by voice: denied by voice" (found live).
        payload = {"decision": "allow"} if approved else {"decision": "deny"}
        try:
            writer.write(json.dumps(payload).encode() + b"\n")
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            logger.warning(
                "failed to deliver the voice approval decision to the pending hook",
                exc_info=True,
            )
        finally:
            with contextlib.suppress(OSError):
                writer.close()
        return True

    # SECURITY EXCEPTION: B101 (assert stripped under python -O), all four
    # asserts below -- type-narrowing assertions on pipes, not security
    # boundaries. Every process this class touches is spawned by
    # _ensure_proc with stdin/stdout/stderr=PIPE, so the streams are
    # non-None by construction; under -O the very next line would raise
    # AttributeError on None instead -- same failure, not a behavior
    # change. Mitigation: single spawn site, private methods only.

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None  # nosec B101 -- spawned with stderr=PIPE
        while True:
            line = await readline_with_stall_diagnostic(
                proc.stderr, proc, "claude_code _drain_stderr",
                busy=self.is_busy,
            )
            if not line:
                return
            logger.debug("claude stderr: %s", line.decode(errors="replace").rstrip())

    async def _write_line(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode() + b"\n"
        proc = await self._ensure_proc()
        assert proc.stdin is not None  # nosec B101 -- spawned with stdin=PIPE
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (ConnectionResetError, BrokenPipeError):
            # The process died but hasn't been reaped, so returncode was
            # still None and _ensure_proc trusted it. Reap it for real,
            # respawn once, and retry -- a second failure is a genuine
            # error that should surface.
            await proc.wait()
            proc = await self._ensure_proc()
            assert proc.stdin is not None  # nosec B101 -- spawned with stdin=PIPE
            proc.stdin.write(data)
            await proc.stdin.drain()

    async def _send_user_message(self, text: str) -> None:
        await self._write_line(
            {
                "type": "user",
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
        )
        self._pending += 1

    async def send_text(self, text: str) -> None:
        await self._send_user_message(text)

    async def send_interject(self, text: str) -> None:
        # Same wire message as send_text: Claude Code's stream-json input
        # has no steer/queue distinction -- a mid-run user message queues
        # as the next turn (confirmed live, see module docstring). Kept as
        # a separate method so the BackendAdapter contract stays uniform
        # and backends with real steering (OpenCode) can honor it.
        await self._send_user_message(text)

    async def send_hard_stop(self) -> None:
        # A pending approval must never survive a hard-stop -- the whole
        # point of a hard-stop is "abort what's happening now," and the
        # tool call that's awaiting approval is exactly that. Without
        # this, a safeword or web Stop during a pending approval left the
        # hook blocked (and every later tool call in the session silently
        # auto-denied) until the gate's own 30s timeout, independent of
        # whatever the hard-stop itself did. Same denial aclose() already
        # does on full teardown; unconditional (checked before the
        # early-return below) so a writer orphaned across an unrelated
        # process restart still gets cleared. Found via autonomous
        # codebase review, 2026-08-08 (GitHub issue #235, finding A2/B4).
        if self._pending_approval_writer is not None:
            await self.resolve_pending_approval(False)
        if self._proc is None or self._proc.returncode is not None:
            # Nothing running; a stray safeword before any send must be a
            # safe no-op (and must not spawn a process just to stop it).
            self._pending = 0
            return
        self._request_seq += 1
        try:
            await self._write_line(
                {
                    "type": "control_request",
                    "request_id": f"convobox-interrupt-{self._request_seq}",
                    "request": {"subtype": "interrupt"},
                }
            )
        except (OSError, ConnectionError):
            logger.warning("claude interrupt write failed", exc_info=True)
        # Queued-but-unstarted messages don't survive an interrupt
        # (still_queued was empty in the live probe), so their result
        # messages will never arrive -- zeroing here instead of waiting
        # for N results that aren't coming. The in-flight turn's own
        # terminal result DOES still arrive; the max(0, ...) guard in
        # events() absorbs that extra decrement.
        self._pending = 0

    def is_busy(self) -> bool:
        if (
            self._pending > 0
            and self._idle_deadline is not None
            and time.monotonic() >= self._idle_deadline
        ):
            logger.warning(
                "claude result arrived but %d send(s) never got their own result "
                "and no turn activity followed for %.0fs -- the CLI folded them "
                "into an earlier turn; treating the backend as idle",
                self._pending, _IDLE_GRACE_S,
            )
            self._pending = 0
            self._idle_deadline = None
        return self._pending > 0

    def background_jobs(self) -> Sequence[BackgroundJob]:
        # Synchronous snapshot of what _observe_background_task_system_message
        # has recorded so far -- no I/O, per BackendAdapter.background_jobs()'s
        # own contract (safe to call from the quit/eject path).
        return tuple(self._background_jobs.values())

    async def stop_background_job(self, job_id: str) -> bool:
        # The only adapter with a real, live-verified per-job stop channel
        # today (control_request {subtype: "stop_task", task_id}) -- see
        # BackendAdapter.stop_background_job()'s own docstring for why this
        # must stay separate from force_kill()/kill_phrase.
        if self._proc is None or self._proc.returncode is not None:
            return False
        if job_id not in self._background_jobs:
            return False
        self._request_seq += 1
        try:
            await self._write_line(
                {
                    "type": "control_request",
                    "request_id": f"convobox-stoptask-{self._request_seq}",
                    "request": {"subtype": "stop_task", "task_id": job_id},
                }
            )
        except (OSError, ConnectionError):
            logger.warning("claude stop_task write failed", exc_info=True)
            return False
        return True

    async def aclose(self) -> None:
        # Terminate the claude subprocess and await it here, while the loop
        # is alive, so its stdin/stdout/stderr pipe transports are closed
        # cleanly. Without this the transports are GC'd after the loop
        # closes and Windows asyncio prints "Event loop is closed" /
        # "unclosed transport" tracebacks on every exit. Idempotent.
        proc, self._proc = self._proc, None
        stderr_task, self._stderr_task = self._stderr_task, None
        reader_task, self._reader_task = self._reader_task, None
        for task in (stderr_task, reader_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        # A pending approval must never be left hanging on a torn-down
        # adapter -- the hook script would otherwise block until its own
        # fail-closed timeout. Deny it now; a real answer just isn't
        # coming.
        if self._pending_approval_writer is not None:
            await self.resolve_pending_approval(False)
        watcher_task, self._pending_approval_watcher_task = (
            self._pending_approval_watcher_task,
            None,
        )
        if watcher_task is not None:
            watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher_task
        server, self._approval_server = self._approval_server, None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
        settings_path, self._settings_path = self._settings_path, None
        if settings_path is not None:
            with contextlib.suppress(OSError):
                settings_path.unlink()
        await self._terminate_and_kill_process(proc)

    async def force_kill(self) -> None:
        # Deliberately skips aclose()'s other teardown (denying a pending
        # approval, closing the approval HTTP server, removing the
        # settings file) -- those aren't part of "make the OS process
        # stop now," and this is expected to be followed by a full normal
        # shutdown (see BackendAdapter.force_kill()'s own docstring),
        # whose own aclose() call moments later is idempotent on an
        # already-dead process and still runs that other teardown then.
        # No session/thread identifier to preserve here unlike codex.py's
        # override -- this adapter runs with --no-session-persistence
        # (see _REQUIRED_FLAGS above), so there's no resumable session for
        # a future Phase 2 to reconnect to even in principle.
        proc, self._proc = self._proc, None
        reader_task, self._reader_task = self._reader_task, None
        if reader_task is not None:
            reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader_task
        await self._terminate_and_kill_process(proc)

    async def _terminate_and_kill_process(
        self, proc: asyncio.subprocess.Process | None
    ) -> None:
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, OSError):
            if proc.stdin is not None:
                proc.stdin.close()  # EOF lets claude exit gracefully
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        """Feeds self._events from the subprocess's stdout -- the other
        source is _handle_approval_connection (the hook TCP server). See
        module docstring's "Refactored events()" paragraph for why this
        can't just be events()'s own loop anymore."""
        assert proc.stdout is not None  # nosec B101 -- spawned with stdout=PIPE
        try:
            while True:
                line = await readline_with_stall_diagnostic(
                    proc.stdout, proc, "claude_code _read_loop",
                    busy=self.is_busy,
                )
                if not line:
                    return
                outer = _safe_json_loads(line.decode(errors="replace"))
                if outer is None:
                    continue
                for event in self._to_backend_events(outer):
                    self._events.put_nowait(event)
        finally:
            self._events.put_nowait(_EOF)

    async def events(self) -> AsyncGenerator[BackendEvent, None]:
        await self._ensure_proc()
        try:
            while True:
                item = await self._events.get()
                if item is _EOF:
                    # Process exited (or closed stdout): terminal for this
                    # generator. _ensure_proc will respawn on next send.
                    return
                yield item  # type: ignore[misc]
        finally:
            # Same last-resort safety net as OpenCodeAdapter: if this
            # generator ends for any reason (process died, consumer
            # cancelled), nothing else would ever clear busy.
            self._pending = 0

    def _to_backend_events(self, outer: dict[str, Any]) -> list[BackendEvent]:
        msg_type = outer.get("type")

        if msg_type in ("assistant", "user"):
            # Real turn activity: the next turn (if any) has started, so
            # the post-result idle countdown no longer applies.
            self._idle_deadline = None

        if msg_type == "assistant":
            events: list[BackendEvent] = []
            for block in _content_blocks(outer):
                block_type = block.get("type")
                if block_type == "text" and block.get("text"):
                    events.append(
                        BackendEvent(type=BackendEventType.TEXT, content=block["text"])
                    )
                elif block_type == "tool_use":
                    tool_input = block.get("input")
                    events.append(
                        BackendEvent(
                            type=BackendEventType.TOOL_CALL,
                            tool=block.get("name"),
                            tool_input=json.dumps(tool_input) if tool_input is not None else None,
                        )
                    )
                    self._stage_artifact_write(block)
                # thinking blocks are deliberately not surfaced: internal
                # deliberation is not something a voice UI should speak.
            return events

        if msg_type == "user":
            # The CLI echoes tool results back as user messages.
            events = []
            for block in _content_blocks(outer):
                if block.get("type") != "tool_result":
                    continue
                events.append(
                    BackendEvent(
                        type=BackendEventType.TOOL_RESULT,
                        tool_output=json.dumps(block.get("content")),
                    )
                )
                artifact = self._resolve_artifact_write(block)
                if artifact is not None:
                    events.append(artifact)
            return events

        if msg_type == "result":
            # One result per turn -- including the interrupted turn's
            # error_during_execution result after a hard stop, which
            # send_hard_stop already accounted for by zeroing _pending
            # (hence the max()).
            self._pending = max(0, self._pending - 1)
            self._idle_deadline = (
                time.monotonic() + _IDLE_GRACE_S if self._pending > 0 else None
            )
            if outer.get("is_error"):
                return [
                    BackendEvent(
                        type=BackendEventType.ERROR,
                        content=str(outer.get("result") or outer.get("subtype") or ""),
                    )
                ]
            return [BackendEvent(type=BackendEventType.DONE)]

        if msg_type == "system":
            self._observe_background_task_system_message(outer)
            return []

        # control_response, rate_limit_event, stream_event (partial
        # chunks), ...: protocol plumbing with no slot in our 5-value
        # model. Narrow on purpose, like OpenCode's mapping.
        return []

    def _observe_background_task_system_message(self, outer: dict[str, Any]) -> None:
        """Side-effects self._background_jobs from one of the four
        background-task ``system`` subtypes -- never emits a BackendEvent;
        background_jobs() is a separate synchronous accessor, not part of
        the events() stream (see docs/BACKGROUND-JOB-OBSERVABILITY-SCOPE.md:
        this must not enter the LLM's own context either).

        Unrecognized subtypes and malformed payloads are silently ignored
        -- this is best-effort observation, and a schema drift here must
        degrade to UNKNOWN/missing data, never raise and break the whole
        read loop over a field this adapter doesn't yet track.
        """
        subtype = outer.get("subtype")
        now = time.time()

        if subtype == "background_tasks_changed":
            # The full current list, every time -- but tasks it lists
            # again just confirm RUNNING; this never removes an entry
            # that already recorded an EXITED/UNKNOWN outcome from
            # task_updated/task_notification, since a task can drop out
            # of this list (finish) before its own task_updated arrives.
            for task in outer.get("tasks") or []:
                task_id = task.get("task_id")
                if not isinstance(task_id, str):
                    continue
                existing = self._background_jobs.get(task_id)
                if existing is not None and existing.state != JobState.RUNNING:
                    continue
                self._background_jobs[task_id] = BackgroundJob(
                    id=task_id,
                    state=JobState.RUNNING,
                    label=str(task.get("description") or task.get("task_type") or task_id),
                    started_at=existing.started_at if existing else now,
                    observed_at=now,
                    source="protocol",
                )
            return

        if subtype == "task_started":
            task_id = outer.get("task_id")
            if not isinstance(task_id, str):
                return
            self._background_jobs[task_id] = BackgroundJob(
                id=task_id,
                state=JobState.RUNNING,
                label=str(outer.get("description") or outer.get("task_type") or task_id),
                started_at=now,
                observed_at=now,
                source="protocol",
            )
            return

        if subtype == "task_updated":
            task_id = outer.get("task_id")
            if not isinstance(task_id, str):
                return
            patch = outer.get("patch") or {}
            status = patch.get("status")
            existing = self._background_jobs.get(task_id)
            # Any status value observed here means Claude Code itself
            # concluded the task -- "completed"/"killed" and anything else
            # this adapter doesn't yet recognize are all treated as
            # EXITED, never left RUNNING on an unrecognized string. Only a
            # genuinely absent status field falls back to UNKNOWN.
            state = JobState.EXITED if status else JobState.UNKNOWN
            self._background_jobs[task_id] = BackgroundJob(
                id=task_id,
                state=state,
                label=existing.label if existing else task_id,
                started_at=existing.started_at if existing else None,
                observed_at=now,
                source="protocol",
            )
            return

        if subtype == "task_notification":
            # Arrives after task_updated for a real completion and mostly
            # reconfirms it; also the only place `summary`/`output_file`
            # show up. Doesn't downgrade an already-EXITED record, and
            # doesn't independently decide EXITED on its own -- task_updated
            # is the one that carries a real status; a notification with
            # no prior task_updated (e.g. this adapter started mid-task)
            # is recorded as UNKNOWN rather than guessed at.
            task_id = outer.get("task_id")
            if not isinstance(task_id, str):
                return
            existing = self._background_jobs.get(task_id)
            if existing is not None and existing.state != JobState.RUNNING:
                return
            self._background_jobs[task_id] = BackgroundJob(
                id=task_id,
                state=JobState.UNKNOWN,
                label=existing.label if existing else str(outer.get("summary") or task_id),
                started_at=existing.started_at if existing else None,
                observed_at=now,
                source="protocol",
            )
            return

    def _stage_artifact_write(self, tool_use_block: dict[str, Any]) -> None:
        """Called for every tool_use block, not just Write/Edit -- narrows
        down to the two whose `input.file_path` is a real file path this
        route can serve, then remembers it by the block's own `id` (the
        SAME id the matching tool_result block references via
        `tool_use_id` -- Anthropic's own tool-use correlation, not
        anything this adapter invented) so the artifact only fires once
        the write is confirmed to have actually happened, not
        optimistically on the call before it's even run.
        """
        if tool_use_block.get("name") not in _ARTIFACT_TOOL_NAMES:
            return
        tool_use_id = tool_use_block.get("id")
        file_path = (tool_use_block.get("input") or {}).get("file_path")
        if not tool_use_id or not isinstance(file_path, str):
            return
        if Path(file_path).suffix.lower() not in ARTIFACT_MEDIA_TYPES:
            return
        self._pending_artifact_writes[tool_use_id] = file_path

    def _resolve_artifact_write(self, tool_result_block: dict[str, Any]) -> BackendEvent | None:
        """The other half of _stage_artifact_write: called for every
        tool_result block. Pops the matching pending write (if any) --
        succeed or fail, it's resolved either way, so a failed write is
        never left staged forever waiting for a tool_use_id that will
        never come back around. `is_error` is Anthropic's own optional
        field on a tool_result block (absent/false means success) --
        checked defensively since this project's own fake CLI fixture
        doesn't model it, but the real wire format can carry it."""
        tool_use_id = tool_result_block.get("tool_use_id")
        file_path = self._pending_artifact_writes.pop(tool_use_id, None) if tool_use_id else None
        if file_path is None or tool_result_block.get("is_error"):
            return None
        artifact_path = self._resolve_artifact_path(file_path)
        if artifact_path is None:
            return None
        return BackendEvent(type=BackendEventType.ARTIFACT, artifact_path=artifact_path)

    def _resolve_artifact_path(self, file_path: str) -> str | None:
        """file_path -> a path relative to working_dir, the same base
        convobox.web.artifacts' serving route resolves against -- or None
        if working_dir isn't configured, or file_path (whether the tool
        reported it absolute or relative) doesn't actually resolve inside
        it. This is independent, redundant fencing on top of that route's
        own check (defense in depth: a bug here must not be the only
        thing standing between an untrusted path and being served)."""
        if self._working_dir is None:
            return None
        base = Path(self._working_dir).resolve()
        raw = Path(file_path)
        absolute = raw.resolve() if raw.is_absolute() else (base / raw).resolve()
        try:
            return str(absolute.relative_to(base))
        except ValueError:
            return None


def _content_blocks(outer: dict[str, Any]) -> list[dict[str, Any]]:
    content = (outer.get("message") or {}).get("content")
    return content if isinstance(content, list) else []


def _safe_json_loads(data: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
