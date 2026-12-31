"""Optional local Unix-socket transport for the unchanged hook protocol."""

import json
import os
from pathlib import Path
import socket
import stat
import time
from contextlib import closing

SOCKET_NAME = "hook.sock"
MAX_REQUEST = 1024 * 1024
IDLE_SECONDS = 600


def location(root):
    return Path(root) / ".kge" / SOCKET_NAME


def connect(root):
    if not hasattr(socket, "AF_UNIX"):
        return None
    path = location(root)
    try:
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
            return None
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(0.1)
            client.connect(str(path))
        except OSError:
            client.close()
            return None
        client.settimeout(5)
        return client
    except OSError:
        return None


def request(client, wire):
    with closing(client):
        client.sendall(wire + b"\n")
        with client.makefile("rb") as stream:
            response = stream.readline(MAX_REQUEST + 1)
        if not response:
            raise OSError("KGE daemon closed after receiving the request")
        return json.loads(response)


def forward(client, command, cap, window, event):
    with closing(client):
        try:
            wire = json.dumps([command, cap, window, event]).encode()
            if len(wire) < MAX_REQUEST:
                answer = request(client, wire)
                if isinstance(answer, dict) and "error" not in answer and "result" in answer:
                    return answer
        except (OSError, ValueError, TypeError):
            pass
    return None


def serve(root, idle, hooks, execute, *, retry_accepted=None, memory_applied=None):
    import sqlite3

    if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
        raise ValueError("Unix sockets are unavailable")
    if idle <= 0:
        raise ValueError("Idle timeout must be positive")
    path = location(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_socket():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.1)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                if path.lstat().st_uid != os.getuid():
                    raise ValueError("The stale hook socket belongs to another user")
                path.unlink()
            else:
                raise ValueError("KGE daemon already running")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        old = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(old)
        owner = path.lstat()
        try:
            listener.listen(8)
            listener.settimeout(idle)
            while True:
                try:
                    peer, _ = listener.accept()
                except socket.timeout:
                    return
                with peer:
                    peer.settimeout(5)
                    try:
                        with peer.makefile("rb") as stream:
                            wire = stream.readline(MAX_REQUEST + 1)
                            if not wire:
                                continue
                            if len(wire) > MAX_REQUEST:
                                raise ValueError("Hook request too large")
                            command, cap, window, event = json.loads(wire)
                            if command not in hooks:
                                raise ValueError("Unknown hook command")
                            result = execute(command, cap, window, time.monotonic(), event)
                        response = {"result": result}
                        if retry_accepted is not None and retry_accepted():
                            response["retry_accepted"] = True
                        if memory_applied is not None and memory_applied():
                            response["memory_applied"] = True
                    except (ValueError, OSError, TypeError, sqlite3.Error) as error:
                        response = {"error": str(error)}
                    try:
                        peer.sendall(json.dumps(response, ensure_ascii=False).encode() + b"\n")
                    except OSError:
                        continue
        finally:
            if path.exists():
                current = path.lstat()
                if (current.st_dev, current.st_ino) == (owner.st_dev, owner.st_ino):
                    path.unlink()
