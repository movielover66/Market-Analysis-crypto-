"""
Phase 5 + TRADEIQ v2.1 — Bar-by-Bar Backtest Engine with 3-Engine Support & Integrity Safeguards.
Rules Enforced:
  1. Signal evaluated only after bar[i] closes (zero look-ahead: strategy sees only bars[0..i]).
  2. Entry fills at bar[i + 1].open plus adverse slippage.
  3. Stop-First Same-Bar Conflict: if bar[j] touches both stop_loss and target_price, stop is assumed hit first.
  4. Gap-Through-Stop: if bar[j].open gaps beyond stop_loss, exit fills at bar[j].open (gap price) plus slippage.
  5. Intraday 15:15 IST Square-Off: INTRADAY trades never hold overnight.
  6. Uses production RiskParameters, CostProfile, and real daily loss lock across trades.
  7. Supports both 3-Engine (ENGINE_1_ORB, ENGINE_2A_VCP, ENGINE_2B_RSI2) and legacy templates.
"""
import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

from ..analytics.performance import PerformanceSummary, compute_performance_analytics
from ..candles.validator import DomainCandle
from ..risk.risk_engine import (
    AccountRiskState,
    CostProfile,
    RiskEvaluationInput,
    RiskParameters,
    compute_leg_charges,
    evaluate_trade_risk,
    round_to_tick,
)
from ..strategies.templates import STRATEGY_REGISTRY, StrategyResult
from ..strategies.three_engine import (
    compute_order_book_imbalance,
    evaluate_engine_1_orb_vwap,
    evaluate_engine_2a_minervini_vcp,
    evaluate_engine_2b_connors_rsi2,
)

THREE_ENGINE_CODES = {"ENGINE_1_ORB", "ENGINE_2A_VCP", "ENGINE_2B_RSI2"}


@dataclass(frozen=True)
class BacktestTrade:
    symbol: str
    strategy_code: str
    direction: str
    signal_bar_ts: str
    entry_bar_ts: str
    exit_bar_ts: str
    planned_entry: Decimal
    entry_fill_price: Decimal
    stop_loss: Decimal
    target_price: Decimal
    exit_fill_price: Decimal
    quantity: int
    gross_pnl_inr: Decimal
    charges_inr: Decimal
    net_pnl_inr: Decimal
    r_multiple: Decimal
    exit_reason: str  # "STOP_HIT" | "GAP_THROUGH_STOP" | "SAME_BAR_CONFLICT_STOP_FIRST" | "TARGET_HIT" | "INTRADAY_SQUARE_OFF" | "END_OF_DATA"
    is_out_of_sample: bool


@dataclass(frozen=True)
class BacktestReport:
    strategy_code: str
    strategy_version: str
    symbol: str
    timeframe: str
    parameter_hash: str
    data_hash: str
    git_sha: str
    assumptions: Dict[str, Any]
    warnings: List[str]
    trades: List[BacktestTrade]
    in_sample_metrics: PerformanceSummary
    out_of_sample_metrics: PerformanceSummary
    equity_curve: List[Dict[str, Any]] = field(default_factory=list)
    max_drawdown_pct: Decimal = Decimal("0.00")
    disclaimer: str = (
        "Historical backtest observation only — NOT a forecast or guarantee of future returns. "
        "Subject to survivorship bias if run on current index constituents."
    )


def _compute_data_hash(candles: List[DomainCandle]) -> str:
    payload = "|".join(
        f"{c.symbol}:{c.timeframe}:{c.ts_ist.isoformat()}:{c.open}:{c.high}:{c.low}:{c.close}:{c.volume}"
        for c in candles
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _compute_param_hash(strategy_code: str, risk_params: RiskParameters, cost_profile: CostProfile) -> str:
    raw = json.dumps(
        {
            "strategy": strategy_code,
            "capital": str(risk_params.capital_inr),
            "risk_pct": str(risk_params.risk_per_trade_pct),
            "slippage_bps": str(cost_profile.slippage_bps),
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def simulate_single_trade_bars(
    symbol: str,
    strategy_code: str,
    direction: str,
    quantity: int,
    planned_entry: Decimal,
    stop_loss: Decimal,
    target_price: Decimal,
    signal_bar: DomainCandle,
    subsequent_bars: List[DomainCandle],
    cost_profile: CostProfile,
    tick_size: Decimal = Decimal("0.05"),
    is_out_of_sample: bool = False,
    trading_mode: str = "INTRADAY",
) -> Optional[BacktestTrade]:
    """
    Executes a single confirmed signal starting at subsequent_bars[0] (next bar open + slippage)
    and walks forward bar-by-bar enforcing Gap-Through-Stop, Stop-First conflict, and 15:15 IST Intraday Square-Off.
    """
    if not subsequent_bars or quantity < 1:
        return None

    entry_bar = subsequent_bars[0]
    entry_date = entry_bar.ts_ist.date()
    slip_rate = cost_profile.slippage_bps / Decimal("10000")
    entry_slip = (entry_bar.open * slip_rate).quantize(Decimal("0.05"))
    entry_fill = round_to_tick(
        entry_bar.open + entry_slip if direction == "LONG" else entry_bar.open - entry_slip,
        tick_size,
    )

    exit_bar = subsequent_bars[-1]
    raw_exit_price = exit_bar.close
    exit_reason = "END_OF_DATA"
    is_intraday = trading_mode.upper() == "INTRADAY"

    for idx, bar in enumerate(subsequent_bars):
        # Rule 5: Intraday trades cannot be held overnight
        if is_intraday and bar.ts_ist.date() != entry_date:
            prev_bar = subsequent_bars[max(0, idx - 1)]
            exit_bar = prev_bar
            raw_exit_price = prev_bar.close
            exit_reason = "INTRADAY_SQUARE_OFF"
            break

        if direction == "LONG":
            if bar.open <= stop_loss:
                exit_bar = bar
                raw_exit_price = bar.open
                exit_reason = "GAP_THROUGH_STOP"
                break
            hit_stop = bar.low <= stop_loss
            hit_target = bar.high >= target_price
            if hit_stop and hit_target:
                exit_bar = bar
                raw_exit_price = stop_loss
                exit_reason = "SAME_BAR_CONFLICT_STOP_FIRST"
                break
            if hit_stop:
                exit_bar = bar
                raw_exit_price = stop_loss
                exit_reason = "STOP_HIT"
                break
            if hit_target:
                exit_bar = bar
                raw_exit_price = target_price
                exit_reason = "TARGET_HIT"
                break
        else:
            if bar.open >= stop_loss:
                exit_bar = bar
                raw_exit_price = bar.open
                exit_reason = "GAP_THROUGH_STOP"
                break
            hit_stop = bar.high >= stop_loss
            hit_target = bar.low <= target_price
            if hit_stop and hit_target:
                exit_bar = bar
                raw_exit_price = stop_loss
                exit_reason = "SAME_BAR_CONFLICT_STOP_FIRST"
                break
            if hit_stop:
                exit_bar = bar
                raw_exit_price = stop_loss
                exit_reason = "STOP_HIT"
                break
            if hit_target:
                exit_bar = bar
                raw_exit_price = target_price
                exit_reason = "TARGET_HIT"
                break

        if is_intraday and bar.ts_ist.strftime("%H:%M") >= "15:15":
            exit_bar = bar
            raw_exit_price = bar.close
            exit_reason = "INTRADAY_SQUARE_OFF"
            break

    exit_slip = (raw_exit_price * slip_rate).quantize(Decimal("0.05"))
    exit_fill = round_to_tick(
        raw_exit_price - exit_slip if direction == "LONG" else raw_exit_price + exit_slip,
        tick_size,
    )

    qty_dec = Decimal(str(quantity))
    entry_turn = entry_fill * qty_dec
    exit_turn = exit_fill * qty_dec
    is_buy_entry = direction == "LONG"
    charges = (
        compute_leg_charges(entry_turn, is_buy=is_buy_entry, profile=cost_profile)
        + compute_leg_charges(exit_turn, is_buy=(not is_buy_entry), profile=cost_profile)
    ).quantize(Decimal("0.01"))

    if direction == "LONG":
        gross = ((exit_fill - entry_fill) * qty_dec).quantize(Decimal("0.01"))
        init_risk = max(Decimal("0.01"), (entry_fill - stop_loss) * qty_dec)
    else:
        gross = ((entry_fill - exit_fill) * qty_dec).quantize(Decimal("0.01"))
        init_risk = max(Decimal("0.01"), (stop_loss - entry_fill) * qty_dec)

    net = (gross - charges).quantize(Decimal("0.01"))
    r_mult = (net / init_risk).quantize(Decimal("0.02"))

    return BacktestTrade(
        symbol=symbol,
        strategy_code=strategy_code,
        direction=direction,
        signal_bar_ts=signal_bar.ts_ist.isoformat(),
        entry_bar_ts=entry_bar.ts_ist.isoformat(),
        exit_bar_ts=exit_bar.ts_ist.isoformat(),
        planned_entry=planned_entry,
        entry_fill_price=entry_fill,
        stop_loss=stop_loss,
        target_price=target_price,
        exit_fill_price=exit_fill,
        quantity=quantity,
        gross_pnl_inr=gross,
        charges_inr=charges,
        net_pnl_inr=net,
        r_multiple=r_mult,
        exit_reason=exit_reason,
        is_out_of_sample=is_out_of_sample,
    )


def _eval_three_engine_bar(strategy_code: str, sym: str, visible_slice: List[DomainCandle]) -> Optional[StrategyResult]:
    ob = compute_order_book_imbalance(sym, depth=None, candles=visible_slice)
    if strategy_code == "ENGINE_1_ORB":
        sig = evaluate_engine_1_orb_vwap(sym, visible_slice, ob)
    elif strategy_code == "ENGINE_2A_VCP":
        sig = evaluate_engine_2a_minervini_vcp(sym, visible_slice, ob)
    elif strategy_code == "ENGINE_2B_RSI2":
        sig = evaluate_engine_2b_connors_rsi2(sym, visible_slice, ob)
    else:
        return None
    latest = visible_slice[-1]
    return StrategyResult(
        strategy_code=sig.engine_code,
        strategy_version="2.1",
        symbol=sym,
        timeframe=latest.timeframe,
        as_of_ist=latest.ts_ist.isoformat(),
        status=sig.status,
        direction=sig.direction,
        proposed_entry=sig.entry_price if sig.status == "CONFIRMED" else None,
        proposed_stop=sig.stop_loss if sig.status == "CONFIRMED" else None,
        proposed_target=sig.target_price if sig.status == "CONFIRMED" else None,
        invalidation_condition=f"Stop {sig.stop_loss}",
        is_provisional=False,
        rule_results=[],
        explanation_keys=sig.passed_rules,
    )


def run_bar_by_bar_backtest(
    candles: List[DomainCandle],
    strategy_code: str = "BREAKOUT_RETEST",
    trading_mode: Optional[str] = None,
    risk_params: Optional[RiskParameters] = None,
    cost_profile: Optional[CostProfile] = None,
    oos_split_ratio: float = 0.70,
    git_sha: str = "v2.1-verified",
    signal_evaluator: Optional[Callable[[List[DomainCandle]], StrategyResult]] = None,
) -> BacktestReport:
    sc = strategy_code.upper()
    inferred_mode = "SWING" if sc in ("ENGINE_2A_VCP", "ENGINE_2B_RSI2") else "INTRADAY"
    t_mode = (trading_mode or inferred_mode).upper()
    r_params = risk_params or RiskParameters()
    c_prof = cost_profile or CostProfile.for_mode(t_mode)
    strat = STRATEGY_REGISTRY.get(sc)
    if strat is None and sc not in THREE_ENGINE_CODES and signal_evaluator is None:
        raise KeyError(f"Unknown strategy_code: {sc}")

    tf = candles[0].timeframe if candles else ("1d" if t_mode == "SWING" else "15m")
    sym = candles[0].symbol if candles else "UNKNOWN"

    oos_idx = int(len(candles) * oos_split_ratio)
    trades: List[BacktestTrade] = []
    daily_pnl_by_date: Dict[str, Decimal] = {}
    equity = r_params.capital_inr
    peak_equity = equity
    max_dd_pct = Decimal("0.00")
    equity_curve: List[Dict[str, Any]] = []

    i = 25
    while i < len(candles) - 1:
        visible_slice = candles[: i + 1]
        if signal_evaluator is not None:
            s_res = signal_evaluator(visible_slice)
        elif sc in THREE_ENGINE_CODES:
            s_res = _eval_three_engine_bar(sc, sym, visible_slice)
        else:
            s_res = strat.evaluate({tf: visible_slice}, {"symbol": sym}, {"setup_timeframe": tf})

        if (
            s_res is not None
            and s_res.status == "CONFIRMED"
            and s_res.proposed_entry is not None
            and s_res.proposed_stop is not None
            and s_res.proposed_target is not None
        ):
            cur_date_str = candles[i].ts_ist.date().isoformat()
            realised_today = daily_pnl_by_date.get(cur_date_str, Decimal("0.00"))
            r_inp = RiskEvaluationInput(
                symbol=sym,
                direction=s_res.direction,
                trading_mode=t_mode,
                entry_price=s_res.proposed_entry,
                stop_loss=s_res.proposed_stop,
                target_price=s_res.proposed_target,
                freshness="HISTORICAL",
                instrument_status="ACTIVE",
                strategy_confirmed=True,
                mtf_aligned=True,
            )
            r_dec = evaluate_trade_risk(
                r_inp,
                r_params,
                AccountRiskState(realised_daily_pnl_inr=realised_today),
                cost_profile=c_prof,
            )
            if r_dec.approved and r_dec.quantity >= 1:
                bt_trade = simulate_single_trade_bars(
                    symbol=sym,
                    strategy_code=sc,
                    direction=s_res.direction,
                    quantity=r_dec.quantity,
                    planned_entry=r_dec.entry_price,
                    stop_loss=r_dec.stop_loss,
                    target_price=r_dec.target_price,
                    signal_bar=candles[i],
                    subsequent_bars=candles[i + 1 :],
                    cost_profile=c_prof,
                    is_out_of_sample=(i >= oos_idx),
                    trading_mode=t_mode,
                )
                if bt_trade is not None:
                    trades.append(bt_trade)
                    exit_date_str = bt_trade.exit_bar_ts[:10]
                    daily_pnl_by_date[exit_date_str] = daily_pnl_by_date.get(exit_date_str, Decimal("0.00")) + bt_trade.net_pnl_inr
                    equity = (equity + bt_trade.net_pnl_inr).quantize(Decimal("0.01"))
                    if equity > peak_equity:
                        peak_equity = equity
                    if peak_equity > 0:
                        dd = (((peak_equity - equity) / peak_equity) * Decimal("100")).quantize(Decimal("0.01"))
                        if dd > max_dd_pct:
                            max_dd_pct = dd
                    equity_curve.append({
                        "ts": bt_trade.exit_bar_ts,
                        "equity": str(equity),
                        "net_pnl": str(bt_trade.net_pnl_inr),
                        "oos": bt_trade.is_out_of_sample,
                    })
                    exit_ts = bt_trade.exit_bar_ts
                    next_i = next((idx for idx in range(i + 1, len(candles)) if candles[idx].ts_ist.isoformat() >= exit_ts), i + 1)
                    i = max(i + 1, next_i + 1)
                    continue
        i += 1

    def _to_dicts(t_list: List[BacktestTrade]) -> List[Dict[str, Any]]:
        return [
            {
                "gross_pnl_inr": t.gross_pnl_inr,
                "charges_inr": t.charges_inr,
                "net_pnl_inr": t.net_pnl_inr,
                "r_multiple": t.r_multiple,
                "strategy_code": t.strategy_code,
                "closed_at_ist": t.exit_bar_ts,
                "rule_adherence": True,
            }
            for t in t_list
        ]

    is_trades = [t for t in trades if not t.is_out_of_sample]
    oos_trades = [t for t in trades if t.is_out_of_sample]

    warnings: List[str] = [
        "SURVIVORSHIP_BIAS_NOTICE: Historical index constituents were not dynamically reconstructed.",
        f"ADJUSTMENT_POLICY: Candles carry adjustment_status={candles[0].adjustment_status if candles else 'UNADJUSTED'}.",
    ]
    if len(trades) < 30:
        warnings.append(f"LOW_SAMPLE_SIZE_WARNING: Only {len(trades)} trades (< 30 minimum statistical sample).")

    return BacktestReport(
        strategy_code=sc,
        strategy_version=strat.version if strat else "2.1",
        symbol=sym,
        timeframe=tf,
        parameter_hash=_compute_param_hash(sc, r_params, c_prof),
        data_hash=_compute_data_hash(candles),
        git_sha=git_sha,
        assumptions={
            "fill_model": "NEXT_BAR_OPEN_PLUS_SLIPPAGE",
            "same_bar_conflict": "STOP_FIRST_PESSIMISTIC",
            "gap_through_stop": "FILL_AT_ADVERSE_GAP_OPEN",
            "intraday_square_off": "15:15_IST_FORCED" if t_mode == "INTRADAY" else "SWING_MULTI_DAY",
            "trading_mode": t_mode,
            "slippage_bps": str(c_prof.slippage_bps),
            "oos_split_ratio": oos_split_ratio,
        },
        warnings=warnings,
        trades=trades,
        in_sample_metrics=compute_performance_analytics(_to_dicts(is_trades)),
        out_of_sample_metrics=compute_performance_analytics(_to_dicts(oos_trades)),
        equity_curve=equity_curve,
        max_drawdown_pct=max_dd_pct,
    )
