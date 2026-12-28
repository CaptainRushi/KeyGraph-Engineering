"""Add optional session memory to the output of the SQLite lifecycle hooks."""

import sys


def finish(command, root, event, result, cap, window):
    prompt = command == "hook-pre-prompt" and (root / ".kge" / "memory.yaml").is_file()
    capture = (command == "hook-stop" and not result and event.get("session_id")
               and (event.get("last_assistant_message") or event.get("transcript_path")))
    if not prompt and not capture:
        return result
    try:
        from . import packer, recall, tools
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        return result

    try:
        client = tools.for_root(root)
        if capture:
            # A previous contract block sets stop_hook_active. An accepted retry can be recorded.
            client.hook({**event, "stop_hook_active": False}, "Stop", lock_timeout=0.25)
        if prompt:
            response = result["hookSpecificOutput"]
            packet = response["additionalContext"]
            cap = min(cap, int(window * 0.15)) if window is not None else cap
            heading = packet + "\n[SESSION MEMORY]\n" if packet else "[SESSION MEMORY]\n"
            budget = min(recall.DEFAULT_BUDGET, cap - packer.est_tokens(heading))
            if budget > 0:
                memory = client.kge_recall(event.get("prompt") or "", budget, include_pins=False)
                if memory and memory != "{}" and packer.est_tokens(heading + memory) <= cap:
                    response["additionalContext"] = heading + memory
    except (OSError, ValueError) as error:
        print(f"KGE: session memory unavailable: {error}", file=sys.stderr)
    return result
