"""Check install requirements and generate project-specific agent configuration."""

import argparse
import base64
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile

from . import __version__, agent_rules, db, project

CLIENTS = (
    "cli", "codex", "codex-hooks", "claude", "claude-hooks", "cursor",
    "gemini", "gemini-hooks", "antigravity", "vscode", "opencode", "mcp", "rules",
)
AGENT_INSTRUCTIONS = (
    "Check the active Git checkout at the start of each session. "
    "Use this workflow if the active or primary checkout has .kge/, project rules specify KGE, "
    "or the user requests it. "
    "Only when the user requests persistent project rules, pass install_rules=true to kge_init once. "
    + " ".join(agent_rules.STEPS)
    + " Use short Decision: or Failure: facts in source_path_or_text. "
    "Use the host session_id if available or omit it for automatic grouping."
)
RULES_BLOCK = agent_rules.RULES_BLOCK
LOCAL_FILES = (
    "/.kge/memory.sqlite", "/.kge/memory.sqlite-*", "/.kge/memory.yaml", "/.kge/archive.yaml",
    "/.kge/backups/", "/.kge/.restore-staging-*/", "/.kge/.config.json.*.tmp",
    "/.kge/memory.lock", "/.kge/hook.sock", "/.kge/.*.yaml.*.tmp", "/.kge/config.json",
)
PROJECT_FILES = ("memory.sqlite", "memory.yaml", "archive.yaml", "memory.lock", "config.json")


def exclude_memory(root):
    path = root / project.git_output(root, "rev-parse", "--git-path", "info/exclude")
    if path.is_symlink() or path.parent.is_symlink():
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


def _index_project(cx, root):
    """Populate optional local indexes without replacing an existing branch snapshot."""
    from . import cochange, import_hints

    result = {}
    try:
        result["cochange"] = cochange.sync(cx, root)
    except (subprocess.SubprocessError, OSError, ValueError, sqlite3.Error):
        result["cochange"] = {"status": "skipped", "reason": "Git history unavailable or empty"}

    source = root / "graphify-out" / "graph.json"
    if cx.execute("SELECT 1 FROM graphify_nodes WHERE scope=? LIMIT 1", (db.branch(root) or "*",)).fetchone():
        result["graphify"] = {"status": "already_indexed"}
    elif source.parent.is_symlink() or source.is_symlink() or source.resolve() != source:
        result["graphify"] = {"status": "skipped", "reason": "Linked export path"}
    elif not source.is_file():
        result["graphify"] = {"status": "missing"}
    else:
        try:
            result["graphify"] = {"status": "imported", **import_hints.import_graphify(cx, source, root)}
        except (OSError, ValueError, RecursionError, sqlite3.Error) as error:
            result["graphify"] = {"status": "skipped", "reason": str(error)}
    return result


def _storage_complete(directory):
    """Check names and types only. Safe to call before the client selects a worktree."""
    from . import backup

    if directory.is_symlink() or (os.name == "nt" and directory.resolve() != directory):
        raise ValueError("KGE storage directory must not be a symlink or junction")
    complete = True
    for name in (*PROJECT_FILES, *backup.SQLITE_SIDECARS, "backups"):
        path = directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            if name not in backup.SQLITE_SIDECARS:
                complete = False
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Refusing linked KGE storage at {name}")
        expected = stat.S_ISDIR if name == "backups" else stat.S_ISREG
        if not expected(info.st_mode):
            raise ValueError(f"Invalid KGE storage at {name}")
    return complete


def startup_instructions(root):
    """Give an MCP client the initial checkout state without creating or reading memory."""
    directory = Path(root) / ".kge"
    try:
        if _storage_complete(directory):
            state = "The server checkout has the expected .kge/ files."
        elif directory.exists():
            state = "The server checkout has incomplete .kge/ storage. Use kge_init to prepare missing files."
        else:
            primary = project.primary_worktree(root)
            if primary and (primary / ".kge").is_dir():
                state = "The primary checkout has .kge/ memory. Use kge_init in this new worktree."
            elif project.sibling_worktrees(root, require_kge=True):
                state = "Another worktree has .kge/ memory. Use kge_init in this new worktree."
            else:
                state = "The server checkout has no .kge/ directory."
    except (OSError, ValueError, RuntimeError):
        return "KGE could not validate .kge/ in the server checkout. Verify the active root and storage before use."
    return state + " " + AGENT_INSTRUCTIONS


def initialize(root, *, index=False, only_missing=False, install_rules=False, agents=None,
               client=None, targets=(), dependencies=(), cached=False,
               seed_from="auto", allow_seed_path=False):
    """Initialize this worktree's stores, preserving hand-edited YAML and existing data.

    On a brand new store (neither memory.yaml nor archive.yaml present), or when
    an explicit seed_from mode/folder is requested, non-private notes are merged
    atomically from the primary checkout, previous linked worktrees, and
    non-deleted session decisions.
    """
    from . import backup, worktree_memory

    if type(install_rules) is not bool:
        raise ValueError("Expected install_rules to be a boolean")
    seed_mode = worktree_memory.validate_seed_mode(seed_from, allow_path=allow_seed_path)
    root = Path(root).resolve()
    directory = root / ".kge"
    complete = _storage_complete(directory)
    if only_missing and complete and seed_mode == "auto":
        return
    try:
        from . import yaml_store
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        if only_missing:
            return  # Keep stdlib-only SQLite commands and hooks usable.
        raise ValueError("Install PyYAML to initialize KGE project memory") from error

    try:
        if project.git_root(root) != root:
            raise ValueError("Point KGE at the Git worktree root")
        exclude_memory(root)
        names = (*backup.DATA_NAMES, *backup.SQLITE_SIDECARS, "backups/", "memory.lock")
        private = {f".kge/{name}" for name in names}
        if project.ignored_paths(root, *private) != private:
            raise ValueError("KGE memory paths are tracked or explicitly included by Git. Check local exclusions.")
    except subprocess.SubprocessError as error:
        raise ValueError("Could not configure local Git exclusions for KGE") from error

    directory.mkdir(mode=0o700, exist_ok=True)
    store = yaml_store.Store(directory, root=root)
    seed_report = None
    with yaml_store._locked(directory / "memory.lock"):
        # Validate both snapshots before creating either. An empty edit would
        # rebalance old notes, and would leave a brand new store unwritten.
        fresh_store = not store.path.exists() and not store.archive_path.exists()
        hot = store.load()
        cold = store.load(archive=True)
        hot_to_write = None
        cold_to_write = None
        should_seed = seed_mode != "none" and (fresh_store if seed_mode == "auto" else True)
        if should_seed:
            if project.shared_enabled():
                sources = worktree_memory.collect_sources(
                    root, seed_mode, allow_path=allow_seed_path, include_history=True
                )
                merged_hot, merged_cold, stats = worktree_memory.merge_into(hot, cold, sources, for_seed=True)
                changed = bool(stats["keywords_added"] or stats["archived_added"] or stats["aliases_added"])
                if changed:
                    worktree_memory.rebalance_pair(merged_hot, merged_cold)
                    yaml_store._validate_memory(merged_hot, store.path.name)
                    yaml_store._validate_memory(merged_cold, store.archive_path.name)
                    encoded_hot = yaml_store._serialize(merged_hot)
                    encoded_cold = yaml_store._serialize(merged_cold)
                    if len(encoded_hot) > yaml_store.MAX_YAML_BYTES or len(encoded_cold) > yaml_store.MAX_YAML_BYTES:
                        if seed_mode != "auto":
                            raise ValueError("Seeded KGE memory exceeds the YAML size limit")
                        seed_report = {
                            "mode": seed_mode, "status": "skipped_size_limit",
                            "sources": [], "keywords_added": 0, "archived_added": 0, "aliases_added": 0,
                        }
                    else:
                        hot_to_write = (merged_hot, encoded_hot)
                        cold_to_write = (merged_cold, encoded_cold)
                        seed_report = {"mode": seed_mode, "status": "seeded", **stats}
                else:
                    seed_report = {"mode": seed_mode, "status": "empty", **stats}
            elif seed_mode != "auto" and seed_mode not in worktree_memory.SEED_MODES:
                raise ValueError("Enable KGE_SHARED_MEMORY to seed from another folder")
            else:
                seed_report = {
                    "mode": seed_mode, "status": "disabled",
                    "sources": [], "keywords_added": 0, "archived_added": 0, "aliases_added": 0,
                }
        if cold_to_write is not None:
            yaml_store._replace(store.archive_path, cold_to_write[0], encoded=cold_to_write[1])
        elif not store.archive_path.exists():
            yaml_store._replace(store.archive_path, yaml_store.empty_memory())
        if hot_to_write is not None:
            yaml_store._replace(store.path, hot_to_write[0], encoded=hot_to_write[1])
        elif not store.path.exists():
            yaml_store._replace(store.path, yaml_store.empty_memory())
        config = directory / "config.json"
        if not config.exists():
            yaml_store._replace(config, {})
        (directory / "backups").mkdir(mode=0o700, exist_ok=True)
        if install_rules:
            installed = agent_rules.manage(root, agents)
    result = {
        "status": "ready", "root": str(root),
        "files": [f".kge/{name}" for name in PROJECT_FILES], "backup_directory": ".kge/backups",
    }
    if seed_report is not None:
        result["seeded"] = seed_report
    if install_rules:
        result["agent_rules"] = installed
    with closing(db.connect(root)) as cx:
        if index:
            if client is None:
                primary = project.primary_worktree(root)
            else:
                primary = client.shared.root if client.shared else None
            result["shared_memory_root"] = str(primary) if primary else None
            result.update(_index_project(cx, root))
            from . import preflight, project_sessions
            result["checkout"] = preflight.drift(root, targets)
            result["readiness"] = preflight.readiness(root, dependencies)
            result["instructions"] = AGENT_INSTRUCTIONS
            history = project_sessions.Index(root, cached=cached)
            if client is not None:
                client.project_sessions = history
            result["git_activity"] = {key: value for key, value in history.activity.items() if key != "worktrees"}
            if cached:
                return result  # Preflight queries the relevant topic and open work separately.
            recent = history.query(limit=2, prefer_open=True)
            result["git_activity"]["recent"] = [{k: item[k] for k in (
                "source", "ref", "worktree", "branch", "status", "summary", "next_action"
            )} for item in recent["observations"]]
            result["project_sessions"] = {"enabled": bool(history.path), "skipped_worktrees": history.skipped,
                                          "recent": [{k: item[k] for k in (
                                              "ref", "worktree", "branch", "status", "summary", "next_action"
                                          )} for item in recent["sessions"]]}
    return result


def ensure_memory(root):
    """First-use fallback for agents that go straight to recall or indexing."""
    root = Path(root)
    if (root / ".git").exists():
        initialize(root, only_missing=True)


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
    join = powershell_command if shell == "powershell" else shlex.join
    if client == "rules":
        return RULES_BLOCK
    if client == "codex-hooks":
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
    if client == "claude-hooks":
        hooks = {}
        for event, hook_event, timeout in (
            ("UserPromptSubmit", "UserPromptSubmit", 5),
            ("Stop", "Stop", 10),
        ):
            argv = [*command("cli", source_root), "hook-yaml", hook_event, "--root", str(root)]
            hooks[event] = [{"hooks": [{"type": "command", "command": join(argv), "timeout": timeout}]}]
        return {"hooks": hooks}
    if client == "gemini-hooks":
        # Gemini CLI hook timeouts are specified in milliseconds and events are BeforeAgent/AfterAgent.
        hooks = {}
        for event, hook_event, timeout_ms in (
            ("BeforeAgent", "UserPromptSubmit", 5000),
            ("AfterAgent", "Stop", 10000),
        ):
            argv = [*command("cli", source_root), "hook-yaml", hook_event, "--root", str(root)]
            hooks[event] = [{"matcher": "", "hooks": [{"type": "command", "command": join(argv), "timeout": timeout_ms}]}]
        return {"hooks": hooks}
    executable, *args = [*command("mcp_server", source_root), "--auto-worktree", "--root", str(root)]
    server = {"command": executable, "args": args}
    if client == "vscode":
        return {"servers": {"kge": {"type": "stdio", **server}}}
    if client == "opencode":
        return {"mcp": {"kge": {"type": "local", "command": [executable, *args], "enabled": True}}}
    return {"mcpServers": {"kge": server}}


def install_antigravity(server, config=None):
    """Merge one server atomically, preserving the original bytes in a private backup."""
    from .project_sessions import _linked

    path = config or Path.home() / ".gemini" / "antigravity" / "mcp_config.json"
    requested = path = path.expanduser().absolute()
    if any(_linked(parent) for parent in path.parents):
        raise ValueError("Refusing linked Antigravity configuration directory")
    if path.is_symlink():
        # Antigravity links its settings to ../config/mcp_config.json on Windows.
        allowed = {path.parent}
        if path.parent.name == "antigravity":
            allowed.add(path.parent.parent / "config")
        try:
            path = path.resolve(strict=True)
        except (RuntimeError, OSError) as error:
            raise ValueError("Broken Antigravity configuration link") from error
        if path.parent not in allowed or path.suffix.lower() != ".json":
            raise ValueError("Refusing Antigravity link outside its configuration directories")
    if _linked(path) or any(_linked(parent) for parent in path.parents):
        raise ValueError("Refusing linked Antigravity configuration")
    if path.exists() and not path.is_file():
        raise ValueError("Expected a regular Antigravity configuration file")
    original = path.read_bytes() if path.exists() else None

    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("Duplicate JSON keys in Antigravity configuration")
        return data

    data = {} if original is None else json.loads(original.decode("utf-8-sig"), object_pairs_hook=unique)
    if not isinstance(data, dict) or not isinstance(data.setdefault("mcpServers", {}), dict):
        raise ValueError("Expected a JSON object with an mcpServers object")
    servers = data["mcpServers"]
    result = {"config": str(path), "changed": False, "backup": None}
    if servers.get("kge") == server:
        return result
    servers["kge"] = server
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if original is not None:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".bak", delete=False) as backup:
            backup.write(original)
            result["backup"] = backup.name
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".kge-", delete=False) as tmp:
        tmp.write((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        if (_linked(path) or requested.resolve() != path or
                (path.read_bytes() if path.exists() else None) != original):
            raise ValueError("Antigravity configuration changed during setup. Retry setup.")
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    result["changed"] = True
    return result


def _semantic_report(root):
    from . import tools

    return tools.for_root(root).kge_semantic_status()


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
    semantic = _semantic_report(root)
    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "git": project.git_output(root, "--version"),
        "sqlite": sqlite3.sqlite_version,
        "fts5_trigram": True,
        "pyyaml": yaml.__version__,
        "root": str(root),
        **semantic,
    }


def main(argv, *, source_root=None):
    action, *rest = argv
    parser = argparse.ArgumentParser(prog=f"kge {action}")
    parser.add_argument("--root", type=Path, help="Git worktree to configure (defaults to the current project)")
    if action == "setup":
        parser.add_argument("client", choices=CLIENTS)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--install", action="store_true", help="Install project rules or Antigravity MCP settings")
        mode.add_argument("--check", action="store_true", help="Check project rules without writing")
        parser.add_argument("--agent", action="append", choices=sorted(agent_rules.TARGETS | agent_rules.ALIASES),
                            help="Limit rules to selected agents (repeatable, defaults to all)")
        parser.add_argument("--config", type=Path, help="Override Antigravity mcp_config.json with --install")
        parser.add_argument("--shell", choices=("posix", "powershell"),
                            default="powershell" if os.name == "nt" else "posix",
                            help="Shell for the generated hook commands")
    args = parser.parse_args(rest)
    try:
        root = project.git_root(args.root or source_root)
        if action == "doctor":
            print(json.dumps(doctor(root), indent=2))
            return 0
        if args.agent and not (args.client == "rules" and (args.install or args.check)):
            parser.error("Use --agent with setup rules --install or --check")
        if args.check and args.client != "rules":
            parser.error("Use --check with setup rules")
        if args.config and not (args.client == "antigravity" and args.install):
            parser.error("Use --config with setup antigravity --install")
        if args.client == "rules":
            if args.check:
                result = agent_rules.manage(root, args.agent, check=True)
                print(json.dumps({"root": str(root), **result}, indent=2))
                return int(any(status != "current" for status in result["files"].values()))
            if args.install:
                result = initialize(root, install_rules=True, agents=args.agent)
                print(json.dumps({"root": str(root), **result["agent_rules"]}, indent=2))
                return 0
        elif args.install and args.client != "antigravity":
            parser.error("Use --install with setup rules or setup antigravity")
        if args.client != "rules":
            initialize(root)
        if args.install:
            server = configuration(args.client, root, source_root, args.shell)["mcpServers"]["kge"]
            if source_root is None:
                server["args"].insert(0, "-I")
            result = install_antigravity(server, args.config)
            print(json.dumps({"root": str(root), **result}, indent=2))
            return 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"KGE: {error}\n")
    if args.client != "rules":
        print(f"KGE local memory is excluded from Git for {root}", file=sys.stderr)
    if args.client == "cli":
        return 0
    result = configuration(args.client, root, source_root, args.shell)
    if args.client == "rules":
        print(result.rstrip())
    elif args.client == "codex":
        server = result["mcpServers"]["kge"]
        print("[mcp_servers.kge]")
        print("command = " + json.dumps(server["command"], ensure_ascii=False))
        print("args = " + json.dumps(server["args"], ensure_ascii=False))
    else:
        print(json.dumps(result, indent=2))
    return 0
