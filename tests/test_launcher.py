import json
import subprocess
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pr_sweep import launcher
from pr_sweep.config import Repo
from pr_sweep.errors import Failed
from pr_sweep.launcher import Ctx, Target
from pr_sweep.models import Pr

PROFILE = "work"
OLD = "1" * 40
NEW = "2" * 40
DIVERGED = "4" * 40
MISSING = "9" * 40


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
        self.capture_rc = 0
        self.capture_seconds = 0.0
        self.shown = done(0, json.dumps({"status": "running"}))
        self.captures = 0
        self.clock = 0.0
        self.timeouts = []
        self.ssh_command = None
        self.tracking = {}
        self.upstream_unreadable = False

    def run(self, cmd, env=None, timeout=60):
        cmd = [str(part) for part in cmd]
        self.calls.append((cmd, env))
        self.timeouts.append((cmd, timeout))
        if cmd[:5] == ["aoe", "list", "--json", "--all", "-p"] and len(cmd) == 6:
            return done(0, json.dumps(self.sessions))
        if cmd[:3] == ["aoe", "send", "-p"] and len(cmd) == 7 and cmd[5] == "--":
            return done()
        if cmd[:2] == ["aoe", "add"]:
            if self.add_rc:
                return done(self.add_rc, "", "add-boom")
            title = cmd[cmd.index("--title") + 1]
            self.sessions.append(session("new-" + title, title, created="2026-12-17T08:00:00Z", path=cmd[2]))
            return done()
        if cmd[:4] == ["aoe", "session", "show", "--json"]:
            return self.shown
        if cmd[:3] == ["aoe", "session", "capture"]:
            shown = self.capture_outputs[min(self.captures, len(self.capture_outputs) - 1)]
            self.captures += 1
            self.clock += min(self.capture_seconds, timeout)
            if self.capture_rc:
                return done(self.capture_rc, "", "capture-boom")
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
        if rest == ["config", "--get", "core.sshCommand"] and self.ssh_command:
            return done(0, self.ssh_command + "\n")
        if rest[:2] == ["config", "--get"] and rest[2].startswith("branch.") and self.upstream_unreadable:
            return done(128, "", "fatal: bad config")
        if rest[:2] == ["config", "--get"] and rest[2] in self.tracking:
            return done(0, self.tracking[rest[2]] + "\n")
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
            first, second = (self.resolve(ref) for ref in rest[2:4])
            if first in (None, MISSING) or second in (None, MISSING):
                return done(128, "", "fatal: Not a valid commit name")
            return done(0 if first == second or (first, second) == (OLD, NEW) else 1)
        if rest[0] == "update-ref":
            self.local[rest[1].removeprefix("refs/heads/")] = rest[2]
            return done()
        if rest[:2] == ["worktree", "add"]:
            return done()
        return done(127, "", "unexpected command")

    def resolve(self, ref):
        if ref.startswith("refs/heads/"):
            return self.local.get(ref.removeprefix("refs/heads/"))
        if ref.startswith("refs/remotes/"):
            return self.remote_refs.get(ref.removeprefix("refs/remotes/"))
        return ref

    def git_verbs(self, *verb):
        return [rest for rest, _ in self.git_calls if tuple(rest[: len(verb)]) == verb]

    def commands(self, *prefix):
        return [cmd for cmd, _ in self.calls if tuple(cmd[: len(prefix)]) == prefix]

    def ctx(self, created=0):
        return Ctx(created=created, state_dir=self.state_dir)

    def target(self, title="pr-widgets-9", where=None, kickoff=None):
        return Target(PROFILE, title, where or Path(self.worktree("feat/pr-9")), kickoff or title)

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

    def worktree(self, branch):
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


def test_find_session_picks_the_newest_live_session_of_the_profile_with_the_title(world, tmp_path):
    where = tmp_path / "wt-existing"
    world.sessions = [
        session("s-old", "pr-widgets-9", created="2026-12-13T08:00:00Z", path=where),
        session("s-new", "pr-widgets-9", created="2026-12-15T08:00:00Z", path=where),
        session("s-trashed", "pr-widgets-9", state="trashed", created="2026-12-16T08:00:00Z", path=where),
        session("s-other-profile", "pr-widgets-9", profile="p2", created="2026-12-16T09:00:00Z", path=where),
    ]
    assert launcher.find_session(PROFILE, "pr-widgets-9", where, "review-widgets").id == "s-new"


@pytest.mark.parametrize(
    ("label", "sessions", "expected"),
    [
        ("live session at the path", [session("s-path", "other", path="@")], "s-path"),
        (
            "title beats the path",
            [session("s-path", "other", path="@"), session("s-title", "pr-widgets-9", path="@")],
            "s-title",
        ),
        ("titled session at another path", [session("s-title", "pr-widgets-9", path="@/elsewhere")], None),
        ("titled session without a path", [session("s-title", "pr-widgets-9")], None),
        ("titled session at a symlink to the path", [session("s-title", "pr-widgets-9", path="@-link")], "s-title"),
        ("trashed session at the path", [session("s-path", "other", state="trashed", path="@")], None),
        ("session of another profile at the path", [session("s-path", "other", profile="p2", path="@")], None),
        ("live session at another path", [session("s-path", "other", path="@/elsewhere")], None),
        ("live session without a path", [session("s-path", "other")], None),
        ("this repo's review session at the path", [session("s-rev", "review-widgets", path="@")], None),
        ("another repo's review session at the path", [session("s-rev", "review-gadgets", path="@")], "s-rev"),
    ],
)
def test_find_session_only_counts_live_sessions_at_the_worktree(world, tmp_path, label, sessions, expected):
    where = tmp_path / "wt-existing"
    where.mkdir()
    Path(f"{where}-link").symlink_to(where)
    for item in sessions:
        if "path" in item:
            item["path"] = item["path"].replace("@", str(where))
    world.sessions = sessions
    found = launcher.find_session(PROFILE, "pr-widgets-9", where, "review-widgets")
    assert (found.id if found else None) == expected, label
    assert len(world.commands("aoe", "list")) == 1


def test_find_session_returns_the_real_title_of_a_session_started_at_the_worktree_under_another_title(world, tmp_path):
    where = tmp_path / "wt-existing"
    world.sessions = [session("s-mine", "my-own-work", path=where)]
    found = launcher.find_session(PROFILE, "pr-widgets-9", where, "review-widgets")
    assert found.id == "s-mine"
    assert found.title == "my-own-work"


def test_find_session_returns_the_titled_session_with_its_title(world, tmp_path):
    where = tmp_path / "wt-existing"
    world.sessions = [session("s-mine", "my-own-work", path=where), session("s-title", "pr-widgets-9", path=where)]
    found = launcher.find_session(PROFILE, "pr-widgets-9", where, "review-widgets")
    assert found.id == "s-title"
    assert found.title == "pr-widgets-9"


def test_review_session_is_the_id_of_the_newest_live_session_at_the_path_with_the_title(world, tmp_path):
    where = tmp_path / "wt-existing"
    world.sessions = [
        session("s-old", "review-widgets", created="2026-12-13T08:00:00Z", path=where),
        session("s-new", "review-widgets", created="2026-12-15T08:00:00Z", path=where),
        session("s-trashed", "review-widgets", state="trashed", created="2026-12-16T08:00:00Z", path=where),
        session("s-other-profile", "review-widgets", profile="p2", created="2026-12-16T09:00:00Z", path=where),
        session("s-elsewhere", "review-widgets", created="2026-12-16T10:00:00Z", path=tmp_path / "elsewhere"),
        session("s-other-title", "pr-widgets-9", created="2026-12-16T11:00:00Z", path=where),
    ]
    assert launcher.review_session(PROFILE, where, "review-widgets") == "s-new"


def test_review_session_is_none_without_a_live_session_at_the_path_with_the_title(world, tmp_path):
    where = tmp_path / "wt-existing"
    world.sessions = [
        session("s-trashed", "review-widgets", state="trashed", path=where),
        session("s-elsewhere", "review-widgets", path=tmp_path / "elsewhere"),
        session("s-other-title", "pr-widgets-9", path=where),
    ]
    assert launcher.review_session(PROFILE, where, "review-widgets") is None


@pytest.mark.parametrize(
    "listed",
    [
        [{"id": "s-1", "state": "live", "profile": PROFILE, "created_at": "x"}],
        [{"id": "s-1", "state": "live", "profile": PROFILE, "title": "pr-widgets-9"}],
        [{"state": "live", "profile": PROFILE, "title": "pr-widgets-9", "created_at": "x"}],
        [{"id": 5, "state": "live", "profile": PROFILE, "title": "pr-widgets-9", "created_at": "x"}],
        ["s-1"],
    ],
)
def test_a_changed_aoe_list_shape_fails_instead_of_raising(world, listed):
    world.sessions = listed
    with pytest.raises(Failed, match="unexpected answer"):
        launcher.find_session(PROFILE, "pr-widgets-9", Path("/nowhere"), "review-widgets")


def owned_by_the_sweep(title):
    return title.startswith("pr-")


def test_busy_title_is_the_title_of_the_newest_live_owned_session_of_the_profile(world):
    world.sessions = [
        session("s-new", "pr-widgets-2", created="2026-12-15T08:00:00Z"),
        session("s-old", "pr-widgets-1", created="2026-12-13T08:00:00Z"),
        session("s-mine", "my-own-work", created="2026-12-16T08:00:00Z"),
        session("s-trashed", "pr-widgets-3", state="trashed", created="2026-12-16T09:00:00Z"),
        session("s-other-profile", "pr-widgets-4", profile="p2", created="2026-12-16T10:00:00Z"),
    ]
    assert launcher.busy_title(PROFILE, owned_by_the_sweep) == "pr-widgets-2"
    assert len(world.commands("aoe", "list")) == 1


@pytest.mark.parametrize("sessions", [[], [session("s-mine", "my-own-work")]])
def test_busy_title_is_none_without_a_live_owned_session(world, sessions):
    world.sessions = sessions
    assert launcher.busy_title(PROFILE, owned_by_the_sweep) is None


@pytest.mark.parametrize(
    "listed",
    [
        [{"id": "s-1", "profile": PROFILE, "title": "pr-widgets-9", "created_at": "x"}],
        [{"id": "s-1", "state": "live", "title": "pr-widgets-9", "created_at": "x"}],
        [{"id": "s-1", "state": "live", "profile": PROFILE, "title": 5, "created_at": "x"}],
        [{"id": "s-1", "state": "live", "profile": PROFILE, "title": "pr-widgets-9", "created_at": 5}],
        ["s-1"],
    ],
)
def test_busy_title_fails_on_a_malformed_aoe_list_row(world, listed):
    world.sessions = listed
    with pytest.raises(Failed, match="unexpected answer"):
        launcher.busy_title(PROFILE, owned_by_the_sweep)


@pytest.mark.parametrize(
    ("answer", "message"),
    [(done(1, "", "list-boom"), "list-boom"), (done(0, "not json"), "unexpected answer")],
)
def test_busy_title_fails_when_aoe_list_exits_non_zero_or_is_not_json(world, monkeypatch, answer, message):
    monkeypatch.setattr(launcher, "run", lambda cmd, env=None, timeout=60: answer)
    with pytest.raises(Failed, match=message):
        launcher.busy_title(PROFILE, owned_by_the_sweep)


@pytest.mark.parametrize("add_rc", [0, 1], ids=["added", "add failed"])
def test_an_attempted_add_records_the_profile_and_title_in_the_context(world, add_rc):
    world.add_rc = add_rc
    ctx = world.ctx()
    with pytest.raises(Failed, match="add-boom") if add_rc else nullcontext():
        launcher.deliver(world.target(), "text", ctx, None)
    assert ctx.opened == {PROFILE: "pr-widgets-9"}


def test_a_kickoff_that_cannot_be_written_records_nothing_in_the_context(world, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    ctx = Ctx(state_dir=blocker / "state")
    with pytest.raises(Failed, match="cannot write"):
        launcher.deliver(world.target(), "text", ctx, None)
    assert ctx.opened == {}
    assert ctx.created == 0


def test_deliver_sends_to_the_session_it_is_given_after_a_double_dash(world):
    ctx = world.ctx()
    assert launcher.deliver(world.target(), "-fix the thread", ctx, "s-10") is True
    assert world.commands("aoe", "send") == [["aoe", "send", "-p", PROFILE, "s-10", "--", "-fix the thread"]]
    assert world.commands("aoe", "add") == []
    assert world.commands("aoe", "list") == []
    assert ctx.created == 0


def test_deliver_without_a_session_writes_the_kickoff_and_adds_one_confirmed_in_the_capture(world):
    where = Path(world.worktree("feat/pr-9"))
    kickoff = world.state_dir / "pr-acme--widgets-9.md"
    world.capture_outputs = ["", "", f"Read {kickoff} and execute it"]
    ctx = world.ctx()
    target = world.target(kickoff="pr-acme--widgets-9")
    assert launcher.deliver(target, "fix the thread\n", ctx, None) is True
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


def prompt_of(world):
    (add,) = world.commands("aoe", "add")
    return add[add.index("--prompt") + 1]


def test_launch_passes_the_default_execute_prompt_formatted_with_the_kickoff_path(world):
    launcher.launch(world.target(), "text", world.ctx())
    kickoff = world.state_dir / "pr-widgets-9.md"
    assert prompt_of(world) == f"Read {kickoff} and execute it. Follow its instructions exactly. Start now."


def test_launch_passes_the_prompt_of_the_target_formatted_with_the_kickoff_path(world):
    target = Target(
        PROFILE, "pr-widgets-9", Path(world.worktree("feat/pr-9")), "pr-widgets-9", "Read {kickoff} (custom)"
    )
    launcher.launch(target, "text", world.ctx())
    assert prompt_of(world) == f"Read {world.state_dir / 'pr-widgets-9.md'} (custom)"


def test_launch_records_the_id_of_the_new_session_as_landed(world):
    world.capture_outputs = ["pr-widgets-9.md"]
    ctx = world.ctx()
    assert launcher.launch(world.target(), "text", ctx) is True
    assert ctx.landed == "new-pr-widgets-9"


def test_launch_records_the_new_session_as_landed_even_when_the_kickoff_never_shows(world):
    ctx = world.ctx()
    assert launcher.launch(world.target(), "text", ctx) is False
    assert ctx.landed == "new-pr-widgets-9"


def test_launch_leaves_landed_none_and_unconfirmed_when_the_session_is_not_listed_after_the_add(world, monkeypatch):
    inner = world.run
    monkeypatch.setattr(
        launcher,
        "run",
        lambda cmd, env=None, timeout=60: done(0, "[]") if cmd[:2] == ["aoe", "list"] else inner(cmd, env, timeout),
    )
    ctx = world.ctx()
    ctx.landed = "stale"
    assert launcher.launch(world.target(), "text", ctx) is False
    assert ctx.landed is None


def test_launch_leaves_landed_none_and_unconfirmed_when_the_list_after_the_add_fails(world, monkeypatch):
    inner = world.run
    monkeypatch.setattr(
        launcher,
        "run",
        lambda cmd, env=None, timeout=60: (
            done(1, "", "list-boom") if cmd[:2] == ["aoe", "list"] else inner(cmd, env, timeout)
        ),
    )
    ctx = world.ctx()
    ctx.landed = "stale"
    assert launcher.launch(world.target(), "text", ctx) is False
    assert ctx.landed is None


def test_deliver_finds_the_kickoff_name_in_a_capture_that_wrapped_it(world):
    world.capture_outputs = ["Read /x/state/pr-wid\ngets-9.md and ex\necute it"]
    assert launcher.deliver(world.target(), "text", world.ctx(), None) is True


def test_a_kickoff_that_never_shows_is_unconfirmed_after_exactly_seventy_seconds_of_captures(world):
    world.capture_outputs = ["a login prompt and nothing else"]
    assert launcher.deliver(world.target(), "text", world.ctx(), None) is False
    assert world.clock == launcher.CONFIRM_SECONDS
    assert world.captures == launcher.CONFIRM_SECONDS


def test_a_failing_capture_stops_the_confirmation_at_once(world):
    world.capture_rc = 1
    assert launcher.deliver(world.target(), "text", world.ctx(), None) is False
    assert world.captures == 1
    assert world.clock == 0


def test_a_hanging_capture_never_runs_past_the_confirmation_deadline(world):
    world.capture_outputs = ["nothing yet"]
    world.capture_seconds = 60
    assert launcher.deliver(world.target(), "text", world.ctx(), None) is False
    assert world.clock <= launcher.CONFIRM_SECONDS + 1
    captures = [timeout for cmd, timeout in world.timeouts if cmd[:3] == ["aoe", "session", "capture"]]
    assert captures[0] == launcher.CONFIRM_SECONDS
    assert sum(min(60, timeout) for timeout in captures) <= launcher.CONFIRM_SECONDS


def test_a_session_that_does_not_show_after_the_add_is_unconfirmed(world, monkeypatch):
    inner = world.run
    monkeypatch.setattr(
        launcher,
        "run",
        lambda cmd, env=None, timeout=60: done(0, "[]") if cmd[:2] == ["aoe", "list"] else inner(cmd, env, timeout),
    )
    ctx = world.ctx()
    assert launcher.deliver(world.target(), "text", ctx, None) is False
    assert world.captures == 0
    assert ctx.created == 1


def test_a_failed_add_raises_and_still_counts_as_an_attempt(world):
    world.add_rc = 1
    ctx = world.ctx()
    with pytest.raises(Failed, match="add-boom"):
        launcher.deliver(world.target(), "text", ctx, None)
    assert ctx.created == 1
    assert world.captures == 0


def test_the_add_gets_a_longer_timeout(world):
    world.capture_outputs = ["pr-widgets-9.md"]
    launcher.deliver(world.target(), "text", world.ctx(), None)
    assert [timeout for cmd, timeout in world.timeouts if cmd[:2] == ["aoe", "add"]] == [launcher.SLOW_SECONDS]


def test_ensure_worktree_fetches_without_prompting_and_adds_it_with_slashes_turned_to_dashes(world):
    pr = world.pr(branch="fix/deep/er")
    assert launcher.ensure_worktree(world.repo(), pr) == Path(world.worktree("fix/deep/er"))
    assert world.worktree("fix/deep/er").endswith("widgets-worktrees/fix-deep-er")
    (fetch,) = world.git_verbs("fetch")
    assert fetch[-2:] == ["origin", "fix/deep/er"]
    env = next(env for rest, env in world.git_calls if rest[0] == "fetch")
    assert (env or {}).get("GIT_TERMINAL_PROMPT") == "0"
    assert world.git_verbs("worktree", "add") == [["worktree", "add", world.worktree("fix/deep/er"), "fix/deep/er"]]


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
    assert launcher.ensure_worktree(world.repo(), pr) == Path(world.worktree("feat/pr-1"))
    (fetch,) = world.git_verbs("fetch")
    assert "fork" in fetch[1:]
    assert "origin" not in fetch[1:]
    assert "feat/pr-1" in " ".join(fetch)
    (add,) = world.git_verbs("worktree", "add")
    assert world.worktree("feat/pr-1") in add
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
    with pytest.raises(Failed, match="ghost/widgets"):
        launcher.ensure_worktree(world.repo(), pr)
    assert world.git_verbs("fetch") == []
    assert world.git_verbs("worktree", "add") == []


def test_the_fetch_gets_a_longer_timeout(world):
    launcher.ensure_worktree(world.repo(), world.pr())
    assert [timeout for cmd, timeout in world.timeouts if "fetch" in cmd] == [launcher.SLOW_SECONDS]


@pytest.mark.parametrize(
    ("env_command", "configured", "expected"),
    [
        (None, None, "ssh -o BatchMode=yes"),
        (None, "ssh -i ~/.ssh/work", "ssh -i ~/.ssh/work -o BatchMode=yes"),
        ("ssh -v", "ssh -i ~/.ssh/work", "ssh -v -o BatchMode=yes"),
    ],
)
def test_the_fetch_keeps_the_ssh_command_and_adds_batch_mode(world, monkeypatch, env_command, configured, expected):
    if env_command:
        monkeypatch.setenv("GIT_SSH_COMMAND", env_command)
    else:
        monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    world.ssh_command = configured
    launcher.ensure_worktree(world.repo(), world.pr())
    env = next(env for rest, env in world.git_calls if rest[0] == "fetch")
    assert env["GIT_SSH_COMMAND"] == expected


@pytest.mark.parametrize(("tracks", "reused"), [(None, False), ("origin", False), ("fork", True)])
def test_a_fork_pr_reuses_a_worktree_of_a_branch_without_its_head_only_when_the_branch_tracks_the_fork(
    world, tracks, reused
):
    world.remotes["fork"] = "git@github.com:me/widgets.git"
    world.local["main"] = OLD
    if tracks:
        world.tracking["branch.main.remote"] = tracks
    pr = world.pr(branch="main", head_repo="me/widgets")
    if reused:
        assert launcher.worktree_for(world.repo(), pr) == world.repo_path
    else:
        with pytest.raises(Failed, match="local main does not track fork"):
            launcher.worktree_for(world.repo(), pr)


def test_a_fork_pr_whose_head_repo_is_gone_never_reuses_a_worktree(world):
    with pytest.raises(Failed, match="head repo is gone"):
        launcher.worktree_for(world.repo(), world.pr(branch="main", head_repo=""))


def fork_pr(world, head, local, *, checked_out):
    world.remotes["fork"] = "git@github.com:me/widgets.git"
    world.local["feat/pr-1"] = local
    world.remote_refs["fork/feat/pr-1"] = head
    if checked_out:
        where = world.worktree("feat/pr-1")
        world.worktrees += f"worktree {where}\nHEAD {local}\nbranch refs/heads/feat/pr-1\n\n"
    return world.pr(branch="feat/pr-1", head_repo="me/widgets")._replace(sha=head)


@pytest.mark.parametrize("checked_out", [True, False], ids=["checked out", "not checked out"])
@pytest.mark.parametrize(("head", "local"), [(NEW, NEW), (OLD, NEW)], ids=["at the head", "ahead of the head"])
def test_a_fork_pr_is_accepted_on_a_branch_without_an_upstream_that_contains_its_head(world, head, local, checked_out):
    pr = fork_pr(world, head, local, checked_out=checked_out)
    where = world.worktree("feat/pr-1")
    try:
        found = launcher.ensure_worktree(world.repo(), pr)
    except Failed as error:
        found = str(error)
    assert found == Path(where)
    assert world.git_verbs("update-ref") == []
    assert world.git_verbs("worktree", "add") == ([] if checked_out else [["worktree", "add", where, "feat/pr-1"]])


@pytest.mark.parametrize("checked_out", [True, False], ids=["checked out", "not checked out"])
@pytest.mark.parametrize(
    ("head", "local", "tracks", "unreadable", "why"),
    [
        (NEW, NEW, "origin", False, "does not track fork$"),
        (NEW, OLD, None, False, "doesn't contain the PR's head"),
        (NEW, DIVERGED, None, False, "doesn't contain the PR's head"),
        (MISSING, NEW, None, False, "doesn't contain the PR's head"),
        (NEW, NEW, None, True, "cannot read the upstream of feat/pr-1: fatal: bad config"),
    ],
    ids=["tracks another remote", "behind the head", "diverged", "head not in the checkout", "unreadable upstream"],
)
def test_a_fork_pr_is_refused_and_no_branch_moves(world, head, local, tracks, unreadable, why, checked_out):  # noqa: PLR0913, PLR0917
    pr = fork_pr(world, head, local, checked_out=checked_out)
    if tracks:
        world.tracking["branch.feat/pr-1.remote"] = tracks
    world.upstream_unreadable = unreadable
    with pytest.raises(Failed, match=why):
        launcher.ensure_worktree(world.repo(), pr)
    assert world.git_verbs("update-ref") == []
    assert world.git_verbs("worktree", "add") == []


def test_a_head_comparison_that_times_out_is_refused_with_that_reason(world, monkeypatch):
    pr = fork_pr(world, NEW, NEW, checked_out=True)
    answer = world.run

    def timed_out(cmd, env=None, timeout=60):
        return done(124, "", "timed out") if "merge-base" in cmd else answer(cmd, env=env, timeout=timeout)

    monkeypatch.setattr(launcher, "run", timed_out)
    with pytest.raises(Failed, match="cannot compare feat/pr-1 with the PR's head: timed out"):
        launcher.worktree_for(world.repo(), pr)


def shown(status):
    return done(0, json.dumps({"status": status}))


def last_lines(error, after=0):
    return "\n".join(["some output", error, "", *["working on it"] * after])


@pytest.mark.parametrize(
    ("status", "pane", "capture_rc", "expected", "captured"),
    [
        ("error", "", 0, "the agent exited", False),
        ("Error", "", 0, "the agent exited", False),
        ("stopped", "API Error: 529 overloaded", 0, "stopped", False),
        ("running", "You've hit your limit", 0, None, False),
        ("waiting", "You've hit your limit", 0, None, False),
        ("unknown", "You've hit your limit", 0, None, False),
        ("idle", last_lines("You've hit your limit \u00b7 resets 3pm"), 0, "hit a usage limit", True),
        ("IDLE", last_lines("Claude AI usage limit reached|1734567890"), 0, "hit a usage limit", True),
        ("idle", last_lines("Credit balance is too low"), 0, "billing: credit balance too low", True),
        ("idle", last_lines("API Error: 401 OAuth access token is invalid."), 0, "signed out", True),
        ("idle", last_lines("Invalid API key \u00b7 Please run /login"), 0, "signed out", True),
        ("idle", last_lines("OAuth token has expired"), 0, "signed out", True),
        ("idle", last_lines("API Error: 529 {secret overloaded body}"), 0, "API error 529", True),
        ("idle", last_lines("You've hit your limit", after=14), 0, "hit a usage limit", True),
        ("idle", last_lines("You've hit your limit", after=15), 0, None, True),
        ("idle", "we may hit a rate limit if we poll this often", 0, None, True),
        ("idle", "all done, waiting for review", 0, None, True),
        ("idle", "", 0, None, True),
        ("idle", "You've hit your limit", 1, launcher.UNREAD, True),
    ],
)
def test_stall_reason_is_a_fixed_reason_from_the_status_and_the_last_lines_of_an_idle_pane(
    world, status, pane, capture_rc, expected, captured
):
    world.shown = shown(status)
    world.capture_outputs = [pane]
    world.capture_rc = capture_rc
    assert launcher.stall_reason(PROFILE, "s-1") == expected
    assert world.captures == int(captured)
    assert world.commands("aoe", "session", "show") == [["aoe", "session", "show", "--json", "-p", PROFILE, "s-1"]]
    if captured:
        assert world.commands("aoe", "session", "capture") == [
            ["aoe", "session", "capture", "-p", PROFILE, "s-1", "--strip-ansi", "-n", "200"]
        ]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (done(1, "", "show-boom"), "show-boom"),
        (done(0, "not json"), "unexpected answer"),
        (done(0, json.dumps({"state": "idle"})), "unexpected answer"),
        (done(0, json.dumps({"status": 5})), "unexpected answer"),
    ],
)
def test_stall_reason_fails_when_aoe_session_show_fails_or_has_no_string_status(world, answer, message):
    world.shown = answer
    with pytest.raises(Failed, match=message):
        launcher.stall_reason(PROFILE, "s-1")
    assert world.captures == 0
