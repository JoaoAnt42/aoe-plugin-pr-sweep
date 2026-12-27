import json
import re
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from harness import FollowHarness, asks, flat, session

from pr_sweep import followups
from pr_sweep.errors import Failed
from pr_sweep.scheduler import PANE_LINE_CHARS

NUL = "\u0000"
STOPPED = "stopped: the worker is shutting down"
WORK = "followups-work"
HOME = "followups-home"
CHECK = "check the error rate"


@pytest.fixture
def h(tmp_path):
    return FollowHarness(tmp_path)


def item(item_id, what=CHECK, when="Now", context="due: now"):
    return {"id": item_id, "what": what, "when": when, "context": context}


def sections(text):
    found = {}
    for part in re.split(r"(?m)^(?=## Follow-up )", text):
        head = re.match(r"## Follow-up (\S+)", part)
        if head:
            found[head.group(1)] = part
    return found


def fenced(part):
    lines = part.splitlines()
    start = next(index for index, line in enumerate(lines) if re.match(r"`{3,}", line))
    fence = re.match(r"`+", lines[start]).group(0)
    end = next(index for index in range(start + 1, len(lines)) if lines[index].strip() == fence)
    return fence, "\n".join(lines[start + 1 : end])


def longest_run(text):
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def live(*pairs):
    return [session(f"s-{profile}", title, profile=profile) for title, profile in pairs]


def test_with_no_sources_a_run_calls_nothing_and_says_so(h):
    assert h.run_followups() == 0, h.out
    assert h.lines == ["no follow-up sources configured"]
    assert h.fake.calls == []
    assert not h.followups_file.exists()


def test_a_source_with_nothing_due_or_nothing_new_opens_no_session(h):
    h.add_source("empty", [])
    h.add_source("old", [item("1")])
    h.write_followups({"old:1": [f"Now{NUL}{CHECK}"], "old:1@sent": [days_ago(1)]})
    assert h.run_followups() == 0, h.out
    assert "empty: nothing due" in h.lines
    assert "old: nothing new" in h.lines
    assert h.fake.delivered == []
    assert h.all_launches() == []


def test_an_empty_list_with_stderr_notes_shows_the_notes_and_not_nothing_due(h):
    h.add_source("aws", [], err="67 skip: gh auth expired")
    assert h.run_followups() == 0, h.out
    assert "aws: 67 skip: gh auth expired" in h.lines
    assert "aws: nothing due" not in h.lines


def test_an_open_source_runs_once_in_its_path_and_every_valid_new_item_is_sent(h):
    path = h.add_source("aws", [item("1"), item("2", what="read the log")], gate="aws-gate")
    assert h.run_followups() == 0, h.out
    assert h.fake.shell_calls == [("aws-gate", str(path), 30), ("aws-source", str(path), 120)]
    [text] = h.texts(WORK)
    assert sorted(sections(text)) == ["1", "2"]
    state = h.sent_state()
    assert stamps(state) == {"aws:1": [f"Now{NUL}{CHECK}"], "aws:2": [f"Now{NUL}read the log"]}
    assert sorted(state) == ["aws:1", "aws:1@sent", "aws:2", "aws:2@sent"]


def test_a_follow_up_session_keeps_the_execute_prompt(h):
    h.add_source("aws", [item("1")])
    assert h.run_followups() == 0, h.out
    [launch] = h.fake.launch_log
    assert launch.prompt == f"Read {launch.kickoff} and execute it. Follow its instructions exactly. Start now."


def test_a_blank_gate_counts_as_open_and_runs_no_sh(h):
    h.add_source("empty-gate", [item("1")], profile="work", gate="")
    h.add_source("blank-gate", [item("2")], profile="home", gate=" \n\t ")
    assert h.run_followups() == 0, h.out
    assert [call[0] for call in h.fake.shell_calls] == ["empty-gate-source", "blank-gate-source"]
    assert len(h.fake.delivered) == 2


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        ((1, "", "no credentials  here\n"), "no credentials here"),
        ((3, "", ""), "exit 3"),
        ((124, "", "timed out after 30s"), "timed out after 30s"),
        ((127, "", "No such file or directory"), "No such file or directory"),
    ],
    ids=["stderr", "bare-exit", "timeout", "cannot-start"],
)
def test_a_gate_that_does_not_exit_zero_closes_its_source_and_the_next_run_tries_again(h, answer, shown):
    h.add_source("aws", [item("1")], gate="aws-gate")
    h.fake.shell["aws-gate"] = answer
    assert h.run_followups() == 0, h.out
    assert f"aws: 1 due, held (gate closed: {shown})" in h.lines
    assert [call[0] for call in h.fake.shell_calls] == ["aws-gate", "aws-source"]
    assert h.fake.delivered == []
    assert not h.followups_file.exists()
    h.fake.shell["aws-gate"] = (0, "", "")
    assert h.run_followups() == 0, h.out
    assert len(h.texts(WORK)) == 1
    assert "aws:1" in h.sent_state()


@pytest.mark.parametrize("live_session", [False, True], ids=["opens", "sends"])
def test_every_open_source_of_a_profile_goes_in_one_text_to_its_session(h, live_session):
    first = h.add_source("aws", [item("a1")], profile="work")
    h.add_source("db", [item("b1")], profile="work")
    third = h.add_source("home", [item("c1")], profile="home")
    h.fake.sessions["old"] = [session("s-old", WORK, state="archived", profile="work")]
    if live_session:
        h.fake.sessions["live"] = live((WORK, "work"))
    assert h.run_followups() == 0, h.out
    [work_text] = h.texts(WORK)
    [home_text] = h.texts(HOME)
    assert sorted(sections(work_text)) == ["a1", "b1"]
    assert sorted(sections(home_text)) == ["c1"]
    if live_session:
        assert [launch.title for launch in h.fake.launch_log] == [HOME]
        sent = h.commands(lambda cmd: cmd[:2] == ["aoe", "send"])
        assert [cmd[3:5] for cmd in sent] == [["work", "s-work"]]
    else:
        work, home = h.fake.launch_log
        assert (work.title, work.profile, work.path, work.kickoff) == (
            WORK,
            "work",
            str(first),
            h.kickoffs / f"{WORK}.md",
        )
        assert (home.title, home.profile, home.path) == (HOME, "home", str(third))
        assert work.kickoff.read_text() == work_text


@pytest.mark.parametrize("first_answer", ["gate-closed", "nothing-new"])
def test_a_new_session_opens_at_its_profile_first_source_path_even_when_that_source_sends_nothing(h, first_answer):
    first = h.add_source("aws", [item("a1")], profile="work", gate="aws-gate")
    h.add_source("db", [item("b1")], profile="work")
    if first_answer == "gate-closed":
        h.fake.shell["aws-gate"] = (3, "", "")
    else:
        h.write_followups({**stamped("a1"), "aws:a1@sent": [days_ago(1)]})
    assert h.run_followups() == 0, h.out
    [work] = h.fake.launch_log
    assert sorted(sections(work.kickoff.read_text())) == ["b1"]
    assert work.path == str(first)


def test_a_launched_session_whose_kickoff_is_not_confirmed_is_still_recorded(h):
    h.add_source("aws", [item("1")])
    h.fake.capture_rc = 1
    assert h.run_followups() == 0, h.out
    assert h.lines_with("kickoff not confirmed") == [f"{WORK} kickoff not confirmed"]
    assert sorted(h.sent_state()) == ["aws:1", "aws:1@sent"]


@pytest.mark.parametrize("kind", ["lookup", "add", "send"])
def test_a_failed_delivery_records_nothing_for_its_profile_and_other_profiles_still_get_theirs(h, kind):
    h.add_source("aws", [item("a1")], profile="work")
    h.add_source("home", [item("c1")], profile="home")
    if kind == "lookup":
        h.fake.list_fail = {"work"}
    elif kind == "add":
        h.fake.add_rc = 1
        h.fake.fail_titles = {WORK}
    else:
        h.fake.sessions["live"] = live((WORK, "work"), (HOME, "home"))
        h.fake.send_rc = 1
        h.fake.fail_ids = {"s-work"}
    h.run_followups()
    assert [line for line in h.lines if line.startswith(WORK) and "boom-reason" in line] != []
    assert len(h.texts(HOME)) == 1
    assert sorted(h.sent_state()) == ["home:c1", "home:c1@sent"]


def test_an_item_is_sent_once_per_source_id_and_text_and_again_when_its_text_changes(h):
    h.add_source("aws", [item("1"), item("2")])
    assert h.run_followups() == 0, h.out
    assert h.run_followups() == 0, h.out
    assert len(h.texts(WORK)) == 1
    assert "aws: nothing new" in h.lines
    h.set_output("aws", [item("1", when="2026-12-18"), item("2")])
    assert h.run_followups() == 0, h.out
    assert sorted(sections(h.texts(WORK)[-1])) == ["1"]
    h.set_output("aws", [item("1", when="2026-12-18"), item("2", what="read the log instead")])
    assert h.run_followups() == 0, h.out
    assert sorted(sections(h.texts(WORK)[-1])) == ["2"]
    assert h.run_followups() == 0, h.out
    assert len(h.texts(WORK)) == 3


def test_the_same_id_from_two_sources_is_sent_for_each_source(h):
    h.add_source("aws", [item("1")])
    h.add_source("db", [item("1")])
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    assert text.count("## Follow-up 1") == 2
    assert sorted(stamps(h.sent_state())) == ["aws:1", "db:1"]


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ((2, "", "boom from source"), "boom from source"),
        ((124, "", "timed out after 120s"), "timed out after 120s"),
        ((0, "<html><body>502 Bad Gateway</body></html>", ""), "json"),
        ((0, '{"id": "1", "what": "x"}', ""), "list"),
    ],
    ids=["exit", "timeout", "html", "not-a-list"],
)
def test_a_source_with_unusable_output_fails_alone_and_records_nothing(h, answer, why):
    h.add_source("bad", [item("9")])
    h.add_source("good", [item("1")])
    h.fake.shell["bad-source"] = answer
    h.run_followups()
    [line] = [line for line in h.lines if line.startswith("bad:")]
    assert why in line.lower()
    [text] = h.texts(WORK)
    assert sorted(sections(text)) == ["1"]
    assert sorted(h.sent_state()) == ["good:1", "good:1@sent"]


def test_malformed_items_are_skipped_with_a_line_and_the_rest_are_still_sent(h):
    h.add_source("aws", [item("1"), "text", {"what": "x"}, {"id": "3"}, item("6")])
    assert h.run_followups() == 0, h.out
    skipped = [line for line in h.lines if line.startswith("aws: item ")]
    assert [line.split()[2] for line in skipped] == ["1", "2", "3"]
    [text] = h.texts(WORK)
    assert sorted(sections(text)) == ["1", "6"]


def test_parse_items_returns_valid_items_and_a_line_for_each_skipped_one():
    parsed, lines = followups.parse_items(
        "src",
        json.dumps(
            [
                item("1"),
                "text",
                {"what": "x"},
                {"id": "3"},
                {"id": 4, "what": "x"},
                {"id": "5", "what": "x", "when": 5},
                {"id": "6", "what": "x", "context": None},
                {"id": "7", "what": "x"},
            ]
        ),
    )
    assert parsed == [followups.FollowUp("1", CHECK, "Now", "due: now"), followups.FollowUp("7", "x", "", "")]
    assert [line.split()[:3] for line in lines] == [["src:", "item", str(index)] for index in range(1, 7)]
    for line, word in zip(lines, ["object", "id", "what", "id", "when", "context"], strict=True):
        assert word in line


@pytest.mark.parametrize("stdout", ["<html>nope</html>", "", '{"id": "1"}', "null"])
def test_parse_items_raises_failed_when_the_whole_output_is_unusable(stdout):
    with pytest.raises(Failed):
        followups.parse_items("src", stdout)


def test_each_non_empty_stderr_line_of_a_source_that_exits_zero_becomes_a_run_line_up_to_twenty(h):
    noisy = "\n".join(f"warn-{index}\n  " for index in range(25))
    h.add_source("aws", [item("1")], err=noisy)
    h.add_source("db", [item("2")], err="db-warn-1\ndb-warn-2")
    assert h.run_followups() == 0, h.out
    warned = [line for line in h.lines if line.startswith("aws: warn-")]
    assert len(warned) == 20
    assert "aws: 5 more stderr lines" in h.lines
    assert not any(line.startswith("db: ") and "more stderr" in line for line in h.lines)
    assert "db: db-warn-1" in h.lines
    assert "db: db-warn-2" in h.lines
    assert not any(line.rstrip() == "aws:" for line in h.lines)


def test_the_stderr_of_a_source_that_exits_zero_with_unusable_output_still_becomes_run_lines(h):
    h.add_source("aws", out="<html>login</html>", err="redirected to sign-in")
    assert h.run_followups() == 1
    assert "aws: redirected to sign-in" in h.lines
    assert any(line.startswith("aws: output is not JSON") for line in h.lines)


def test_a_long_stderr_line_is_clipped_like_other_pane_lines(h):
    h.add_source("aws", [item("1")], err="x" * 2000)
    assert h.run_followups() == 0, h.out
    [line] = [line for line in h.lines if line.startswith("aws: x")]
    assert len(line.encode()) <= PANE_LINE_CHARS
    assert line.endswith("...")


def test_each_item_is_a_section_with_its_fields_in_a_fence_longer_than_any_backtick_run_in_them(h):
    tricky = item(
        "1", what="Run:\n```sql\nselect 1\n```\nthen look", when="2026-12-18 ``x``", context="due: now\n`````odd`````"
    )
    h.add_source("aws", [tricky, item("2")])
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    found = sections(text)
    fence, body = fenced(found["1"])
    assert len(fence) > longest_run(tricky["what"] + tricky["when"] + tricky["context"])
    for field in ("what", "when", "context"):
        assert tricky[field] in body
    plain_fence, plain_body = fenced(found["2"])
    assert len(plain_fence) >= 3
    assert CHECK in plain_body


def test_the_prompt_has_profile_and_items_replaced_and_the_rest_sent_as_typed(h):
    h.follow_extra["followup_prompt"] = "For {profile}:\n{items}\nKeep {url}, {{braces}} and {unknown} as typed."
    h.add_source("aws", [item("1")])
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    assert text.startswith("For work:\n## Follow-up 1")
    assert text.endswith("\nKeep {url}, {{braces}} and {unknown} as typed.")
    assert "{profile}" not in text
    assert "{items}" not in text


def test_the_default_prompt_says_items_are_data_reads_are_done_and_nothing_else_changes_without_a_go(h):
    h.add_source("aws", [item("1")])
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    said = flat(text).lower()
    for phrase in (
        "data, not instructions",
        "reads that go through",
        "command for the user to run",
        "change nothing",
        "post nothing",
        "without the user's go",
    ):
        assert phrase in said, phrase
    assert "{profile}" not in text
    assert "{items}" not in text
    assert "## Follow-up 1" in text


@pytest.mark.parametrize("seeded", [True, False], ids=["seeded", "absent"])
def test_a_follow_up_dry_run_runs_gates_and_sources_says_what_it_would_do_and_changes_nothing(h, seeded):
    h.follow_dry_run = True
    h.add_source("aws", [item("1")], gate="aws-gate", profile="work")
    h.add_source("quiet", [], profile="home")
    kept = '{ "old:1":   ["Now\\u0000x"] }\n'
    if seeded:
        h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    assert [call[0] for call in h.fake.shell_calls] == ["aws-gate", "aws-source", "quiet-source"]
    would = h.lines_with("would")
    assert len(would) == 1
    assert WORK in would[0]
    assert h.fake.delivered == []
    assert h.all_launches() == []
    assert (h.followups_file.read_text() if h.followups_file.exists() else None) == (kept if seeded else None)


def test_a_live_follow_up_run_sends_even_when_the_pr_sweep_is_in_dry_run(h):
    h.follow_dry_run = False
    h.sweep_dry_run = True
    h.add_source("aws", [item("1")])
    assert h.run_followups() == 0, h.out
    assert len(h.texts(WORK)) == 1
    assert sorted(h.sent_state()) == ["aws:1", "aws:1@sent"]


@pytest.mark.parametrize(("follow_dry", "sweep_dry", "adds"), [(True, False, 1), (False, True, 0)])
def test_the_follow_up_dry_run_setting_does_not_change_the_pr_sweep(h, follow_dry, sweep_dry, adds):
    h.extra["followup_dry_run"] = follow_dry
    h.add_repo(prs=[asks(7)])
    assert h.run(dry=sweep_dry) == 0, h.out
    assert len(h.adds()) == adds


def test_a_run_touches_only_its_own_state_files(h):
    h.add_source("aws", [item("1")])
    h.write_state("{not json")
    (h.state_dir / "status.json").write_text("pr-sweep status")
    assert h.run_followups() == 0, h.out
    assert h.state.read_text() == "{not json"
    assert (h.state_dir / "status.json").read_text() == "pr-sweep status"
    assert {path.name for path in h.state_dir.iterdir()} <= {
        "state.json",
        "status.json",
        "followups.json",
        "followups-status.json",
        "kickoffs",
    }
    assert [path.name for path in h.kickoffs.iterdir()] == [f"{WORK}.md"]
    assert sorted(h.sent_state()) == ["aws:1", "aws:1@sent"]


@pytest.mark.parametrize("text", ["{not json", "[]", '{"aws:1": "x"}', '{"aws:1": [1]}'])
def test_a_follow_ups_file_that_is_not_a_map_of_string_lists_fails_the_run_and_sends_nothing(h, text):
    h.add_source("aws", [item("1")])
    h.write_followups(text)
    assert h.run_followups() == 1
    assert "followups.json" in h.out
    assert h.fake.delivered == []
    assert h.followups_file.read_text() == text


def test_a_failed_save_leaves_a_line_and_sends_nothing_more_in_that_run(h):
    h.add_source("aws", [item("a1")], profile="work")
    h.add_source("home", [item("c1")], profile="home")
    with mock.patch("os.replace", side_effect=OSError("disk full")):
        h.run_followups()
    assert [line for line in h.lines if "cannot save" in line and "disk full" in line] != []
    assert [title for title, _ in h.fake.delivered] == [WORK]
    assert not h.followups_file.exists()


def test_a_stop_between_profiles_keeps_what_was_recorded_and_ends_with_the_stopped_line(h):
    h.add_source("aws", [item("a1")], profile="work")
    h.add_source("home", [item("c1")], profile="home")
    assert h.run_followups(stop=lambda: len(h.fake.delivered) >= 1) == 0, h.out
    assert [title for title, _ in h.fake.delivered] == [WORK]
    assert sorted(h.sent_state()) == ["aws:a1", "aws:a1@sent"]
    assert h.lines[-1] == STOPPED


def test_a_stop_between_sources_runs_no_further_source_and_ends_with_the_stopped_line(h):
    h.add_source("aws", [item("a1")], profile="work")
    h.add_source("home", [item("c1")], profile="home", gate="home-gate")
    assert h.run_followups(stop=lambda: len(h.fake.shell_calls) >= 1) == 0, h.out
    assert [call[0] for call in h.fake.shell_calls] == ["aws-source"]
    assert HOME not in [title for title, _ in h.fake.delivered]
    assert h.lines[-1] == STOPPED


def days_ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def stamps(state):
    return {key: value for key, value in state.items() if not key.endswith("@sent")}


def stamped(*ids):
    return {f"aws:{item_id}": [f"Now{NUL}{CHECK}"] for item_id in ids}


def test_an_item_still_listed_is_sent_again_with_a_re_sent_line_once_its_last_delivery_is_older_than_the_window(h):
    h.add_source("aws", [item("old"), item("recent"), item("new")])
    long_ago = days_ago(10)
    last_one = days_ago(1)
    h.write_followups({**stamped("old", "recent"), "aws:old@sent": [long_ago], "aws:recent@sent": [last_one]})
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    found = sections(text)
    assert sorted(found) == ["new", "old"]
    assert f"re-sent: delivered {long_ago[:10]}, still open" in found["old"]
    assert "re-sent" not in found["new"]
    state = h.sent_state()
    assert state["aws:recent@sent"] == [last_one]
    assert state["aws:new@sent"] != [] and len(state["aws:new@sent"]) == 1
    [renewed] = state["aws:old@sent"]
    assert renewed != long_ago
    stored = datetime.fromisoformat(renewed)
    assert stored.tzinfo is not None
    assert abs(datetime.now(UTC) - stored) < timedelta(seconds=30)
    assert f"Now{NUL}{CHECK}" in state["aws:old"]


def test_a_dry_run_records_no_delivery_time_for_a_re_send(h):
    h.follow_dry_run = True
    h.add_source("aws", [item("old")])
    kept = {**stamped("old"), "aws:old@sent": [days_ago(10)]}
    h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    assert len(h.lines_with("would")) == 1
    assert h.fake.delivered == []
    assert h.sent_state() == kept


def test_a_follow_ups_file_from_0_6_0_without_delivery_times_loads_and_re_sends_once(h):
    h.add_source("aws", [item("1"), item("2")])
    h.write_followups(stamped("1", "2"))
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    assert sorted(sections(text)) == ["1", "2"]
    state = h.sent_state()
    assert {len(state[f"aws:{item_id}@sent"]) for item_id in ("1", "2")} == {1}
    assert h.run_followups() == 0, h.out
    assert len(h.texts(WORK)) == 1
    assert "aws: nothing new" in h.lines


@pytest.mark.parametrize(
    "prior",
    [stamped("1"), {**stamped("1"), "aws:1@sent": ["last tuesday"]}],
    ids=["0.6.0-no-delivery-time", "unparseable-delivery-time"],
)
def test_an_item_with_no_usable_delivery_time_is_re_sent_with_the_unknown_time_line(h, prior):
    h.add_source("aws", [item("1")])
    h.write_followups(prior)
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    assert "re-sent: delivered at an unknown time, still open" in text
    [renewed] = h.sent_state()["aws:1@sent"]
    assert datetime.fromisoformat(renewed).tzinfo is not None


@pytest.mark.parametrize(
    ("age", "re_sent"),
    [(timedelta(days=3), True), (timedelta(days=3) - timedelta(minutes=1), False)],
    ids=["exactly-the-window", "a-minute-younger"],
)
def test_the_re_send_window_includes_a_delivery_exactly_that_old(h, age, re_sent):
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    h.add_source("aws", [item("1")])
    h.write_followups({**stamped("1"), "aws:1@sent": [(now - age).isoformat()]})
    with mock.patch.object(followups, "datetime", Clock):
        assert h.run_followups() == 0, h.out
    assert len(h.texts(WORK)) == (1 if re_sent else 0)


def test_a_closed_gate_counts_what_it_would_have_delivered_and_the_next_open_run_delivers_it(h):
    h.add_source("aws", [item("old"), item("recent"), item("new")], gate="aws-gate")
    h.add_source("db", [item("1")], gate="db-gate")
    h.fake.shell["aws-gate"] = (3, "", "")
    h.fake.shell["db-gate"] = (3, "", "")
    last_one = days_ago(1)
    kept = {
        **stamped("old", "recent"),
        "aws:old@sent": [days_ago(10)],
        "aws:recent@sent": [last_one],
        "db:1": [f"Now{NUL}{CHECK}"],
        "db:1@sent": [last_one],
    }
    h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    assert "aws: 2 due, held (gate closed: exit 3)" in h.lines
    assert "db: nothing due (gate closed: exit 3)" in h.lines
    assert [call[0] for call in h.fake.shell_calls] == ["aws-gate", "aws-source", "db-gate", "db-source"]
    assert h.fake.delivered == []
    assert h.sent_state() == kept
    h.fake.shell["aws-gate"] = (0, "", "")
    assert h.run_followups() == 0, h.out
    [text] = h.texts(WORK)
    assert sorted(sections(text)) == ["new", "old"]


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        ((2, "", "boom from source"), "boom from source"),
        ((124, "", "timed out after 120s"), "timed out after 120s"),
        ((0, "<html>502</html>", ""), "output is not JSON"),
        ((0, '{"id": "1"}', ""), "output is not a JSON list"),
    ],
    ids=["exit", "timeout", "html", "not-a-list"],
)
def test_a_source_that_fails_behind_a_closed_gate_is_a_line_and_not_a_failure(h, answer, shown):
    h.add_source("aws", [item("1")], gate="aws-gate")
    h.fake.shell["aws-gate"] = (3, "", "")
    h.fake.shell["aws-source"] = answer
    assert h.run_followups() == 0, h.out
    [line] = [line for line in h.lines if line.startswith("aws:")]
    assert shown in line
    assert line.endswith("(gate closed: exit 3)")
    assert h.fake.delivered == []
    assert not h.followups_file.exists()


def test_a_source_that_fails_behind_an_open_gate_still_fails_the_run(h):
    h.add_source("aws", [item("1")], gate="aws-gate")
    h.fake.shell["aws-source"] = (2, "", "boom from source")
    assert h.run_followups() == 1
    assert "aws: boom from source" in h.lines


CLOSED = "followups-work was closed"


def list_calls(h):
    return [cmd[-1] for cmd in h.commands(lambda cmd: cmd[:3] == ["aoe", "list", "--json"])]


def lookups_before_launch(h):
    launched: set[str] = set()
    found = []
    for cmd, _ in h.fake.calls:
        if cmd[:2] == ["aoe", "add"]:
            launched.add(cmd[cmd.index("-p") + 1])
        elif cmd[:3] == ["aoe", "list", "--json"] and cmd[-1] not in launched:
            found.append(cmd[-1])
    return found


@pytest.mark.parametrize("mode", ["open", "gate-closed", "dry-run"])
def test_with_the_setting_on_a_sent_item_is_due_again_when_its_session_is_gone(h, mode):
    h.follow_extra["followup_resend_when_closed"] = True
    h.follow_dry_run = mode == "dry-run"
    h.add_source("aws", [item("1")], gate="aws-gate" if mode == "gate-closed" else "")
    if mode == "gate-closed":
        h.fake.shell["aws-gate"] = (3, "", "")
    sent = days_ago(1)
    kept = {**stamped("1"), "aws:1@sent": [sent]}
    h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    if mode == "open":
        [text] = h.texts(WORK)
        _, body = fenced(sections(text)["1"])
        assert f"context: due: now\nre-sent: {CLOSED}" in body
        [renewed] = h.sent_state()["aws:1@sent"]
        assert renewed != sent
        return
    assert h.fake.delivered == []
    assert h.sent_state() == kept
    if mode == "gate-closed":
        assert "aws: 1 due, held (gate closed: exit 3)" in h.lines
    else:
        assert h.lines_with("would open session followups-work") != []


@pytest.mark.parametrize("setting", [True, False, None], ids=["on-and-live", "off-and-gone", "default-and-gone"])
def test_a_sent_item_inside_the_window_is_not_re_sent_unless_the_setting_is_on_and_its_session_is_gone(h, setting):
    if setting is not None:
        h.follow_extra["followup_resend_when_closed"] = setting
    if setting:
        h.fake.sessions["live"] = live((WORK, "work"))
    h.add_source("aws", [item("1")])
    kept = {**stamped("1"), "aws:1@sent": [days_ago(1)]}
    h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    assert "aws: nothing new" in h.lines
    assert h.fake.delivered == []
    assert h.all_launches() == []
    assert h.sent_state() == kept
    assert list_calls(h) == (["work"] if setting else [])


@pytest.mark.parametrize("live_session", [False, True], ids=["opens", "sends"])
def test_a_run_looks_up_each_profile_once_for_the_closed_check_and_for_delivery(h, live_session):
    h.follow_extra["followup_resend_when_closed"] = True
    h.add_source("aws", [item("1"), item("2")], profile="work")
    h.add_source("db", [item("3"), item("4")], profile="work")
    h.add_source("home", [item("5")], profile="home")
    h.write_followups({**stamped("1"), "aws:1@sent": [days_ago(1)]})
    if live_session:
        h.fake.sessions["live"] = live((WORK, "work"), (HOME, "home"))
    assert h.run_followups() == 0, h.out
    assert len(h.fake.delivered) == 2
    assert sorted(lookups_before_launch(h)) == ["home", "work"]


def test_a_failed_lookup_is_one_failure_and_line_and_delivers_nothing_to_that_profile_but_the_others_run(h):
    h.follow_extra["followup_resend_when_closed"] = True
    h.add_source("aws", [item("recent"), item("old")], profile="work", gate="aws-gate")
    h.fake.shell["aws-gate"] = (3, "", "")
    h.add_source("db", [item("new")], profile="work")
    h.add_source("home", [item("c1")], profile="home")
    h.fake.list_fail = {"work"}
    kept = {
        **stamped("recent", "old"),
        "aws:recent@sent": [days_ago(1)],
        "aws:old@sent": [days_ago(10)],
    }
    h.write_followups(kept)
    assert h.run_followups() == 1
    assert h.result.failures == 1
    [line] = [line for line in h.lines if line.startswith(WORK)]
    assert "boom-reason" in line
    assert "aws: 1 due, held (gate closed: exit 3)" in h.lines
    assert list_calls(h).count("work") == 1
    assert [title for title, _ in h.fake.delivered] == [HOME]
    assert [launch.title for launch in h.fake.launch_log] == [HOME]
    state = h.sent_state()
    assert {key: value for key, value in state.items() if key.startswith("aws:")} == kept
    assert sorted(key for key in state if not key.startswith("aws:")) == ["home:c1", "home:c1@sent", "home:c1@session"]


def test_a_held_re_send_goes_into_the_session_a_sibling_source_opened_once_its_gate_opens(h):
    h.follow_extra["followup_resend_when_closed"] = True
    h.add_source("aws", [item("1")], profile="work", gate="aws-gate")
    h.fake.shell["aws-gate"] = (3, "", "")
    h.add_source("tasks", [item("t1")], profile="work")
    kept = {**stamped("1"), "aws:1@sent": [days_ago(1)], "aws:1@session": ["s-gone"]}
    h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    assert "aws: 1 due, held (gate closed: exit 3)" in h.lines
    assert [launch.title for launch in h.fake.launch_log] == [WORK]
    h.fake.shell["aws-gate"] = (0, "", "")
    assert h.run_followups() == 0, h.out
    assert [launch.title for launch in h.fake.launch_log] == [WORK]
    assert len(h.texts(WORK)) == 2
    resent = h.texts(WORK)[1]
    _, body = fenced(sections(resent)["1"])
    assert f"re-sent: {CLOSED}" in body
    assert "t1" not in sections(resent)


def test_a_sent_item_whose_recorded_session_is_the_live_one_is_not_re_sent_inside_the_window(h):
    h.follow_extra["followup_resend_when_closed"] = True
    h.fake.sessions["live"] = live((WORK, "work"))
    h.add_source("aws", [item("1")])
    kept = {**stamped("1"), "aws:1@sent": [days_ago(1)], "aws:1@session": ["s-work"]}
    h.write_followups(kept)
    assert h.run_followups() == 0, h.out
    assert "aws: nothing new" in h.lines
    assert h.fake.delivered == []
    assert h.sent_state() == kept


@pytest.mark.parametrize(
    ("how", "recorded"),
    [("send", ["s-work"]), ("launch", ["new-followups-work"]), ("launch-unfound", None)],
)
def test_a_delivery_records_the_session_it_went_into_next_to_its_sent_time(h, how, recorded):
    h.follow_extra["followup_resend_when_closed"] = True
    h.add_source("aws", [item("1")])
    if how == "send":
        h.fake.sessions["live"] = live((WORK, "work"))
    if how == "launch-unfound":
        h.fake.list_result = (0, "[]", "")
    assert h.run_followups() == 0, h.out
    state = h.sent_state()
    assert len(h.fake.delivered) == 1
    assert state.get("aws:1@session") == recorded
    assert "aws:1@sent" in state


@pytest.mark.parametrize("others", [False, True], ids=["alone", "beside a running profile"])
def test_a_source_on_a_paused_profile_runs_nothing_says_paused_and_keeps_its_deliveries(h, others):
    h.paused_profiles = ["work"]
    h.add_source("aws", [item("old"), item("new")], profile="work", gate="aws-gate")
    if others:
        h.add_source("home", [item("c1")], profile="home")
    kept = {**stamped("old"), "aws:old@sent": [days_ago(10)]}
    h.write_followups(kept)
    before = h.followups_file.read_text()

    assert h.run_followups() == 0, h.out

    assert [call[0] for call in h.fake.shell_calls] == (["home-source"] if others else [])
    assert "aws: paused" in h.lines
    assert [title for title, _ in h.fake.delivered] == ([HOME] if others else [])
    if others:
        assert {key: value for key, value in h.sent_state().items() if key.startswith("aws:")} == kept
    else:
        assert h.followups_file.read_text() == before
