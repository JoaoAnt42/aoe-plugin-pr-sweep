import json
import os
from datetime import UTC, datetime
from unittest import mock

import pytest

from pr_sweep.errors import Failed
from pr_sweep.models import Item, Pr
from pr_sweep.routing import load_state, prune_state, route, save_state

URL = "https://github.com/acme/widgets/pull/1"
OTHER = "https://github.com/acme/widgets/pull/2"
HEAD = "ab" * 20

PR_SWEEP_STATE = {
    URL: ["t1", "c-1", "ci:" + HEAD],
    "review:" + URL: ["rv-1"],
    "review-wait:" + URL: ["rv-wait"],
    "ready:me-dev": [URL],
    "lines:me-dev": ["queued line"],
}


def approved_pr():
    return Pr(
        url=URL,
        number=1,
        decision="APPROVED",
        sha=HEAD,
        branch="feat/rename",
        committed=datetime(2026, 12, 1, tzinfo=UTC),
        threads=[],
        notes=[],
        rollup="SUCCESS",
        title="Rename widget",
        mergeable="MERGEABLE",
    )


def test_a_pr_sweep_state_file_loads_as_it_is(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps(PR_SWEEP_STATE, indent=2) + "\n")
    assert load_state(tmp_path) == PR_SWEEP_STATE


def test_ids_pr_sweep_already_sent_are_not_sent_again(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps(PR_SWEEP_STATE))
    sent = load_state(tmp_path).get(URL, [])
    items = [Item("t1", "thread"), Item("c-1", "comment"), Item("ci:" + HEAD, "checks failure")]
    assert route(approved_pr(), items, sent, [], False, 3)[0] == "ready"


@pytest.mark.parametrize("text", ["{not json", "[]", "null", '"text"', '{"u": "x"}', '{"u": [1]}'])
def test_a_state_file_that_is_not_a_map_of_string_lists_fails_and_is_left_alone(tmp_path, text):
    path = tmp_path / "state.json"
    path.write_text(text)
    with pytest.raises(Failed, match=r"state\.json"):
        load_state(tmp_path)
    assert path.read_text() == text


def test_a_state_file_of_the_wrong_shape_says_it_must_map_keys_to_lists_of_ids(tmp_path):
    (tmp_path / "state.json").write_text('{"u": "x"}')
    with pytest.raises(Failed, match=r"state\.json must map keys to lists of ids"):
        load_state(tmp_path)


def test_save_writes_a_temp_file_and_replaces_the_state_file_in_one_step(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"old": ["x"]}')
    seen = {}
    real_replace = os.replace

    def spy(src, dst):
        seen["old"] = path.read_text()
        seen["tmp"] = json.loads(open(src).read())  # noqa: PTH123, SIM115
        seen["dst"] = os.fspath(dst)
        real_replace(src, dst)

    with mock.patch("os.replace", side_effect=spy):
        save_state(tmp_path, PR_SWEEP_STATE)
    assert seen == {"old": '{"old": ["x"]}', "tmp": PR_SWEEP_STATE, "dst": str(path)}
    assert json.loads(path.read_text()) == PR_SWEEP_STATE
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_a_missing_state_file_loads_empty_and_a_saved_state_loads_back_the_same(tmp_path):
    assert load_state(tmp_path) == {}
    save_state(tmp_path, PR_SWEEP_STATE)
    assert load_state(tmp_path) == PR_SWEEP_STATE


def test_prune_drops_closed_pr_keys_and_unknown_profile_keys():
    state = {
        URL: ["t1"],
        OTHER: ["t2"],
        "review:" + URL: ["rv-1"],
        "review:" + OTHER: ["rv-2"],
        "review-wait:" + URL: ["w-1"],
        "review-wait:" + OTHER: ["w-2"],
    }
    assert prune_state(state, {URL}) == {
        URL: ["t1"],
        "review:" + URL: ["rv-1"],
        "review-wait:" + URL: ["w-1"],
    }


def test_a_named_state_file_loads_and_saves_apart_from_the_pr_sweep_state(tmp_path):
    followups = {"aws:1": ["Now\u0000check the error rate"]}
    save_state(tmp_path, PR_SWEEP_STATE)
    assert load_state(tmp_path, "followups.json") == {}
    save_state(tmp_path, followups, "followups.json")
    assert load_state(tmp_path, "followups.json") == followups
    assert load_state(tmp_path) == PR_SWEEP_STATE
    assert sorted(p.name for p in tmp_path.iterdir()) == ["followups.json", "state.json"]


@pytest.mark.parametrize("text", ["{not json", "[]", '{"aws:1": [1]}'])
def test_a_named_state_file_that_is_not_a_map_of_string_lists_fails_naming_that_file(tmp_path, text):
    path = tmp_path / "followups.json"
    path.write_text(text)
    with pytest.raises(Failed, match=r"followups\.json"):
        load_state(tmp_path, "followups.json")
    assert path.read_text() == text
