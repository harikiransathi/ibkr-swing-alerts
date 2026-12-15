"""Offline unit tests for the Read-Only TFSA LEAPS Scanner."""
from __future__ import annotations

import numpy as np

from alerts.leaps_scanner import (
    LeapsCandidate,
    best_per_symbol,
    bs_delta,
    format_report,
    score_leaps_candidate,
    wilder_rsi2,
)


def test_bs_delta_monotonic_and_bounds():
    d_itm = bs_delta(spot=260.0, strike=220.0, years=1.0, rate=0.04, sigma=0.40)
    d_atm = bs_delta(spot=260.0, strike=260.0, years=1.0, rate=0.04, sigma=0.40)
    d_otm = bs_delta(spot=260.0, strike=300.0, years=1.0, rate=0.04, sigma=0.40)
    assert 0.70 < d_itm < 0.90
    assert 0.50 < d_atm < 0.70
    assert 0.30 < d_otm < 0.55
    assert d_itm > d_atm > d_otm


def test_wilder_rsi2_oversold_and_overbought():
    down = np.array([100.0, 99.0, 97.0, 94.0, 90.0, 85.0, 80.0])
    up = np.array([80.0, 82.0, 85.0, 89.0, 94.0, 98.0, 103.0])
    assert wilder_rsi2(down) < 5.0
    assert wilder_rsi2(up) > 95.0


def test_score_prefers_high_delta_low_rent_tight_spread_and_swing_alert():
    strong = score_leaps_candidate(
        delta=0.78, annual_rent_pct=9.5, spread_pct=1.5, days_to_expiry=400,
        implied_vol_pct=42.0, realized_vol_30d_pct=45.0, is_active_swing_alert=True, off_52w_high_pct=-20.0,
    )
    weak = score_leaps_candidate(
        delta=0.55, annual_rent_pct=16.0, spread_pct=5.5, days_to_expiry=190,
        implied_vol_pct=55.0, realized_vol_30d_pct=30.0, is_active_swing_alert=False, off_52w_high_pct=-3.0,
    )
    assert strong > weak


def test_best_per_symbol_and_format_report():
    c1 = LeapsCandidate("AAPL", "2028-01-21", 403, 340.0, 1, 43.3, 44.3, 43.8, 4380.0, 0.60, 34.2, 25.7, 0.0, 43.8, 11.9, 383.8, 15.4, 2.3, 4379, True, 332.7, -7.8, 3.7, 10.5)
    c2 = LeapsCandidate("AAPL", "2027-09-17", 277, 345.0, 1, 35.0, 36.0, 35.5, 3550.0, 0.56, 35.0, 25.7, 0.0, 35.5, 14.0, 380.5, 14.4, 2.8, 900, True, 332.7, -7.8, 3.7, 4.2)
    c3 = LeapsCandidate("NVDA", "2028-01-21", 403, 90.0, 1, 47.0, 48.0, 47.5, 4750.0, 0.81, 63.5, 106.7, 33.6, 13.9, 10.3, 137.5, 11.4, 1.5, 1642, False, 123.6, -49.1, 17.9, 20.1)
    ranked = sorted([c1, c2, c3], key=lambda x: x.score, reverse=True)
    per = best_per_symbol(ranked)
    assert [x.symbol for x in per] == ["NVDA", "AAPL"]
    assert per[1].strike == 340.0

    txt = format_report(
        {"AAPL": {"spot": 332.7, "off_52w_high_pct": -7.8, "vs_200sma_pct": 7.7, "rsi2": 3.7, "realized_vol_30d_pct": 25.7, "is_active_swing_alert": True}},
        ranked,
        budget_usd=5000.0,
    )
    assert "TFSA LEAPS SCANNER" in txt and "NVDA" in txt and "AAPL" in txt
