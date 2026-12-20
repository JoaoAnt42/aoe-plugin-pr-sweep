import json
import os
import queue
import threading
import time
from datetime import datetime, timedelta

import pytest

from pr_sweep import worker
from pr_sweep.sweep import RunResult

T0 = datetime(2026, 12, 17, 12, 0)  # noqa: DTZ001
WAIT = 5


class Host:
    def __init__(self, tmp_path, run_once=None, followup_run_once=None):
        worker_in, self._to_worker = os.pipe()
        self._from_worker, worker_out = os.pipe()
        self.to_worker = os.fdopen(self._to_worker, "w", buffering=1)
        self.from_worker = os.fdopen(self._from_worker)
        extra = {"followup_run_once": followup_run_once} if followup_run_once else {}
        self.runtime = worker.Runtime(
            stdin=os.fdopen(worker_in),
            stdout=os.fdopen(worker_out, "w"),
            run_once=run_once or self.quick_run,
            state=tmp_path,
            clock=lambda: T0,
            **extra,
        )
        self.requests = queue.Queue()
        self.replies = queue.Queue()
        self.answer = self.default_answer
        self.runs = 0
        self.closed = False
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
        try:
            self.to_worker.write(json.dumps(message) + "\n")
        except ValueError:
            if not self.closed:
                raise

    def reply(self, msg_id, result):
        self.write({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def start_reader(self):
        threading.Thread(target=self.runtime.read_stdin, daemon=True).start()

    def start(self):
        thread = threading.Thread(target=self.runtime.run, daemon=True)
        thread.start()
        return thread

    def close(self):
        self.closed = True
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


@pytest.mark.parametrize("job", ["sweep", "followups"])
def test_end_of_input_mid_run_stops_the_job_and_records_nothing(tmp_path, job):
    seen = {}

    def stoppable_run(_cfg, _state_dir, stop):
        seen["started"] = True
        deadline = time.monotonic() + WAIT
        while not stop() and time.monotonic() < deadline:
            time.sleep(0.01)
        seen["stopped"] = stop()
        return RunResult(["partial"])

    host = Host(tmp_path, **{"run_once" if job == "sweep" else "followup_run_once": stoppable_run})
    thread = host.start()
    until(lambda: seen.get("started"))
    host.close()
    thread.join(WAIT)

    assert not thread.is_alive()
    assert seen["stopped"] is True
    assert not (tmp_path / STATUS_FILES[job]).exists()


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


def test_the_follow_up_resend_when_closed_setting_reaches_the_loaded_config(tmp_path):
    host = Host(tmp_path)
    host.answer = lambda message: (
        {"value": True, "revision": 1}
        if message["params"]["key"] == "followup_resend_when_closed"
        else {"value": None, "revision": 1}
    )
    host.start_reader()

    assert host.runtime.load_config().followup_resend_when_closed is True
    host.close()


STATUS_FILES = {"sweep": "status.json", "followups": "followups-status.json"}
RUN_NOW = {"jsonrpc": "2.0", "params": {}}


def save_status(tmp_path, name, next_run_at, lines=()):
    body = {"last_run_at": None, "next_run_at": next_run_at.isoformat(), "lines": list(lines), "error": None}
    (tmp_path / name).write_text(json.dumps(body))


def saved(tmp_path, job):
    return json.loads((tmp_path / STATUS_FILES[job]).read_text())


def run_for(job, ran):
    def run(_cfg, _state_dir, _stop):
        ran[job].append(True)
        return RunResult([f"{job} ran"])

    return run


@pytest.mark.parametrize(
    ("message", "job"),
    [
        ({"id": "h-1", "method": "provider.run_now"}, "sweep"),
        ({"method": "pr_sweep.run_now"}, "sweep"),
        ({"id": "h-1", "method": "provider.followups_run_now"}, "followups"),
        ({"method": "pr_sweep.followups_run_now"}, "followups"),
    ],
)
def test_each_run_now_method_starts_only_its_own_job(tmp_path, message, job):
    other = "sweep" if job == "followups" else "followups"
    for name in STATUS_FILES.values():
        save_status(tmp_path, name, T0 + timedelta(hours=1))
    ran = {"sweep": [], "followups": []}
    host = Host(tmp_path, run_for("sweep", ran), followup_run_once=run_for("followups", ran))
    thread = host.start()
    try:
        host.write(RUN_NOW | message)
        until(lambda: saved(tmp_path, job)["lines"] == [f"{job} ran"])
        time.sleep(0.2)

        assert len(ran[job]) == 1
        assert ran[other] == []
        assert saved(tmp_path, other)["lines"] == []
        if "id" in message:
            assert host.reply_to("h-1")["result"] == {"accepted": True}
    finally:
        host.close()
    thread.join(WAIT)


@pytest.mark.parametrize("blocked", ["sweep", "followups"])
def test_a_run_in_progress_does_not_delay_the_other_job(tmp_path, blocked):
    release = threading.Event()
    blocked_started = threading.Event()
    other = "followups" if blocked == "sweep" else "sweep"

    def run_for_job(job):
        def run(_cfg, _state_dir, _stop):
            if job == blocked:
                blocked_started.set()
                release.wait(WAIT)
                return RunResult(["done"])
            return RunResult([f"ran while {blocked} was running: {blocked_started.wait(WAIT)}"])

        return run

    host = Host(tmp_path, run_for_job("sweep"), followup_run_once=run_for_job("followups"))
    thread = host.start()
    try:
        expected = [f"ran while {blocked} was running: True"]
        until(lambda: (tmp_path / STATUS_FILES[other]).exists() and saved(tmp_path, other)["lines"] == expected)
    finally:
        release.set()
        host.close()
    thread.join(WAIT)
    assert not thread.is_alive()


def test_shutdown_waits_for_the_sweep_thread_and_the_follow_up_thread(tmp_path):
    started = {"sweep": threading.Event(), "followups": threading.Event()}
    finished = {"sweep": False, "followups": False}

    def run_for_job(job):
        def run(_cfg, _state_dir, stop):
            started[job].set()
            while not stop():
                time.sleep(0.01)
            time.sleep(0.3)
            finished[job] = True
            return RunResult(["partial"])

        return run

    host = Host(tmp_path, run_for_job("sweep"), followup_run_once=run_for_job("followups"))
    thread = host.start()
    host.write(RUN_NOW | {"method": "pr_sweep.run_now"})
    assert started["sweep"].wait(WAIT)
    assert started["followups"].wait(WAIT)
    host.close()
    thread.join(WAIT)

    assert not thread.is_alive()
    assert finished == {"sweep": True, "followups": True}


def test_a_settings_change_restarts_both_countdowns_each_at_its_own_frequency(tmp_path):
    for name in STATUS_FILES.values():
        save_status(tmp_path, name, T0 + timedelta(minutes=5))
    host = Host(tmp_path, followup_run_once=run_for("followups", {"followups": []}))
    thread = host.start()
    try:
        host.write(RUN_NOW | {"method": "plugin.settings.changed", "params": {"revision": 2}})

        until(
            lambda: (
                (saved(tmp_path, "sweep")["next_run_at"], saved(tmp_path, "followups")["next_run_at"])
                == ((T0 + timedelta(minutes=20)).isoformat(), (T0 + timedelta(minutes=60)).isoformat())
            )
        )
    finally:
        host.close()
    thread.join(WAIT)


def test_the_worker_pushes_the_pr_sweep_pane_and_the_follow_ups_pane_with_their_own_run_now(tmp_path):
    host = Host(tmp_path, followup_run_once=run_for("followups", {"followups": []}))
    panes = {}

    def methods_of(payload):
        return {block.get("method") for block in payload["blocks"] if block["kind"] == "action"}

    def both_idle():
        while not host.requests.empty():
            request = host.requests.get_nowait()
            params = request["params"]
            if request["method"] == "ui.state.set" and params["slot"] == "home-pane":
                panes[params["id"]] = params["payload"]
        ids = {"pr_sweep_pane", "pr_sweep_followups_pane"}
        return ids <= set(panes) and all(None not in methods_of(panes[pane_id]) for pane_id in ids)

    thread = host.start()
    try:
        until(both_idle)
    finally:
        host.close()
    thread.join(WAIT)

    methods = {pane_id: methods_of(payload) for pane_id, payload in panes.items()}
    assert panes["pr_sweep_followups_pane"]["title"] == "Follow-ups"
    assert methods["pr_sweep_followups_pane"] == {"pr_sweep.followups_run_now"}
    assert methods["pr_sweep_pane"] == {"pr_sweep.run_now"}
