"""Scanner end to end against a fake data source: alerts, paper book, restart safety, holidays, cap skips."""
import json
from datetime import datetime

import pytest

import alerts.scanner as S

NY = S.NY


class FakeSrc:
    name = "IB"

    def __init__(self, hist, px, closed=False):
        self.h, self.px, self.closed = hist, px, closed

    def session_close(self, sym, today):
        return None if self.closed else datetime(today.year, today.month, today.day, 16, 0, tzinfo=NY)

    def daily_closes(self, sym, today):
        return list(self.h[sym])

    def prices(self, syms):
        return {s: self.px[s] for s in syms if s in self.px}

    def connected(self):
        return False

    def disconnect(self):
        pass


CFG = {"alerts_only": True, "ib": {"host": "x", "port": 1, "client_id": 1},
       "schedule": {"decide_minutes_before_close": 5, "preview_minutes_before_decide": 5},
       "rules": {"buy_usd": 3000, "cap_usd": 6000, "max_buys": 3, "max_days": 5}, "sanity_max_move": 0.25,
       "universe": {"mode": "fixed", "symbols": ["AAA", "BBB", "CCC"]}, "files": {}}

UP = [100 + i * 0.5 for i in range(300)]          # steady riser
DIP = UP[:-3] + [UP[-3] * 0.97, UP[-3] * 0.94, UP[-3] * 0.91]


def make(tmp_path, monkeypatch, src, day="2026-11-24"):
    cfg = json.loads(json.dumps(CFG)); cfg["files"]["state_dir"] = str(tmp_path)
    sent = []
    monkeypatch.setattr(S, "now", lambda: datetime.fromisoformat(day + "T15:56:00").replace(tzinfo=NY))
    sc = S.Scanner(cfg, dry_run=True)
    sc.send = sent.append
    monkeypatch.setattr(sc, "connect", lambda give_up: setattr(sc, "src", src))
    monkeypatch.setattr(S, "YahooData", lambda: src)
    return sc, sent


def test_buy_skip_and_no_repeat(tmp_path, monkeypatch):
    src = FakeSrc({"AAA": DIP, "BBB": DIP, "CCC": DIP}, {"AAA": DIP[-1] * 0.97, "BBB": DIP[-1] * 0.96,
                                                        "CCC": DIP[-1] * 0.98})
    sc, sent = make(tmp_path, monkeypatch, src)
    sc.run(immediate=True)
    text = "\n".join(sent)
    assert sum(m.startswith("BUY ") for m in sent) == 2 and "SKIPPED BUY CCC" in text          # cap 6000 = 2 buys, lowest RSI first
    assert set(sc.state["positions"]) == {"AAA", "BBB"}
    sc2, sent2 = make(tmp_path, monkeypatch, src)                       # restart same day: nothing resent
    sc2.run(immediate=True)
    assert not sent2 and sc2.state["positions"].keys() == {"AAA", "BBB"}


def test_sell_next_up_day(tmp_path, monkeypatch):
    src = FakeSrc({"AAA": DIP, "BBB": UP, "CCC": UP}, {"AAA": DIP[-1] * 0.97, "BBB": UP[-1] + 1, "CCC": UP[-1] + 1})
    sc, _ = make(tmp_path, monkeypatch, src)
    sc.run(immediate=True)
    buy = sc.state["positions"]["AAA"]["buys"][0]["px"]
    src2 = FakeSrc({"AAA": DIP + [buy], "BBB": UP, "CCC": UP}, {"AAA": buy * 1.02, "BBB": UP[-1], "CCC": UP[-1]})
    sc2, sent = make(tmp_path, monkeypatch, src2, day="2026-11-25")
    sc2.run(immediate=True)
    msg = next(m for m in sent if m.startswith("SELL AAA"))
    assert "+2.00%" in msg and "up day" in msg and not sc2.state["positions"]
    assert sc2.state["trades"][0]["pnl"] == pytest.approx(60, abs=0.01)


def test_resend_after_crash_and_holiday(tmp_path, monkeypatch):
    src = FakeSrc({"AAA": DIP, "BBB": UP, "CCC": UP}, {"AAA": DIP[-1] * 0.97, "BBB": UP[-1], "CCC": UP[-1]})
    sc, _ = make(tmp_path, monkeypatch, src)
    monkeypatch.setattr(sc, "announce", lambda *a: (_ for _ in ()).throw(RuntimeError("telegram died")))
    with pytest.raises(RuntimeError):
        sc.run(immediate=True)
    sc2, sent = make(tmp_path, monkeypatch, src)
    sc2.run(immediate=True)
    assert any("resending" in m for m in sent) and any(m.startswith("BUY AAA") for m in sent)
    sc3, sent3 = make(tmp_path, monkeypatch, FakeSrc({}, {}, closed=True), day="2026-11-26")
    sc3.run(immediate=True)
    assert not sent3 and "2026-11-26" not in sc3.state["decisions"]


def test_ibs_filter_and_rsi50_exit():
    from alerts import rules
    cfg = {"buy_usd": 3000, "cap_usd": 30000, "max_buys": 3, "max_days": 7,
           "ibs_max": 0.25, "exit_mode": "rsi2_gt_50", "exit_rsi": 50, "min_breadth": 1}
    p_dip = DIP[-1] * 0.97
    # AAA closes near bottom of day range (IBS = 0.10 < 0.25) -> BUY
    # BBB closes near top of day range (IBS = 0.80 >= 0.25) -> filtered out
    hl = {"AAA": (p_dip + 9.0, p_dip - 1.0), "BBB": (p_dip + 2.0, p_dip - 8.0)}
    state = {}
    ev = rules.step(state, "2026-11-24", {"AAA": p_dip, "BBB": p_dip}, {"AAA": DIP, "BBB": DIP}, ["AAA", "BBB"], cfg, day_hl=hl)
    assert [e["sym"] for e in ev if e["type"] == "buy"] == ["AAA"]
    assert ev[0]["ibs"] == pytest.approx(0.10, abs=0.01)
    assert ev[0]["breadth"] == (2, 2)
    # Next day tiny bounce (+0.1%): up day, but RSI(2) is still <= 50 -> must HOLD under rsi2_gt_50!
    ev2 = rules.step(state, "2026-11-25", {"AAA": p_dip * 1.001}, {"AAA": DIP + [p_dip]}, ["AAA"], cfg)
    assert not any(e["type"] == "sell" for e in ev2) and "AAA" in state["positions"]
    # Strong bounce (+5%) -> RSI(2) > 50 -> SELL!
    ev3 = rules.step(state, "2026-11-26", {"AAA": p_dip * 1.05}, {"AAA": DIP + [p_dip, p_dip * 1.001]}, ["AAA"], cfg)
    assert any(e["type"] == "sell" and "RSI(2)" in e["why"] for e in ev3) and "AAA" not in state["positions"]


def test_min_breadth_blocks_solo_dip_and_preview():
    from alerts import rules
    cfg = {"buy_usd": 3000, "cap_usd": 30000, "max_buys": 3, "max_days": 7,
           "ibs_max": 0.25, "exit_mode": "rsi2_gt_50", "exit_rsi": 50, "min_breadth": 3}
    p_dip = DIP[-1] * 0.97
    hl = {s: (p_dip + 9.0, p_dip - 1.0) for s in ("AAA", "BBB", "CCC")}
    # Only 2/3 oversold -> blocked by min_breadth=3 in both preview and step
    px2 = {"AAA": p_dip, "BBB": p_dip, "CCC": UP[-1] + 1.0}
    h2 = {"AAA": DIP, "BBB": DIP, "CCC": UP}
    prev = rules.preview({}, px2, h2, ["AAA", "BBB", "CCC"], cfg, day_hl=hl)
    assert any("skip (breadth 2/3 < 3)" in ln for ln in prev) and not any("BUY at 3:55" in ln for ln in prev)
    state = {}
    ev = rules.step(state, "2026-11-24", px2, h2, ["AAA", "BBB", "CCC"], cfg, day_hl=hl)
    assert not ev and not state.get("positions")
    # All 3/3 oversold -> allowed
    px3 = {"AAA": p_dip, "BBB": p_dip, "CCC": p_dip}
    h3 = {"AAA": DIP, "BBB": DIP, "CCC": DIP}
    prev3 = rules.preview({}, px3, h3, ["AAA", "BBB", "CCC"], cfg, day_hl=hl)
    assert sum("BUY at 3:55" in ln for ln in prev3) == 3
    ev3 = rules.step(state, "2026-11-24", px3, h3, ["AAA", "BBB", "CCC"], cfg, day_hl=hl)
    assert sum(e["type"] == "buy" for e in ev3) == 3


def test_bear_cap_blocks_adds_below_qqq_sma200():
    """Bear shield: when QQQ < SMA(200), 1st buy still fires but 2nd/3rd adds are capped in both step() and preview()."""
    from alerts import rules

    cfg = {
        "buy_usd": 3000, "cap_usd": 30000, "max_buys": 3, "max_days": 7,
        "ibs_max": 0.25, "exit_mode": "rsi2_gt_50", "exit_rsi": 50, "min_breadth": 1,
        "bear_regime_symbol": "QQQ", "bear_sma_days": 200, "bear_max_buys": 1,
    }
    qqq_hist = [500.0] * 210
    p_dip = DIP[-1] - 5.0
    hl = {"AAA": (p_dip + 9.0, p_dip - 1.0)}
    # 1. Bear market (QQQ = 480 < SMA200 ~500): 1st buy allowed with max=1 & bear_mode=True
    state = {}
    ev1 = rules.step(state, "2026-12-18", {"AAA": p_dip, "QQQ": 480.0}, {"AAA": DIP, "QQQ": qqq_hist}, ["AAA"], cfg, day_hl=hl)
    assert len(ev1) == 1 and ev1[0]["type"] == "buy" and ev1[0]["max"] == 1 and ev1[0]["bear_mode"] is True

    # 2. Next day drops > 1 ATR further in bear market -> add is SKIPPED (bear shield) and preview says no adds
    p_add = p_dip - 10.0
    hist2 = {"AAA": DIP + [p_dip], "QQQ": qqq_hist + [480.0]}
    prev_bear = rules.preview(state, {"AAA": p_add, "QQQ": 475.0}, hist2, ["AAA"], cfg)
    assert any("bear shield: no adds" in ln for ln in prev_bear) and not any("add #2" in ln for ln in prev_bear)
    ev2 = rules.step(state, "2026-12-21", {"AAA": p_add, "QQQ": 475.0}, hist2, ["AAA"], cfg)
    assert len(state["positions"]["AAA"]["buys"]) == 1
    assert any(e["type"] == "skip" and "bear shield" in e["why"] for e in ev2)

    # 3. Bull market (QQQ = 520 > SMA200 ~500): same drop triggers add #2 normally
    prev_bull = rules.preview(state, {"AAA": p_add, "QQQ": 520.0}, hist2, ["AAA"], cfg)
    assert any("add #2" in ln for ln in prev_bull)
    ev3 = rules.step(state, "2026-12-22", {"AAA": p_add, "QQQ": 520.0}, hist2, ["AAA"], cfg)
    assert any(e["type"] == "add" and e["n"] == 2 and e["bear_mode"] is False for e in ev3)
    assert len(state["positions"]["AAA"]["buys"]) == 2


def test_cross_stock_leaps_summary_ranks_best_pick(monkeypatch):
    """Verify cross-stock TFSA LEAPS summary picks #1 Best and #2 Runner-Up with leverage & +3% bounce."""
    from alerts import leaps_scanner as ls

    c1 = ls.LeapsCandidate(
        symbol="NVDA", expiry="2028-01-21", days_to_expiry=399, strike=100.0, contracts=1,
        bid=54.45, ask=54.85, mid=54.65, total_cost_usd=5465.0, delta=0.82,
        implied_vol_pct=60.4, realized_vol_30d_pct=110.7, intrinsic_usd=41.22, extrinsic_usd=13.43,
        annual_rent_pct=8.7, breakeven_px=154.65, breakeven_pct=9.5, spread_pct=0.7,
        open_interest=7189, is_active_swing_alert=True, spot=141.22, off_52w_high_pct=-41.9,
        rsi2=4.2, score=22.0, effective_leverage=2.12, est_3pct_bounce_usd=347.0,
    )
    c2 = ls.LeapsCandidate(
        symbol="GOOG", expiry="2028-01-21", days_to_expiry=399, strike=300.0, contracts=1,
        bid=40.00, ask=40.85, mid=40.42, total_cost_usd=4042.0, delta=0.56,
        implied_vol_pct=42.5, realized_vol_30d_pct=40.1, intrinsic_usd=0.0, extrinsic_usd=40.42,
        annual_rent_pct=13.3, breakeven_px=340.42, breakeven_pct=22.2, spread_pct=2.1,
        open_interest=9306, is_active_swing_alert=True, spot=278.61, off_52w_high_pct=-31.0,
        rsi2=5.1, score=-3.0, effective_leverage=3.86, est_3pct_bounce_usd=468.0,
    )
    monkeypatch.setattr(ls, "scan_leaps", lambda *a, **kw: ({}, [c1, c2]))
    msg = ls.best_cross_stock_leaps_summary(["GOOG", "NVDA"], budget_usd=5000.0, top_n=2)
    assert msg is not None
    assert "#1 BEST PICK: NVDA 2028-01-21" in msg
    assert "#2 RUNNER-UP: GOOG 2028-01-21" in msg
    assert "Est +3% Bounce ~+$347" in msg


