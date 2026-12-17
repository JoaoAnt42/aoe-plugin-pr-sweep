import tomllib
from pathlib import Path

import pytest

from pr_sweep import config, worker

MANIFEST = tomllib.loads((Path(__file__).resolve().parent.parent / "aoe-plugin.toml").read_text())
SETTINGS = {setting["key"]: setting for setting in MANIFEST["settings"]}


def test_the_worker_reads_every_setting_the_manifest_declares():
    assert sorted(worker.SETTING_KEYS) == sorted(SETTINGS)


@pytest.mark.parametrize("key", [key for key in SETTINGS if key != "repos"])
def test_each_manifest_default_matches_the_config_default(key):
    assert SETTINGS[key]["default"] == getattr(config.Config(), key)


def test_dry_run_is_on_by_default_in_the_manifest():
    assert SETTINGS["dry_run"]["default"] is True


def test_the_frequency_bounds_match_the_manifest():
    assert (SETTINGS["frequency_minutes"]["min"], SETTINGS["frequency_minutes"]["max"]) == config.FREQUENCY_BOUNDS


def test_the_merge_command_setting_says_url_is_replaced():
    merge = next(field for field in SETTINGS["repos"]["fields"] if field["key"] == "merge_command")
    assert "{url}" in merge["description"]
