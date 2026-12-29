"""Check install requirements and generate project-specific agent configuration."""

import argparse
import base64
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys

from . import __version__, project

CLIENTS = ("cli", "codex", "codex-hooks", "claude", "cursor", "gemini", "vscode", "opencode", "mcp")
LOCAL_FILES = (
    "/.kge/memory.sqlite", "/.kge/memory.sqlite-*", "/.kge/memory.yaml", "/.kge/archive.yaml",
    "/.kge/memory.lock", "/.kge/hook.sock", "/.kge/.*.yaml.*.tmp",
)


def exclude_memory(root):
    path = root / project.git_output(root, "rev-parse", "--git-path", "info/exclude")
    if path.is_symlink():
        raise ValueError(f"Add the KGE ignore patterns manually because {path} is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        prior = stream.read()
        existing = set(prior.splitlines())
        missing = [pattern.encode() for pattern in LOCAL_FILES if pattern.encode() not in existing]
        if missing:
            newline = b"\r\n" if b"\r\n" in prior else b"\n"
            if prior and not prior.endswith(b"\n"):
                stream.write(newline)
            stream.write(newline.join([b"# Keyword Engineering local memory", *missing, b""]))


def command(module, source_root):
    if source_root is None:
        return [sys.executable, "-m", f"kge.{module}"]
    return [sys.executable, str(source_root / ".kge" / "kge" / f"{module}.py")]


def powershell_command(argv):
    invocation = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
    script = (
        "$utf8 = [System.Text.UTF8Encoding]::new($false)\n"
        "[Console]::InputEncoding = $utf8\n"
        "[Console]::OutputEncoding = $utf8\n"
        "$OutputEncoding = $utf8\n"
        f"[Console]::In.ReadToEnd() | {invocation}\n"
        "exit $LASTEXITCODE\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    executable = "powershell.exe" if os.name == "nt" else "pwsh"
    return f"{executable} -NoLogo -NoProfile -NonInteractive -EncodedCommand {encoded}"


def configuration(client, root, source_root, shell):
    if client == "codex-hooks":
        join = powershell_command if shell == "powershell" else shlex.join
        hooks = {}
        for event, subcommand, timeout in (
            ("SessionStart", "hook-session-start", 3), ("UserPromptSubmit", "hook-pre-prompt", 3),
            ("PostToolUse", "hook-post-tool", 5), ("Stop", "hook-stop", 5),
        ):
            argv = [*command("cli", source_root), subcommand, "--root", str(root)]
            if shell == "powershell":
                timeout = 10
            entry = {"hooks": [{"type": "command", "command": join(argv), "timeout": timeout}]}
            if event == "SessionStart":
                entry["matcher"] = "startup|resume|compact|clear"
            hooks[event] = [entry]
        return {"hooks": hooks}
    executable, *args = [*command("mcp_server", source_root), "--root", str(root)]
    server = {"command": executable, "args": args}
    if client == "vscode":
        return {"servers": {"kge": {"type": "stdio", **server}}}
    if client == "opencode":
        return {"mcp": {"kge": {"type": "local", "command": [executable, *args], "enabled": True}}}
    return {"mcpServers": {"kge": server}}


def doctor(root):
    try:
        import yaml
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        raise ValueError("Install PyYAML in this Python environment") from error
    try:
        with closing(sqlite3.connect(":memory:")) as cx:
            cx.execute("CREATE VIRTUAL TABLE probe USING fts5(value, tokenize='trigram')")
    except sqlite3.OperationalError as error:
        raise ValueError("This Python build needs SQLite FTS5 with the trigram tokenizer") from error
    return {"version": __version__, "python": sys.version.split()[0], "git": project.git_output(root, "--version"),
            "sqlite": sqlite3.sqlite_version, "fts5_trigram": True, "pyyaml": yaml.__version__, "root": str(root)}


def main(argv, *, source_root=None):
    action, *rest = argv
    parser = argparse.ArgumentParser(prog=f"kge {action}")
    parser.add_argument("--root", type=Path, help="Git worktree to configure (defaults to the current project)")
    if action == "setup":
        parser.add_argument("client", choices=CLIENTS)
        parser.add_argument("--shell", choices=("posix", "powershell"),
                            default="powershell" if os.name == "nt" else "posix",
                            help="Shell for the generated Codex hook commands")
    args = parser.parse_args(rest)
    try:
        root = project.git_root(args.root or source_root)
        if action == "doctor":
            print(json.dumps(doctor(root), indent=2))
            return 0
        exclude_memory(root)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"KGE: {error}\n")
    print(f"KGE local memory is excluded from Git for {root}", file=sys.stderr)
    if args.client == "cli":
        return 0
    result = configuration(args.client, root, source_root, args.shell)
    if args.client == "codex":
        server = result["mcpServers"]["kge"]
        print("[mcp_servers.kge]")
        print("command = " + json.dumps(server["command"], ensure_ascii=False))
        print("args = " + json.dumps(server["args"], ensure_ascii=False))
    else:
        print(json.dumps(result, indent=2))
    return 0
