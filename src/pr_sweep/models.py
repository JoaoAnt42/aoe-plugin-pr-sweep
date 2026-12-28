from datetime import datetime
from typing import NamedTuple


class Note(NamedTuple):
    id: str
    kind: str
    author: str
    state: str
    body: str
    at: datetime
    person: bool


class Item(NamedTuple):
    id: str
    text: str


class Thread(NamedTuple):
    id: str
    author: str
    blocking: bool
    item_id: str


class Pr(NamedTuple):
    url: str
    number: int
    decision: str | None
    sha: str
    branch: str
    committed: datetime
    threads: list[Thread]
    notes: list[Note]
    rollup: str | None
    title: str
    mergeable: str
    items: list[Item] | None = None
    squash: bool = False
    head_repo: str | None = None


class Review(NamedTuple):
    url: str
    sha: str
    skip: str | None
    held: bool = False


class Waiting(NamedTuple):
    url: str
    title: str
    author: str
    committed_at: datetime
    asked: bool = False


class OpenPr(NamedTuple):
    url: str
    title: str
    repo: str
    draft: bool
