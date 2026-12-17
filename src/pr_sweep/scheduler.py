from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from pr_sweep.config import Config
from pr_sweep.sweep import RunResult


class Scheduler:
    def __init__(
        self,
        host_call: Callable[[str, dict[str, Any]], Any],
        run_once: Callable[[Config, Path, datetime], RunResult],
        load_config: Callable[[], Config],
        clock: Callable[[], datetime],
        state_dir: Path,
    ) -> None:
        self.host_call = host_call
        self.run_once = run_once
        self.load_config = load_config
        self.clock = clock
        self.state_dir = state_dir

    def start(self) -> None:
        return None

    def due(self) -> bool:
        return False

    def seconds_until_next(self) -> float:
        return 0.0

    def tick(self) -> None:
        return None

    def request_run(self) -> None:
        return None

    def on_settings_changed(self) -> None:
        return None

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:  # noqa: ARG002
        return None
