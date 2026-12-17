import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pr_sweep import launcher
from pr_sweep.config import Repo
from pr_sweep.errors import Failed, NoRemote
from pr_sweep.launcher import Ctx
from pr_sweep.models import Pr

PROFILE = "work"
OLD = "1" * 40
NEW = "2" * 40
DIVERGED = "4" * 40


def done(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


def session(sid, title, state="live", profile=PROFILE, created="2026-12-14T08:00:00Z", path=None):
    found = {"id": sid, "title": title, "profile": profile, "state": state, "created_at": created}
    if path is not None:
        found["path"] = str(path)
    return found


class World:
    def __init__(self, tmp_path):
        self.repo_path = tmp_path / "widgets"
        self.repo_path.mkdir()
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir()
        self.sessions = []
        self.calls = []
        self.git_calls = []
        self.worktrees = f"worktree {self.repo_path}\nHEAD {'0' * 40}\nbranch refs/heads/main\n\n"
        self.remotes = {"origin": "git@github.com:acme/widgets.git"}
        self.local = {}
        self.remote_refs = {}
        self.add_rc = 0
        self.capture_outputs = [""]
        self.captures = 0
        self.clock = 0.0

    def run(self, cmd, env=None, cwd=None, timeout=60):  # noqa: ARG002
        cmd = [str(part) for part in cmd]
        self.calls.append((cmd, env))
        if cmd[:5] == ["aoe", "list", "--json", "--all", "-p"] and len(cmd) == 6:
            return done(0, json.dumps(self.sessions))
        if cmd[:3] == ["aoe", "send", "-p"] and len(cmd) == 6:
            return done()
        if cmd[:2] == ["aoe", "add"]:
            if self.add_rc:
                return done(self.add_rc, "", "add-boom")
            title = cmd[cmd.index("--title") + 1]
            self.sessions.append(session("new-" + title, title, created="2026-12-17T08:00:00Z"))
            return done()
        if cmd[:3] == ["aoe", "session", "capture"]:
            shown = self.capture_outputs[min(self.captures, len(self.capture_outputs) - 1)]
            self.captures += 1
            return done(0, shown)
        if cmd[:2] == ["git", "-C"]:
            self.git_calls.append((cmd[3:], env))
            return self.git(cmd[3:])
        return done(127, "", "unexpected command")

    def git(self, rest):
        if rest == ["worktree", "list", "--porcelain"]:
            return done(0, self.worktrees)
        if rest == ["remote", "-v"]:
            return done(0, "".join(f"{n}\t{u} (fetch)\n{n}\t{u} (push)\n" for n, u in self.remotes.items()))
        if rest[0] == "fetch":
            return done()
        if rest[0] == "config":
            return done(1)
        if rest[0] == "rev-parse":
            ref = rest[-1]
            if ref.startswith("refs/heads/"):
                sha = self.local.get(ref.removeprefix("refs/heads/"))
            else:
                sha = self.remote_refs.get(ref.removeprefix("refs/remotes/"))
            return done(0, sha + "\n") if sha else done(1, "", "fatal: Needed a single revision")
        if rest[:2] == ["merge-base", "--is-ancestor"]:
            first, second = rest[2:4]
            return done(0 if first == second or (first, second) == (OLD, NEW) else 1)
        if rest[0] == "update-ref":
            self.local[rest[1].removeprefix("refs/heads/")] = rest[2]
            return done()
        if rest[:2] == ["worktree", "add"]:
            return done()
        return done(127, "", "unexpected command")

    def git_verbs(self, *verb):
        return [rest for rest, _ in self.git_calls if tuple(rest[: len(verb)]) == verb]

    def commands(self, *prefix):
        return [cmd for cmd, _ in self.calls if tuple(cmd[: len(prefix)]) == prefix]

    def ctx(self, launch_cap=5, created=0):
        return Ctx(dry_run=False, launch_cap=launch_cap, created=created, state_dir=self.state_dir, lines=[])

    def repo(self):
        return Repo(repo="acme/widgets", path=self.repo_path, profile=PROFILE, gh_account="me-dev")

    def pr(self, number=9, branch="feat/pr-9", head_repo=None):
        return Pr(
            url=f"https://github.com/acme/widgets/pull/{number}",
            number=number,
            decision=None,
            sha="a" * 40,
            branch=branch,
            committed=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
            threads=["t1"],
            notes=[],
            rollup=None,
            title="Rename widget",
            mergeable="MERGEABLE",
            head_repo=head_repo,
        )

    def target(self, branch):
        return f"{self.repo_path}-worktrees/{branch.replace('/', '-')}"


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = World(tmp_path)

    def sleep(seconds):
        world.clock += seconds

    monkeypatch.setattr(launcher, "run", world.run)
    monkeypatch.setattr(launcher.time, "sleep", sleep)
    monkeypatch.setattr(launcher.time, "monotonic", lambda: world.clock)
    return world


def test_find_session_picks_the_newest_live_session_of_the_profile_with_the_title(world):
    world.sessions = [
        session("s-old", "pr-widgets-9", created="2026-12-13T08:00:00Z"),
        session("s-new", "pr-widgets-9", created="2026-12-15T08:00:00Z"),
        session("s-trashed", "pr-widgets-9", state="trashed", created="2026-12-16T08:00:00Z"),
        session("s-other-profile", "pr-widgets-9", profile="p2", created="2026-12-16T09:00:00Z"),
    ]
    assert launcher.find_session(PROFILE, "pr-widgets-9", Path("/nowhere")) == "s-new"


@pytest.mark.parametrize(
    ("label", "sessions", "expected"),
    [
        ("live session at the path", [session("s-path", "other", path="@")], "s-path"),
        ("title beats the path", [session("s-path", "other", path="@"), session("s-title", "pr-widgets-9")], "s-title"),
        ("trashed session at the path", [session("s-path", "other", state="trashed", path="@")], None),
        ("session of another profile at the path", [session("s-path", "other", profile="p2", path="@")], None),
        ("live session at another path", [session("s-path", "other", path="@/elsewhere")], None),
        ("live session without a path", [session("s-path", "other")], None),
    ],
)
def test_find_session_falls_back_to_the_live_session_at_the_worktree(world, tmp_path, label, sessions, expected):
    where = tmp_path / "wt-existing"
    for item in sessions:
        if "path" in item:
            item["path"] = item["path"].replace("@", str(where))
    world.sessions = sessions
    assert launcher.find_session(PROFILE, "pr-widgets-9", where) == expected, label
    assert len(world.commands("aoe", "list")) == 1


@pytest.mark.parametrize("by", ["title", "path"])
def test_deliver_sends_to_the_live_session_found_by_title_or_worktree(world, tmp_path, by):
    where = tmp_path / "wt-existing"
    world.sessions = [session("s-10", "pr-widgets-9" if by == "title" else "other", path=where)]
    ctx = world.ctx()
    assert launcher.deliver(PROFILE, "pr-widgets-9", where, "fix the thread", ctx) is True
    assert world.commands("aoe", "send") == [["aoe", "send", "-p", PROFILE, "s-10", "fix the thread"]]
    assert world.commands("aoe", "add") == []
    assert ctx.created == 0


def test_deliver_without_a_session_writes_the_kickoff_and_adds_one_confirmed_in_the_capture(world):
    where = Path(world.target("feat/pr-9"))
    kickoff = world.state_dir / "pr-widgets-9.md"
    world.capture_outputs = ["", "", f"Read {kickoff} and execute it"]
    ctx = world.ctx()
    assert launcher.deliver(PROFILE, "pr-widgets-9", where, "fix the thread\n", ctx) is True
    assert kickoff.read_text() == "fix the thread\n"
    prompt = f"Read {kickoff} and execute it. Follow its instructions exactly. Start now."
    assert world.commands("aoe", "add") == [
        [
            "aoe",
            "add",
            str(where),
            "-p",
            PROFILE,
            "--tool",
            "claude",
            "--title",
            "pr-widgets-9",
            "--trust-hooks",
            "--launch",
            "--prompt",
            prompt,
        ],
    ]
    assert world.commands("aoe", "send") == []
    assert world.commands("aoe", "session", "capture")[0] == [
        "aoe",
        "session",
        "capture",
        "-p",
        PROFILE,
        "new-pr-widgets-9",
        "--strip-ansi",
        "-n",
        "200",
    ]
    assert world.captures == 3
    assert ctx.created == 1


def test_deliver_finds_the_kickoff_name_in_a_capture_that_wrapped_it(world):
    where = Path(world.target("feat/pr-9"))
    world.capture_outputs = ["Read /x/state/pr-wid\ngets-9.md and ex\necute it"]
    assert launcher.deliver(PROFILE, "pr-widgets-9", where, "text", world.ctx()) is True


@pytest.mark.parametrize("failure", ["add fails", "kickoff never shows"])
def test_deliver_returns_false_and_gives_up_after_seventy_seconds_when_the_launch_is_not_confirmed(world, failure):
    where = Path(world.target("feat/pr-9"))
    world.capture_outputs = ["a login prompt and nothing else"]
    world.add_rc = 1 if failure == "add fails" else 0
    assert launcher.deliver(PROFILE, "pr-widgets-9", where, "text", world.ctx()) is False
    assert len(world.commands("aoe", "add")) == 1
    if failure == "kickoff never shows":
        assert 60 <= world.clock <= 80
    else:
        assert world.captures == 0


def test_deliver_stops_creating_at_the_launch_cap_but_still_sends(world, tmp_path):
    world.capture_outputs = ["pr-a.md pr-b.md pr-c.md"]
    world.sessions = [session("s-live", "pr-live")]
    ctx = world.ctx(launch_cap=2)
    titles = ("pr-a", "pr-b", "pr-c", "pr-live")
    results = [launcher.deliver(PROFILE, title, tmp_path / title, "text", ctx) for title in titles]
    assert results == [True, True, False, True]
    assert [cmd[cmd.index("--title") + 1] for cmd in world.commands("aoe", "add")] == ["pr-a", "pr-b"]
    assert [cmd[4] for cmd in world.commands("aoe", "send")] == ["s-live"]
    assert ctx.created == 2


def test_ensure_worktree_fetches_without_prompting_and_adds_it_with_slashes_turned_to_dashes(world):
    pr = world.pr(branch="fix/deep/er")
    assert launcher.ensure_worktree(world.repo(), pr) == Path(world.target("fix/deep/er"))
    assert world.target("fix/deep/er").endswith("widgets-worktrees/fix-deep-er")
    (fetch,) = world.git_verbs("fetch")
    assert fetch[-2:] == ["origin", "fix/deep/er"]
    env = next(env for rest, env in world.git_calls if rest[0] == "fetch")
    assert (env or {}).get("GIT_TERMINAL_PROMPT") == "0"
    assert world.git_verbs("worktree", "add") == [["worktree", "add", world.target("fix/deep/er"), "fix/deep/er"]]


def test_ensure_worktree_reuses_the_worktree_that_has_the_branch_checked_out(world, tmp_path):
    existing = tmp_path / "wt-existing"
    world.worktrees += f"worktree {existing}\nHEAD {'0' * 40}\nbranch refs/heads/feat/pr-9\n\n"
    assert launcher.ensure_worktree(world.repo(), world.pr()) == existing
    assert world.git_verbs("fetch") == []
    assert world.git_verbs("worktree", "add") == []


def test_ensure_worktree_fast_forwards_a_local_branch_that_is_behind(world):
    world.local["feat/pr-9"] = OLD
    world.remote_refs["origin/feat/pr-9"] = NEW
    launcher.ensure_worktree(world.repo(), world.pr())
    assert world.git_verbs("update-ref") == [["update-ref", "refs/heads/feat/pr-9", NEW, OLD]]
    assert world.local["feat/pr-9"] == NEW
    assert len(world.git_verbs("worktree", "add")) == 1


def test_ensure_worktree_fails_on_a_diverged_branch_without_adding_a_worktree(world):
    world.local["feat/pr-9"] = DIVERGED
    world.remote_refs["origin/feat/pr-9"] = NEW
    with pytest.raises(Failed, match="diverged"):
        launcher.ensure_worktree(world.repo(), world.pr())
    assert world.git_verbs("update-ref") == []
    assert world.git_verbs("worktree", "add") == []


def test_ensure_worktree_builds_a_fork_pr_from_the_remote_naming_its_head_repo(world):
    world.remotes["upstream"] = "git@github.com:someone/widgets.git"
    world.remotes["fork"] = "git@github.com:me/widgets.git"
    pr = world.pr(branch="feat/pr-1", head_repo="me/widgets")
    assert launcher.ensure_worktree(world.repo(), pr) == Path(world.target("feat/pr-1"))
    (fetch,) = world.git_verbs("fetch")
    assert "fork" in fetch[1:]
    assert "origin" not in fetch[1:]
    assert "feat/pr-1" in " ".join(fetch)
    (add,) = world.git_verbs("worktree", "add")
    assert world.target("feat/pr-1") in add
    assert any(part.endswith("fork/feat/pr-1") for part in add)


def test_ensure_worktree_fast_forwards_a_fork_pr_from_the_fork_remote_ref(world):
    world.remotes["fork"] = "git@github.com:me/widgets.git"
    world.local["feat/pr-1"] = OLD
    world.remote_refs["fork/feat/pr-1"] = NEW
    world.git = lambda rest, inner=world.git: (
        done(0, "fork\n") if rest == ["config", "--get", "branch.feat/pr-1.remote"] else inner(rest)
    )
    launcher.ensure_worktree(world.repo(), world.pr(branch="feat/pr-1", head_repo="me/widgets"))
    assert world.git_verbs("update-ref") == [["update-ref", "refs/heads/feat/pr-1", NEW, OLD]]
    assert all("origin/feat/pr-1" not in " ".join(rest) for rest, _ in world.git_calls)


def test_ensure_worktree_fails_on_a_fork_pr_whose_head_repo_no_remote_names(world):
    world.remotes["fork"] = "git@github.com:me/widgets.git"
    pr = world.pr(branch="feat/pr-1", head_repo="ghost/widgets")
    with pytest.raises(NoRemote, match="ghost/widgets"):
        launcher.ensure_worktree(world.repo(), pr)
    assert world.git_verbs("fetch") == []
    assert world.git_verbs("worktree", "add") == []
