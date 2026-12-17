"""Agent of Empires worker: JSON-RPC 2.0 over newline-delimited JSON on stdio.

The host spawns this process, sends one JSON-RPC request per line on stdin, and
reads one response per line on stdout. The worker exits cleanly on EOF.
"""

from __future__ import annotations

import itertools
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from pr_sweep import config, sweep
from pr_sweep.rpc import MethodNotFoundError, error_response, result_response
from pr_sweep.scheduler import SCHEDULER_METHODS, Scheduler

RUNTIME = "python"
HOST_RPC_TIMEOUT = 10.0
STARTUP_GRACE = 1.0
SETTING_KEYS = (
    "repos",
    "frequency_minutes",
    "dry_run",
    "inbox_mode",
    "inbox_profile",
    "receive_prompt",
    "review_prompt",
    "ignore_logins",
    "launch_cap",
    "ci_rounds",
    "gh_path",
)

_EOF = object()
_outbound_ids = itertools.count(1_000_000)
_stdout_lock = threading.Lock()


def handle(method: str, _params: dict[str, Any]) -> dict[str, Any]:
    # The host maps a command id to a method; dispatch on the trailing segment so
    # the worker is robust to the host's exact method prefix. A real handler reads
    # `_params` for the request arguments.
    command = method.rsplit(".", 1)[-1]
    if command == "status":
        return {"ok": True, "runtime": RUNTIME, "message": "PR Sweep worker is running"}
    raise MethodNotFoundError(method)


def process_request(request: dict[str, Any]) -> dict[str, Any] | None:
    msg_id = request.get("id")
    if msg_id is None:
        return None  # a notification: no response
    try:
        result = handle(request.get("method", ""), request.get("params") or {})
    except Exception as exc:  # noqa: BLE001 - any handler failure becomes an error response
        return error_response(msg_id, exc)
    return result_response(msg_id, result)


def process_line(line: str) -> dict[str, Any] | None:
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(request, dict):
        return None  # not a JSON-RPC object: ignore
    return process_request(request)


def send(message: dict[str, Any]) -> None:
    with _stdout_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "aoe-pr-sweep"


class Runtime:
    def __init__(self) -> None:
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.stopped = False
        self.scheduler = Scheduler(self.call_host, sweep.run_once, self.load_config, datetime.now, state_dir())

    def read_stdin(self) -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict):
                self.inbox.put(message)
        self.inbox.put(_EOF)

    def call_host(self, method: str, params: dict[str, Any], timeout: float = HOST_RPC_TIMEOUT) -> Any:
        req_id = next(_outbound_ids)
        send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                item = self.inbox.get(timeout=remaining)
            except queue.Empty:
                return None
            if item is _EOF:
                self.stopped = True
                self.inbox.put(_EOF)
                return None
            if item.get("id") == req_id and "method" not in item:
                return item.get("result")
            self.handle_inbound(item)

    def handle_inbound(self, message: dict[str, Any]) -> None:
        if "method" not in message:
            return
        handler = self.scheduler.handle if message["method"] in SCHEDULER_METHODS else process_request
        reply = handler(message)
        if reply is not None:
            send(reply)

    def load_config(self) -> config.Config:
        settings: dict[str, Any] = {}
        for key in SETTING_KEYS:
            result = self.call_host("config.get", {"key": key})
            if isinstance(result, dict) and result.get("value") is not None:
                settings[key] = result["value"]
        return config.load(settings)

    def run(self) -> None:
        threading.Thread(target=self.read_stdin, daemon=True).start()
        started = False
        grace_ends = time.monotonic() + STARTUP_GRACE
        while not self.stopped:
            wait = self.scheduler.seconds_until_next() if started else max(0.0, grace_ends - time.monotonic())
            try:
                item = self.inbox.get(timeout=wait)
            except queue.Empty:
                item = None
            if item is _EOF:
                break
            if not started and (item is None or item.get("method") in SCHEDULER_METHODS):
                self.scheduler.start()
                started = True
            if item is not None:
                self.handle_inbound(item)
            if started:
                self.scheduler.tick()


def main() -> None:
    Runtime().run()


if __name__ == "__main__":
    main()
