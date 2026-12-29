"""Read Codex lifecycle hook JSON on stdin and write hook JSON on stdout."""

import json
from pathlib import Path
import sys
import time

_source_script = not __package__
if _source_script:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "kge"

_fast_payload = None
if (_source_script and len(sys.argv) == 2 and sys.argv[1].startswith("hook-")
        and sys.argv[1] != "hook-yaml"):
    _root = Path(__file__).resolve().parents[2]
    if (_root / ".kge" / "hook.sock").is_socket():
        from . import daemon

        _client = daemon.connect(_root)
        if _client:
            try:
                _fast_payload = sys.stdin.buffer.read()
                _event = json.loads(_fast_payload)
            except (OSError, ValueError) as _error:
                _client.close()
                print(f"KGE: {_error}", file=sys.stderr)
                raise SystemExit(1)
            if _answer := daemon.forward(_client, sys.argv[1], 280, None, _event):
                if _answer.get("memory_applied"):
                    _result = _answer["result"]
                else:
                    from . import hook_memory

                    _result = hook_memory.finish(
                        sys.argv[1], _root, _event, _answer["result"], 280, None,
                        retry_accepted=bool(_answer.get("retry_accepted")),
                    )
                print(json.dumps(_result, ensure_ascii=False))
                raise SystemExit(0)

from contextlib import closing, nullcontext
import re
import shlex
import sqlite3

from . import __version__, db, graph, packer, project, verifier

PATCH_PATH = re.compile(r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
TEST_PATH = db.TEST_PATH
CHECK_STATUS = "KGE_CHECK_EXIT="
PYTHON = re.compile(r"(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?", re.IGNORECASE)
HOOKS = ("hook-session-start", "hook-pre-prompt", "hook-post-tool", "hook-stop")
COMMANDS = (*HOOKS, "stats", "cochange", "daemon", "import-graphify", "graphify-index", "graphify-query",
            "work-save", "work-resume")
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


def session_start(cx, event, cap, window, root=db.ROOT):
    session = state_key(event).removeprefix("pending:")
    scope = db.branch(root)
    with db.write(cx):
        cache = db.session_cache(cx, session)
        if event.get("source") in ("compact", "clear") or cache.get("scope") != scope:
            cache = {"scope": scope}
        anchors = index_anchors(cx, cache, scope)
        db.save_cache(cx, session, cache)
    delta = verifier.latest_delta(cx, session, scope)
    packet = packer.pack(anchors, token_cap=cap, context_window=window, delta=delta)
    if event.get("source") != "clear":
        from . import work

        packet = work.context(cx, root, session, packet, cap, window)
    return additional_context("SessionStart", packet)


def index_anchors(cx, cache, scope):
    cache["anchors"] = packer.stable_anchors(db.anchors(cx, scope), cache.get("anchors", ()))
    return [{"slug": slug, "score": score} for slug, score in cache["anchors"]]


def pre_prompt(cx, root, event, cap, window, start):
    from . import compiler

    key = state_key(event)
    session = key.removeprefix("pending:")
    prompt = event.get("prompt", "") or ""
    scope = db.branch(root)
    with db.write(cx):
        previous = db.get_meta(cx, key, {})
        turn_id = event.get("turn_id")
        replay = bool(turn_id and previous.get("turn_id") == turn_id and previous.get("scope") == scope)
        if replay:
            state = previous
            keywords, outputs = state["keywords"], state["outputs"]
        else:
            compiled = compiler.compile_prompt(cx, prompt, scope)
            keywords = compiled.keywords
            outputs = compiled.out_tokens
            state = {"turn_id": turn_id, "keywords": keywords, "scope": scope,
                     "edits": {}, "evidence": {}, "retries": 0}
            if not keywords and not verifier.error_signature(prompt)[0]:
                state["shadow"] = compiler.shadow_phrases(prompt)
                if state["shadow"]:
                    state["shadow_files"] = verifier.shadow_snapshot(cx, root, scope)
        active = graph.activate(cx, root, keywords, deadline=start + graph.LOOKUP_SECONDS, scope=scope)
        if not replay:
            outputs = tuple(dict.fromkeys(
                (*outputs, *(token for slug in keywords for token in graph.inherit(cx, slug, scope)),
                 *(token for node in active for token in node.out_tokens))
            ))
            state["outputs"] = outputs
        cache = db.session_cache(cx, session)
        if cache.get("scope") != scope:
            cache = {"scope": scope}
        seen = cache.get("seen", {})
        anchors = index_anchors(cx, cache, scope)
        risk = (bool(outputs) or any(node.stale or node.kind == "dead_end" or node.slug.startswith("hint:")
                                     or (node.slug in keywords and node.kind in ("decision", "invariant")
                                         and (node.ok_note or node.fail_note)) for node in active)
                or bool(verifier.error_signature(prompt)[0]) or cache.get("failed", False))
        emitted = {}
        packet = packer.pack(anchors, keywords, outputs, active, token_cap=cap, context_window=window,
                             seen={} if replay else seen, emitted=emitted, routine=not risk)
        injected = state.get("injected", [])
        new_hits = [slug for slug in emitted if slug not in injected]
        cx.executemany("UPDATE nodes SET recall_hits=recall_hits+1,injected_count=injected_count+1 WHERE slug=?",
                       ((slug,) for slug in new_hits))
        state["injected"] = [*injected, *new_hits]
        for slug, digest in emitted.items():
            if digest:
                seen.pop(slug, None)
                seen[slug] = digest
        cache["seen"] = dict(list(seen.items())[-128:])
        db.save_cache(cx, session, cache)
        if not replay:
            patterns = verifier.file_globs(outputs)
            if patterns:
                state["outside"] = verifier.worktree_fingerprint(root, ignore=patterns, timeout=1)
        db.set_meta(cx, key, state)
    return additional_context("UserPromptSubmit", packet)


def _parse_runner(command):
    if not isinstance(command, str) or re.search(r"[\n\r`]|\$\(", command):
        return [], ""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        args = list(lexer)
    except ValueError:
        return [], ""
    if len(args) >= 4 and args[0] == "cd" and args[2] == "&&":
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", args[1]) or args[1].startswith(("/", "-")) or ".." in args[1].split("/"):
            return [], ""
        args = args[3:]
    if args[-3:] == ["2", ">&", "1"]:
        args = args[:-3]
    tail_cmd = ""
    if "|" in args:
        bar = args.index("|")
        tail = args[bar + 1:]
        if not tail or tail[0] not in ("tail", "head") or not re.fullmatch(
            r"(?:-n \+?\d{1,6}|-\d{1,6})?", " ".join(tail[1:])
        ):
            return [], ""
        tail_cmd = tail[0]
        args = args[:bar]
        if args[-3:] == ["2", ">&", "1"]:
            args = args[:-3]
    if any(re.fullmatch(r"[;&|<>()]+", arg) for arg in args):
        return [], ""
    return args, tail_cmd


def safe_runner(command):
    args, tail_cmd = _parse_runner(command)
    return args, bool(tail_cmd)


def kge_launcher_size(args):
    if args and Path(args[0]).name.casefold() in ("kge", "kge.exe"):
        return 1
    if len(args) >= 2 and PYTHON.fullmatch(Path(args[0]).name):
        if Path(args[1]).parts[-3:] == (".kge", "kge", "cli.py"):
            return 2
        if args[1:3] == ["-m", "kge.cli"]:
            return 3
    return 0


def wrapped_runner(args):
    size = kge_launcher_size(args)
    return bool(size and args[size:size + 2] == ["check", "--"] and len(args) > size + 2)


def verified_runner(args):
    size = kge_launcher_size(args)
    return bool(size and args[size:size + 1] == ["verify"] and "--" in args[size + 1:])


def runner_checks(args):
    if not args:
        return ()
    if wrapped_runner(args):
        args = args[kge_launcher_size(args) + 2:]
    elif verified_runner(args):
        args = args[args.index("--", kge_launcher_size(args) + 1) + 1:]
    if not args:
        return ()
    if any(arg in ("-h", "-V") or arg.split("=", 1)[0].lower() in NON_EXECUTION_FLAGS for arg in args[1:]):
        return ()
    if args[:2] in (["npm", "test"], ["pnpm", "test"], ["yarn", "test"]) or args[:3] in (
        ["npm", "run", "test"], ["pnpm", "run", "test"], ["yarn", "run", "test"]
    ):
        return ("tests",)
    if args[0] in ("pytest", "vitest") or (
        PYTHON.fullmatch(Path(args[0]).name) and len(args) >= 3
        and args[1] == "-m" and args[2] in ("unittest", "pytest")
    ) or args[:2] in (["go", "test"], ["cargo", "test"]) or args[:3] == ["uv", "run", "pytest"]:
        return ("tests",)
    if (args[0] == "tsc" or args[:2] in (["npx", "tsc"], ["pnpm", "tsc"])
        or args[:3] in (["npm", "run", "typecheck"], ["pnpm", "run", "typecheck"],
                        ["yarn", "run", "typecheck"]) or args[:2] == ["yarn", "typecheck"]):
        return ("typecheck",)
    return ()


def command_checks(command):
    args, _ = safe_runner(command)
    return runner_checks(args)


def empty_test_run(output):
    if ZERO_TEST_OUTPUT.search(output):
        return True
    go_results = GO_TEST_SUMMARY.findall(output)
    if go_results and all(line.endswith(("[no test files]", "[no tests to run]")) for line in go_results):
        return True
    cargo_counts = CARGO_TEST_COUNTS.findall(output)
    return bool(cargo_counts and all(count == ("0", "0") for count in cargo_counts))


def tool_output(response):
    if isinstance(response, str):
        return response
    if not isinstance(response, dict):
        return ""
    return "\n".join(
        value for field in ("output", "stdout", "stderr") if isinstance(value := response.get(field), str)
    )


PYTEST_COUNT = (
    r"(?:[1-9]\d*\s+(?:passed|skipped|deselected|xfailed|xpassed|warnings?|rerun|subtests passed)"
    r"|0\s+(?:failed|errors?|passed|skipped|deselected|xfailed|xpassed|warnings?))"
)
PYTEST_SUMMARY = re.compile(
    rf"^[= ]*{PYTEST_COUNT}(?:,\s*{PYTEST_COUNT})*\s+in\s+[\d.]+s(?:\s*\([^)]*\))?[ =]*$",
    re.IGNORECASE,
)


def reported_status(output, wrapped, *, truncated_tail=False):
    # The pipeline exit code belongs to head/tail, so require the runner's own receipt or summary.
    marker = re.search(rf"(?m)^{CHECK_STATUS}(-?\d+)[ \t]*$", output) if wrapped else None
    if marker:
        return "passed" if marker[1] == "0" else "failed"
    if re.search(
        r"(?im)^(?:FAILED|ERROR|ERRORS)\b|\b[1-9]\d*\s+(?:failed|errors?)\b|^FAIL(?:\s|$)|\btest result:\s*FAILED\b",
        output,
    ):
        return "failed"
    if truncated_tail:
        return None
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    tail_text = "\n".join(lines[-2:])
    if re.fullmatch(r"Ran [1-9]\d* tests? in [\d.]+s\nOK(?:\s*\([^)]*\))?", tail_text, re.IGNORECASE):
        if not re.search(r"\b(?:failures|errors)=[1-9]", tail_text, re.IGNORECASE):
            return "passed"
    last = lines[-1]
    if PYTEST_SUMMARY.fullmatch(last) and re.search(r"\b[1-9]\d*\s+passed\b", last, re.IGNORECASE):
        return "passed"
    if re.fullmatch(r"test result:\s*ok\.\s*[1-9]\d*\s+passed;\s*0\s+failed;\s*.*", last, re.IGNORECASE):
        return "passed"
    window = "\n".join(lines[-6:])
    if re.search(r"(?m)^(?:Time|Duration)\b", window) and re.search(
        r"(?m)^Tests:?\s+[^\n]*\b[1-9]\d*\s+passed\b", window
    ):
        return "passed"
    return None


def tool_command(event):
    tool_input = event.get("tool_input", {})
    command = tool_input.get("command", tool_input.get("cmd", "")) if isinstance(tool_input, dict) else ""
    return command if isinstance(command, str) else ""


def tool_observation(root, event):
    if event.get("tool_target_is_remote"):
        return {}, {}
    response = event.get("tool_response")
    tool = event.get("tool_name", "")
    tool_input = event.get("tool_input", {})
    command = tool_command(event)
    status = None
    edits = {}
    shell_tools = ("Bash", "exec_command", "shell_command", "Shell")
    args, tail_cmd = _parse_runner(command) if tool in shell_tools else ([], "")
    piped = bool(tail_cmd)
    wrapped = wrapped_runner(args)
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
        elif wrapped:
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
    kinds = runner_checks(args)
    checks = {}
    if kinds:
        output = tool_output(response)
        if verified_runner(args):
            from . import verification

            match = re.search(rf"(?m)^{verification.MARKER}(passed|failed)\s*\Z", output[-256:])
            status = ("failed" if status == "failed" else match[1]) if match else None
        elif (piped and status != "failed") or status is None:
            status = reported_status(output, wrapped, truncated_tail=tail_cmd == "head")
        if status and not (status == "passed" and "tests" in kinds and empty_test_run(output)):
            checks = dict.fromkeys(kinds, status)
    return relative, checks


def same_turn(state, event):
    return bool(state) and (not event.get("turn_id") or state["turn_id"] == event["turn_id"])


def observed_pin(event):
    name = event.get("tool_name", "")
    tool = event.get("tool_input")
    response = event.get("tool_response")
    if (name != "kge_pin" and not name.endswith("__kge__kge_pin")) or event.get("tool_target_is_remote"):
        return ""
    if not isinstance(tool, dict) or not isinstance(response, dict):
        return ""
    result = response.get("structuredContent", response)
    if not isinstance(result, dict) or not result.get("stored") or response.get("isError"):
        return ""
    try:
        return db.slug_id(result.get("slug") or tool.get("slug"))
    except ValueError:
        return ""


def post_tool(cx, root, event, edits, checks):
    key = state_key(event)
    snapshot = verifier.worktree_fingerprint(root) if "passed" in checks.values() else None
    if snapshot:
        args, _ = _parse_runner(tool_command(event))
        if verified_runner(args) and not has_current_receipt(cx, root, event, args, snapshot):
            checks = {kind: status for kind, status in checks.items() if status != "passed"}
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
        pin = observed_pin(event)
        if pin:
            state["pins"] = list(dict.fromkeys([*state.get("pins", ()), pin]))[-8:]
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
            if status == "failed":
                response = event.get("tool_response")
                exit_code = response.get("exit_code") if isinstance(response, dict) else None
                slug, repeated = verifier.remember_failure(cx, root, state, tool_output(response), kind, exit_code)
                if slug:
                    state["failures"] = list(dict.fromkeys([*state.get("failures", ()), slug]))[-8:]
                if repeated:
                    state["repeat_failure"] = True
        db.set_meta(cx, key, state)
    return {}


def has_current_receipt(cx, root, event, args, snapshot):
    import argparse

    from . import verification

    launcher_size = kge_launcher_size(args)
    separator = args.index("--", launcher_size + 1)
    parser = verification_parser("verify", for_hook=True)
    try:
        options, unknown = parser.parse_known_args(args[launcher_size + 1:separator])
        tool_input = event.get("tool_input", {})
        cwd = (root / (tool_input.get("workdir") or event.get("cwd") or ".")).resolve()
        command = tool_command(event)
        if match := re.match(r"\s*cd\s+([A-Za-z0-9_./-]+)\s+&&", command):
            cwd /= match[1]
        if options.root is not None:
            check_root = (cwd / options.root).resolve()
        elif launcher_size == 2:
            check_root = (cwd / args[1]).resolve().parents[2]
        else:
            check_root = project.git_root(cwd)
        if unknown or check_root != root:
            return False
        receipt = verification.lookup(cx, root, db.work_scope(root), args[separator + 1:],
                                      task=options.task, cwd=cwd)
        return bool(receipt and receipt["result"] == "passed" and receipt["snapshot"] == snapshot)
    except (argparse.ArgumentError, IndexError, OSError, TypeError, ValueError):
        return False


def stop(cx, root, event, *, accepted=None):
    key = state_key(event)
    pending = db.get_meta(cx, key)
    if not same_turn(pending, event):
        return {}
    snapshot = None
    if any(pending["evidence"].get(kind) == "passed" for kind in ("tests", "typecheck")):
        snapshot = verifier.worktree_fingerprint(root)
    patterns = verifier.file_globs(pending["outputs"])
    outside = verifier.worktree_fingerprint(root, ignore=patterns, timeout=1) if patterns else None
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
        evidence = state["evidence"]
        contract_evidence = dict(evidence, changed_files=state["edits"])
        if patterns:
            contract_evidence["outside_files_changed"] = outside is None or outside != state.get("outside")
        errors = verifier.verify(state["outputs"], event.get("last_assistant_message") or "", contract_evidence)
        if state.get("repeat_failure") and "failed" in evidence.values() and not state.get("warned"):
            errors.append("Repeated failure detected. Change approach before retrying.")
            state["warned"] = True
        if errors and state["retries"] < verifier.MAX_RETRIES:
            state["retries"] += 1
            db.set_meta(cx, key, state)
            return {"decision": "block", "reason": " ".join(errors)}
        if accepted is not None and not errors and state["retries"] > 0:
            accepted.append(True)
        verifier.checkpoint(cx, root, key.removeprefix("pending:"), state, errors)
        cx.execute("DELETE FROM meta WHERE key=?", (key,))
        if errors:
            return {"systemMessage": "KGE retry limit reached. " + " ".join(errors)}
    return {}


def stats(cx, root):
    database = root / ".kge" / "memory.sqlite"
    branch_anchors = db.anchors(cx, db.branch(root))
    return {
        "db_bytes": database.stat().st_size,
        "wal_bytes": sum(path.stat().st_size for path in database.parent.glob("memory.sqlite-wal")),
        "nodes": cx.execute("SELECT count(*) FROM nodes").fetchone()[0],
        "edges": cx.execute("SELECT count(*) FROM edges").fetchone()[0],
        "aliases": cx.execute("SELECT count(*) FROM aliases").fetchone()[0],
        "tier_1": len(branch_anchors), "index_tokens": packer.est_tokens(packer.index_line(branch_anchors)),
    }


def main(default_root=None):
    start = time.monotonic()
    if sys.platform == "win32":
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--version"]:
        print(f"kge {__version__}")
        return 0
    if len(sys.argv) > 1 and sys.argv[1] in ("doctor", "setup"):
        from . import onboarding

        return onboarding.main(sys.argv[1:], source_root=default_root)
    if len(sys.argv) > 1 and (
        sys.argv[1].startswith("kge_")
        or sys.argv[1] in ("hook-yaml", "save", "show", "label", "labels", "reindex", "semantic-status")
    ):
        return yaml_main(default_root)
    if len(sys.argv) > 1 and sys.argv[1] in ("verify", "check-status"):
        return verification_main(default_root)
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
    if default_root is not None and len(sys.argv) == 2 and sys.argv[1] in (*HOOKS, "stats", "cochange"):
        return run(sys.argv[1], default_root, packer.DEFAULT_CAP, None, start)
    if default_root is not None and sys.argv[1:] == ["daemon"]:
        return daemon_main(default_root, 600)
    import argparse

    parser = argparse.ArgumentParser(
        description="Local repository memory for coding agents",
        epilog="Start with 'kge doctor' and 'kge setup CLIENT'. Other commands include kge_recall, "
               "kge_compress_session, check, verify, check-status, and --version.",
    )
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("source", nargs="?")
    parser.add_argument("--root", type=Path, default=default_root)
    parser.add_argument("--token-cap", type=int, default=packer.DEFAULT_CAP)
    parser.add_argument("--context-window", type=int)
    parser.add_argument("--idle-seconds", type=float, default=600)
    parser.add_argument("--source-id", help="Stable name for a Graphify import across different export paths")
    parser.add_argument("--kind", default="callers", choices=("callers", "callees", "tests", "impact"))
    parser.add_argument("--depth", type=int, default=1)
    parser.add_argument("--limit", type=int, default=25)
    args = parser.parse_intermixed_args()
    try:
        root = project.resolve(args.root)
    except (OSError, ValueError) as error:
        parser.exit(1, f"KGE: {error}\n")
    if args.command == "daemon":
        return daemon_main(root, args.idle_seconds)
    if args.command in ("work-save", "work-resume"):
        from . import work

        try:
            with closing(db.connect(root)) as cx:
                if args.command == "work-save":
                    if args.source is None:
                        parser.error("work-save requires a task ID and a JSON object on stdin")
                    raw = sys.stdin.buffer.read(16 * 1024 + 1)
                    if len(raw) > 16 * 1024:
                        raise ValueError("Checkpoint JSON exceeds 16 KiB")
                    fields = json.loads(raw)
                    if not isinstance(fields, dict):
                        raise ValueError("Expected a checkpoint JSON object")
                    result = work.save(cx, root, args.source, **fields)
                else:
                    result = work.resume(cx, root, args.source)
        except (OSError, ValueError, TypeError, sqlite3.Error) as error:
            print(f"KGE: {error}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command in ("import-graphify", "graphify-index", "graphify-query"):
        if args.command == "graphify-index" and args.source is not None:
            parser.error("graphify-index takes the repository from --root or the installed checkout")
        if args.command in ("import-graphify", "graphify-query") and not args.source:
            parser.error("Expected a JSON export for import-graphify or a symbol for graphify-query")
        from . import import_hints, source_graph
        import subprocess

        try:
            if args.command == "graphify-index":
                subprocess.run(["graphify", "extract", ".", "--code-only"], cwd=root,
                               stdout=sys.stderr, check=True)
                source = root / "graphify-out" / "graph.json"
            elif args.command == "import-graphify":
                source = Path(args.source)
            with closing(db.connect(root)) as cx:
                if args.command == "graphify-query":
                    result = source_graph.query(cx, db.branch(root), args.source, args.kind, args.depth, args.limit)
                else:
                    result = import_hints.import_graphify(cx, source, root, source_id=args.source_id)
                db.maintain(cx, root)
        except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
            print(f"KGE: {error}", file=sys.stderr)
            return 1
        print(json.dumps(result))
        return 0
    if args.source is not None:
        parser.error("Unexpected positional argument")
    return run(args.command, root, args.token_cap, args.context_window, start)


def verification_parser(command, *, for_hook=False):
    import argparse

    parser = argparse.ArgumentParser(prog=command, add_help=not for_hook, allow_abbrev=False,
                                     exit_on_error=not for_hook,
                                     usage=f"{command} [--root ROOT] [--task TASK] -- COMMAND [ARG ...]")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--task")
    return parser


def verification_main(default_root=None):
    from . import verification

    command, *arguments = sys.argv[1:]
    parser = verification_parser(command)
    options = parser.parse_args(arguments[:arguments.index("--")] if "--" in arguments else arguments)
    if "--" not in arguments or not (argv := arguments[arguments.index("--") + 1:]):
        parser.error("Pass the exact command and arguments after --")
    kinds = runner_checks(argv)
    if not kinds or wrapped_runner(argv) or verified_runner(argv):
        parser.error("Expected a supported test or typecheck runner")
    try:
        root, cwd = project.resolve(options.root or default_root), Path.cwd().resolve()
        if command == "verify":
            return verification.verify(root, argv, kinds[0], task=options.task, cwd=cwd)
        with closing(db.connect(root)) as cx:
            result = verification.status(cx, root, argv, task=options.task, cwd=cwd)
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"KGE: {error}", file=sys.stderr)
        return 1


def yaml_main(default_root=None):
    import argparse
    import difflib

    try:
        from . import recall, tools
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        message = "PyYAML is required for YAML memory tools: python3 -m pip install -r .kge/requirements.txt"
        if len(sys.argv) > 1 and sys.argv[1] == "hook-yaml":
            print(message, file=sys.stderr)
            print("{}")
            return 0
        print(f"KGE: {message}", file=sys.stderr)
        return 1

    commands = argparse.ArgumentParser(description="KGE YAML memory tools")
    subcommands = commands.add_subparsers(dest="command", required=True)
    all_cmds = (
        *tools.YAML_TOOLS, "hook-yaml", "save", "show", "label", "labels", "reindex", "semantic-status"
    )
    for command in dict.fromkeys(all_cmds):
        parser = subcommands.add_parser(command)
        parser.add_argument("--root", type=Path, default=default_root)
        if command == "kge_recall":
            parser.add_argument("prompt")
            parser.add_argument("--max-tokens", type=int, default=recall.DEFAULT_BUDGET)
            parser.add_argument("--label", dest="labels", action="append", help="Filter by label (repeatable or comma-separated)")
            parser.add_argument("--match-all", action="store_true", help="Require all specified labels")
        elif command in ("kge_get", "show"):
            parser.add_argument("keyword")
        elif command in ("kge_save", "save"):
            parser.add_argument("keyword")
            parser.add_argument("--ok", default="")
            parser.add_argument("--fail", default="")
            parser.add_argument("--where", default="")
            parser.add_argument("--label", dest="labels", action="append", help="Label slug (repeatable or comma-separated)")
            parser.add_argument("--alias", dest="aliases", action="append", help="Alias phrase (repeatable)")
            parser.add_argument("--kind", help="Core kind label (invariant, decision, dead_end, gotcha)")
            parser.add_argument("--replace-labels", action="store_true")
            parser.add_argument("--score", type=float, default=0.85)
        elif command in ("kge_label", "label"):
            parser.add_argument("keyword")
            parser.add_argument("action", choices=("add", "rm", "set"))
            parser.add_argument("values", nargs="*", help="Label slugs")
        elif command in ("kge_labels", "labels", "kge_semantic_status", "semantic-status"):
            pass
        elif command in ("kge_reindex", "reindex"):
            parser.add_argument("--backend", choices=("auto", "fastembed", "ollama", "openai", "none"))
            parser.add_argument("--model")
            parser.add_argument("--no-download", action="store_true")
        elif command == "kge_compress_session":
            parser.add_argument("session_id")
            parser.add_argument("source_path_or_text", help="File path, literal text, or - for stdin")
            parser.add_argument("--keyword", help="Override primary keyword slug")
            parser.add_argument("--label", dest="labels", action="append", help="Explicit label slug(s)")
        elif command == "kge_link":
            parser.add_argument("src")
            parser.add_argument("dst")
            parser.add_argument("rel", choices=db.RELATIONS)
        elif command == "kge_alias":
            parser.add_argument("phrase")
            parser.add_argument("keyword")
        else:
            parser.add_argument("event", choices=("SessionStart", "UserPromptSubmit", "Stop"))
    options = vars(commands.parse_args())
    root = options.pop("root")
    command = options.pop("command")
    try:
        client = tools.for_root(project.resolve(root))
        if command == "hook-yaml":
            result = client.hook(json.load(sys.stdin), options["event"])
        elif command == "show":
            result = client.kge_get(options["keyword"])
            if not result:
                memory = client._all_memory()
                query = options["keyword"].casefold().strip().removeprefix("#")
                candidates = set(memory["keywords"]) | set(memory["aliases"])
                database = client.root / ".kge" / "memory.sqlite"
                if database.is_file() and not database.is_symlink():
                    try:
                        with closing(client._connect_readonly(database)) as cx:
                            candidates.update(
                                row["slug"] for row in cx.execute("SELECT slug FROM nodes WHERE slug NOT LIKE 'hint:%'")
                            )
                    except sqlite3.Error:
                        pass
                suggestions = difflib.get_close_matches(query, sorted(candidates), n=3, cutoff=0.4)
                hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
                print(f"KGE: Unknown keyword {options['keyword']!r}.{hint}", file=sys.stderr)
                return 1
        elif command in ("save", "kge_save"):
            result = client.kge_save(
                options["keyword"],
                ok=options["ok"],
                fail=options["fail"],
                where=options["where"],
                labels_list=options["labels"],
                aliases=options["aliases"],
                kind=options["kind"],
                replace_labels=options["replace_labels"],
                score=options["score"],
            )
        elif command in ("label", "kge_label"):
            result = client.kge_label(options["keyword"], options["action"], options["values"])
        elif command in ("labels", "kge_labels"):
            result = client.kge_labels()
        elif command in ("reindex", "kge_reindex"):
            result = client.kge_reindex(
                backend=options["backend"],
                model=options["model"],
                allow_download=not options["no_download"],
            )
        elif command in ("semantic-status", "kge_semantic_status"):
            result = client.kge_semantic_status()
        elif command == "kge_compress_session" and options.get("source_path_or_text") == "-":
            result = client.compress_stream(
                options["session_id"], sys.stdin.buffer,
                keyword=options["keyword"], labels=options["labels"],
            )
        elif command == "kge_recall":
            result = client.kge_recall(
                options["prompt"],
                options["max_tokens"],
                labels=options["labels"],
                match_all=options["match_all"],
                allow_semantic_load=True,
            )
        else:
            result = getattr(client, command)(**options)
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
        if command != "hook-yaml":
            print(f"KGE: {error}", file=sys.stderr)
            return 1
        print("KGE YAML hook could not process the event", file=sys.stderr)
        result = {}
    print(result.rstrip() if isinstance(result, str) else json.dumps(result, ensure_ascii=False))
    return 0


def daemon_main(root, idle):
    import signal
    from . import daemon, hook_memory

    def shutdown(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    accepted = []
    applied = []
    try:
        with closing(db.connect(root)) as cx:
            # Pre-warm a cached local embedding model only when embeddings are actually indexed.
            try:
                has_embeddings = cx.execute("SELECT 1 FROM memory_embeddings LIMIT 1").fetchone()
                if has_embeddings:
                    from . import embeddings

                    embeddings.get_backend(root, allow_download=False, allow_load=True)
            except (OSError, ValueError, RuntimeError, ImportError, sqlite3.Error):
                pass
            def handle(command, cap, window, start, event):
                accepted.clear()
                applied.clear()
                result = execute(command, root, cap, window, start, event, connection=cx, accepted=accepted)
                result = hook_memory.finish(
                    command, root, event, result, cap, window,
                    retry_accepted=bool(accepted), warm_semantic=True,
                )
                applied.append(True)
                return result

            daemon.serve(
                root, idle, HOOKS, handle,
                retry_accepted=lambda: bool(accepted),
                memory_applied=lambda: bool(applied),
            )
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"KGE: {error}", file=sys.stderr)
        return 1
    return 0


def execute(command, root, cap, window, start, event, *, connection=None, accepted=None):
    if not isinstance(event, dict):
        raise ValueError("Expected a JSON object")
    if command == "hook-post-tool":
        edits, checks = tool_observation(root, event)
        if not edits and not checks and not observed_pin(event):
            return {}
    with (nullcontext(connection) if connection is not None else closing(db.connect(root))) as cx:
        if command == "hook-session-start":
            result = session_start(cx, event, cap, window, root)
        elif command == "hook-pre-prompt":
            result = pre_prompt(cx, root, event, cap, window, start)
        elif command == "hook-post-tool":
            result = post_tool(cx, root, event, edits, checks)
        elif command == "hook-stop":
            result = stop(cx, root, event, accepted=accepted)
        elif command == "cochange":
            import subprocess
            from . import cochange

            try:
                result = cochange.sync(cx, root)
            except subprocess.SubprocessError as error:
                raise ValueError("Could not read bounded Git history for co-change sync") from error
        else:
            return stats(cx, root)
        db.maintain(cx, root)
        return result


def run(command, root, cap, window, start):
    from . import daemon, hook_memory

    accepted = []
    try:
        event = ({} if command in ("stats", "cochange") else json.loads(_fast_payload)
                 if _fast_payload is not None else json.load(sys.stdin))
        answer = None
        if command in HOOKS and _fast_payload is None and (client := daemon.connect(root)):
            answer = daemon.forward(client, command, cap, window, event)
        if answer is None:
            result = execute(command, root, cap, window, start, event, accepted=accepted)
            result = hook_memory.finish(command, root, event, result, cap, window,
                                        retry_accepted=bool(accepted))
        else:
            result = answer["result"]
            accepted = [True] if answer.get("retry_accepted") else []
            if not answer.get("memory_applied"):
                result = hook_memory.finish(command, root, event, result, cap, window,
                                            retry_accepted=bool(accepted))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"KGE: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(db.ROOT if _source_script else None))
