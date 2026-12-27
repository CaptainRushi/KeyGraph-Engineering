"""Read Codex lifecycle hook JSON on stdin and write hook JSON on stdout."""

from contextlib import closing
import json
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "kge"

from . import db, graph, packer, verifier

PATCH_PATH = re.compile(r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_|[._](?:test|spec)\.[^.]+$")
CHECK_STATUS = "KGE_CHECK_EXIT="
COMMANDS = ("hook-session-start", "hook-pre-prompt", "hook-post-tool", "hook-stop", "stats")
NON_EXECUTION_FLAGS = frozenset({
    "--help", "--version", "--collect-only", "--collectonly", "--co", "--list", "--list-tests",
    "--listtests", "--list-test-files", "--listtestfiles", "--dry-run", "--dryrun", "--no-run",
    "--setup-only", "--setup-plan", "--fixtures", "--fixtures-per-test", "--markers", "--if-present",
    "--passwithnotests", "--pass-with-no-tests", "--showconfig", "--show-config", "--listfilesonly",
    "-help", "-list", "-dry-run",
})
ZERO_TEST_OUTPUT = re.compile(r"(?im)^(?:Ran 0 tests?\b|[= ]*no tests (?:ran|found)\b|No test files found\b)")
GO_TEST_SUMMARY = re.compile(r"(?m)^(?:ok|\?)[ \t]*\t[^\n]+")
CARGO_TEST_COUNTS = re.compile(r"(?m)^test result: [^.]+\. (\d+) passed; (\d+) failed;")


def additional_context(event, packet):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": packet}}


def state_key(event):
    session = event.get("session_id", "default")
    if not isinstance(session, str) or not session or len(session) > 128:
        raise ValueError("Invalid hook session_id")
    return "pending:" + session


def session_start(cx, event, cap, window):
    delta = verifier.latest_delta(cx, state_key(event).removeprefix("pending:"))
    return additional_context("SessionStart", packer.pack(db.anchors(cx), token_cap=cap,
                                                           context_window=window, delta=delta))


def pre_prompt(cx, root, event, cap, window, start):
    from . import compiler

    key = state_key(event)
    with db.write(cx):
        previous = db.get_meta(cx, key, {})
        turn_id = event.get("turn_id")
        if turn_id and previous.get("turn_id") == turn_id:
            keywords = previous["keywords"]
            outputs = previous["outputs"]
        else:
            compiled = compiler.compile_prompt(cx, event.get("prompt", "") or "")
            keywords = compiled.keywords
            outputs = compiled.out_tokens
        active = graph.activate(cx, root, keywords, deadline=start + graph.LOOKUP_SECONDS)
        if not turn_id or previous.get("turn_id") != turn_id:
            outputs = tuple(dict.fromkeys(
                (*outputs, *(token for slug in keywords for token in graph.inherit(cx, slug)),
                 *(token for node in active for token in node.out_tokens))
            ))
            db.set_meta(cx, key, {"turn_id": turn_id, "keywords": keywords, "outputs": outputs,
                                 "edits": {}, "evidence": {}, "retries": 0})
    packet = packer.pack(db.anchors(cx), keywords, outputs, active, token_cap=cap, context_window=window)
    return additional_context("UserPromptSubmit", packet)


def command_checks(command):
    if not isinstance(command, str):
        return ()
    try:
        args = shlex.split(command, posix=True)
    except ValueError:
        return ()
    if not args or re.search(r"[;&|<>\n\r`]", command):
        return ()
    python = r"python(?:3(?:\.\d+)?)?"
    if (len(args) >= 5 and re.fullmatch(python, Path(args[0]).name)
        and Path(args[1]).as_posix() == ".kge/kge/cli.py" and args[2:4] == ["check", "--"]):
        args = args[4:]
    if any(arg in ("-h", "-V") or arg.split("=", 1)[0].lower() in NON_EXECUTION_FLAGS for arg in args[1:]):
        return ()
    if args[:2] in (["npm", "test"], ["pnpm", "test"], ["yarn", "test"]) or args[:3] in (
        ["npm", "run", "test"], ["pnpm", "run", "test"], ["yarn", "run", "test"]
    ):
        return ("tests",)
    if args[0] in ("pytest", "vitest") or (
        re.fullmatch(python, Path(args[0]).name) and len(args) >= 3
        and args[1] == "-m" and args[2] in ("unittest", "pytest")
    ) or args[:2] in (["go", "test"], ["cargo", "test"]) or args[:3] == ["uv", "run", "pytest"]:
        return ("tests",)
    if (args[0] == "tsc" or args[:2] in (["npx", "tsc"], ["pnpm", "tsc"])
        or args[:3] in (["npm", "run", "typecheck"], ["pnpm", "run", "typecheck"],
                        ["yarn", "run", "typecheck"]) or args[:2] == ["yarn", "typecheck"]):
        return ("typecheck",)
    return ()


def empty_test_run(output):
    if ZERO_TEST_OUTPUT.search(output):
        return True
    go_results = GO_TEST_SUMMARY.findall(output)
    if go_results and all(line.endswith(("[no test files]", "[no tests to run]")) for line in go_results):
        return True
    cargo_counts = CARGO_TEST_COUNTS.findall(output)
    return bool(cargo_counts and all(count == ("0", "0") for count in cargo_counts))


def tool_observation(root, event):
    if event.get("tool_target_is_remote"):
        return {}, {}
    response = event.get("tool_response")
    tool = event.get("tool_name", "")
    tool_input = event.get("tool_input", {})
    command = tool_input.get("command", tool_input.get("cmd", "")) if isinstance(tool_input, dict) else ""
    if not isinstance(command, str):
        command = ""
    status = None
    edits = {}
    if isinstance(response, dict):
        exit_code = response.get("exit_code")
        if type(exit_code) is int:
            status = "passed" if exit_code == 0 else "failed"
        elif isinstance(response.get("ok"), bool):
            status = "passed" if response["ok"] else "failed"
    elif isinstance(response, str):
        if match := re.search(r"(?m)^(?:Process exited with code |Exit code: )(-?\d+)[ \t]*$",
                              response[:4096].split("\nOutput:", 1)[0]):
            status = "passed" if match[1] == "0" else "failed"
        elif tool == "apply_patch" and response.startswith("Success."):
            status = "passed"
        elif re.search(r"(?:^|\s)\.?/?\.kge/kge/cli\.py\s+check\s+--\s", command):
            if match := re.search(rf"(?m)^{CHECK_STATUS}(-?\d+)\s*\Z", response[-128:]):
                status = "passed" if match[1] == "0" else "failed"

    if status == "passed" and tool == "apply_patch":
        patch = command or (tool_input.get("patch", "") if isinstance(tool_input, dict) else tool_input)
        if isinstance(patch, str):
            previous = None
            for operation, path in PATCH_PATH.findall(patch):
                if operation == "Move to":
                    if previous:
                        edits[previous] = "Delete File" if not TEST_PATH.search(path) else "Move to"
                    edits[path] = "Add File"
                else:
                    edits[path] = operation
                previous = path if operation == "Update File" else None
    if isinstance(response, dict) and status != "failed":
        files = response.get("edited_files", ())
        if isinstance(files, list):
            edits.update((path, "Update File") for path in files if isinstance(path, str))

    relative = {}
    cwd = Path(event.get("cwd") or root)
    for path, operation in list(edits.items())[:64]:
        try:
            path = (cwd / path).resolve().relative_to(root).as_posix()
            relative[db.path_ref(path)] = operation
        except (OSError, RuntimeError, ValueError):
            continue
    shell_tools = ("Bash", "exec_command", "shell_command", "Shell")
    checks = {kind: status for kind in command_checks(command)} if status and tool in shell_tools else {}
    if checks.get("tests") == "passed":
        output = response if isinstance(response, str) else "\n".join(
            value for field in ("output", "stdout", "stderr") if isinstance(value := response.get(field), str)
        )
        if empty_test_run(output):
            checks.pop("tests")
    return relative, checks


def same_turn(state, event):
    return bool(state) and (not event.get("turn_id") or state["turn_id"] == event["turn_id"])


def post_tool(cx, root, event, edits, checks):
    key = state_key(event)
    snapshot = verifier.worktree_fingerprint(root) if "passed" in checks.values() else None
    with db.write(cx):
        state = db.get_meta(cx, key)
        if not same_turn(state, event):
            return {}
        call_id = event.get("tool_use_id")
        if isinstance(call_id, str):
            seen = state.get("observed_tools", [])
            if call_id in seen:
                return {}
            state["observed_tools"] = [*seen[-127:], call_id]
        fingerprints = state.setdefault("check_fingerprints", {})
        if edits:
            state["edits"] = dict(list({**state["edits"], **edits}.items())[:64])
            state["evidence"].pop("tests", None)
            state["evidence"].pop("typecheck", None)
            fingerprints.clear()
            state["evidence"]["deleted_test"] = any(
                operation == "Delete File" and TEST_PATH.search(path)
                for path, operation in state["edits"].items()
            )
        for kind, status in checks.items():
            fingerprints.pop(kind, None)
            if status == "passed" and snapshot is None:
                state["evidence"].pop(kind, None)
                continue
            if status == "passed":
                fingerprints[kind] = snapshot
            state["evidence"][kind] = status
        db.set_meta(cx, key, state)
    return {}


def stop(cx, root, event):
    key = state_key(event)
    pending = db.get_meta(cx, key)
    if not same_turn(pending, event):
        return {}
    snapshot = None
    if any(pending["evidence"].get(kind) == "passed" for kind in ("tests", "typecheck")):
        snapshot = verifier.worktree_fingerprint(root)
    with db.write(cx):
        state = db.get_meta(cx, key)
        if not same_turn(state, event):
            return {}
        fingerprints = state.get("check_fingerprints", {})
        for kind in ("tests", "typecheck"):
            if state["evidence"].get(kind) == "passed" and (
                snapshot is None or fingerprints.get(kind) != snapshot
            ):
                state["evidence"].pop(kind)
                fingerprints.pop(kind, None)
        errors = verifier.verify(state["outputs"], event.get("last_assistant_message") or "",
                                 state["evidence"])
        if errors and state["retries"] < verifier.MAX_RETRIES:
            state["retries"] += 1
            db.set_meta(cx, key, state)
            return {"decision": "block", "reason": " ".join(errors)}
        verifier.checkpoint(cx, root, key.removeprefix("pending:"), state, errors)
        cx.execute("DELETE FROM meta WHERE key=?", (key,))
        if errors:
            return {"systemMessage": "KGE retry limit reached. " + " ".join(errors)}
    return {}


def stats(cx, root):
    database = root / ".kge" / "memory.sqlite"
    return {
        "db_bytes": database.stat().st_size,
        "wal_bytes": sum(path.stat().st_size for path in database.parent.glob("memory.sqlite-wal")),
        "nodes": cx.execute("SELECT count(*) FROM nodes").fetchone()[0],
        "edges": cx.execute("SELECT count(*) FROM edges").fetchone()[0],
        "aliases": cx.execute("SELECT count(*) FROM aliases").fetchone()[0],
        "tier_1": len(db.anchors(cx)), "index_tokens": packer.est_tokens(packer.index_line(db.anchors(cx))),
    }


def main():
    start = time.monotonic()
    if sys.argv[1:3] == ["check", "--"]:
        import subprocess

        if not sys.argv[3:]:
            print("Usage: cli.py check -- COMMAND [ARGS ...]", file=sys.stderr)
            return 2
        try:
            result = subprocess.run(sys.argv[3:], check=False).returncode
        except OSError as error:
            print(f"KGE: {error}", file=sys.stderr)
            result = 127
        # Codex's Bash hook can receive raw output without the process exit code.
        print(f"\n{CHECK_STATUS}{result}", flush=True)
        return result if result >= 0 else 128 - result
    if len(sys.argv) == 2 and sys.argv[1] in COMMANDS:
        return run(sys.argv[1], db.ROOT, packer.DEFAULT_CAP, None, start)
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--root", type=Path, default=db.ROOT)
    parser.add_argument("--token-cap", type=int, default=packer.DEFAULT_CAP)
    parser.add_argument("--context-window", type=int)
    args = parser.parse_args()
    return run(args.command, args.root.resolve(), args.token_cap, args.context_window, start)


def run(command, root, cap, window, start):
    try:
        event = {} if command == "stats" else json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("Expected a JSON object")
        if command == "hook-post-tool":
            edits, checks = tool_observation(root, event)
            if not edits and not checks:
                print("{}")
                return 0
        with closing(db.connect(root)) as cx:
            if command == "hook-session-start":
                result = session_start(cx, event, cap, window)
            elif command == "hook-pre-prompt":
                result = pre_prompt(cx, root, event, cap, window, start)
            elif command == "hook-post-tool":
                result = post_tool(cx, root, event, edits, checks)
            elif command == "hook-stop":
                result = stop(cx, root, event)
            else:
                result = stats(cx, root)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"KGE: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
