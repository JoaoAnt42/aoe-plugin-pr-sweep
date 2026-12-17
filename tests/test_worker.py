import json
import os
import queue
import threading
import time
from datetime import datetime

import pytest

from pr_sweep import worker
from pr_sweep.sweep import RunResult

T0 = datetime(2026, 12, 17, 12, 0)  # noqa: DTZ001
WAIT = 5


class Host:
    def __init__(self, tmp_path, run_once=None):
        worker_in, self._to_worker = os.pipe()
        self._from_worker, worker_out = os.pipe()
        self.to_worker = os.fdopen(self._to_worker, "w", buffering=1)
        self.from_worker = os.fdopen(self._from_worker)
        self.runtime = worker.Runtime(
            stdin=os.fdopen(worker_in),
            stdout=os.fdopen(worker_out, "w"),
            run_once=run_once or self.quick_run,
            state=tmp_path,
            clock=lambda: T0,
        )
        self.requests = queue.Queue()
        self.replies = queue.Queue()
        self.answer = self.default_answer
        self.runs = 0
        threading.Thread(target=self.serve, daemon=True).start()

    def quick_run(self, _cfg, _state_dir, _stop):
        self.runs += 1
        return RunResult(["done"])

    def default_answer(self, message):
        if message["method"] == "config.get":
            return {"value": None, "revision": 1}
        if message["method"] == "sessions.list":
            return {"sessions": []}
        return {}

    def serve(self):
        for line in self.from_worker:
            message = json.loads(line)
            if "method" not in message:
                self.replies.put(message)
                continue
            self.requests.put(message)
            answer = self.answer(message)
            if answer is not None:
                self.reply(message["id"], answer)

    def write(self, message):
        self.to_worker.write(json.dumps(message) + "\n")

    def reply(self, msg_id, result):
        self.write({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def start_reader(self):
        threading.Thread(target=self.runtime.read_stdin, daemon=True).start()

    def start(self):
        thread = threading.Thread(target=self.runtime.run, daemon=True)
        thread.start()
        return thread

    def close(self):
        self.to_worker.close()

    def reply_to(self, msg_id):
        while True:
            message = self.replies.get(timeout=WAIT)
            if message.get("id") == msg_id:
                return message


def until(check, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.fixture
def host(tmp_path):
    made = Host(tmp_path)
    yield made
    made.close()


def test_replies_reach_their_own_caller_whatever_their_order(host):
    held = {}

    def answer(message):
        if message["method"] == "slow":
            held["slow"] = message["id"]
        else:
            host.reply(message["id"], "fast-result")
            host.reply(held["slow"], "slow-result")

    host.answer = answer
    host.start_reader()
    results = {}
    slow = threading.Thread(target=lambda: results.update(slow=host.runtime.call_host("slow", {})))
    slow.start()
    until(lambda: "slow" in held)
    results["fast"] = host.runtime.call_host("fast", {})
    slow.join(WAIT)

    assert results == {"slow": "slow-result", "fast": "fast-result"}


def test_a_request_from_the_host_while_a_call_waits_goes_to_the_main_loop_and_the_reply_to_the_call(host):
    def answer(message):
        host.write({"jsonrpc": "2.0", "method": "plugin.settings.changed", "params": {"revision": 2}})
        return {"value": 30, "revision": 2}

    host.answer = answer
    host.start_reader()

    assert host.runtime.call_host("config.get", {"key": "frequency_minutes"}) == {"value": 30, "revision": 2}
    assert host.runtime.inbox.get(timeout=WAIT)["method"] == "plugin.settings.changed"


def test_run_now_gets_its_reply_while_a_sweep_is_running(tmp_path):
    release = threading.Event()
    started = threading.Event()

    def blocking_run(_cfg, _state_dir, _stop):
        started.set()
        release.wait(WAIT)
        return RunResult(["done"])

    host = Host(tmp_path, blocking_run)
    thread = host.start()
    try:
        host.write({"jsonrpc": "2.0", "id": "h-1", "method": "provider.run_now", "params": {}})
        assert host.reply_to("h-1")["result"] == {"accepted": True}
        assert started.wait(WAIT)
        host.write({"jsonrpc": "2.0", "id": "h-2", "method": "provider.run_now", "params": {}})
        assert host.reply_to("h-2")["result"] == {"accepted": True}
        assert not release.is_set()
    finally:
        release.set()
        host.close()
    thread.join(WAIT)
    assert not thread.is_alive()


def test_end_of_input_mid_run_stops_the_sweep_and_records_nothing(tmp_path):
    seen = {}

    def stoppable_run(_cfg, _state_dir, stop):
        seen["started"] = True
        deadline = time.monotonic() + WAIT
        while not stop() and time.monotonic() < deadline:
            time.sleep(0.01)
        seen["stopped"] = stop()
        return RunResult(["partial"])

    host = Host(tmp_path, stoppable_run)
    thread = host.start()
    host.write({"jsonrpc": "2.0", "method": "pr_sweep.run_now", "params": {}})
    until(lambda: seen.get("started"))
    host.close()
    thread.join(WAIT)

    assert not thread.is_alive()
    assert seen["stopped"] is True
    assert not (tmp_path / "status.json").exists()


def test_a_run_whose_settings_get_no_reply_runs_nothing_and_records_nothing(tmp_path):
    host = Host(tmp_path)
    host.runtime.rpc_timeout = 0.05
    host.answer = lambda message: None if message["method"] == "config.get" else host.default_answer(message)
    thread = host.start()
    host.write({"jsonrpc": "2.0", "method": "pr_sweep.run_now", "params": {}})
    until(lambda: host.requests.qsize() > 3)
    time.sleep(0.2)
    host.close()
    thread.join(WAIT)

    assert not thread.is_alive()
    assert host.runs == 0
    assert not (tmp_path / "status.json").exists()


def test_an_error_reply_to_config_get_counts_as_unset(tmp_path):
    host = Host(tmp_path)
    host.answer = lambda message: None
    host.start_reader()
    results = {}
    loader = threading.Thread(target=lambda: results.update(cfg=host.runtime.load_config()))
    loader.start()
    for _ in worker.SETTING_KEYS:
        request = host.requests.get(timeout=WAIT)
        host.write({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32602, "message": "unknown key"}})
    loader.join(WAIT)
    host.close()

    assert results["cfg"].frequency_minutes == 20
