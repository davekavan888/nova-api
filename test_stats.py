import pytest
from stats import (wilson_interval, hit_rate_summary, baseline_comparison,
                   breakeven_hit_rate, expected_value_per_trade, expected_value_range,
                   calibration_check, bucket_report)


def test_wilson_known_values():
    lo, hi = wilson_interval(51, 100)
    assert lo == pytest.approx(0.4135, abs=0.005)
    assert hi == pytest.approx(0.6058, abs=0.005)


def test_wilson_empty_and_extremes():
    assert wilson_interval(0, 0) == (0.0, 1.0)
    lo, hi = wilson_interval(10, 10)
    assert hi == pytest.approx(1.0) and lo < 1.0


def test_range_narrows_with_more_rows():
    a = wilson_interval(510, 1000)
    b = wilson_interval(51, 100)
    assert (a[1] - a[0]) < (b[1] - b[0])


def test_verdicts():
    assert hit_rate_summary(10, 20)["verdict"] == "too_few"
    assert hit_rate_summary(51, 100)["verdict"] == "inconclusive"
    assert hit_rate_summary(70, 100)["verdict"] == "above"
    assert hit_rate_summary(30, 100)["verdict"] == "below"


def test_baselines():
    rows = [("CALL", "UP"), ("PUT", "UP"), ("CALL", "UP"), ("PUT", "DOWN"), ("CALL", None)]
    out = baseline_comparison(rows)
    assert out["rule"]["n"] == 4          # unresolved row skipped
    assert out["rule"]["hits"] == 3
    assert out["always_call"]["hits"] == 3
    assert out["always_put"]["hits"] == 1
    assert out["repeat_last"]["n"] == 3


def test_breakeven():
    assert breakeven_hit_rate(1.0) == pytest.approx(0.5)
    assert breakeven_hit_rate(2.0) == pytest.approx(1 / 3)
    assert breakeven_hit_rate(1.0, 0.1) > 0.5     # costs raise the bar


def test_expected_value_matches_hand_calc():
    # Rule A: 55% wins of 1000, 45% losses of 2250
    assert expected_value_per_trade(0.55, 1000 / 2250, 2250) == pytest.approx(-462.5)
    # Rule B: 40% wins of 4500, 60% losses of 2250
    assert expected_value_per_trade(0.40, 2.0, 2250) == pytest.approx(450.0)


def test_costs_hurt():
    assert expected_value_per_trade(0.5, 1.0, 2250, 100) < expected_value_per_trade(0.5, 1.0, 2250, 0)


def test_ev_range_orders():
    r = expected_value_range(51, 100, 1.0)
    assert r["low"] < r["point"] < r["high"]


def test_calibration():
    assert calibration_check(0.8, [True] * 60 + [False] * 40)["verdict"] == "too_narrow"
    assert calibration_check(0.8, [True] * 80 + [False] * 20)["verdict"] == "consistent"
    assert calibration_check(0.8, [True] * 10)["verdict"] == "too_few"
    assert calibration_check(0.5, [True] * 95 + [False] * 5)["verdict"] == "too_wide"


def test_small_buckets_hidden_and_warning():
    rows = [("am", True)] * 120 + [("pm", False)] * 130 + [("noon", True)] * 10
    out = bucket_report(rows, key=lambda r: r[0], success=lambda r: r[1])
    by = {b["bucket"]: b for b in out["buckets"]}
    assert by["noon"]["hidden"] is True
    assert by["am"]["hidden"] is False and by["pm"]["hidden"] is False
    assert out["warning"]
