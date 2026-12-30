"""The output label identifies inert data for a trusted observer."""
import json

import pytest
from test_failure_paths import data, decode

from scrutare.engine.regression import _example_input


@pytest.mark.parametrize("label", ["result", "http.status", "response body", "résultat"])
def test_observation_labels_reach_the_observer_verbatim(tmp_path, label):
    row = data()
    given = {"values": [], "options": {"normalize": False}}
    row["evidence"].update(trigger=json.dumps({"given": given, "observe": label}),
                           preconditions=["empty cache"])
    source = decode(tmp_path, row)
    assert _example_input(source) == {
        "file": "a.py", "given": given, "observe": label, "preconditions": ["empty cache"]}


@pytest.mark.parametrize("label", [False, None, {}, "", " ", "a\nb", "a\0b", "a" * 65])
def test_invalid_observation_labels_cannot_start_an_example(tmp_path, label):
    row = data()
    row["evidence"]["trigger"] = json.dumps({"given": {}, "observe": label})
    assert _example_input(decode(tmp_path, row)) is None
