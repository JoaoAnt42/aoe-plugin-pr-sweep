from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pr_sweep.proc import run  # noqa: F401

DEFAULT_RECEIVE_PROMPT = "Handle the feedback, failing checks and conflicts on {url}. Push fixes to the PR branch."
DEFAULT_REVIEW_PROMPT = "Review the pull request {url} and leave your review on it."


@dataclass
class Repo:
    repo: str
    path: Path
    profile: str
    gh_account: str = ""
    sweep: bool = True
    review: bool = False
    merge_command: str = ""
    azure_config_dir: str = ""
    azure_extension_dir: str = ""
    host: str = ""
    name: str = ""
    org_url: str = ""
    project: str = ""


@dataclass
class Config:
    repos: list[Repo] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    partial_profiles: set[str] = field(default_factory=set)
    frequency_minutes: int = 20
    dry_run: bool = True
    inbox_mode: str = "overall"
    inbox_profile: str = "default"
    receive_prompt: str = DEFAULT_RECEIVE_PROMPT
    review_prompt: str = DEFAULT_REVIEW_PROMPT
    ignore_logins: list[str] = field(default_factory=lambda: ["*[bot]"])
    launch_cap: int = 5
    ci_rounds: int = 3
    gh_path: str = "gh"


def load(settings: dict[str, Any]) -> Config:  # noqa: ARG001
    return Config()


def parse_remote(url: str) -> tuple[str, dict[str, str]] | None:  # noqa: ARG001
    return None
