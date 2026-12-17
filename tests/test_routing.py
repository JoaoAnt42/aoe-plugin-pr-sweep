from datetime import UTC, datetime, timedelta

import pytest

from pr_sweep.models import Item, Note, Pr, Review
from pr_sweep.routing import URL_PREFIXES, feedback, review_due, route

ME = "me-dev"
HEAD = "ab" * 20
PUSHED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
AFTER = PUSHED + timedelta(hours=1)
BEFORE = PUSHED - timedelta(hours=1)
IGNORE = ["*[bot]", "otter-*"]
CI_ROUNDS = 3


def note(note_id, author="rev-a", *, kind="comment", state="COMMENTED", body="please fix", at=AFTER):
    return Note(note_id, kind, author, state, body, at, person=True)


def make_pr(**changes):
    fields = {
        "url": "https://github.com/acme/widgets/pull/1",
        "number": 1,
        "decision": "APPROVED",
        "sha": HEAD,
        "branch": "feat/rename",
        "committed": PUSHED,
        "threads": [],
        "notes": [],
        "rollup": "SUCCESS",
        "title": "Rename widget",
        "mergeable": "MERGEABLE",
    }
    return Pr(**{**fields, **changes})


def item_ids(pr):
    items, _ = feedback(pr, ME, IGNORE)
    return {item.id for item in items}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"threads": ["t1", "t2"]}, {"t1", "t2"}),
        (
            {"decision": "CHANGES_REQUESTED", "notes": [note("r-cr", state="CHANGES_REQUESTED", at=BEFORE)]},
            {"r-cr"},
        ),
        ({"decision": "CHANGES_REQUESTED"}, {"changes-requested:" + HEAD}),
        ({"notes": [note("c-after")]}, {"c-after"}),
        ({"mergeable": "CONFLICTING"}, {"conflict:" + HEAD}),
        ({"rollup": "FAILURE"}, {"ci:" + HEAD}),
        ({"rollup": "ERROR"}, {"ci:" + HEAD}),
    ],
)
def test_each_rule_makes_its_own_item(changes, expected):
    assert item_ids(make_pr(**changes)) == expected


def test_comments_that_need_no_action_are_left_out():
    notes = [
        note("c-after"),
        note("c-before", at=BEFORE),
        note("c-at-head", at=PUSHED),
        note("c-own", ME),
        note("c-bot", "renovate[bot]"),
        note("c-glob", "otter-review"),
        note("c-empty", body="  "),
        note("c-approval", state="APPROVED", body="lgtm"),
    ]
    items, commenters = feedback(make_pr(notes=notes, rollup="PENDING"), ME, IGNORE)
    assert [item.id for item in items] == ["c-after"]
    assert commenters == ["rev-a"]


def test_only_the_configured_logins_are_ignored():
    notes = [note("c-linear", "linear"), note("c-other", "otter-review"), note("c-bot", "renovate[bot]")]
    items, _ = feedback(make_pr(notes=notes), ME, ["linear"])
    assert [item.id for item in items] == ["c-other", "c-bot"]


def test_commenters_are_listed_once_in_order_of_first_comment():
    notes = [note("c1", "rev-b"), note("c2", "rev-a"), note("c3", "rev-b")]
    _, commenters = feedback(make_pr(notes=notes), ME, IGNORE)
    assert commenters == ["rev-b", "rev-a"]


def test_provider_supplied_items_are_used_as_they_are():
    supplied = [Item("p1", "provider item")]
    items, _ = feedback(make_pr(items=supplied, rollup="FAILURE"), ME, IGNORE)
    assert [item.id for item in items] == ["p1", "ci:" + HEAD]


def test_new_items_go_to_receive():
    items = [Item("t1", "thread"), Item("t2", "thread")]
    assert route(make_pr(), items, ["t1"], [], False, CI_ROUNDS) == ("receive", [Item("t2", "thread")])


def test_items_already_sent_are_not_sent_again():
    items = [Item("t1", "thread"), Item("conflict:" + HEAD, "conflict")]
    kind, _ = route(make_pr(), items, ["t1", "conflict:" + HEAD], [], False, CI_ROUNDS)
    assert kind == "ready"


def test_red_ci_stops_after_ci_rounds_and_is_held_for_the_coordinator():
    ci = Item("ci:" + HEAD, "checks failure")
    sent = ["c-old", "ci:" + "a1" * 20, "ci:" + "a2" * 20, "ci:" + "a3" * 20]
    assert route(make_pr(rollup="FAILURE"), [ci], sent, [], False, CI_ROUNDS) == ("capped", [ci])


def test_red_ci_is_still_sent_below_ci_rounds():
    ci = Item("ci:" + HEAD, "checks failure")
    sent = ["ci:" + "a1" * 20, "ci:" + "a2" * 20]
    assert route(make_pr(rollup="FAILURE"), [ci], sent, [], False, CI_ROUNDS) == ("receive", [ci])


def test_other_new_items_go_to_receive_without_the_capped_ci():
    ci, thread = Item("ci:" + HEAD, "checks failure"), Item("t1", "thread")
    sent = [f"ci:{n}" for n in "123"]
    assert route(make_pr(rollup="FAILURE"), [ci, thread], sent, [], False, CI_ROUNDS) == ("receive", [thread])


@pytest.mark.parametrize(
    ("changes", "was_ready", "commenters", "reason"),
    [
        ({"decision": None}, False, [], "not approved (no review)"),
        ({"decision": "REVIEW_REQUIRED"}, False, [], "not approved (REVIEW_REQUIRED)"),
        ({"rollup": "PENDING"}, False, [], "checks pending"),
        ({"rollup": None}, False, [], "checks none"),
        ({"mergeable": "UNKNOWN"}, False, [], "mergeability unknown"),
        ({"mergeable": "CONFLICTING"}, False, [], "not mergeable (CONFLICTING)"),
        ({"threads": ["t1"]}, False, [], "unresolved threads"),
        ({}, False, ["rev-a", "rev-b"], "comments since last push (by rev-a, rev-b)"),
        ({"decision": None, "rollup": None, "threads": ["t1"]}, False, ["rev-a"], "not approved (no review)"),
        ({"rollup": "PENDING", "mergeable": "CONFLICTING", "threads": ["t1"]}, False, [], "checks pending"),
        ({"mergeable": "CONFLICTING", "threads": ["t1"]}, False, ["rev-a"], "not mergeable (CONFLICTING)"),
        ({"threads": ["t1"]}, False, ["rev-a"], "unresolved threads"),
    ],
)
def test_a_pr_with_nothing_new_waits_with_the_first_failing_reason(changes, was_ready, commenters, reason):
    assert route(make_pr(**changes), [], [], commenters, was_ready, CI_ROUNDS) == ("wait", reason)


def test_a_pr_with_nothing_new_and_every_gate_met_is_ready():
    assert route(make_pr(), [], [], [], False, CI_ROUNDS)[0] == "ready"


def test_unknown_mergeability_is_ready_only_if_it_was_ready_last_run():
    pr = make_pr(mergeable="UNKNOWN")
    assert route(pr, [], [], [], True, CI_ROUNDS)[0] == "ready"
    assert route(pr, [], [], [], False, CI_ROUNDS) == ("wait", "mergeability unknown")


def test_my_own_comment_needs_no_action_whatever_the_case_of_my_login():
    items, commenters = feedback(make_pr(notes=[note("c-mine", author="Me-Dev")]), ME, IGNORE)
    assert items == []
    assert commenters == []


REVIEW_URL = "https://dev.azure.com/acme/proj/_git/widgets/pullrequest/7"
OLD_HEAD = "cd" * 20


@pytest.mark.parametrize(
    ("skip", "saved", "held_key", "due"),
    [
        (None, [HEAD], True, True),
        ("reviewed by me on this head", [HEAD], True, True),
        (None, [HEAD], False, False),
        (None, [OLD_HEAD], False, True),
        (None, None, False, True),
        ("reviewed by me on this head", [HEAD], False, False),
        ("waiting on the author", [OLD_HEAD], True, False),
        ("approved by me", [OLD_HEAD], True, False),
        ("draft", None, True, False),
    ],
)
def test_a_review_is_due_on_a_new_head_or_once_the_author_answers_a_held_one(skip, saved, held_key, due):
    state = {}
    if saved is not None:
        state[f"review:{REVIEW_URL}"] = saved
    if held_key:
        state[f"review-held:{REVIEW_URL}"] = []
    assert review_due(Review(REVIEW_URL, HEAD, skip), state) is due


@pytest.mark.parametrize("held_key", [False, True])
def test_a_held_review_is_never_due(held_key):
    state = {f"review-held:{REVIEW_URL}": []} if held_key else {}
    review = Review(REVIEW_URL, HEAD, "waiting on the author", held=True)
    assert review_due(review, state) is False


def test_a_review_is_not_held_unless_said_so():
    assert Review(REVIEW_URL, HEAD, None).held is False


def test_the_review_held_key_is_pruned_with_the_other_review_keys():
    assert "review-held:" in URL_PREFIXES
    assert {"review:", "review-wait:"} <= set(URL_PREFIXES)
