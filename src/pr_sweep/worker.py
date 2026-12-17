"""Agent of Empires worker: JSON-RPC 2.0 over newline-delimited JSON on stdio.

The host spawns this process, sends one JSON-RPC request per line on stdin, and
reads one response per line on stdout. The worker exits cleanly on EOF.
"""

from __future__ import annotations

import importlib
import itertools
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from pr_sweep import config, sweep
from pr_sweep.errors import NoHostReply
from pr_sweep.rpc import MethodNotFoundError, error_response, result_response
from pr_sweep.scheduler import (
    ACTION_FOLLOWUPS_RUN_NOW,
    ACTION_RUN_NOW,
    PROVIDER_FOLLOWUPS_RUN_NOW,
    PROVIDER_RUN_NOW,
    SETTINGS_CHANGED,
    Scheduler,
)

if TYPE_CHECKING:
    from collections.abc import Callable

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
    "gate",
    "followups",
    "followup_frequency_minutes",
    "followup_prompt",
    "followup_dry_run",
)

_EOF = object()
_WAKE = object()
_outbound_ids = itertools.count(1_000_000)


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


def _followup_run_once(cfg: config.Config, state: Path, stop: Callable[[], bool]) -> sweep.RunResult:
    result: sweep.RunResult = importlib.import_module("pr_sweep.followups").run_once(cfg, state, stop)
    return result


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "aoe-pr-sweep"


class Runtime:
    def __init__(  # noqa: PLR0913
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        run_once: Callable[[config.Config, Path, Callable[[], bool]], sweep.RunResult] = sweep.run_once,
        state: Path | None = None,
        clock: Callable[[], datetime] = datetime.now,
        *,
        followup_run_once: Callable[[config.Config, Path, Callable[[], bool]], sweep.RunResult] = _followup_run_once,
    ) -> None:
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.rpc_timeout = HOST_RPC_TIMEOUT
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.stopped = threading.Event()
        self._waiting: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._waiting_lock = threading.Lock()
        self._stdout_lock = threading.Lock()
        self._run_threads: list[threading.Thread] = []
        directory = state or state_dir()
        self.scheduler = Scheduler(
            self.call_host,
            run_once,
            self.load_config,
            clock,
            directory,
            stop=self.stopped.is_set,
            spawn=lambda job: self._spawn("pr-sweep-run", job),
        )
        self.followups = Scheduler(
            self.call_host,
            followup_run_once,
            self.load_config,
            clock,
            directory,
            stop=self.stopped.is_set,
            spawn=lambda job: self._spawn("pr-sweep-followups-run", job),
            title="Follow-ups",
            pane_id="pr_sweep_followups_pane",
            status_file="followups-status.json",
            frequency_of=lambda cfg: cfg.followup_frequency_minutes,
            provider_call=PROVIDER_FOLLOWUPS_RUN_NOW,
            run_action=ACTION_FOLLOWUPS_RUN_NOW,
            row_title=None,
        )
        self.schedulers = [self.scheduler, self.followups]
        self.routes: dict[str, list[Scheduler]] = {
            PROVIDER_RUN_NOW: [self.scheduler],
            ACTION_RUN_NOW: [self.scheduler],
            PROVIDER_FOLLOWUPS_RUN_NOW: [self.followups],
            ACTION_FOLLOWUPS_RUN_NOW: [self.followups],
            SETTINGS_CHANGED: self.schedulers,
        }

    def send(self, message: dict[str, Any]) -> None:
        with self._stdout_lock:
            try:
                self.stdout.write(json.dumps(message) + "\n")
                self.stdout.flush()
            except (OSError, ValueError):
                self.stopped.set()

    def read_stdin(self) -> None:
        for raw in self.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message:
                self.inbox.put(message)
            else:
                self._deliver(message)
        self.stopped.set()
        with self._waiting_lock:
            for slot in self._waiting.values():
                slot.put(None)
        self.inbox.put(_EOF)

    def _deliver(self, reply: dict[str, Any]) -> None:
        reply_id = reply.get("id")
        with self._waiting_lock:
            slot = self._waiting.get(reply_id) if isinstance(reply_id, int) else None
        if slot is not None:
            slot.put(reply)

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        req_id = next(_outbound_ids)
        slot: queue.Queue[dict[str, Any] | None] = queue.Queue()
        with self._waiting_lock:
            if self.stopped.is_set():
                return None
            self._waiting[req_id] = slot
        try:
            self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return slot.get(timeout=self.rpc_timeout)
        except queue.Empty:
            return None
        finally:
            with self._waiting_lock:
                self._waiting.pop(req_id, None)

    def call_host(self, method: str, params: dict[str, Any]) -> Any:
        reply = self._request(method, params)
        return reply.get("result") if reply else None

    def handle_inbound(self, message: dict[str, Any]) -> None:
        targets = self.routes.get(message["method"])
        if targets is None:
            reply = process_request(message)
        else:
            replies = [target.handle(message) for target in targets]
            reply = next((found for found in replies if found is not None), None)
        if reply is not None:
            self.send(reply)

    def load_config(self) -> config.Config:
        settings: dict[str, Any] = {}
        for key in SETTING_KEYS:
            reply = self._request("config.get", {"key": key})
            if reply is None:
                raise NoHostReply(f"no reply to config.get {key}")
            result = reply.get("result")
            if isinstance(result, dict) and result.get("value") is not None:
                settings[key] = result["value"]
        return config.load(settings)

    def _spawn(self, name: str, job: Callable[[], None]) -> None:
        def body() -> None:
            try:
                job()
            finally:
                self.inbox.put(_WAKE)

        thread = threading.Thread(target=body, name=name)
        self._run_threads = [alive for alive in self._run_threads if alive.is_alive()]
        self._run_threads.append(thread)
        thread.start()

    def run(self) -> None:
        threading.Thread(target=self.read_stdin, daemon=True).start()
        started = False
        grace_ends = time.monotonic() + STARTUP_GRACE
        while True:
            wait = self._wait() if started else max(0.0, grace_ends - time.monotonic())
            try:
                item = self.inbox.get(timeout=wait)
            except queue.Empty:
                item = None
            if item is _EOF:
                break
            if item is _WAKE:
                item = None
            if not started and (item is None or item.get("method") in self.routes):
                self._each(Scheduler.start)
                started = True
            if item is not None:
                self.handle_inbound(item)
            if started:
                self._each(Scheduler.tick)
        for thread in self._run_threads:
            thread.join()

    def _each(self, action: Callable[[Scheduler], None]) -> None:
        for scheduler in self.schedulers:
            action(scheduler)

    def _wait(self) -> float | None:
        waits = [wait for wait in (s.seconds_until_next() for s in self.schedulers) if wait is not None]
        return min(waits, default=None)


def main() -> None:
    Runtime().run()


if __name__ == "__main__":
    main()
