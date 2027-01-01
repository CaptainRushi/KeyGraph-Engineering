"""Add persistent SQLite event capture and optional YAML session memory to lifecycle hooks."""

from contextlib import closing
import json
from pathlib import Path
import re
import shlex
import sqlite3
import sys

from . import capture, db

_HOOK_COMMANDS = frozenset({
    "hook-session-start", "hook-pre-prompt", "hook-post-tool", "hook-stop",
})
_SHELL_TOOLS = frozenset({"Bash", "exec_command", "shell_command", "Shell"})
_PATCH_PATH_RE = re.compile(r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
_EXIT_CODE_RE = re.compile(r"(?m)^(?:Process exited with code |Exit code: )(-?\d+)[ \t]*$")
_CHECK_MARKER_RE = re.compile(r"(?m)^KGE_CHECK_EXIT=(-?\d+)\s*\Z")
_VERIFY_MARKER_RE = re.compile(r"(?m)^KGE_VERIFY_RESULT=(passed|failed)\s*\Z")
_PYTHON_NAME_RE = re.compile(r"python(?:3(?:\.\d+)?)?")
_KEYWORD_RE = re.compile(r"#([a-z0-9][a-z0-9_-]*(?::[a-z0-9][a-z0-9_-]*)*)")
_DECISION_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?Decision:\s*(.+)$", re.IGNORECASE)
_DEAD_END_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:Dead[- ]end|Failed approach):\s*(.+)$", re.IGNORECASE,
)
_NON_EXEC_FLAGS = frozenset({
    "--help", "--version", "--collect-only", "--collectonly", "--co", "--list",
    "--list-tests", "--listtests", "--dry-run", "--dryrun", "--no-run",
    "--setup-only", "--showconfig", "-help", "-list", "-dry-run",
})
_MAX_INTENT_CHARS = 120
_MAX_STOP_SUMMARY_CHARS = 160
_MAX_EXTRACTED_NOTES = 3


def _valid_session_id(event) -> str:
    raw = event.get("session_id")
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and len(cleaned) <= 128:
            return cleaned
    return ""


def _extract_agent(event) -> str:
    raw = event.get("agent")
    if isinstance(raw, str):
        return raw.strip()[:64]
    return ""


def _safe_rel_edit(root_path: Path, cwd: Path, raw_path: str):
    """Return (safe_posix_path_or_None, is_sensitive_or_outside)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, False
    text = raw_path.strip().replace("\\", "/")
    if capture.is_sensitive_file(text):
        return None, True
    try:
        rel = (cwd / text).resolve().relative_to(root_path.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None, False
    if capture.is_sensitive_file(rel):
        return None, True
    try:
        return db.path_ref(rel), False
    except ValueError:
        return None, False


def _quick_runner_kinds(command: str):
    if not isinstance(command, str) or not command or re.search(r"[\n\r`]|\$\(", command):
        return (), False, False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        args = list(lexer)
    except ValueError:
        return (), False, False
    if len(args) >= 4 and args[0] == "cd" and args[2] == "&&":
        args = args[3:]
    if "|" in args:
        args = args[:args.index("|")]
    wrapped = (
        len(args) >= 5 and bool(_PYTHON_NAME_RE.fullmatch(Path(args[0]).name))
        and Path(args[1]).parts[-3:] == (".kge", "kge", "cli.py") and args[2:4] == ["check", "--"]
    )
    verified = (
        len(args) >= 5 and bool(_PYTHON_NAME_RE.fullmatch(Path(args[0]).name))
        and Path(args[1]).parts[-3:] == (".kge", "kge", "cli.py") and args[2] == "verify"
        and "--" in args[3:]
    )
    if wrapped:
        args = args[4:]
    elif verified:
        args = args[args.index("--", 3) + 1:]
    if not args:
        return (), wrapped, verified
    if any(arg in ("-h", "-V") or arg.split("=", 1)[0].lower() in _NON_EXEC_FLAGS for arg in args[1:]):
        return (), wrapped, verified
    if args[:2] in (["npm", "test"], ["pnpm", "test"], ["yarn", "test"]) or args[:3] in (
        ["npm", "run", "test"], ["pnpm", "run", "test"], ["yarn", "run", "test"],
    ):
        return ("tests",), wrapped, verified
    if args[0] in ("pytest", "vitest") or (
        _PYTHON_NAME_RE.fullmatch(Path(args[0]).name) and len(args) >= 3
        and args[1] == "-m" and args[2] in ("unittest", "pytest")
    ) or args[:2] in (["go", "test"], ["cargo", "test"]) or args[:3] == ["uv", "run", "pytest"]:
        return ("tests",), wrapped, verified
    if (
        args[0] == "tsc" or args[:2] in (["npx", "tsc"], ["pnpm", "tsc"])
        or args[:3] in (["npm", "run", "typecheck"], ["pnpm", "run", "typecheck"],
                        ["yarn", "run", "typecheck"])
        or args[:2] == ["yarn", "typecheck"]
    ):
        return ("typecheck",), wrapped, verified
    return (), wrapped, verified


def _extract_post_tool(root_path: Path, event: dict):
    """Lightweight stdlib inspection of PostToolUse events; avoids opening SQLite on no-ops."""
    if event.get("tool_target_is_remote"):
        return {}, 0, {}, None, ""
    tool_name = event.get("tool_name", "")
    if not isinstance(tool_name, str):
        tool_name = ""
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    response = event.get("tool_response")
    command = tool_input.get("command", tool_input.get("cmd", ""))
    if not isinstance(command, str):
        command = ""

    status = None
    exit_code = None
    if isinstance(response, dict):
        code = response.get("exit_code")
        if type(code) is int:
            exit_code = code
            status = "passed" if code == 0 else "failed"
        elif isinstance(response.get("ok"), bool):
            status = "passed" if response["ok"] else "failed"
    elif isinstance(response, str):
        if match := _EXIT_CODE_RE.search(response[:4096].split("\nOutput:", 1)[0]):
            exit_code = int(match[1])
            status = "passed" if exit_code == 0 else "failed"
        elif tool_name == "apply_patch" and response.startswith("Success."):
            status = "passed"

    raw_edits = {}
    if status == "passed" and tool_name == "apply_patch":
        patch = command or tool_input.get("patch", "")
        if isinstance(patch, str):
            previous = None
            for op, path in _PATCH_PATH_RE.findall(patch):
                if op == "Move to":
                    if previous:
                        raw_edits[previous] = "Delete File"
                    raw_edits[path] = "Add File"
                else:
                    raw_edits[path] = op
                previous = path if op == "Update File" else None
    if isinstance(response, dict) and status != "failed":
        files = response.get("edited_files", ())
        if isinstance(files, list):
            for path in files:
                if isinstance(path, str):
                    raw_edits[path] = "Update File"

    safe_edits = {}
    redacted_count = 0
    cwd = Path(event.get("cwd") or root_path)
    for raw_path, op in list(raw_edits.items())[:64]:
        cleaned_path, sensitive = _safe_rel_edit(root_path, cwd, raw_path)
        if cleaned_path:
            safe_edits[cleaned_path] = op
        elif sensitive:
            redacted_count += 1

    checks = {}
    if tool_name in _SHELL_TOOLS and command:
        kinds, wrapped, verified = _quick_runner_kinds(command)
        if kinds:
            out_text = ""
            if isinstance(response, str):
                out_text = response
            elif isinstance(response, dict):
                out_text = "\n".join(
                    val for k in ("output", "stdout", "stderr")
                    if isinstance(val := response.get(k), str)
                )
            if verified:
                match = _VERIFY_MARKER_RE.search(out_text[-256:])
                check_status = ("failed" if status == "failed" else match[1]) if match else None
            elif wrapped and status is None:
                match = _CHECK_MARKER_RE.search(out_text[-128:])
                check_status = ("passed" if match[1] == "0" else "failed") if match else None
            else:
                check_status = status
            if check_status:
                checks = dict.fromkeys(kinds, check_status)

    pin = ""
    if (tool_name == "kge_pin" or tool_name.endswith("__kge__kge_pin")) and isinstance(response, dict):
        structured = response.get("structuredContent", response)
        if isinstance(structured, dict) and structured.get("stored") and not response.get("isError"):
            candidate = structured.get("slug") or tool_input.get("slug")
            try:
                pin = db.slug_id(candidate)
            except ValueError:
                pin = ""

    return safe_edits, redacted_count, checks, exit_code, pin


def _extract_stop_notes(message: str):
    """Extract up to 3 explicit short Decision and Dead-end lines without leaking secrets."""
    decisions = []
    dead_ends = []
    if not isinstance(message, str) or not message:
        return decisions, dead_ends
    for line in message.splitlines():
        if len(decisions) < _MAX_EXTRACTED_NOTES:
            if match := _DECISION_LINE_RE.match(line):
                text, redactions = capture.scrub_text(match[1], limit=capture.MAX_EVENT_SUMMARY)
                if text and redactions == 0:
                    decisions.append(text)
                continue
        if len(dead_ends) < _MAX_EXTRACTED_NOTES:
            if match := _DEAD_END_LINE_RE.match(line):
                text, redactions = capture.scrub_text(match[1], limit=capture.MAX_EVENT_SUMMARY)
                if text and redactions == 0:
                    dead_ends.append(text)
        if len(decisions) >= _MAX_EXTRACTED_NOTES and len(dead_ends) >= _MAX_EXTRACTED_NOTES:
            break
    return decisions, dead_ends


def _turn_progress(cx, session_id, root):
    """Summarize only observed edits and checks since this turn began."""
    files = []
    checks = {}
    for row in cx.execute("""
        SELECT event_type,related_files,payload FROM session_events
        WHERE session_id=? AND scope=? ORDER BY timestamp DESC, rowid DESC LIMIT 32
    """, (session_id, db.work_scope(root))):
        kind = row["event_type"]
        if kind in ("user_intent", "session_start", "session_stop"):
            break
        if kind == "file_edit":
            for path in json.loads(row["related_files"]):
                if (len(files) < 5 and path not in files and re.fullmatch(r"[\w./-]{1,120}", path)
                        and not capture.is_sensitive_file(path)):
                    files.append(path)
        if kind == "command_check":
            status = json.loads(row["payload"]).get("checks", {})
            for check in ("tests", "typecheck"):
                if status.get(check) in ("passed", "failed"):
                    checks.setdefault(check, status[check])
    parts = ["Edited " + ", ".join(files)] if files else []
    parts.extend(f"{name} {status}" for name, status in checks.items())
    return ". ".join(parts)


def _capture_hook_event(command, root_path: Path, event: dict, result, *, retry_accepted: bool = False):
    session_id = _valid_session_id(event)
    if not session_id:
        return

    post_tool_data = None
    if command == "hook-post-tool":
        post_tool_data = _extract_post_tool(root_path, event)
        safe_edits, redacted_edits, checks, _, pin = post_tool_data
        if not safe_edits and not redacted_edits and not checks and not pin:
            return

    if command == "hook-stop":
        if isinstance(result, dict) and result.get("decision") == "block":
            return
        if event.get("stop_hook_active") and not retry_accepted:
            return

    if command == "hook-pre-prompt":
        prompt_text = event.get("prompt")
        if not isinstance(prompt_text, str) or not prompt_text.strip():
            return

    kge_dir = root_path / ".kge"
    if kge_dir.is_symlink():
        raise ValueError("Refusing symlink .kge directory")

    agent = _extract_agent(event)
    turn_id = event.get("turn_id")
    turn_id = turn_id.strip()[:128] if isinstance(turn_id, str) else ""
    tool_use_id = event.get("tool_use_id")
    tool_use_id = tool_use_id.strip()[:128] if isinstance(tool_use_id, str) else ""

    with closing(db.connect(root_path)) as cx:
        if command == "hook-session-start":
            source = str(event.get("source") or "startup")[:32]
            summary = f"Session started ({source})"
            dedup = capture.compute_dedup_key(
                session_id, "session_start",
                turn_id=turn_id, summary=summary,
            )
            capture.record_event(
                cx, root_path, session_id, "session_start",
                summary=summary,
                payload={"source": source},
                agent=agent,
                turn_id=turn_id,
                dedup_key=dedup,
                durable=True,
                auto_backup=False,
            )
            try:
                capture.detect_interrupted_sessions(cx, exclude_session_id=session_id)
            except (OSError, ValueError, sqlite3.Error) as error:
                capture.record_capture_failure(cx, root_path, session_id, "interrupted-scan", error)
            return

        if command == "hook-pre-prompt":
            prompt_text = event.get("prompt") or ""
            scrubbed_full, _ = capture.scrub_text(prompt_text, limit=capture.MAX_EVENT_SUMMARY)
            intent, _ = capture.scrub_text(prompt_text, limit=_MAX_INTENT_CHARS)
            keywords = list(dict.fromkeys(_KEYWORD_RE.findall(scrubbed_full.lower())))[:16]
            payload = {
                "prompt_chars": len(prompt_text),
                "keyword_count": len(keywords),
                "has_directives": bool(re.search(r"@[a-z][a-z0-9_]*", scrubbed_full)),
                "truncated": len(prompt_text) > _MAX_INTENT_CHARS,
            }
            capture.record_event(
                cx, root_path, session_id, "user_intent",
                summary=f"Intent: {intent}" if intent else "Intent: [REDACTED]",
                payload=payload,
                keywords=keywords,
                agent=agent,
                turn_id=turn_id,
                durable=True,
                auto_backup=False,
            )
            return

        if command == "hook-post-tool":
            safe_edits, redacted_edits, checks, exit_code, pin = post_tool_data
            tool_name = str(event.get("tool_name") or "")[:64]
            if safe_edits or redacted_edits:
                if safe_edits and redacted_edits:
                    summary = f"Edited {len(safe_edits)} file(s) ({redacted_edits} sensitive redacted) via {tool_name}"
                elif safe_edits:
                    summary = f"Edited {len(safe_edits)} file(s) via {tool_name}"
                else:
                    summary = f"Edited {redacted_edits} sensitive file(s) (redacted) via {tool_name}"
                capture.record_event(
                    cx, root_path, session_id, "file_edit",
                    summary=summary,
                    related_files=tuple(safe_edits.keys()),
                    payload={
                        "tool": tool_name,
                        "operations": dict(list(safe_edits.items())[:16]),
                        "redacted_files": redacted_edits,
                    },
                    agent=agent,
                    tool_use_id=tool_use_id,
                    turn_id=turn_id,
                    durable=True,
                    auto_backup=False,
                )
            if checks:
                label = ", ".join(f"{kind}={status}" for kind, status in sorted(checks.items()))
                payload = {"tool": tool_name, "checks": checks}
                if exit_code is not None:
                    payload["exit_code"] = exit_code
                capture.record_event(
                    cx, root_path, session_id, "command_check",
                    summary=f"Check {label} via {tool_name}",
                    payload=payload,
                    agent=agent,
                    tool_use_id=tool_use_id,
                    turn_id=turn_id,
                    durable=True,
                    auto_backup=False,
                )
            if pin:
                capture.record_event(
                    cx, root_path, session_id, "decision",
                    summary=f"Pinned keyword #{pin}",
                    keywords=(pin,),
                    payload={"tool": tool_name, "slug": pin},
                    agent=agent,
                    tool_use_id=tool_use_id,
                    turn_id=turn_id,
                    durable=True,
                    auto_backup=False,
                )
            return

        if command == "hook-stop":
            progress = _turn_progress(cx, session_id, root_path)
            message = event.get("last_assistant_message") or ""
            incomplete = bool(isinstance(result, dict) and result.get("systemMessage"))
            preview, _ = capture.scrub_text(message, limit=_MAX_STOP_SUMMARY_CHARS)
            if incomplete:
                summary = f"Stop (retry limit reached): {preview}" if preview else "Stop (retry limit reached)"
            else:
                summary = f"Stop: {preview}" if preview else "Turn stopped"
            capture.record_event(
                cx, root_path, session_id, "session_stop",
                summary=summary,
                payload={
                    "retry_accepted": bool(retry_accepted),
                    "has_transcript": bool(event.get("transcript_path")),
                    "incomplete": incomplete,
                },
                agent=agent,
                turn_id=turn_id,
                durable=True, auto_backup=False,
            )
            if incomplete:
                with capture._durable_write(cx, durable=True):
                    cx.execute(
                        "UPDATE session_records SET incomplete_flag=1 WHERE session_id=?",
                        (session_id,),
                    )
            decisions, dead_ends = _extract_stop_notes(message)
            for idx, note in enumerate(decisions):
                capture.record_event(
                    cx, root_path, session_id, "decision",
                    summary=f"Decision: {note}",
                    payload={"source": "stop_summary", "index": idx},
                    agent=agent,
                    turn_id=turn_id,
                    durable=True, auto_backup=False,
                )
            for idx, note in enumerate(dead_ends):
                capture.record_event(
                    cx, root_path, session_id, "dead_end",
                    summary=f"Dead end: {note}",
                    payload={"source": "stop_summary", "index": idx},
                    agent=agent,
                    turn_id=turn_id,
                    durable=True, auto_backup=False,
                )
            return progress


def _with_session_memory(client, prompt, packet, cap, *, warm_semantic=False):
    from . import packer, recall

    lines = packet.splitlines()
    # Output directives and the first matched SQLite note survive competition with YAML.
    required = [line for line in lines if line.startswith("[OUT]")]
    pin = next((line for line in lines if line.startswith("#") and not line.startswith("#hint:")
                and (" ok:" in line or " fail:" in line)), None)
    if pin and packer.est_tokens(pin) <= cap // 3:
        required.extend(("[MEM]", pin))
    label = "[SESSION MEMORY]"
    budget = min(recall.DEFAULT_BUDGET, cap - packer.est_tokens("\n".join((*required, label))) - 1)
    if budget < 1:
        return packet
    memory = client.kge_recall(prompt, budget, include_pins=False, allow_semantic_load=warm_semantic)
    if not memory or memory == "{}":
        return packet
    tail = [label, memory]
    kept = set(required)
    for line in lines:
        if line in kept or "#hint:" in line or line == "[MEM]":
            continue
        selected = [entry for entry in lines if entry in kept or entry == line]
        if packer.est_tokens("\n".join((*selected, *tail))) <= cap:
            kept.add(line)
    result = "\n".join((*(line for line in lines if line in kept), *tail))
    return result if packer.est_tokens(result) <= cap else packet


def finish(command, root, event, result, cap, window, *, retry_accepted=False, warm_semantic=False):
    if command not in _HOOK_COMMANDS or not isinstance(event, dict):
        return result
    root_path = Path(root)

    progress = None
    try:
        progress = _capture_hook_event(command, root_path, event, result, retry_accepted=retry_accepted)
    except (OSError, ValueError, TypeError, sqlite3.Error) as error:
        capture.record_capture_failure(None, root_path, _valid_session_id(event), command, error)

    try:
        return _apply_yaml(command, root_path, event, result, cap, window, retry_accepted, warm_semantic, progress)
    finally:
        if progress is not None:
            # Snapshot an accepted Stop after both SQLite and YAML have been updated.
            capture._maybe_daily_backup(root_path)


def _apply_yaml(command, root_path, event, result, cap, window, retry_accepted, warm_semantic, progress):
    prompt = command == "hook-pre-prompt" and any(
        (root_path / ".kge" / name).is_file() for name in ("memory.yaml", "archive.yaml")
    )
    yaml_capture = (
        command == "hook-stop" and not result and event.get("session_id")
        and (progress or event.get("last_assistant_message") or event.get("transcript_path"))
    )
    if not prompt and not yaml_capture:
        return result
    try:
        from . import tools
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        return result

    try:
        client = tools.for_root(root_path)
        if yaml_capture:
            # Override stop_hook_active only when KGE itself accepted a retried contract turn.
            stop_event = {**event, "stop_hook_active": False} if retry_accepted else event
            client.hook(stop_event, "Stop", lock_timeout=0.25, progress=progress)
        if prompt:
            response = result["hookSpecificOutput"]
            cap = min(cap, int(window * 0.15)) if window is not None else cap
            response["additionalContext"] = _with_session_memory(
                client, event.get("prompt") or "", response["additionalContext"], cap,
                warm_semantic=warm_semantic,
            )
    except (OSError, ValueError) as error:
        print(f"KGE: session memory unavailable: {error}", file=sys.stderr)
    return result
