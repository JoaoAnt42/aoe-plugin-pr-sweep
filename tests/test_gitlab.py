import copy
import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

from pr_sweep.config import Config, Repo
from pr_sweep.errors import Failed
from pr_sweep.models import Thread
from pr_sweep.providers import gitlab

FIXTURES = Path(__file__).parent / "fixtures" / "gitlab"
RECORDED_BASE = "https://gitlab.com/me-dev/pr-sweep-fixtures"
HOST = "gitlab.com"
PATH = "me-dev/pr-sweep-fixtures"
USER = "me-dev"
REV_A = "rev-a"
PAGE_SIZE = 100
TOKEN_VARS = ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN")
NOT_JSON = "<html>sign in</html>"
ERROR_BODY = {"message": "500 Internal Server Error"}
MR_ROUTE = re.compile(r"projects/.+/merge_requests(?:/(\d+)(?:/(discussions|approvals))?)?")


def make_repo(host=HOST, path=PATH):
    return Repo(
        repo=path,
        path=Path("/work/fixtures"),
        profile="work",
        host="gitlab",
        name=path,
        gitlab_host=host,
    )


HEAD = datetime(2026, 12, 18, 12, 21, 31, tzinfo=UTC)
CUTOFF = HEAD - timedelta(days=7)
STALE_DATE = (CUTOFF - timedelta(seconds=1)).isoformat()


def mr_url(number, host=HOST, path=PATH):
    return f"https://{host}/{path}/-/merge_requests/{number}"


def load(name, base):
    return json.loads((FIXTURES / name).read_text().replace(RECORDED_BASE, base))


class FakeGlab:
    def __init__(self, repo):
        self.calls = []
        self.envs = []
        base = f"https://{repo.gitlab_host}/{repo.name}"
        self.answers = {
            ("user",): load("user.json", base),
            ("list", "mine"): load("mrs_mine.json", base),
            ("list", "others"): load("mrs_others.json", base),
        }
        for number in range(1, 7):
            self.answers[("mr", number)] = load(f"mr_{number}.json", base)
            self.answers[("discussions", number)] = load(f"discussions_{number}.json", base)
            self.answers[("approvals", number)] = load(f"approvals_{number}.json", base)
        self.commit = load("commit_1.json", base)
        self.project = load("project.json", base)

    def route(self, endpoint):
        parts = urlsplit(endpoint.lstrip("/"))
        path, query = unquote(parts.path), parse_qs(parts.query)
        if path == "user":
            return ("user",)
        if found := re.fullmatch(r"projects/(\d+)", path):
            return ("project", int(found[1]))
        if found := re.fullmatch(r"projects/.+/repository/commits/(\w+)", path):
            return ("commit", found[1])
        if found := MR_ROUTE.fullmatch(path):
            if found[1] is None:
                return ("list", "mine" if "author_username" in query else "others")
            return (found[2] or "mr", int(found[1]))
        return ("unknown", endpoint)

    def __call__(self, cmd, env=None, cwd=None, timeout=60):
        self.calls.append(list(cmd))
        self.envs.append(env)
        key = self.route(cmd[-1])
        if key in self.answers:
            answer = self.answers[key]
            if key[0] == "discussions" and isinstance(answer, list):
                answer = self.page_of(cmd[-1], answer)
                if answer is None:
                    return subprocess.CompletedProcess(cmd, 1, "", f"unexpected endpoint {cmd[-1]}")
        elif key[0] == "commit":
            answer = self.commit
        elif key[0] == "project":
            answer = self.project
        else:
            return subprocess.CompletedProcess(cmd, 1, "", f"unexpected endpoint {cmd[-1]}")
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        return subprocess.CompletedProcess(cmd, 0, answer if isinstance(answer, str) else json.dumps(answer), "")

    @staticmethod
    def page_of(endpoint, answer):
        query = parse_qs(urlsplit(endpoint).query)
        if (
            query.get("per_page") != [str(PAGE_SIZE)]
            or len(query.get("page", [])) != 1
            or not query["page"][0].isdigit()
        ):
            return None
        page = int(query["page"][0])
        return answer[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]

    def endpoints(self):
        return [cmd[-1] for cmd in self.calls]

    def discussion_pages(self, number):
        return [
            parse_qs(urlsplit(endpoint).query).get("page", ["missing"])[0]
            for endpoint in self.endpoints()
            if self.route(endpoint) == ("discussions", number)
        ]

    def query(self, listing):
        [endpoint] = [e for e in self.endpoints() if self.route(e) == ("list", listing)]
        return parse_qs(urlsplit(endpoint).query)

    def edit(self, number, change):
        for listing in ("mine", "others"):
            for node in self.answers[("list", listing)]:
                if node["iid"] == number:
                    change(node)
        change(self.answers[("mr", number)])

    def keep(self, *numbers, listing="mine"):
        self.answers[("list", listing)] = [n for n in self.answers[("list", listing)] if n["iid"] in numbers]

    def hand_over(self):
        for number in range(1, 7):
            self.edit(number, lambda node: node["author"].update(username=REV_A))
        self.answers[("list", "others")] = self.answers[("list", "mine")]
        self.answers[("list", "mine")] = []


def install(monkeypatch, repo):
    fake = FakeGlab(repo)
    monkeypatch.setattr(gitlab, "run", fake)
    return fake


@pytest.fixture
def repo():
    return make_repo()


@pytest.fixture
def glab(monkeypatch, repo):
    return install(monkeypatch, repo)


def mine(repo, cfg=None):
    return gitlab.list_mine(repo, cfg or Config(), USER)


def others(repo, cfg=None, **kwargs):
    return gitlab.list_others(repo, cfg or Config(), USER, **kwargs)


def only(result):
    prs, failures, _ = result
    assert failures == []
    assert len(prs) == 1
    return prs[0]


def by_number(prs):
    return {pr.number: pr for pr in prs}


def test_list_mine_maps_a_merge_request_and_leaves_drafts_alone(glab, repo):
    prs, failures, drafts = mine(repo)

    assert failures == []
    assert drafts == [mr_url(4)]
    assert sorted(by_number(prs)) == [1, 2, 3, 5, 6]
    pr = by_number(prs)[1]
    assert (pr.url, pr.sha, pr.branch, pr.title) == (
        mr_url(1),
        glab.answers[("mr", 1)]["sha"],
        "feat/feedback",
        "Scenario feedback",
    )
    assert pr.committed == datetime(2026, 12, 18, 12, 21, 31, tzinfo=UTC)
    assert pr.head_repo is None
    assert not any("merge_requests/4" in endpoint for endpoint in glab.endpoints())
    query = glab.query("mine")
    assert (query["state"], query["author_username"], query["per_page"]) == (["opened"], [USER], ["100"])
    assert any(f"projects/{quote(PATH, safe='')}/merge_requests" in endpoint for endpoint in glab.endpoints())


def test_every_call_for_a_self_managed_host_passes_its_hostname(monkeypatch):
    repo = make_repo("git.example.org", "team/sub/app")
    glab = install(monkeypatch, repo)

    prs, failures, drafts = mine(repo)
    reviews, review_failures = others(repo)

    assert failures == review_failures == []
    assert reviews == []
    assert gitlab.url_prefix(repo) == "https://git.example.org/team/sub/app/-/merge_requests/"
    assert [pr.url for pr in prs] == [mr_url(n, "git.example.org", "team/sub/app") for n in (6, 5, 3, 2, 1)]
    assert drafts == [mr_url(4, "git.example.org", "team/sub/app")]
    assert len(glab.calls) > 2
    for cmd in glab.calls:
        assert cmd[:4] == ["glab", "api", "--hostname", "git.example.org"]
        assert len(cmd) == 5
    assert any("team%2Fsub%2Fapp/merge_requests" in endpoint for endpoint in glab.endpoints())
    assert glab.query("others")["not[author_username]"] == [USER]


def test_glab_user_reads_the_username_for_the_host(glab, repo):
    assert gitlab.glab_user(repo) == USER
    assert glab.calls == [["glab", "api", "--hostname", HOST, "user"]]


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (subprocess.CompletedProcess([], 1, "", "glab: 401 Unauthorized"), "glab: 401 Unauthorized"),
        (subprocess.CompletedProcess([], 127, "", "No such file or directory: 'glab'"), "No such file"),
        (subprocess.CompletedProcess([], 0, "", ""), ""),
        (subprocess.CompletedProcess([], 0, json.dumps(ERROR_BODY), ""), ""),
    ],
    ids=["not logged in", "glab missing", "no output", "no username"],
)
def test_glab_user_fails_with_the_host_and_the_reason(glab, repo, result, reason):
    glab.answers[("user",)] = result

    with pytest.raises(Failed, match=rf"^no glab user for {HOST}: .*{re.escape(reason)}"):
        gitlab.glab_user(repo)


def discussion_by(notes):
    return {"id": "d" * 40, "individual_note": False, "resolvable": True, "notes": notes}


def note_by(login, *, resolved=False, bot=None, number=1):
    author = {"id": 7, "username": login, **({} if bot is None else {"bot": bot})}
    return {
        "id": number,
        "type": "DiscussionNote",
        "body": "please change this",
        "author": author,
        "created_at": "2026-12-18T12:30:00.000Z",
        "system": False,
        "resolvable": True,
        "resolved": resolved,
    }


@pytest.mark.parametrize(
    ("notes", "blocking", "item_suffix"),
    [
        ([note_by(REV_A)], True, ""),
        ([note_by(REV_A), note_by(USER)], True, ""),
        ([note_by("review-bot")], False, ""),
        ([note_by("svc", bot=True)], False, ""),
        ([note_by("review-bot"), note_by("review-bot"), note_by(USER)], False, ""),
        ([note_by("review-bot"), note_by(REV_A)], True, ":person"),
        ([note_by("svc", bot=True), note_by(REV_A)], True, ":person"),
    ],
    ids=[
        "person",
        "person then me",
        "bot by ignore_logins",
        "bot by flag",
        "bot then bots and me",
        "bot then a person",
        "flagged bot then a person",
    ],
)
def test_a_discussion_started_by_a_bot_only_blocks_once_a_person_other_than_me_replies(
    glab, repo, notes, blocking, item_suffix
):
    resolved = {**discussion_by([note_by(REV_A, resolved=True)]), "id": "r" * 40}
    glab.answers[("discussions", 1)] = [discussion_by(notes), resolved]
    glab.keep(1)

    pr = only(mine(repo, Config(ignore_logins=["review-bot*"])))

    assert pr.threads == [Thread("d" * 40, notes[0]["author"]["username"], blocking, "d" * 40 + item_suffix)]


def test_notes_are_the_top_level_comments_of_other_people(glab, repo):
    comment = glab.answers[("discussions", 1)][2]
    comment["notes"][0]["author"]["username"] = REV_A
    mine_comment = copy.deepcopy(comment)
    mine_comment["notes"][0].update(id=5, author={"id": 1001, "username": USER})
    system = copy.deepcopy(comment)
    system["notes"][0].update(id=6, system=True)
    reply = glab.answers[("discussions", 1)][0]
    reply["notes"][1]["author"]["username"] = REV_A
    glab.answers[("discussions", 1)] += [mine_comment, system]
    glab.keep(1)

    pr = only(mine(repo))

    [note] = pr.notes
    assert (note.kind, note.author, note.state, note.body, note.person) == (
        "comment",
        REV_A,
        "",
        "Looks close, one more pass.",
        True,
    )
    assert note.at == datetime(2026, 12, 18, 12, 22, 13, 829000, tzinfo=UTC)
    assert [thread.id for thread in pr.threads] == [reply["id"]]


@pytest.mark.parametrize(
    ("status", "same_sha", "rollup"),
    [
        ("success", True, "SUCCESS"),
        ("skipped", True, "SUCCESS"),
        ("failed", True, "FAILURE"),
        ("canceled", True, "ERROR"),
        ("running", True, "PENDING"),
        ("pending", True, "PENDING"),
        ("created", True, "PENDING"),
        ("manual", True, "PENDING"),
        ("success", False, None),
        ("failed", False, None),
        (None, True, None),
    ],
    ids=[
        "success",
        "skipped",
        "failed",
        "canceled",
        "running",
        "pending",
        "created",
        "manual",
        "stale success",
        "stale failure",
        "no pipeline",
    ],
)
def test_the_rollup_comes_from_the_head_pipeline_only_when_it_ran_on_the_head_commit(
    glab, repo, status, same_sha, rollup
):
    glab.keep(5)
    single = glab.answers[("mr", 5)]
    pipeline = copy.deepcopy(glab.answers[("mr", 1)]["head_pipeline"])
    pipeline.update(status=status, sha=single["sha"] if same_sha else "0" * 40)
    single["head_pipeline"] = None if status is None else pipeline

    pr = only(mine(repo))

    assert pr.rollup == rollup


def test_the_recorded_stale_pipeline_and_the_missing_one_give_no_rollup(glab, repo):
    prs, failures, _ = mine(repo)

    assert failures == []
    assert {number: pr.rollup for number, pr in by_number(prs).items()} == {
        1: "FAILURE",
        2: "SUCCESS",
        3: "SUCCESS",
        5: None,
        6: None,
    }


@pytest.mark.parametrize(
    ("status", "conflicts", "mergeable"),
    [
        ("mergeable", False, "MERGEABLE"),
        ("mergeable", True, "CONFLICTING"),
        ("conflict", True, "CONFLICTING"),
        ("conflict", False, "CONFLICTING"),
        ("broken_status", False, "CONFLICTING"),
        ("checking", False, "UNKNOWN"),
        ("unchecked", False, "UNKNOWN"),
        ("preparing", False, "UNKNOWN"),
        ("approvals_syncing", False, "UNKNOWN"),
        ("not_approved", False, "MERGEABLE"),
        ("discussions_not_resolved", False, "MERGEABLE"),
        ("ci_must_pass", False, "MERGEABLE"),
        ("ci_still_running", False, "MERGEABLE"),
        ("requested_changes", False, "MERGEABLE"),
        ("jira_association_missing", False, "JIRA_ASSOCIATION_MISSING"),
    ],
)
def test_the_merge_status_maps_to_mergeable(glab, repo, status, conflicts, mergeable):
    glab.keep(5)
    glab.edit(5, lambda node: node.update(detailed_merge_status=status, has_conflicts=conflicts))

    pr = only(mine(repo))

    assert pr.mergeable == mergeable


def approver(login):
    return {"user": {"id": 9, "username": login}, "approved_at": "2026-12-18T12:22:14.455Z"}


@pytest.mark.parametrize(
    ("status", "approved", "approved_by", "decision"),
    [
        ("mergeable", True, [], None),
        ("mergeable", True, [approver(REV_A)], "APPROVED"),
        ("mergeable", False, [approver(REV_A)], None),
        ("requested_changes", True, [approver(REV_A)], "CHANGES_REQUESTED"),
        ("requested_changes", False, [], "CHANGES_REQUESTED"),
    ],
    ids=[
        "approved with no approver",
        "approved",
        "not approved",
        "changes requested over approved",
        "changes requested",
    ],
)
def test_the_decision_needs_an_approver_and_changes_requested_wins(glab, repo, status, approved, approved_by, decision):
    glab.keep(5)
    glab.edit(5, lambda node: node.update(detailed_merge_status=status))
    glab.answers[("approvals", 5)].update(approved=approved, approved_by=approved_by)

    pr = only(mine(repo))

    assert pr.decision == decision


def test_a_merge_request_from_a_fork_names_the_fork_and_a_deleted_fork_names_nothing(glab, repo):
    glab.keep(3, 5, 6)
    glab.edit(6, lambda node: node.update(source_project_id=222))
    glab.edit(5, lambda node: node.update(source_project_id=None))
    glab.answers[("project", 222)] = {"id": 222, "path_with_namespace": "rev-b/fork"}

    prs, failures, _ = mine(repo)

    assert failures == []
    assert {number: pr.head_repo for number, pr in by_number(prs).items()} == {3: None, 5: "", 6: "rev-b/fork"}
    assert sum(endpoint == "projects/222" or endpoint.endswith("/projects/222") for endpoint in glab.endpoints()) == 1


def test_empty_listings_give_empty_results(glab, repo):
    glab.answers[("list", "mine")] = []

    assert mine(repo) == ([], [], [])
    assert others(repo) == ([], [])
    assert [glab.route(endpoint) for endpoint in glab.endpoints()] == [("list", "mine"), ("list", "others")]


LISTING_BREAKS = {
    "not json": subprocess.CompletedProcess([], 0, NOT_JSON, ""),
    "error body": subprocess.CompletedProcess([], 0, json.dumps(ERROR_BODY), ""),
    "not a list": subprocess.CompletedProcess([], 0, json.dumps({"iid": 1}), ""),
    "project not found": subprocess.CompletedProcess(
        [], 1, (FIXTURES / "missing_project.json").read_text(), "glab: 404 Project Not Found (HTTP 404)"
    ),
}


@pytest.mark.parametrize("lister", ["mine", "others"])
@pytest.mark.parametrize("answer", LISTING_BREAKS.values(), ids=LISTING_BREAKS.keys())
def test_a_malformed_listing_fails_the_repo(glab, repo, lister, answer):
    glab.answers[("list", lister)] = answer

    with pytest.raises(Failed):
        (mine if lister == "mine" else others)(repo)


def test_a_missing_project_names_the_reason(glab, repo):
    glab.answers[("list", "mine")] = LISTING_BREAKS["project not found"]

    with pytest.raises(Failed, match="404 Project Not Found"):
        mine(repo)


MINE_FIELDS = {
    "iid": lambda node: node.pop("iid"),
    "web_url": lambda node: node.pop("web_url"),
    "sha": lambda node: node.update(sha=123),
    "source_branch": lambda node: node.pop("source_branch"),
    "title": lambda node: node.update(title=None),
    "draft": lambda node: node.update(draft="no"),
    "detailed_merge_status": lambda node: node.pop("detailed_merge_status"),
    "source_project_id": lambda node: node.pop("source_project_id"),
    "target_project_id": lambda node: node.update(target_project_id="abc"),
}

ANSWER_BREAKS = {
    "single not json": lambda g: g.answers.update({("mr", 1): NOT_JSON}),
    "single error body": lambda g: g.answers.update({("mr", 1): ERROR_BODY}),
    "discussions not json": lambda g: g.answers.update({("discussions", 1): NOT_JSON}),
    "discussions error body": lambda g: g.answers.update({("discussions", 1): ERROR_BODY}),
    "notes not a list": lambda g: g.answers[("discussions", 1)][0].update(notes="none"),
    "note without resolvable": lambda g: g.answers[("discussions", 1)][0]["notes"][0].pop("resolvable"),
    "note without resolved": lambda g: g.answers[("discussions", 1)][0]["notes"][0].pop("resolved"),
    "note without system": lambda g: g.answers[("discussions", 1)][0]["notes"][0].pop("system"),
    "note without author username": lambda g: g.answers[("discussions", 1)][0]["notes"][0]["author"].pop("username"),
    "note without created_at": lambda g: g.answers[("discussions", 1)][2]["notes"][0].pop("created_at"),
    "approvals not json": lambda g: g.answers.update({("approvals", 1): NOT_JSON}),
    "approvals error body": lambda g: g.answers.update({("approvals", 1): ERROR_BODY}),
    "approved_by not a list": lambda g: g.answers[("approvals", 1)].update(approved_by="nobody"),
    "commit not json": lambda g: g.answers.update({("commit", g.answers[("mr", 1)]["sha"]): NOT_JSON}),
    "commit error body": lambda g: g.answers.update({("commit", g.answers[("mr", 1)]["sha"]): ERROR_BODY}),
    "commit without committed_date": lambda g: g.answers.update(
        {("commit", g.answers[("mr", 1)]["sha"]): {k: v for k, v in g.commit.items() if k != "committed_date"}}
    ),
}


@pytest.mark.parametrize("field", MINE_FIELDS)
def test_a_merge_request_with_a_bad_field_fails_only_that_one(glab, repo, field):
    glab.keep(1, 2)
    glab.edit(1, MINE_FIELDS[field])

    prs, failures, drafts = mine(repo)

    assert [pr.number for pr in prs] == [2]
    assert drafts == []
    label = "a PR without a url" if field == "web_url" else mr_url(1)
    assert len(failures) == 1
    assert failures[0].startswith(f"{label}: ")


@pytest.mark.parametrize("name", ANSWER_BREAKS)
def test_a_malformed_per_merge_request_answer_fails_only_that_one(glab, repo, name):
    glab.keep(1, 2)
    glab.answers[("discussions", 1)][2]["notes"][0]["author"]["username"] = REV_A
    ANSWER_BREAKS[name](glab)

    prs, failures, drafts = mine(repo)

    assert [pr.number for pr in prs] == [2]
    assert drafts == []
    assert len(failures) == 1
    assert failures[0].startswith(f"{mr_url(1)}: ")


def test_a_hundred_open_merge_requests_fail_the_repo(glab, repo):
    template = glab.answers[("list", "mine")][0]
    glab.answers[("list", "mine")] = [{**template, "iid": n} for n in range(1, 101)]
    glab.answers[("list", "others")] = glab.answers[("list", "mine")]

    with pytest.raises(Failed, match="100 or more"):
        mine(repo)
    with pytest.raises(Failed, match="100 or more"):
        others(repo)


def resolved_discussions(count, start=0):
    return [{**discussion_by([note_by(REV_A, resolved=True)]), "id": f"{n:040d}"} for n in range(start, start + count)]


def discussions_endpoint(number, page):
    return f"projects/{quote(PATH, safe='')}/merge_requests/{number}/discussions?per_page={PAGE_SIZE}&page={page}"


@pytest.mark.parametrize(
    ("count", "pages"),
    [
        (5, ["1"]),
        (99, ["1"]),
        (100, ["1", "2"]),
        (101, ["1", "2"]),
        (250, ["1", "2", "3"]),
        (950, [str(n) for n in range(1, 11)]),
    ],
    ids=["a short page", "99", "one full page", "101", "250", "950"],
)
def test_discussions_are_read_page_by_page_until_a_page_is_short(glab, repo, count, pages):
    glab.keep(1)
    glab.answers[("discussions", 1)] = resolved_discussions(count)

    pr = only(mine(repo))

    assert pr.threads == []
    assert glab.discussion_pages(1) == pages
    asked = [e for e in glab.endpoints() if glab.route(e) == ("discussions", 1)]
    assert asked == [discussions_endpoint(1, page) for page in pages]


def test_a_blocking_discussion_on_the_second_page_still_gives_a_thread(glab, repo):
    glab.keep(1)
    blocking = {**discussion_by([note_by(REV_A)]), "id": "b" * 40}
    glab.answers[("discussions", 1)] = [*resolved_discussions(PAGE_SIZE), blocking]

    pr = only(mine(repo))

    assert pr.threads == [Thread("b" * 40, REV_A, True, "b" * 40)]
    assert glab.discussion_pages(1) == ["1", "2"]


def test_more_than_a_thousand_discussions_fail_only_that_merge_request(glab, repo):
    glab.keep(1, 2)
    glab.answers[("discussions", 1)] = resolved_discussions(10 * PAGE_SIZE)

    prs, failures, _ = mine(repo)

    assert [pr.number for pr in prs] == [2]
    assert len(failures) == 1
    assert failures[0].startswith(f"{mr_url(1)}: ")
    assert "more than 1000 discussions" in failures[0]
    assert glab.discussion_pages(1) == [str(n) for n in range(1, 11)]


def test_a_review_blocked_on_the_second_page_of_discussions_is_held(glab, repo):
    glab.hand_over()
    glab.keep(1, listing="others")
    mine_open = {**discussion_by([note_by(USER)]), "id": "m" * 40}
    glab.answers[("discussions", 1)] = [*resolved_discussions(PAGE_SIZE), mine_open]

    [review], failures = others(repo)

    assert failures == []
    assert (review.skip, review.held) == ("waiting on the author", True)
    assert glab.discussion_pages(1) == ["1", "2"]


def test_a_review_with_more_than_a_thousand_discussions_fails_only_that_one(glab, repo):
    glab.hand_over()
    glab.keep(1, 3, listing="others")
    glab.answers[("discussions", 1)] = resolved_discussions(10 * PAGE_SIZE)

    reviews, failures = others(repo)

    assert [review.url for review in reviews] == [mr_url(3)]
    assert len(failures) == 1
    assert failures[0].startswith(f"{mr_url(1)}: ")
    assert "more than 1000 discussions" in failures[0]


MERGE_REF_SHA = "e" * 40


def merged_results_pipeline(glab, ref, status="failed", sha=MERGE_REF_SHA):
    single = glab.answers[("mr", 5)]
    pipeline = copy.deepcopy(glab.answers[("mr", 1)]["head_pipeline"])
    pipeline.update(status=status, sha=sha, ref=ref)
    single["head_pipeline"] = pipeline
    return single


def commit_endpoints(glab, sha):
    return [e for e in glab.endpoints() if glab.route(e) == ("commit", sha)]


@pytest.mark.parametrize(
    ("suffix", "status", "rollup"),
    [("merge", "failed", "FAILURE"), ("merge", "success", "SUCCESS"), ("train", "running", "PENDING")],
    ids=["merged results failed", "merged results passed", "merge train running"],
)
def test_a_merged_results_pipeline_counts_when_its_commit_has_the_head_as_a_parent(glab, repo, suffix, status, rollup):
    glab.keep(5)
    single = merged_results_pipeline(glab, f"refs/merge-requests/5/{suffix}", status)
    glab.answers[("commit", MERGE_REF_SHA)] = {"id": MERGE_REF_SHA, "parent_ids": ["f" * 40, single["sha"]]}

    pr = only(mine(repo))

    assert pr.rollup == rollup
    assert commit_endpoints(glab, MERGE_REF_SHA) == [
        f"projects/{quote(PATH, safe='')}/repository/commits/{MERGE_REF_SHA}"
    ]


@pytest.mark.parametrize("suffix", ["merge", "train"])
def test_a_merged_results_pipeline_on_another_parent_counts_as_no_pipeline(glab, repo, suffix):
    glab.keep(5)
    merged_results_pipeline(glab, f"refs/merge-requests/5/{suffix}", "success")
    glab.answers[("commit", MERGE_REF_SHA)] = {"id": MERGE_REF_SHA, "parent_ids": ["f" * 40, "d" * 40]}

    pr = only(mine(repo))

    assert pr.rollup is None
    assert len(commit_endpoints(glab, MERGE_REF_SHA)) == 1


@pytest.mark.parametrize("ref", ["feat/ready", "refs/merge-requests/999/merge", "refs/merge-requests/5/head"])
def test_a_pipeline_of_another_ref_on_another_commit_counts_as_no_pipeline_without_a_commit_call(glab, repo, ref):
    glab.keep(5)
    merged_results_pipeline(glab, ref, "success")

    pr = only(mine(repo))

    assert pr.rollup is None
    assert commit_endpoints(glab, MERGE_REF_SHA) == []


def test_glab_runs_without_ambient_gitlab_tokens_and_keeps_the_rest_of_the_environment(monkeypatch, glab, repo):
    for name in TOKEN_VARS:
        monkeypatch.setenv(name, f"leaked-{name}")
    monkeypatch.setenv("PR_SWEEP_PASSTHROUGH", "kept")

    gitlab.glab_user(repo)
    mine(repo)
    others(repo)

    assert glab.envs
    expected = {key: value for key, value in os.environ.items() if key not in TOKEN_VARS}
    for env in glab.envs:
        assert env is not None
        assert not set(TOKEN_VARS) & set(env)
        assert expected.items() <= env.items()
    assert expected["PR_SWEEP_PASSTHROUGH"] == "kept"


@pytest.mark.parametrize(
    "url",
    [
        "http://gitlab.com/me-dev/pr-sweep-fixtures/-/merge_requests/1",
        "https://gitlab.com/gitlab/me-dev/pr-sweep-fixtures/-/merge_requests/1",
        "https://gitlab.com/Me-Dev/pr-sweep-fixtures/-/merge_requests/1",
    ],
    ids=["http", "relative url root", "different case"],
)
def test_a_web_url_outside_the_repo_prefix_fails_the_repo(glab, repo, url):
    glab.keep(1)
    glab.edit(1, lambda node: node.update(web_url=url))
    glab.answers[("list", "others")] = glab.answers[("list", "mine")]
    prefix = "https://gitlab.com/me-dev/pr-sweep-fixtures/-/merge_requests/"
    assert gitlab.url_prefix(repo) == prefix
    message = re.escape(f"web_url {url} does not match {prefix}")

    with pytest.raises(Failed, match=message):
        mine(repo)
    with pytest.raises(Failed, match=message):
        others(repo)


HANDED_OVER_SKIPS = {
    1: "waiting on the author",
    2: "approved by me",
    3: None,
    4: "draft",
    5: None,
    6: None,
}


def test_list_others_returns_reviews_with_the_reason_to_skip(glab, repo):
    glab.hand_over()

    reviews, failures = others(repo)

    assert failures == []
    by_url = {review.url: review for review in reviews}
    assert set(by_url) == {mr_url(n) for n in range(1, 7)}
    assert {n: by_url[mr_url(n)].skip for n in range(1, 7)} == HANDED_OVER_SKIPS
    assert by_url[mr_url(1)].held
    assert not by_url[mr_url(5)].held
    assert by_url[mr_url(3)].sha == glab.answers[("mr", 3)]["sha"]
    assert glab.query("others")["not[author_username]"] == [USER]


def test_a_fork_merge_request_is_skipped_for_review(glab, repo):
    glab.hand_over()
    glab.edit(5, lambda node: node.update(source_project_id=222))

    reviews, failures = others(repo)

    assert failures == []
    assert {review.url: review.skip for review in reviews}.get(mr_url(5)) == "fork with no remote"


@pytest.mark.parametrize(
    "author",
    [{"username": "svc", "bot": True}, {"username": "review-bot"}],
    ids=["flagged bot", "ignore_logins"],
)
def test_a_bot_author_is_skipped_for_review(glab, repo, author):
    glab.hand_over()
    glab.edit(5, lambda node: node["author"].update(author))

    reviews, failures = others(repo, Config(ignore_logins=["review-bot*"]))

    assert failures == []
    assert {review.url: review.skip for review in reviews}.get(mr_url(5)) == "bot"


OTHERS_FIELDS = {
    "iid": MINE_FIELDS["iid"],
    "web_url": MINE_FIELDS["web_url"],
    "sha": MINE_FIELDS["sha"],
    "draft": MINE_FIELDS["draft"],
    "author.username": lambda node: node["author"].pop("username"),
    "source_project_id": MINE_FIELDS["source_project_id"],
    "target_project_id": MINE_FIELDS["target_project_id"],
}


@pytest.mark.parametrize("field", OTHERS_FIELDS)
def test_a_review_with_a_bad_field_fails_only_that_one(glab, repo, field):
    glab.hand_over()
    glab.keep(3, 5, listing="others")
    glab.edit(5, OTHERS_FIELDS[field])

    reviews, failures = others(repo)

    assert [review.url for review in reviews] == [mr_url(3)]
    label = "a PR without a url" if field == "web_url" else mr_url(5)
    assert len(failures) == 1
    assert failures[0].startswith(f"{label}: ")


def committed_on(glab, number, date):
    glab.answers[("commit", glab.answers[("mr", number)]["sha"])] = {**glab.commit, "committed_date": date}


def lookups_for(glab, number, kind):
    return [e for e in glab.endpoints() if glab.route(e) == (kind, number)]


def commit_lookups(glab):
    return [e for e in glab.endpoints() if glab.route(e)[0] == "commit"]


def commit_lookups_for_sha(glab, number):
    return [e for e in commit_lookups(glab) if glab.route(e) == ("commit", glab.answers[("mr", number)]["sha"])]


def test_a_merge_request_inside_the_window_keeps_its_result_when_a_cutoff_is_set(glab, repo):
    glab.hand_over()
    for number in range(1, 7):
        committed_on(glab, number, HEAD.isoformat())

    reviews, failures = others(repo, cutoff=CUTOFF)

    assert failures == []
    assert {review.url: review.skip for review in reviews} == {mr_url(n): why for n, why in HANDED_OVER_SKIPS.items()}
    assert {review.url for review in reviews if review.held} == {mr_url(1)}


def test_a_merge_request_past_the_cutoff_is_skipped_as_old_before_any_other_reason_and_call(glab, repo):
    glab.hand_over()
    for number in (1, 2, 3, 5):
        committed_on(glab, number, STALE_DATE)
    for number in (4, 6):
        committed_on(glab, number, HEAD.isoformat())

    reviews, failures = others(repo, Config(review_max_age_days=7), cutoff=CUTOFF)

    assert failures == []
    by_url = {review.url: review for review in reviews}
    assert {n: by_url[mr_url(n)].skip for n in range(1, 7)} == {
        1: "older than 7 days",
        2: "older than 7 days",
        3: "older than 7 days",
        4: "draft",
        5: "older than 7 days",
        6: None,
    }
    assert not any(review.held for review in reviews)
    assert by_url[mr_url(3)].sha == glab.answers[("mr", 3)]["sha"]
    for number in (1, 2, 3, 5):
        assert lookups_for(glab, number, "approvals") == []
        assert lookups_for(glab, number, "discussions") == []
        assert len(commit_lookups_for_sha(glab, number)) == 1
    assert commit_lookups_for_sha(glab, 4) == []
    assert len(lookups_for(glab, 6, "approvals")) == 1


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda node: node.update(source_project_id=222), "fork with no remote"),
        (lambda node: node["author"].update(username="svc", bot=True), "bot"),
    ],
    ids=["fork", "bot"],
)
def test_an_old_fork_or_bot_merge_request_keeps_its_skip_with_no_commit_lookup(glab, repo, change, why):
    glab.hand_over()
    glab.edit(5, change)
    committed_on(glab, 5, STALE_DATE)

    reviews, failures = others(repo, Config(review_max_age_days=7), cutoff=CUTOFF)

    assert failures == []
    assert {review.url: review.skip for review in reviews}[mr_url(5)] == why
    assert commit_lookups_for_sha(glab, 5) == []


def test_a_merge_request_whose_newest_commit_is_exactly_at_the_cutoff_is_reviewed(glab, repo):
    glab.hand_over()
    glab.keep(3, listing="others")
    committed_on(glab, 3, CUTOFF.isoformat())

    reviews, failures = others(repo, cutoff=CUTOFF)

    assert failures == []
    assert [(review.url, review.skip) for review in reviews] == [(mr_url(3), None)]


def test_a_merge_request_without_a_cutoff_never_looks_up_the_commit(glab, repo):
    glab.hand_over()
    for number in range(1, 7):
        glab.answers[("commit", glab.answers[("mr", number)]["sha"])] = NOT_JSON

    reviews, failures = others(repo, cutoff=None)

    assert failures == []
    assert {review.url: review.skip for review in reviews} == {mr_url(n): why for n, why in HANDED_OVER_SKIPS.items()}
    assert commit_lookups(glab) == []


BAD_COMMITS = {
    "no committed_date": lambda commit: {key: value for key, value in commit.items() if key != "committed_date"},
    "committed_date null": lambda commit: {**commit, "committed_date": None},
    "committed_date not a string": lambda commit: {**commit, "committed_date": 1765360800},
    "committed_date without a timezone": lambda commit: {**commit, "committed_date": "2026-12-18T12:21:31"},
    "committed_date not a date": lambda commit: {**commit, "committed_date": "last tuesday"},
    "the call exits non-zero": lambda commit: subprocess.CompletedProcess([], 1, "", "glab: 500 Server Error"),
    "answer not json": lambda commit: NOT_JSON,
}


@pytest.mark.parametrize("damage", BAD_COMMITS.values(), ids=list(BAD_COMMITS))
def test_a_merge_request_whose_commit_date_cannot_be_read_fails_only_that_one(glab, repo, damage):
    glab.hand_over()
    glab.keep(3, 5, listing="others")
    committed_on(glab, 3, HEAD.isoformat())
    glab.answers[("commit", glab.answers[("mr", 5)]["sha"])] = damage(glab.commit)

    reviews, failures = others(repo, cutoff=CUTOFF)

    assert [(review.url, review.skip) for review in reviews] == [(mr_url(3), None)]
    assert len(failures) == 1
    assert failures[0].startswith(f"{mr_url(5)}: ")
    assert failures[0].removeprefix(f"{mr_url(5)}: ").strip()
