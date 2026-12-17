import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("loadtest_histograms", Path(__file__).parents[1] / "loadtest.py")
loadtest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loadtest)


def snapshot(counts):
    return {name + "_bucket": [({"le": edge, **labels}, count) for edge, count in zip(["1", "10", "+Inf"], counts)]
            for name, labels in [
                ("sandstorm_store_lock_wait_seconds", {}),
                ("sandstorm_store_lock_held_seconds", {}),
                ("sandstorm_http_request_duration_seconds", {"method": "POST", "route": "/v1/sandboxes"}),
            ]}


def test_earlier_fast_requests_do_not_hide_slow_requests_in_this_run():
    before = snapshot([90, 100, 100])
    after = snapshot([90, 110, 110])
    report = loadtest.control_plane_delta(before, after, after)
    assert report["store_lock_wait_p50"] == pytest.approx(5.5)
    for key in ["store_lock_wait_p99", "store_lock_held_p99", "create_route_p99"]:
        assert report[key] == pytest.approx(9.91)


@pytest.mark.parametrize("before", [{}, snapshot([110, 120, 120])])
def test_missing_baseline_or_counter_reset_has_no_window_quantile(before):
    after = snapshot([90, 110, 110])
    report = loadtest.control_plane_delta(before, after, after)
    assert report["store_lock_wait_p50"] is None
    assert report["create_route_p99"] is None


def test_a_new_route_series_starts_at_zero():
    before = snapshot([0, 0, 0])
    del before["sandstorm_http_request_duration_seconds_bucket"]
    after = snapshot([0, 10, 10])
    report = loadtest.control_plane_delta(before, after, after)
    assert report["create_route_p99"] == pytest.approx(9.91)
