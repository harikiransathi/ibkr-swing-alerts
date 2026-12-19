"""Read-Only TFSA LEAPS Scanner & Objective Comparator.

Scans live 2027-2028 option chains (>= 180 days to expiration) across active Swing Alert
oversold leaders plus mega-cap Nasdaq names, filters for liquid contracts fitting a target
USD budget, and ranks them objectively by Delta, Annualized Time-Value Rent, Bid/Ask Spread,
Implied vs Realized Volatility, and Swing-Alert oversold status.

Strictly read-only: contains zero broker order code.

Usage:
  python -m alerts.leaps_scanner --budget 5000
  python -m alerts.leaps_scanner --budget 5000 --symbols GOOG AAPL MSFT NVDA
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

DEFAULT_TICKERS = ("GOOG", "AAPL", "MSFT", "COST", "AMZN", "META", "NVDA", "QQQ")
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class LeapsCandidate:
    symbol: str
    expiry: str
    days_to_expiry: int
    strike: float
    contracts: int
    bid: float
    ask: float
    mid: float
    total_cost_usd: float
    delta: float
    implied_vol_pct: float
    realized_vol_30d_pct: float
    intrinsic_usd: float
    extrinsic_usd: float
    annual_rent_pct: float
    breakeven_px: float
    breakeven_pct: float
    spread_pct: float
    open_interest: int
    is_active_swing_alert: bool
    spot: float
    off_52w_high_pct: float
    rsi2: float
    score: float
    effective_leverage: float = 0.0
    est_3pct_bounce_usd: float = 0.0


def bs_delta(spot: float, strike: float, years: float, rate: float, sigma: float) -> float:
    """Black-Scholes Call Delta."""
    if years <= 0.0 or sigma <= 0.0 or spot <= 0.0 or strike <= 0.0:
        return 1.0 if spot > strike else 0.0
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * years) / (sigma * math.sqrt(years))
    return 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))


def wilder_rsi2(closes: np.ndarray) -> float:
    """2-period Wilder RSI matching swing-alerts rules."""
    if len(closes) < 5:
        return 50.0
    diffs = np.diff(closes)
    gains = np.where(diffs > 0, diffs, 0.0)
    losses = np.where(diffs < 0, -diffs, 0.0)
    avg_g = float(np.mean(gains[:2]))
    avg_l = float(np.mean(losses[:2]))
    for g, l in zip(gains[2:], losses[2:]):
        avg_g = (avg_g + float(g)) / 2.0
        avg_l = (avg_l + float(l)) / 2.0
    if avg_l < 1e-9:
        return 100.0
    rs = avg_g / avg_l
    return float(100.0 - 100.0 / (1.0 + rs))


def score_leaps_candidate(
    *,
    delta: float,
    annual_rent_pct: float,
    spread_pct: float,
    days_to_expiry: int,
    implied_vol_pct: float,
    realized_vol_30d_pct: float,
    is_active_swing_alert: bool,
    off_52w_high_pct: float,
) -> float:
    """Objective composite score favoring high Delta, low annual time rent, tight spreads, and oversold dips."""
    iv_premium = max(0.0, implied_vol_pct - realized_vol_30d_pct)
    dte_bonus = 6.0 if days_to_expiry >= 300 else (2.0 if days_to_expiry >= 240 else 0.0)
    swing_bonus = 8.0 if is_active_swing_alert else 0.0
    pullback_bonus = 4.0 if off_52w_high_pct <= -15.0 else 0.0
    return round(
        delta * 40.0
        - annual_rent_pct * 2.2
        - spread_pct * 2.5
        + dte_bonus
        + swing_bonus
        + pullback_bonus
        - iv_premium * 0.4,
        2,
    )


def load_active_swing_symbols(state_path: Path | None = None) -> set[str]:
    """Read currently open Swing Alert symbols from state/alerts.json if present."""
    p = state_path or (REPO_ROOT / "state" / "alerts.json")
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return set((data.get("positions") or {}).keys())
    except Exception:  # noqa: BLE001
        return set()


def scan_leaps(
    symbols: list[str],
    *,
    budget_usd: float = 5000.0,
    budget_tol_pct: float = 0.20,
    min_dte: int = 180,
    max_dte: int = 450,
    min_delta: float = 0.55,
    max_delta: float = 0.85,
    max_spread_pct: float = 6.0,
    min_open_interest: int = 100,
    risk_free_rate: float = 0.04,
    active_swing_symbols: set[str] | None = None,
    today: date | None = None,
) -> tuple[dict[str, dict[str, Any]], list[LeapsCandidate]]:
    """Fetch live option chains via yfinance and return (stock_context, ranked_candidates)."""
    import yfinance as yf

    ref_today = today or date.today()
    swing_set = active_swing_symbols if active_swing_symbols is not None else load_active_swing_symbols()
    min_cost = budget_usd * (1.0 - budget_tol_pct)
    max_cost = budget_usd * (1.0 + budget_tol_pct)

    stock_ctx: dict[str, dict[str, Any]] = {}
    candidates: list[LeapsCandidate] = []

    for sym in symbols:
        ticker = yf.Ticker(sym)
        hist = ticker.history(period="1y")
        if len(hist) < 30:
            continue
        closes = hist["Close"].values.astype(float)
        spot = float(closes[-1])
        hi52 = float(hist["High"].max())
        off_hi = (spot / hi52 - 1.0) * 100.0
        rsi2 = wilder_rsi2(closes)
        rets = np.diff(np.log(closes[-31:]))
        rv30 = float(np.std(rets) * math.sqrt(252.0) * 100.0)
        sma200 = float(np.mean(closes[-200:])) if len(closes) >= 200 else float(np.mean(closes))
        vs_sma200 = (spot / sma200 - 1.0) * 100.0
        is_swing = sym in swing_set

        stock_ctx[sym] = {
            "spot": round(spot, 2),
            "off_52w_high_pct": round(off_hi, 1),
            "vs_200sma_pct": round(vs_sma200, 1),
            "rsi2": round(rsi2, 1),
            "realized_vol_30d_pct": round(rv30, 1),
            "is_active_swing_alert": is_swing,
        }

        for exp in ticker.options:
            dte = (date.fromisoformat(exp) - ref_today).days
            if not (min_dte <= dte <= max_dte):
                continue
            years = dte / 365.0
            try:
                calls = ticker.option_chain(exp).calls
            except Exception:  # noqa: BLE001
                continue
            for r in calls.itertuples():
                strike = float(r.strike)
                bid = float(r.bid or 0.0)
                ask = float(r.ask or 0.0)
                if bid <= 0.0 or ask <= 0.0:
                    continue
                mid = 0.5 * (bid + ask)
                spread_pct = (ask - bid) / mid * 100.0
                oi = int(r.openInterest) if (r.openInterest == r.openInterest) else 0
                iv = float(r.impliedVolatility or 0.30)
                if iv < 0.05 or iv > 1.50 or oi < min_open_interest or spread_pct > max_spread_pct:
                    continue
                delta = bs_delta(spot, strike, years, risk_free_rate, iv)
                if not (min_delta <= delta <= max_delta):
                    continue

                for qty in range(1, 6):
                    total_cost = mid * 100.0 * qty
                    if not (min_cost <= total_cost <= max_cost):
                        continue
                    intr = max(0.0, spot - strike)
                    extr = max(0.0, mid - intr)
                    ann_rent = (extr / spot) / years * 100.0
                    be_px = strike + mid
                    be_pct = (be_px / spot - 1.0) * 100.0
                    iv_pct = iv * 100.0
                    eff_lev = (delta * spot / mid) if mid > 0 else 0.0
                    est_3pct = 0.03 * spot * delta * 100.0 * qty
                    score = score_leaps_candidate(
                        delta=delta,
                        annual_rent_pct=ann_rent,
                        spread_pct=spread_pct,
                        days_to_expiry=dte,
                        implied_vol_pct=iv_pct,
                        realized_vol_30d_pct=rv30,
                        is_active_swing_alert=is_swing,
                        off_52w_high_pct=off_hi,
                    )
                    candidates.append(
                        LeapsCandidate(
                            symbol=sym,
                            expiry=exp,
                            days_to_expiry=dte,
                            strike=strike,
                            contracts=qty,
                            bid=round(bid, 2),
                            ask=round(ask, 2),
                            mid=round(mid, 2),
                            total_cost_usd=round(total_cost, 2),
                            delta=round(delta, 2),
                            implied_vol_pct=round(iv_pct, 1),
                            realized_vol_30d_pct=round(rv30, 1),
                            intrinsic_usd=round(intr, 2),
                            extrinsic_usd=round(extr, 2),
                            annual_rent_pct=round(ann_rent, 1),
                            breakeven_px=round(be_px, 2),
                            breakeven_pct=round(be_pct, 1),
                            spread_pct=round(spread_pct, 1),
                            open_interest=oi,
                            is_active_swing_alert=is_swing,
                            spot=round(spot, 2),
                            off_52w_high_pct=round(off_hi, 1),
                            rsi2=round(rsi2, 1),
                            score=score,
                            effective_leverage=round(eff_lev, 2),
                            est_3pct_bounce_usd=round(est_3pct, 0),
                        )
                    )

    candidates.sort(key=lambda c: c.score, reverse=True)
    return stock_ctx, candidates


def best_per_symbol(candidates: list[LeapsCandidate]) -> list[LeapsCandidate]:
    """Return the single highest-scoring LEAPS contract per underlying symbol."""
    seen: set[str] = set()
    out: list[LeapsCandidate] = []
    for c in candidates:
        if c.symbol not in seen:
            seen.add(c.symbol)
            out.append(c)
    return out


def best_leaps_hint_line(
    symbol: str,
    *,
    budget_usd: float = 5000.0,
    max_spread_pct: float = 5.0,
) -> str | None:
    """Return a concise one-line TFSA LEAPS suggestion for Telegram BUY/ADD alerts (fault-isolated, read-only)."""
    try:
        _, cands = scan_leaps(
            [symbol.upper()],
            budget_usd=budget_usd,
            max_spread_pct=max_spread_pct,
            active_swing_symbols={symbol.upper()},
        )
        if not cands:
            return None
        c = cands[0]
        return (
            f"TFSA LEAPS hint (~${budget_usd:,.0f}): {c.symbol} {c.expiry} ${c.strike:.0f}C x{c.contracts} "
            f"| Limit Mid ${c.mid:.2f} (${c.total_cost_usd:,.0f}) | Delta {c.delta:.2f} ({c.effective_leverage:.1f}x) "
            f"| Spread {c.spread_pct:.1f}% | Annual Rent {c.annual_rent_pct:.1f}% | Est +3% Bounce ~+${c.est_3pct_bounce_usd:,.0f}"
        )
    except Exception:  # noqa: BLE001
        return None


def best_cross_stock_leaps_summary(
    symbols: list[str],
    *,
    budget_usd: float = 5000.0,
    max_spread_pct: float = 5.0,
    top_n: int = 2,
) -> str | None:
    """Rank ALL triggered BUY/ADD stocks head-to-head and return a concise Telegram '#1 BEST LEAPS PICK' summary."""
    syms = sorted({s.upper() for s in symbols if s})
    if not syms:
        return None
    try:
        _, cands = scan_leaps(
            syms,
            budget_usd=budget_usd,
            max_spread_pct=max_spread_pct,
            active_swing_symbols=set(syms),
        )
        picks = best_per_symbol(cands)[:top_n]
        if not picks:
            return None
        lines = [f"BEST TFSA LEAPS PICK TODAY (~${budget_usd:,.0f} budget across {', '.join(syms)}):"]
        for i, c in enumerate(picks, 1):
            label = "#1 BEST PICK" if i == 1 else f"#{i} RUNNER-UP"
            lines.append(
                f"  {label}: {c.symbol} {c.expiry} ({c.days_to_expiry}d) ${c.strike:.0f} Call x{c.contracts}\n"
                f"    Limit Mid ${c.mid:.2f} (Cost ${c.total_cost_usd:,.0f}) | Delta {c.delta:.2f} ({c.effective_leverage:.1f}x lev) "
                f"| Rent {c.annual_rent_pct:.1f}%/yr | Spread {c.spread_pct:.1f}% | Est +3% Bounce ~+${c.est_3pct_bounce_usd:,.0f}"
            )
        return "\n".join(lines)
    except Exception:  # noqa: BLE001
        return None


def format_report(
    stock_ctx: dict[str, dict[str, Any]],
    candidates: list[LeapsCandidate],
    budget_usd: float,
    top_n: int = 8,
) -> str:
    lines = [
        "=" * 118,
        f"TFSA LEAPS SCANNER (Target Budget: ~${budget_usd:,.0f} USD | Strictly Read-Only, Zero Orders)",
        "=" * 118,
        "\nUnderlying Stock Snapshot:",
    ]
    for sym, ctx in stock_ctx.items():
        tag = "  [ACTIVE SWING ALERT]" if ctx["is_active_swing_alert"] else ""
        lines.append(
            f"  {sym:<5} | Spot=${ctx['spot']:7.2f} | Off 52-Week High={ctx['off_52w_high_pct']:+6.1f}% | "
            f"vs 200-Day SMA={ctx['vs_200sma_pct']:+6.1f}% | RSI(2)={ctx['rsi2']:5.1f} | "
            f"30-Day Realized Vol={ctx['realized_vol_30d_pct']:4.1f}%{tag}"
        )

    lines.append("\nBest LEAPS Contract Per Symbol:")
    per_sym = best_per_symbol(candidates)
    if not per_sym:
        lines.append("  No liquid LEAPS matched the budget and Delta/Spread filters.")
    for c in per_sym:
        tag = "*" if c.is_active_swing_alert else " "
        lines.append(
            f" {tag}{c.symbol:<4} {c.expiry} ({c.days_to_expiry:3d}d) ${c.strike:5.0f} Call x{c.contracts} | "
            f"Mid=${c.mid:6.2f} (Bid/Ask {c.bid:.2f}/{c.ask:.2f}, Spread {c.spread_pct:3.1f}%) | "
            f"Cost=${c.total_cost_usd:6,.0f} | Delta={c.delta:.2f} | Implied Vol={c.implied_vol_pct:4.1f}% | "
            f"Annual Rent={c.annual_rent_pct:4.1f}%/yr | Breakeven=${c.breakeven_px:6.1f} ({c.breakeven_pct:+5.1f}%) | "
            f"Open Interest={c.open_interest:5d} | Score={c.score:5.1f}"
        )

    lines.append(f"\nTop {min(top_n, len(candidates))} Overall Ranked Contracts:")
    for idx, c in enumerate(candidates[:top_n], 1):
        tag = "[SWING]" if c.is_active_swing_alert else "       "
        lines.append(
            f"  #{idx:2d} {tag} {c.symbol:<4} {c.expiry} ({c.days_to_expiry:3d}d) ${c.strike:5.0f} Call x{c.contracts} | "
            f"Limit Mid=${c.mid:6.2f} | Cost=${c.total_cost_usd:6,.0f} | Delta={c.delta:.2f} | "
            f"Annual Rent={c.annual_rent_pct:4.1f}%/yr | Spread={c.spread_pct:3.1f}% | Breakeven={c.breakeven_pct:+5.1f}% | "
            f"Score={c.score:5.1f}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Read-Only TFSA LEAPS Scanner & Comparator")
    ap.add_argument("--budget", type=float, default=5000.0, help="Target USD budget per LEAPS position (default: 5000)")
    ap.add_argument("--tol", type=float, default=0.20, help="Budget +/- tolerance fraction (default: 0.20)")
    ap.add_argument("--min-dte", type=int, default=180, help="Minimum days to expiration (default: 180)")
    ap.add_argument("--max-dte", type=int, default=450, help="Maximum days to expiration (default: 450)")
    ap.add_argument("--min-delta", type=float, default=0.55, help="Minimum Call Delta (default: 0.55)")
    ap.add_argument("--max-delta", type=float, default=0.85, help="Maximum Call Delta (default: 0.85)")
    ap.add_argument("--max-spread", type=float, default=6.0, help="Maximum Bid/Ask spread %% of mid (default: 6.0)")
    ap.add_argument("--min-oi", type=int, default=100, help="Minimum Open Interest (default: 100)")
    ap.add_argument("--top", type=int, default=8, help="Number of top overall contracts to show (default: 8)")
    ap.add_argument("--symbols", nargs="+", default=list(DEFAULT_TICKERS), help="Underlying symbols to scan")
    args = ap.parse_args(argv)

    stock_ctx, cands = scan_leaps(
        [s.upper() for s in args.symbols],
        budget_usd=args.budget,
        budget_tol_pct=args.tol,
        min_dte=args.min_dte,
        max_dte=args.max_dte,
        min_delta=args.min_delta,
        max_delta=args.max_delta,
        max_spread_pct=args.max_spread,
        min_open_interest=args.min_oi,
    )
    print(format_report(stock_ctx, cands, args.budget, top_n=args.top))


if __name__ == "__main__":
    main()
