# Copyright (c) 2022-2026 MKM Research Labs.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Lineage of gauge_calibration — an optional step that rewrites gauge.json in place.

It runs only for catchments with a calibration file, so a catchment without one
must see exactly the chain it had before, and a calibrated one must have its
consumers checked against the calibrated file.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.commands.port.stages import portfolios

from lineage.manifest import load_manifest, pre_hash_inputs, record_step, repair_manifest
from lineage.query import get_file_lineage
from lineage.validation import (
    _find_producer,
    check_inputs_fresh,
    check_step_prerequisites,
    resolve_prerequisites,
    validate_full_chain,
)


def _steps(calibrated, consumed):
    steps = {
        "gauges": {"outputs": {"gauge.json": {"hash": "a" * 16}}},
        "synthetic_gauges": {"inputs": {"gauge.json": {"hash": "a" * 16}},
                             "outputs": {"gauge.json": {"hash": "b" * 16}}},
        "properties": {"inputs": {"gauge.json": {"hash": consumed}}, "outputs": {}},
    }
    if calibrated:
        steps["gauge_calibration"] = {"inputs": {"gauge.json": {"hash": "b" * 16}},
                                      "outputs": {"gauge.json": {"hash": "c" * 16}}}
    return {"runs": {}, "steps": steps}


class TestTopology:
    def test_counts_as_the_producer_only_once_recorded(self):
        assert _find_producer("properties", "gauge.json") == "synthetic_gauges"
        for step in ("properties", "gaugehd", "stressm", "hazard"):
            assert _find_producer(step, "gauge.json", {"gauge_calibration"}) == "gauge_calibration"

    @pytest.mark.parametrize("calibrated, consumed, fresh", [
        (False, "b" * 16, True),     # uncalibrated catchment: unchanged
        (True, "c" * 16, True),      # calibrated, consumer read the calibrated file
        (True, "b" * 16, False),     # calibrated after the consumer ran
    ])
    def test_consumers_are_checked_against_the_last_writer(self, calibrated, consumed, fresh):
        with patch("lineage.validation.load_manifest", return_value=_steps(calibrated, consumed)):
            assert check_inputs_fresh("properties")[0] is fresh

    def test_an_uncalibrated_catchment_is_not_missing_a_step(self):
        with patch("lineage.validation.load_manifest", return_value=_steps(False, "b" * 16)):
            assert check_step_prerequisites("properties") == (True, [])
            assert "gauge_calibration" not in validate_full_chain()["missing_steps"]

    @pytest.mark.parametrize("calibrated, producer", [
        (False, "synthetic_gauges"), (True, "gauge_calibration")])
    def test_query_names_the_step_that_wrote_the_file(self, calibrated, producer):
        with patch("lineage.query.load_manifest", return_value=_steps(calibrated, "x")):
            assert get_file_lineage("gauge.json")["produced_by"] == producer

    def test_repair_does_not_invent_a_calibration(self, tmp_path):
        (tmp_path / "gauge.json").write_text("{}")
        assert "gauge_calibration" not in repair_manifest(tmp_path)["repaired"]


    def test_prerequisites_skip_it_until_it_has_been_applied(self):
        manifest = _steps(False, "b" * 16)
        with patch("lineage.validation.load_manifest", return_value=manifest):
            assert resolve_prerequisites(["properties"]) == []


class TestStage:
    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
        """Run the stage on a file; the 'calibration' writes *level* into it."""
        import database
        import lineage.manifest._core as core
        from port.src.gauge import calibration
        path = tmp_path / "gauge.json"
        path.write_text("uncalibrated")
        monkeypatch.setattr(core, "manifest_path", lambda data_dir=None: tmp_path / "lineage.json")
        monkeypatch.setattr(database, "get_gauge_portfolio", lambda c: {"flood_gauges": []})
        monkeypatch.setattr(calibration, "load_gauge_calibration", lambda c: {"gauges": {}})
        monkeypatch.setattr(calibration, "apply_gauge_calibration", lambda doc, cal: 1)
        record_step("synthetic_gauges", "g", {}, {"gauge.json": path}, {}, 0.0)
        ctx = SimpleNamespace(
            args=SimpleNamespace(), run_all=True, catchment="thames", input_dir=tmp_path,
            hash_inputs=pre_hash_inputs, record=lambda **kw: record_step(**kw))

        def _run(level):
            monkeypatch.setattr(database, "save_gauges", lambda c, doc: path.write_text(level))
            portfolios.run_gauge_calibration(ctx)
            return load_manifest()["steps"]
        return _run

    def test_records_the_input_it_read_not_the_file_it_wrote(self, run):
        steps = run("v1")
        entry = steps["gauge_calibration"]
        assert entry["inputs"]["gauge.json"]["hash"] == steps["synthetic_gauges"]["outputs"]["gauge.json"]["hash"]
        assert entry["outputs"]["gauge.json"]["hash"] != entry["inputs"]["gauge.json"]["hash"]

    @pytest.mark.parametrize("second", ["v1", "v2"])
    def test_reapplying_does_not_make_the_step_stale(self, run, second):
        first = run("v1")["gauge_calibration"]
        again = run(second)
        assert again["gauge_calibration"]["inputs"] == first["inputs"]
        with patch("lineage.validation.load_manifest", return_value={"steps": again}):
            assert check_inputs_fresh("gauge_calibration") == (True, [])

    def test_without_lineage_there_is_nothing_to_hash(self):
        assert portfolios._calibration_input_hashes(None) is None
