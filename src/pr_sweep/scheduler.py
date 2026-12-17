import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pr_sweep.config import Config
from pr_sweep.rpc import result_response
from pr_sweep.sweep import RunResult

PROVIDER_RUN_NOW = "provider.run_now"
ACTION_RUN_NOW = "pr_sweep.run_now"
SETTINGS_CHANGED = "plugin.settings.changed"
SCHEDULER_METHODS = frozenset({PROVIDER_RUN_NOW, ACTION_RUN_NOW, SETTINGS_CHANGED})
INBOX_TITLE = "pr-sweep"
STATUS_FILE = "status.json"
NEVER = "never"


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _stamp(moment: datetime | None, fmt: str) -> str:
    return moment.strftime(fmt) if moment else NEVER


class Scheduler:
    def __init__(
        self,
        host_call: Callable[[str, dict[str, Any]], Any],
        run_once: Callable[[Config, Path, Callable[[], bool]], RunResult],
        load_config: Callable[[], Config],
        clock: Callable[[], datetime],
        state_dir: Path,
    ) -> None:
        self.host_call = host_call
        self.run_once = run_once
        self.load_config = load_config
        self.clock = clock
        self.state_dir = state_dir
        self.last_run_at: datetime | None = None
        self.next_run_at: datetime | None = None
        self.lines: list[str] = []
        self.error: str | None = None
        self.frequency = timedelta(minutes=Config().frequency_minutes)
        self.run_pending = False
        self.running = False

    def start(self) -> None:
        self._load_status()
        self._push()

    def due(self) -> bool:
        return self.run_pending or self.next_run_at is None or self.clock() >= self.next_run_at

    def seconds_until_next(self) -> float:
        if self.run_pending or self.next_run_at is None:
            return 0.0
        return max(0.0, (self.next_run_at - self.clock()).total_seconds())

    def tick(self) -> None:
        if self.running or not self.due():
            return
        self.running = True
        self.run_pending = False
        self._push_pane()
        try:
            cfg = self.load_config()
            self.frequency = timedelta(minutes=cfg.frequency_minutes)
            result = self.run_once(cfg, self.state_dir, lambda: False)
        except Exception as error:  # noqa: BLE001
            self.error = str(error)
            self.host_call("ui.notify", {"tone": "danger", "title": "PR Sweep run failed", "body": self.error})
        else:
            self.lines = result.lines
            self.error = None
        self.running = False
        self.last_run_at = self.clock()
        self.next_run_at = self.last_run_at + self.frequency
        self._save_status()
        self._push()

    def request_run(self) -> None:
        if not self.running:
            self.run_pending = True

    def on_settings_changed(self) -> None:
        self.frequency = timedelta(minutes=self.load_config().frequency_minutes)
        self.next_run_at = self.clock() + self.frequency
        self._save_status()
        self._push()

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        if method == PROVIDER_RUN_NOW:
            self.request_run()
            if message.get("id") is None:
                return None
            return result_response(message["id"], {"accepted": True})
        if method == ACTION_RUN_NOW:
            self.request_run()
        elif method == SETTINGS_CHANGED:
            self.on_settings_changed()
        return None

    def _load_status(self) -> None:
        try:
            saved = json.loads((self.state_dir / STATUS_FILE).read_text())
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
        self.state_dir.mkdir(parents=True, exist_ok=True)
        body = {
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "next_run_at": self.next_run_at.isoformat() if self.next_run_at else None,
            "lines": self.lines,
            "error": self.error,
        }
        target = self.state_dir / STATUS_FILE
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(body))
        temp.replace(target)

    def _push(self) -> None:
        self._push_pane()
        self._push_row()

    def _push_pane(self) -> None:
        blocks: list[dict[str, Any]] = [{"kind": "heading", "text": "PR Sweep"}]
        if self.running:
            blocks.append({"kind": "note", "text": "Running now", "tone": "info"})
        if self.error:
            blocks.append({"kind": "note", "text": f"Last run failed: {self.error}", "tone": "danger"})
        fmt = "%Y-%m-%d %H:%M"
        blocks.append({"kind": "row", "label": "Last run", "value": _stamp(self.last_run_at, fmt)})
        blocks.append({"kind": "row", "label": "Next run", "value": _stamp(self.next_run_at, fmt)})
        if self.lines:
            blocks.append(
                {
                    "kind": "section",
                    "title": "Last run",
                    "children": [{"kind": "note", "text": line} for line in self.lines],
                }
            )
        if self.running:
            blocks.append({"kind": "action", "label": "Run now", "disabled": True})
        else:
            blocks.append({"kind": "action", "label": "Run now", "method": ACTION_RUN_NOW, "variant": "primary"})
        self.host_call(
            "ui.state.set",
            {"slot": "home-pane", "id": "pr_sweep_pane", "payload": {"title": "PR Sweep", "blocks": blocks}},
        )

    def _push_row(self) -> None:
        listing = self.host_call("sessions.list", {"exclude": ["archived", "trashed"]})
        sessions = listing.get("sessions") if isinstance(listing, dict) else None
        if not isinstance(sessions, list):
            return
        text = f"last {_stamp(self.last_run_at, '%H:%M')} · next {_stamp(self.next_run_at, '%H:%M')}"
        for session in sessions:
            if isinstance(session, dict) and session.get("title") == INBOX_TITLE:
                self.host_call(
                    "ui.state.set",
                    {
                        "slot": "row-column",
                        "id": "pr_sweep_status",
                        "session_id": session.get("id"),
                        "payload": {"text": text},
                    },
                )
