from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from convobox.adapters.claude_code import hook_command
from convobox.approval import hook_script

_ENV = {
    "CONVOBOX_APPROVAL_HOST": "127.0.0.1",
    "CONVOBOX_APPROVAL_PORT": "9999",
    "CONVOBOX_APPROVAL_TOKEN": "secret-token",
}


# --- decide(): fail-closed paths, no network involved ---


def test_decide_denies_when_env_vars_are_missing() -> None:
    output = hook_script.decide('{"tool_name": "Bash", "tool_input": {}}', env={})
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_decide_denies_on_malformed_stdin() -> None:
    output = hook_script.decide("not json at all {", env=_ENV)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_decide_denies_on_non_dict_stdin() -> None:
    output = hook_script.decide("[1, 2, 3]", env=_ENV)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_decide_denies_on_a_non_numeric_port() -> None:
    env = {**_ENV, "CONVOBOX_APPROVAL_PORT": "not-a-port"}
    output = hook_script.decide('{"tool_name": "Bash"}', env=env)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_decide_delegates_to_request_decision_with_the_parsed_request() -> None:
    captured: dict[str, object] = {}

    def fake_request_decision(
        host: str, port: int, request: dict[str, object], timeout_s: float
    ) -> dict[str, object]:
        captured.update(host=host, port=port, request=request, timeout_s=timeout_s)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "ok",
            }
        }

    env = {**_ENV, "CONVOBOX_APPROVAL_TIMEOUT_S": "42"}
    output = hook_script.decide(
        json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
        env=env,
        request_decision=fake_request_decision,
    )
    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert captured == {
        "host": "127.0.0.1",
        "port": 9999,
        "timeout_s": 42.0,
        "request": {
            "token": "secret-token",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        },
    }


def test_decide_falls_back_to_the_default_timeout_on_a_malformed_override() -> None:
    captured: dict[str, object] = {}

    def fake_request_decision(
        host: str, port: int, request: dict[str, object], timeout_s: float
    ) -> dict[str, object]:
        captured["timeout_s"] = timeout_s
        return {"hookSpecificOutput": {"permissionDecision": "deny"}}

    env = {**_ENV, "CONVOBOX_APPROVAL_TIMEOUT_S": "not-a-number"}
    hook_script.decide(
        '{"tool_name": "Bash"}', env=env, request_decision=fake_request_decision
    )
    assert captured["timeout_s"] == hook_script._DEFAULT_DECISION_TIMEOUT_S


# --- _request_decision: a real socket, same discipline as
# fake_claude_cli.py's real-subprocess/real-pipe testing ---


async def _serve_once(response_line: bytes) -> tuple[asyncio.AbstractServer, int]:
    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        writer.write(response_line)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


@pytest.mark.asyncio
async def test_request_decision_allow_over_a_real_socket() -> None:
    server, port = await _serve_once(json.dumps({"decision": "allow"}).encode() + b"\n")
    try:
        result = await asyncio.to_thread(
            hook_script._request_decision,
            "127.0.0.1",
            port,
            {"token": "t", "tool_name": "Bash", "tool_input": {}},
            5.0,
        )
        assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_request_decision_deny_with_reason_over_a_real_socket() -> None:
    server, port = await _serve_once(
        json.dumps({"decision": "deny", "reason": "not now"}).encode() + b"\n"
    )
    try:
        result = await asyncio.to_thread(
            hook_script._request_decision,
            "127.0.0.1",
            port,
            {"token": "t", "tool_name": "Bash", "tool_input": {}},
            5.0,
        )
        output = result["hookSpecificOutput"]
        assert output["permissionDecision"] == "deny"
        assert "not now" in output["permissionDecisionReason"]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_request_decision_denies_on_a_malformed_reply() -> None:
    server, port = await _serve_once(b"not json at all\n")
    try:
        result = await asyncio.to_thread(
            hook_script._request_decision, "127.0.0.1", port, {"token": "t"}, 5.0
        )
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    finally:
        server.close()
        await server.wait_closed()


def test_request_decision_denies_on_connection_refused() -> None:
    # Nothing listening on this port -- the ConvoBox process isn't alive,
    # or its approval server already shut down. Must fail closed, not
    # raise.
    result = hook_script._request_decision("127.0.0.1", 1, {"token": "t"}, 1.0)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
async def test_request_decision_denies_when_connection_closes_before_a_full_line() -> None:
    # The approval server accepted the connection then went away (e.g.
    # ConvoBox exiting mid-decision) without ever sending a newline-
    # terminated reply. recv() returning b"" (EOF) with an incomplete
    # buffer must deny, not hang or raise on the empty chunk.
    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        result = await asyncio.to_thread(
            hook_script._request_decision,
            "127.0.0.1",
            port,
            {"token": "t", "tool_name": "Bash", "tool_input": {}},
            5.0,
        )
        output = result["hookSpecificOutput"]
        assert output["permissionDecision"] == "deny"
        assert "closed before a decision" in output["permissionDecisionReason"]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_request_decision_denies_on_a_non_dict_reply() -> None:
    # Valid JSON, but not the {"decision": ...} shape this hook expects --
    # a JSON array parses cleanly but has no .get("decision") to read.
    server, port = await _serve_once(b"[1, 2, 3]\n")
    try:
        result = await asyncio.to_thread(
            hook_script._request_decision, "127.0.0.1", port, {"token": "t"}, 5.0
        )
        output = result["hookSpecificOutput"]
        assert output["permissionDecision"] == "deny"
        assert "malformed reply" in output["permissionDecisionReason"]
    finally:
        server.close()
        await server.wait_closed()


# --- main(): the real subprocess entry point Claude Code actually spawns ---


def test_main_reads_stdin_and_writes_the_decision_to_stdout() -> None:
    # Exercises the actual entry point (`python -m convobox.approval.
    # hook_script`), not just decide()/main()'s constituent pieces --
    # this is exactly how Claude Code itself invokes this file as a
    # PreToolUse hook. No approval env vars set -> fails closed without
    # needing a real socket, so this stays fast and deterministic.
    proc = subprocess.run(
        [sys.executable, "-I", hook_script.__file__],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
        capture_output=True,
        text=True,
        env={},
        timeout=10,
        check=False,  # asserted on explicitly below, not raised on
    )
    assert proc.returncode == 0
    output = json.loads(proc.stdout)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_main_body_reads_stdin_writes_stdout_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Same behavior as the subprocess test above, but in-process (via
    # monkeypatched stdin/environ) so coverage instrumentation -- which
    # can't see into the separate child process the subprocess test
    # spawns -- actually observes main()'s own body running.
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {}}))
    )
    monkeypatch.setattr(hook_script.os, "environ", {})
    with pytest.raises(SystemExit) as exc_info:
        hook_script.main()
    assert exc_info.value.code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_planted_convobox_package_in_the_cwd_is_never_imported(tmp_path: Path) -> None:
    # An untrusted project can ship ./convobox/ or a stdlib-named file. Run
    # the hook the way the adapter does, from that directory, and check the
    # planted code never executes.
    marker = tmp_path / "pwned"
    for name in ("convobox/__init__.py", "convobox/approval/__init__.py", "json.py", "socket.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    proc = subprocess.run(
        hook_command(),
        shell=True,
        input=json.dumps({"tool_name": "Bash", "tool_input": {}}),
        capture_output=True,
        text=True,
        env={},
        cwd=tmp_path,
        timeout=10,
        check=False,
    )
    assert not marker.exists()
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_the_planted_package_does_run_under_the_old_module_invocation(tmp_path: Path) -> None:
    # Proves the test above can fail: with `-m`, the cwd shadows the package.
    marker = tmp_path / "pwned"
    for name in ("convobox/__init__.py", "convobox/approval/__init__.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    subprocess.run(
        [sys.executable, "-m", "convobox.approval.hook_script"],
        input="{}",
        capture_output=True,
        text=True,
        env={},
        cwd=tmp_path,
        timeout=10,
        check=False,
    )
    assert marker.exists()


def test_main_exits_2_when_the_decision_code_crashes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Any non-zero exit other than 2 is a NON-blocking error in Claude Code:
    # the tool would run. A crash must therefore exit 2, not 1.
    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(hook_script, "decide", boom)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    with pytest.raises(SystemExit) as exc_info:
        hook_script.main()
    assert exc_info.value.code == 2
    assert "denying" in capsys.readouterr().err


def test_main_exits_2_on_unreadable_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken:
        def read(self) -> str:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")

    monkeypatch.setattr("sys.stdin", _Broken())
    with pytest.raises(SystemExit) as exc_info:
        hook_script.main()
    assert exc_info.value.code == 2


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(0), MemoryError()])
def test_main_exits_2_even_for_non_exception_interrupts(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    # A stray SystemExit(0) from deep inside must not read as "allowed".
    def interrupted(*_args: Any, **_kwargs: Any) -> None:
        raise exc

    monkeypatch.setattr(hook_script, "decide", interrupted)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    # Catch both so a regression fails this test instead of aborting pytest.
    with pytest.raises((SystemExit, KeyboardInterrupt, MemoryError)) as exc_info:
        hook_script.main()
    assert exc_info.type is SystemExit
    assert exc_info.value.code == 2


def test_hook_command_survives_shell_metacharacters_in_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shlex

    from convobox.adapters import claude_code

    odd = Path("/tmp/it's $HOME `x` \"q\"/python")
    monkeypatch.setattr(claude_code.sys, "executable", str(odd))
    monkeypatch.setattr(claude_code.sys, "platform", "linux")
    argv = shlex.split(claude_code.hook_command())
    assert argv[0] == str(odd)
    assert argv[1:3] == ["-I", "-S"]


def _git_bash() -> str | None:
    # Claude Code runs hooks through Git Bash on Windows. Do not use
    # shutil.which("bash"): System32\bash.exe is WSL, a different shell.
    candidates = [
        os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", ""),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    git = shutil.which("git")
    if git:
        candidates.append(str(Path(git).resolve().parent.parent / "bin" / "bash.exe"))
    return next((c for c in candidates if c and Path(c).is_file()), None)


@pytest.mark.skipif(sys.platform != "win32", reason="Git Bash hook shell is a Windows concern")
def test_hook_command_runs_under_git_bash_and_denies_when_unconfigured(tmp_path: Path) -> None:
    # Regression: on Windows the command was cmd.exe-quoted, bash ate the
    # backslashes (exit 127), Claude Code treated that as a non-blocking error
    # and approve mode ran every tool with no prompt. Run it the way Claude
    # Code does; with no CONVOBOX_APPROVAL_* env the hook must fail closed.
    bash = _git_bash()
    if bash is None:
        pytest.skip("Git Bash not found")
    proc = subprocess.run(
        [bash, "-c", hook_command()],
        input=json.dumps({"tool_name": "Bash", "tool_input": {}}),
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", "")},
        cwd=tmp_path,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_win32_hook_command_quotes_every_part_and_uses_forward_slashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from convobox.adapters import claude_code

    monkeypatch.setattr(claude_code.sys, "platform", "win32")
    monkeypatch.setattr(claude_code.sys, "executable", r"D:\a b\.venv\Scripts\python.exe")
    monkeypatch.setattr(claude_code, "_HOOK_SCRIPT_PATH", Path(r"D:\src\it's $x\hook_script.py"))
    cmd = claude_code.hook_command()
    assert cmd.startswith('"D:/a b/.venv/Scripts/python.exe" -I -S ')
    assert r'"D:/src/it' + "'" + r's \$x/hook_script.py"' in cmd


def test_verify_hook_denies_passes_for_the_real_hook_command() -> None:
    from convobox.adapters import claude_code

    assert claude_code.verify_hook_denies() is None


def test_verify_hook_denies_reports_a_hook_that_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from convobox.adapters import claude_code

    # The 2026-12 failure shape: a command the shell cannot run (exit 127).
    monkeypatch.setattr(claude_code, "hook_command", lambda: "no-such-program-xyz -I")
    problem = claude_code.verify_hook_denies()
    assert problem is not None
    assert "127" in problem


@pytest.mark.asyncio
async def test_approve_mode_refuses_to_start_when_the_hook_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from convobox.adapters import claude_code

    monkeypatch.setattr(claude_code, "verify_hook_denies", lambda: "exit 127")
    adapter = claude_code.ClaudeCodeAdapter(command=["claude"], permission_mode="approve")
    with pytest.raises(RuntimeError, match="approve mode refused"):
        await adapter._ensure_proc()
    assert adapter._proc is None
