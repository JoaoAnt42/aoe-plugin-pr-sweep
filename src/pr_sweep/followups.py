import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from pr_sweep import launcher
from pr_sweep.config import Config, Source
from pr_sweep.errors import Failed
from pr_sweep.launcher import Ctx, Target
from pr_sweep.proc import run
from pr_sweep.providers import reason
from pr_sweep.routing import load_state, save_state
from pr_sweep.scheduler import PANE_LINE_CHARS, _clip
from pr_sweep.sweep import RunResult

STATE_FILE = "followups.json"
GATE_SECONDS = 30
SOURCE_SECONDS = 120
STDERR_LINES = 20
PLACEHOLDER = re.compile(r"\{(profile|items)\}")


class FollowUp(NamedTuple):
    id: str
    what: str
    when: str
    context: str


def _problem(item: Any) -> str | None:
    if not isinstance(item, dict):
        return "is not an object"
    for key in ("id", "what"):
        if key not in item:
            return f"has no {key}"
        if not isinstance(item[key], str):
            return f"{key} is not a string"
    for key in ("when", "context"):
        if key in item and not isinstance(item[key], str):
            return f"{key} is not a string"
    return None


def parse_items(name: str, stdout: str) -> tuple[list[FollowUp], list[str]]:
    try:
        listed = json.loads(stdout)
    except ValueError as error:
        raise Failed(f"output is not JSON: {error}") from error
    if not isinstance(listed, list):
        raise Failed("output is not a JSON list")
    items: list[FollowUp] = []
    lines: list[str] = []
    for index, item in enumerate(listed):
        problem = _problem(item)
        if problem:
            lines.append(f"{name}: item {index} {problem}")
        else:
            items.append(FollowUp(item["id"], item["what"], item.get("when", ""), item.get("context", "")))
    return items, lines


def gate_closed(source: Source) -> str | None:
    if not source.gate.strip():
        return None
    result = run(["sh", "-c", source.gate], timeout=GATE_SECONDS, cwd=source.path)
    return reason(result) if result.returncode else None


def _stamp(item: FollowUp) -> str:
    return f"{item.when}\u0000{item.what}"


def _section(item: FollowUp) -> str:
    fields = [("when", item.when), ("what", item.what), ("context", item.context)]
    shown = [f"{label}: {value}" for label, value in fields if value]
    longest = max((len(ticks) for ticks in re.findall(r"`+", "\n".join(shown))), default=0)
    fence = "`" * max(3, longest + 1)
    return f"## Follow-up {' '.join(item.id.split())}\n\n{fence}\n" + "\n".join(shown) + f"\n{fence}"


def _text(cfg: Config, profile: str, items: list[FollowUp]) -> str:
    values = {"profile": profile, "items": "\n\n".join(_section(item) for item in items)}
    return PLACEHOLDER.sub(lambda found: values[found[1]], cfg.followup_prompt)


class _Run:
    def __init__(self, cfg: Config, state_dir: Path, stop: Callable[[], bool], state: dict[str, list[str]]) -> None:
        self.cfg = cfg
        self.state_dir = state_dir
        self.stop = stop
        self.state = state
        self.lines = list(cfg.followup_lines)
        self.failures = 0
        self.fresh: dict[str, list[tuple[Source, FollowUp]]] = {}
        self.where: dict[str, Path] = {}

    def fail(self, line: str) -> None:
        self.lines.append(line)
        self.failures += 1

    def collect(self, source: Source) -> None:
        closed = gate_closed(source)
        if closed is not None:
            self.lines.append(f"{source.name}: gate closed ({closed})")
            return
        result = run(["sh", "-c", source.source], timeout=SOURCE_SECONDS, cwd=source.path)
        if result.returncode:
            self.fail(f"{source.name}: {reason(result)}")
            return
        try:
            items, skipped = parse_items(source.name, result.stdout)
        except Failed as error:
            self.fail(f"{source.name}: {error}")
            return
        self.lines.extend(skipped)
        stderr = [line.strip() for line in result.stderr.splitlines() if line.strip()]
        self.lines.extend(_clip(f"{source.name}: {line}", PANE_LINE_CHARS) for line in stderr[:STDERR_LINES])
        new = [item for item in items if _stamp(item) not in self.state.get(f"{source.name}:{item.id}", [])]
        if new:
            self.where.setdefault(source.profile, source.path)
            self.fresh.setdefault(source.profile, []).extend((source, item) for item in new)
        elif items:
            self.lines.append(f"{source.name}: nothing new")
        elif not skipped:
            self.lines.append(f"{source.name}: nothing due")

    @staticmethod
    def _would(profile: str, title: str, session: str | None) -> str:
        if session:
            return f"would send to {session} ({title})"
        return f"would open session {title} in profile {profile}"

    def deliver(self, profile: str, found: list[tuple[Source, FollowUp]]) -> bool:
        title = f"followups-{profile}"
        try:
            session = launcher.find_inbox(profile, title)
            if self.cfg.followup_dry_run:
                self.lines.append(self._would(profile, title, session))
                return True
            text = _text(self.cfg, profile, [item for _, item in found])
            target = Target(profile, title, self.where[profile], title)
            confirmed = launcher.deliver(target, text, Ctx(state_dir=self.state_dir / "kickoffs"), session)
        except Failed as error:
            self.fail(f"{title} {error}")
            return True
        for source, item in found:
            key = f"{source.name}:{item.id}"
            self.state[key] = [*self.state.get(key, []), _stamp(item)]
        if not confirmed:
            self.lines.append(f"{title} kickoff not confirmed")
        try:
            save_state(self.state_dir, self.state, STATE_FILE)
        except Failed as error:
            self.fail(str(error))
            return False
        return True

    def send(self) -> None:
        for profile, found in self.fresh.items():
            if self.stop() or not self.deliver(profile, found):
                return


def run_once(cfg: Config, state_dir: Path, stop: Callable[[], bool]) -> RunResult:
    lines = list(cfg.followup_lines)
    if not cfg.followups:
        if not lines:
            lines.append("no follow-up sources configured")
        return RunResult(lines)
    try:
        state = load_state(state_dir, STATE_FILE)
    except Failed as error:
        return RunResult([*lines, str(error)], 1)
    current = _Run(cfg, state_dir, stop, state)
    for source in cfg.followups:
        if stop():
            break
        current.collect(source)
    if not stop():
        current.send()
    if stop():
        current.lines.append("stopped: the worker is shutting down")
    return RunResult(current.lines, current.failures)
