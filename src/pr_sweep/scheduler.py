import json
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pr_sweep.config import Config
from pr_sweep.errors import NoHostReply
from pr_sweep.rpc import result_response
from pr_sweep.sweep import RunResult

PROVIDER_RUN_NOW = "provider.run_now"
ACTION_RUN_NOW = "pr_sweep.run_now"
PROVIDER_FOLLOWUPS_RUN_NOW = "provider.followups_run_now"
ACTION_FOLLOWUPS_RUN_NOW = "pr_sweep.followups_run_now"
SETTINGS_CHANGED = "plugin.settings.changed"
TITLE = "PR Sweep"
PANE_ID = "pr_sweep_pane"
INBOX_TITLE = "pr-sweep"
STATUS_FILE = "status.json"
NEVER = "never"
PANE_LINES = 200
PANE_LINE_CHARS = 500
PANE_TEXT_BYTES = 32 * 1024
NOTIFY_BODY_BYTES = 4000


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


def _stamp(moment: datetime | None, fmt: str) -> str:
    return moment.strftime(fmt) if moment else NEVER


def _clip(text: str, limit: int) -> str:
    data = text.encode()
    return text if len(data) <= limit else data[: limit - 3].decode(errors="ignore") + "..."


def _recent(lines: list[str]) -> tuple[list[str], int]:
    shown: list[str] = []
    used = 0
    for line in reversed(lines[-PANE_LINES:]):
        cut = _clip(line, PANE_LINE_CHARS)
        used += len(cut.encode())
        if used > PANE_TEXT_BYTES:
            break
        shown.append(cut)
    shown.reverse()
    return shown, len(lines) - len(shown)


def _inline(job: Callable[[], None]) -> None:
    job()


def _sweep_frequency(cfg: Config) -> int:
    return cfg.frequency_minutes


class Scheduler:
    def __init__(  # noqa: PLR0913
        self,
        host_call: Callable[[str, dict[str, Any]], Any],
        run_once: Callable[[Config, Path, Callable[[], bool]], RunResult],
        load_config: Callable[[], Config],
        clock: Callable[[], datetime],
        state_dir: Path,
        *,
        stop: Callable[[], bool] = lambda: False,
        spawn: Callable[[Callable[[], None]], None] = _inline,
        title: str = TITLE,
        pane_id: str = PANE_ID,
        status_file: str = STATUS_FILE,
        frequency_of: Callable[[Config], int] = _sweep_frequency,
        provider_call: str = PROVIDER_RUN_NOW,
        run_action: str = ACTION_RUN_NOW,
        row_title: str | None = INBOX_TITLE,
    ) -> None:
        self.host_call = host_call
        self.run_once = run_once
        self.load_config = load_config
        self.clock = clock
        self.state_dir = state_dir
        self.stop = stop
        self.spawn = spawn
        self.title = title
        self.pane_id = pane_id
        self.status_file = status_file
        self.frequency_of = frequency_of
        self.provider_call = provider_call
        self.run_action = run_action
        self.row_title = row_title
        self.last_run_at: datetime | None = None
        self.next_run_at: datetime | None = None
        self.lines: list[str] = []
        self.error: str | None = None
        self.frequency = timedelta(minutes=frequency_of(Config()))
        self.run_pending = False
        self.running = False
        self._lock = threading.Lock()

    def start(self) -> None:
        self._load_status()
        self._push()

    def due(self) -> bool:
        return self.run_pending or self.next_run_at is None or self.clock() >= self.next_run_at

    def seconds_until_next(self) -> float | None:
        if self.running:
            return None
        if self.run_pending or self.next_run_at is None:
            return 0.0
        return max(0.0, (self.next_run_at - self.clock()).total_seconds())

    def tick(self) -> None:
        with self._lock:
            if self.running or self.stop() or not self.due():
                return
            self.running = True
            self.run_pending = False
        self._push_pane()
        self.spawn(self._run)

    def _run(self) -> None:
        lines: list[str] | None = None
        error: str | None = None
        try:
            cfg = self.load_config()
            self.frequency = timedelta(minutes=self.frequency_of(cfg))
            lines = self.run_once(cfg, self.state_dir, self.stop).lines
        except NoHostReply:
            pass
        except Exception as failure:  # noqa: BLE001
            error = str(failure)
        recorded = (lines is not None or error is not None) and not self.stop()
        with self._lock:
            self.running = False
            if recorded:
                if lines is not None:
                    self.lines = lines
                self.error = error
                self.last_run_at = self.clock()
                self.next_run_at = self.last_run_at + self.frequency
        if recorded and error is not None:
            self._notify(f"{self.title} run failed", error)
        if recorded:
            self._save_status()
        self._push()

    def request_run(self) -> None:
        with self._lock:
            self.run_pending = True

    def on_settings_changed(self) -> None:
        try:
            frequency = timedelta(minutes=self.frequency_of(self.load_config()))
        except NoHostReply:
            return
        with self._lock:
            self.frequency = frequency
            self.next_run_at = self.clock() + frequency
        self._save_status()
        self._push()

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        if method == self.provider_call:
            self.request_run()
            if message.get("id") is None:
                return None
            return result_response(message["id"], {"accepted": True})
        if method == self.run_action:
            self.request_run()
        elif method == SETTINGS_CHANGED:
            self.on_settings_changed()
        return None

    def _notify(self, title: str, body: str) -> None:
        self.host_call("ui.notify", {"tone": "danger", "title": title, "body": _clip(body, NOTIFY_BODY_BYTES)})

    def _load_status(self) -> None:
        try:
            saved = json.loads((self.state_dir / self.status_file).read_text())
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        self.last_run_at = _moment(saved.get("last_run_at"))
        self.next_run_at = _moment(saved.get("next_run_at"))
        lines = saved.get("lines")
        self.lines = [line for line in lines if isinstance(line, str)] if isinstance(lines, list) else []
        error = saved.get("error")
        self.error = error if isinstance(error, str) else None

    def _save_status(self) -> None:
        target = self.state_dir / self.status_file
        with self._lock:
            body = {
                "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
                "next_run_at": self.next_run_at.isoformat() if self.next_run_at else None,
                "lines": self.lines,
                "error": self.error,
            }
            try:
                self.state_dir.mkdir(parents=True, exist_ok=True)
                temp = target.with_suffix(".tmp")
                temp.write_text(json.dumps(body))
                temp.replace(target)
            except OSError as failure:
                problem = f"cannot save {target}: {failure}"
                self.error = problem
            else:
                return
        self._notify(f"{self.title} cannot save its status", problem)

    def _push(self) -> None:
        self._push_pane()
        if self.row_title is not None:
            self._push_row()

    def _push_pane(self) -> None:
        blocks: list[dict[str, Any]] = [{"kind": "heading", "text": self.title}]
        if self.running:
            blocks.append({"kind": "note", "text": "Running now", "tone": "info"})
        if self.error:
            text = _clip(f"Last run failed: {self.error}", PANE_LINE_CHARS)
            blocks.append({"kind": "note", "text": text, "tone": "danger"})
        fmt = "%Y-%m-%d %H:%M"
        blocks.append({"kind": "row", "label": "Last run", "value": _stamp(self.last_run_at, fmt)})
        blocks.append({"kind": "row", "label": "Next run", "value": _stamp(self.next_run_at, fmt)})
        if self.lines:
            shown, hidden = _recent(self.lines)
            children = [{"kind": "note", "text": line} for line in shown]
            if hidden:
                more = f"{hidden} earlier lines are in {self.state_dir / self.status_file}"
                children.insert(0, {"kind": "note", "text": more})
            blocks.append({"kind": "section", "title": "Last run", "children": children})
        if self.running:
            blocks.append({"kind": "action", "label": "Run now", "disabled": True})
        else:
            blocks.append({"kind": "action", "label": "Run now", "method": self.run_action, "variant": "primary"})
        self.host_call(
            "ui.state.set",
            {"slot": "home-pane", "id": self.pane_id, "payload": {"title": self.title, "blocks": blocks}},
        )

    def _push_row(self) -> None:
        listing = self.host_call("sessions.list", {"exclude": ["archived", "trashed"]})
        sessions = listing.get("sessions") if isinstance(listing, dict) else None
        if not isinstance(sessions, list):
            return
        text = f"last {_stamp(self.last_run_at, '%H:%M')} · next {_stamp(self.next_run_at, '%H:%M')}"
        for session in sessions:
            if isinstance(session, dict) and session.get("title") == self.row_title:
                self.host_call(
                    "ui.state.set",
                    {
                        "slot": "row-column",
                        "id": "pr_sweep_status",
                        "session_id": session.get("id"),
                        "payload": {"text": text},
                    },
                )
