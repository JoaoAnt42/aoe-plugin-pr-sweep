import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pr_sweep.config import Config
from pr_sweep.scheduler import Scheduler
from pr_sweep.sweep import RunResult

T0 = datetime(2026, 12, 17, 12, 0)  # noqa: DTZ001
RUN_NOW_CALL = {"jsonrpc": "2.0", "id": "h-1", "method": "provider.run_now", "params": {}}
RUN_NOW_ACTION = {"jsonrpc": "2.0", "method": "pr_sweep.run_now", "params": {"origin": "dashboard"}}
SETTINGS_CHANGED = {
    "jsonrpc": "2.0",
    "method": "plugin.settings.changed",
    "params": {"revision": 2, "changed_keys": ["frequency_minutes"]},
}
INBOX = {"id": "s-inbox", "title": "pr-sweep"}


class Rig:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.now = T0
        self.cfg = Config()
        self.sessions: list[dict[str, Any]] = [{"id": "s-other", "title": "pr-acme-7"}, INBOX]
        self.events: list[tuple[Any, ...]] = []
        self.outcome: Any = RunResult(lines=["opened pr-acme-1"])
        self.during_run: Any = None
        self.scheduler = Scheduler(
            host_call=self.host_call,
            run_once=self.run_once,
            load_config=lambda: self.cfg,
            clock=lambda: self.now,
            state_dir=state_dir,
        )

    def host_call(self, method: str, params: dict[str, Any]) -> Any:
        self.events.append(("host", method, params))
        return {"sessions": self.sessions} if method == "sessions.list" else {}

    def run_once(self, _cfg: Config, _state_dir: Path, _stop: Callable[[], bool]) -> RunResult:
        self.events.append(("run",))
        if self.during_run:
            self.during_run()
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def runs(self) -> int:
        return sum(1 for event in self.events if event[0] == "run")

    def pushes(self, slot: str) -> list[dict[str, Any]]:
        return [event[2] for event in self.events if event[:2] == ("host", "ui.state.set") and event[2]["slot"] == slot]

    def notifies(self) -> list[dict[str, Any]]:
        return [event[2] for event in self.events if event[:2] == ("host", "ui.notify")]

    def status(self) -> dict[str, Any]:
        path = self.state_dir / "status.json"
        assert path.exists()
        return json.loads(path.read_text())

    def write_status(self, **fields: Any) -> None:
        body = {"last_run_at": None, "next_run_at": None, "lines": [], "error": None} | fields
        (self.state_dir / "status.json").write_text(json.dumps(body))


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def blocks_of(push: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    pending = list(push["payload"].get("blocks", []))
    while pending:
        block = pending.pop(0)
        found.append(block)
        pending.extend(block.get("children", []))
    return found


def text_of(push: dict[str, Any]) -> str:
    return json.dumps(push["payload"]).lower()


def index_of_first_run(rig: Rig) -> int:
    return next(i for i, event in enumerate(rig.events) if event[0] == "run")


def test_runs_at_once_when_status_has_no_next_run(rig):
    rig.scheduler.start()

    assert rig.scheduler.due()
    rig.scheduler.tick()

    assert rig.runs() == 1


@pytest.mark.parametrize(("frequency", "seconds"), [(None, 1200), (7, 420)])
def test_next_run_is_one_frequency_after_the_run(rig, frequency, seconds):
    if frequency:
        rig.cfg.frequency_minutes = frequency
    rig.scheduler.start()

    rig.scheduler.tick()

    assert datetime.fromisoformat(rig.status()["next_run_at"]) == T0 + timedelta(seconds=seconds)
    assert not rig.scheduler.due()
    assert rig.scheduler.seconds_until_next() == seconds
    rig.advance(seconds=seconds - 1)
    rig.scheduler.tick()
    assert rig.runs() == 1
    rig.advance(seconds=1)
    assert rig.scheduler.due()
    rig.scheduler.tick()
    assert rig.runs() == 2


def test_waits_for_a_next_run_saved_in_the_future(rig):
    rig.write_status(last_run_at=T0.isoformat(), next_run_at=(T0 + timedelta(minutes=9)).isoformat())
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 0
    assert rig.scheduler.seconds_until_next() == 540


def test_settings_change_restarts_the_countdown(rig):
    rig.scheduler.start()
    rig.scheduler.tick()
    rig.advance(minutes=10)
    rig.cfg = Config(frequency_minutes=30)

    assert rig.scheduler.handle(SETTINGS_CHANGED) is None

    assert datetime.fromisoformat(rig.status()["next_run_at"]) == rig.now + timedelta(minutes=30)
    assert rig.scheduler.seconds_until_next() == 1800
    rig.advance(minutes=20)
    rig.scheduler.tick()
    assert rig.runs() == 1


def test_runs_never_overlap(rig):
    rig.during_run = lambda: (rig.scheduler.request_run(), rig.scheduler.tick(), rig.scheduler.tick())
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 1


def test_run_now_provider_call_accepts_at_once_then_runs_after_a_running_push(rig):
    rig.write_status(last_run_at=T0.isoformat(), next_run_at=(T0 + timedelta(minutes=15)).isoformat())
    rig.scheduler.start()

    reply = rig.scheduler.handle(RUN_NOW_CALL)

    assert reply == {"jsonrpc": "2.0", "id": "h-1", "result": {"accepted": True}}
    assert rig.runs() == 0
    rig.scheduler.tick()
    assert rig.runs() == 1
    running = [push for push in rig.pushes("home-pane") if "running" in text_of(push)]
    assert running
    assert rig.events.index(("host", "ui.state.set", running[0])) < index_of_first_run(rig)


def test_pane_run_now_action_starts_a_run_after_a_running_push(rig):
    rig.write_status(last_run_at=T0.isoformat(), next_run_at=(T0 + timedelta(minutes=15)).isoformat())
    rig.scheduler.start()
    pushes_at_start = len(rig.pushes("home-pane"))

    assert rig.scheduler.handle(RUN_NOW_ACTION) is None
    rig.scheduler.tick()

    assert rig.runs() == 1
    running = [push for push in rig.pushes("home-pane")[pushes_at_start:] if "running" in text_of(push)]
    assert running
    assert rig.events.index(("host", "ui.state.set", running[0])) < index_of_first_run(rig)


def test_start_pushes_the_saved_status_to_the_pane_and_the_inbox_row(rig):
    rig.write_status(
        last_run_at=T0.replace(hour=11, minute=40).isoformat(),
        next_run_at=T0.replace(hour=12, minute=0).isoformat(),
        lines=["sent ready list"],
    )

    rig.scheduler.start()

    assert rig.pushes("home-pane")
    assert rig.pushes("row-column")
    pane = rig.pushes("home-pane")[-1]
    assert "11:40" in text_of(pane)
    assert "12:00" in text_of(pane)
    assert "sent ready list" in text_of(pane)
    assert any(b["kind"] == "action" and b["method"] == "pr_sweep.run_now" for b in blocks_of(pane))
    row = rig.pushes("row-column")[-1]
    assert row["session_id"] == "s-inbox"
    assert row["payload"]["text"] == "last 11:40 · next 12:00"


def test_pane_and_inbox_row_update_after_each_run(rig):
    rig.scheduler.start()
    rig.scheduler.tick()

    assert rig.pushes("home-pane")
    assert rig.pushes("row-column")
    pane = rig.pushes("home-pane")[-1]
    assert "opened pr-acme-1" in text_of(pane)
    assert "running" not in text_of(pane)
    row = rig.pushes("row-column")[-1]
    assert row["session_id"] == "s-inbox"
    assert row["payload"]["text"] == "last 12:00 · next 12:20"


def test_no_inbox_row_without_the_inbox_session(rig):
    rig.sessions = [{"id": "s-other", "title": "pr-acme-7"}]
    rig.scheduler.start()
    rig.scheduler.tick()

    assert rig.pushes("home-pane")
    assert rig.pushes("row-column") == []


def test_failed_run_notifies_once_records_the_error_and_stays_scheduled(rig):
    rig.outcome = RuntimeError("gh exploded")
    rig.scheduler.start()

    rig.scheduler.tick()

    assert len(rig.notifies()) == 1
    assert "gh exploded" in json.dumps(rig.notifies()[0])
    assert "gh exploded" in rig.status()["error"]
    assert datetime.fromisoformat(rig.status()["next_run_at"]) == T0 + timedelta(minutes=20)
    rig.advance(minutes=20)
    rig.outcome = RunResult()
    rig.scheduler.tick()
    assert rig.runs() == 2
    assert rig.status()["error"] is None
