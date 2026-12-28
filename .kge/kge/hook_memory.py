"""Add optional session memory to the output of the SQLite lifecycle hooks."""

import sys


def finish(command, root, event, result, cap, window, *, retry_accepted=False):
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
            # Override stop_hook_active only when KGE itself accepted a retried contract turn.
            stop_event = {**event, "stop_hook_active": False} if retry_accepted else event
            client.hook(stop_event, "Stop", lock_timeout=0.25)
        if prompt:
            response = result["hookSpecificOutput"]
            packet = response["additionalContext"]
            cap = min(cap, int(window * 0.15)) if window is not None else cap
            heading = packet + "\n[SESSION MEMORY]\n" if packet else "[SESSION MEMORY]\n"
            budget = min(recall.DEFAULT_BUDGET, cap - packer.est_tokens(heading))
            if budget > 0:
                prompt_text = event.get("prompt") or ""
                memory = client.kge_recall(prompt_text, budget, include_pins=False)
                overflow = packer.est_tokens(heading + memory) - cap if memory and memory != "{}" else 0
                if overflow > 0 and budget - overflow > 0:
                    budget -= overflow
                    memory = client.kge_recall(prompt_text, budget, include_pins=False)
                if memory and memory != "{}" and packer.est_tokens(heading + memory) <= cap:
                    response["additionalContext"] = heading + memory
    except (OSError, ValueError) as error:
        print(f"KGE: session memory unavailable: {error}", file=sys.stderr)
    return result
