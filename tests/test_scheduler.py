import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pr_sweep.config import Config
from pr_sweep.errors import NoHostReply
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
    status_file = "status.json"

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.now = T0
        self.cfg = Config()
        self.sessions: list[dict[str, Any]] = [{"id": "s-other", "title": "pr-acme-7"}, INBOX]
        self.events: list[tuple[Any, ...]] = []
        self.outcome: Any = RunResult(lines=["opened pr-acme-1"])
        self.during_run: Any = None
        self.scheduler = self.make_scheduler()

    def make_scheduler(self) -> Scheduler:
        return Scheduler(
            host_call=self.host_call,
            run_once=self.run_once,
            load_config=lambda: self.cfg,
            clock=lambda: self.now,
            state_dir=self.state_dir,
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
        path = self.state_dir / self.status_file
        assert path.exists()
        return json.loads(path.read_text())

    def write_status(self, **fields: Any) -> None:
        body = {"last_run_at": None, "next_run_at": None, "lines": [], "error": None} | fields
        (self.state_dir / self.status_file).write_text(json.dumps(body))


class FollowRig(Rig):
    status_file = "followups-status.json"

    def make_scheduler(self) -> Scheduler:
        return Scheduler(
            host_call=self.host_call,
            run_once=self.run_once,
            load_config=lambda: self.cfg,
            clock=lambda: self.now,
            state_dir=self.state_dir,
            title="Follow-ups",
            pane_id="pr_sweep_followups_pane",
            status_file="followups-status.json",
            frequency_of=lambda cfg: cfg.followup_frequency_minutes,
            run_action="pr_sweep.followups_run_now",
            row_title=None,
        )


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
def follow_rig(tmp_path: Path) -> FollowRig:
    return FollowRig(tmp_path)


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


def test_run_now_during_a_run_is_accepted_and_queues_one_more_run(rig):
    replies = []
    rig.during_run = lambda: replies.extend(rig.scheduler.handle(RUN_NOW_CALL) for _ in range(3))
    rig.scheduler.start()

    rig.scheduler.tick()

    assert replies == [{"jsonrpc": "2.0", "id": "h-1", "result": {"accepted": True}}] * 3
    assert rig.scheduler.due()
    rig.during_run = None
    rig.scheduler.tick()
    rig.scheduler.tick()
    assert rig.runs() == 2


def test_a_run_whose_settings_could_not_be_read_records_nothing(rig):
    rig.write_status(last_run_at=T0.isoformat(), next_run_at=T0.isoformat(), lines=["old line"])
    rig.scheduler.load_config = lambda: (_ for _ in ()).throw(NoHostReply("no reply to config.get repos"))
    before = rig.status()
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 0
    assert rig.status() == before
    assert rig.notifies() == []
    assert not rig.scheduler.running
    assert "running" not in text_of(rig.pushes("home-pane")[-1])
    assert rig.scheduler.lines == ["old line"]


def test_a_run_stopped_by_shutdown_records_nothing(rig):
    stopping = []
    rig.scheduler.stop = lambda: bool(stopping)
    rig.during_run = lambda: stopping.append(True)
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 1
    assert not (rig.state_dir / "status.json").exists()
    assert rig.notifies() == []


def test_no_run_starts_once_shutdown_began(rig):
    rig.scheduler.stop = lambda: True
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 0


def test_the_pane_shows_the_newest_lines_and_stays_under_the_payload_cap(rig):
    rig.outcome = RunResult(lines=[f"line {n} " + "é" * 500 for n in range(1000)])
    rig.scheduler.start()

    rig.scheduler.tick()

    pane = rig.pushes("home-pane")[-1]
    assert len(json.dumps(pane["payload"], ensure_ascii=False).encode()) < 48 * 1024
    texts = [block.get("text", "") for block in blocks_of(pane)]
    assert any(text.startswith("line 999 ") for text in texts)
    assert not any(text.startswith("line 0 ") for text in texts)
    assert any("earlier lines" in text and "status.json" in text for text in texts)
    assert len(rig.status()["lines"]) == 1000


def test_the_pane_shows_every_line_of_a_short_run(rig):
    rig.outcome = RunResult(lines=["one", "two"])
    rig.scheduler.start()

    rig.scheduler.tick()

    texts = [block.get("text", "") for block in blocks_of(rig.pushes("home-pane")[-1])]
    assert "one" in texts and "two" in texts
    assert not any("earlier lines" in text for text in texts)


@pytest.mark.parametrize("char", ["x", "é"])
def test_a_long_failure_is_cut_to_fit_the_notification_body(rig, char):
    rig.outcome = RuntimeError(char * 10_000)
    rig.scheduler.start()

    rig.scheduler.tick()

    (notice,) = rig.notifies()
    assert len(notice["body"].encode()) < 4096
    assert notice["body"].startswith(char * 100)
    assert len(rig.status()["error"]) == 10_000


def test_a_status_file_that_cannot_be_saved_is_reported_and_the_worker_goes_on(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the state dir should be")
    rig = Rig(blocked)
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 1
    assert any("cannot save" in notice["body"] for notice in rig.notifies())
    assert "cannot save" in (rig.scheduler.error or "")
    assert rig.scheduler.next_run_at == T0 + timedelta(minutes=20)


@pytest.mark.parametrize(
    "status",
    [
        "{not json",
        "[]",
        json.dumps({"next_run_at": 5}),
        json.dumps({"next_run_at": "tomorrow"}),
        json.dumps({"lines": "x"}),
    ],
)
def test_an_unreadable_status_file_runs_at_once(rig, status):
    (rig.state_dir / "status.json").write_text(status)
    rig.scheduler.start()

    assert rig.scheduler.due()
    rig.scheduler.tick()
    assert rig.runs() == 1


def test_a_next_run_saved_with_a_timezone_is_compared_without_crashing(rig):
    rig.write_status(next_run_at="2999-01-01T00:00:00+00:00")
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 0
    assert rig.scheduler.seconds_until_next() > 0


@pytest.mark.parametrize("listing", [None, {}, {"sessions": None}, {"sessions": ["s-inbox", 5]}])
def test_an_odd_sessions_list_answer_pushes_no_row(rig, listing):
    rig.host_call = lambda method, params: (rig.events.append(("host", method, params)), listing)[1]
    rig.scheduler.host_call = rig.host_call
    rig.scheduler.start()

    rig.scheduler.tick()

    assert rig.runs() == 1
    assert rig.pushes("row-column") == []


@pytest.mark.parametrize(("minutes", "seconds"), [(None, 3600), (7, 420)])
def test_follow_up_next_run_is_one_follow_up_frequency_after_the_run(follow_rig, minutes, seconds):
    follow_rig.cfg.frequency_minutes = 5
    if minutes:
        follow_rig.cfg.followup_frequency_minutes = minutes
    follow_rig.scheduler.start()

    follow_rig.scheduler.tick()

    assert datetime.fromisoformat(follow_rig.status()["next_run_at"]) == T0 + timedelta(seconds=seconds)
    assert follow_rig.scheduler.seconds_until_next() == seconds
    assert not (follow_rig.state_dir / "status.json").exists()


def test_follow_up_settings_change_restarts_the_countdown_at_the_follow_up_frequency(follow_rig):
    follow_rig.scheduler.start()
    follow_rig.scheduler.tick()
    follow_rig.advance(minutes=10)
    follow_rig.cfg.frequency_minutes = 5
    follow_rig.cfg.followup_frequency_minutes = 45

    follow_rig.scheduler.handle(SETTINGS_CHANGED)

    assert datetime.fromisoformat(follow_rig.status()["next_run_at"]) == follow_rig.now + timedelta(minutes=45)
    assert follow_rig.scheduler.seconds_until_next() == 2700


def test_follow_up_pane_shows_its_own_saved_status_and_a_run_now_button(follow_rig):
    follow_rig.write_status(
        last_run_at=T0.replace(hour=11, minute=0).isoformat(),
        next_run_at=T0.replace(hour=13, minute=0).isoformat(),
        lines=["aws: nothing due"],
    )
    (follow_rig.state_dir / "status.json").write_text(json.dumps({"lines": ["sweep line"]}))

    follow_rig.scheduler.start()

    panes = follow_rig.pushes("home-pane")
    assert panes
    assert {pane["id"] for pane in panes} == {"pr_sweep_followups_pane"}
    pane = panes[-1]
    assert pane["payload"]["title"] == "Follow-ups"
    assert "11:00" in text_of(pane)
    assert "13:00" in text_of(pane)
    assert "aws: nothing due" in text_of(pane)
    assert "sweep line" not in text_of(pane)
    assert any(b["kind"] == "action" and b["method"] == "pr_sweep.followups_run_now" for b in blocks_of(pane))


def test_follow_up_job_pushes_no_row_to_any_session(follow_rig):
    follow_rig.scheduler.start()

    follow_rig.scheduler.tick()

    assert follow_rig.pushes("home-pane")
    assert follow_rig.pushes("row-column") == []


def test_a_failed_follow_up_run_notifies_under_its_own_title_and_keeps_its_own_status(follow_rig):
    follow_rig.outcome = RuntimeError("source exploded")
    follow_rig.scheduler.start()

    follow_rig.scheduler.tick()

    (notice,) = follow_rig.notifies()
    assert notice["title"] == "Follow-ups run failed"
    assert "source exploded" in follow_rig.status()["error"]
    assert follow_rig.pushes("home-pane")[-1]["payload"]["title"] == "Follow-ups"


def test_a_follow_up_status_file_that_cannot_be_saved_is_reported_under_its_own_title(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the state dir should be")
    rig = FollowRig(blocked)
    rig.scheduler.start()

    rig.scheduler.tick()

    assert any(notice["title"] == "Follow-ups cannot save its status" for notice in rig.notifies())
