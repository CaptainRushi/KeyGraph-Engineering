"""Add optional session memory to the output of the SQLite lifecycle hooks."""

import sys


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
    prompt = command == "hook-pre-prompt" and any(
        (root / ".kge" / name).is_file() for name in ("memory.yaml", "archive.yaml")
    )
    capture = (command == "hook-stop" and not result and event.get("session_id")
               and (event.get("last_assistant_message") or event.get("transcript_path")))
    if not prompt and not capture:
        return result
    try:
        from . import tools
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        return result

    try:
        client = tools.for_root(root)
        if capture:
            # Override stop_hook_active only when KGE itself accepted a retried contract turn.
            stop_event = {**event, "stop_hook_active": False} if retry_accepted else event
            client.hook(stop_event, "Stop", lock_timeout=2)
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
