"""
Tests for TRADEIQ v2.1 Bugfixes, Strategy Lab CSV Backtester, and Data Health Monitor.
"""
import datetime
import unittest
from decimal import Decimal
from fastapi.testclient import TestClient

from app.domain.backtest.engine import run_bar_by_bar_backtest, simulate_single_trade_bars
from app.domain.calendar.nse_calendar import IST
from app.domain.candles.validator import DomainCandle
from app.domain.paper.simulator import PaperTradingSimulator
from app.domain.risk.risk_engine import CostProfile
from app.domain.strategies.three_engine import (
    compute_order_book_imbalance,
    evaluate_engine_1_orb_vwap,
    evaluate_engine_2b_connors_rsi2,
    evaluate_market_regime,
)
from app.jobs.auto_trader import AutoPaperTrader
from app.main import create_app
from app.services.alerts_and_news import NewsAndAlertsService, NewsItem
from app.core.auth import issue_owner_token
from tests._auth_helpers import owner_headers, owner_settings


def _candle(sym, tf, dt, o, h, l, c, vol=10000, is_closed=True):
    return DomainCandle(
        symbol=sym,
        timeframe=tf,
        ts_ist=dt,
        open=Decimal(str(o)),
        high=Decimal(str(h)),
        low=Decimal(str(l)),
        close=Decimal(str(c)),
        volume=vol,
        is_closed=is_closed,
        source="TEST",
        freshness="HISTORICAL",
        quality_status="VALID" if is_closed else "PROVISIONAL",
        adjustment_status="ADJUSTED",
    )


class TestV21Bugfixes(unittest.TestCase):
    def test_rsi2_zero_not_treated_as_falsy_50(self):
        base = datetime.datetime(2026, 11, 1, 15, 30, tzinfo=IST)
        # 28 rising bars above SMA, followed by 2 consecutive down bars -> Wilder RSI(2) near 0.00
        candles = []
        price = Decimal("100.00")
        for i in range(28):
            price += Decimal("2.00")
            candles.append(_candle("TCS", "1d", base + datetime.timedelta(days=i), price - 1, price + 1, price - 1, price))
        # Two sharp down days
        candles.append(_candle("TCS", "1d", base + datetime.timedelta(days=28), price, price, price - 10, price - 10))
        candles.append(_candle("TCS", "1d", base + datetime.timedelta(days=29), price - 10, price - 10, price - 25, price - 25))
        ob = compute_order_book_imbalance("TCS")
        sig = evaluate_engine_2b_connors_rsi2("TCS", candles, ob)
        self.assertTrue(any("WILDER_RSI2_EXTREME_DIP" in r for r in sig.passed_rules), f"Expected extreme dip, got {sig.passed_rules} / {sig.failed_rules}")
        self.assertNotIn("RSI2=50.00", sig.rationale)

    def test_orb_uses_0915_candle_and_ignores_unclosed_bar(self):
        day = datetime.datetime(2026, 11, 20, 9, 15, tzinfo=IST)
        bars = [
            # 09:15 ORB candle: high 105, low 100
            _candle("RELIANCE", "15m", day, 101, 105, 100, 104, vol=50000),
        ]
        # Add 10 flat bars inside range
        for k in range(1, 11):
            bars.append(_candle("RELIANCE", "15m", day + datetime.timedelta(minutes=15 * k), 103, 104, 101, 102, vol=10000))
        # Closed breakout bar at 12:00 above 09:15 high (105)
        bars.append(_candle("RELIANCE", "15m", day + datetime.timedelta(minutes=15 * 11), 104, 109, 104, 108, vol=40000, is_closed=True))
        # Unclosed bar that dips back inside range — must be ignored!
        bars.append(_candle("RELIANCE", "15m", day + datetime.timedelta(minutes=15 * 12), 108, 108, 99, 101, vol=5000, is_closed=False))

        ob = compute_order_book_imbalance("RELIANCE", depth={"total_buy_qty": 5000, "total_sell_qty": 2000})
        sig = evaluate_engine_1_orb_vwap("RELIANCE", bars, ob)
        self.assertEqual(sig.direction, "LONG")
        self.assertIn("09:15 High 105", " ".join(sig.passed_rules))

    def test_regime_gate_uses_real_atr_pcts(self):
        reg = evaluate_market_regime(
            indices_snapshot=[{"symbol": "NIFTY 50", "change_pct": "0.10"}],
            advances=18,
            declines=12,
            sample_atr_pcts=[Decimal("0.30"), Decimal("0.35")],
        )
        self.assertEqual(reg.regime, "CHOPPY")
        self.assertFalse(reg.allow_auto_trading)

    def test_news_shield_word_boundary_prevents_false_positive(self):
        svc = NewsAndAlertsService()
        svc._news_by_hash["h1"] = NewsItem(
            news_id="n1",
            headline="Market falls BELOW key support level",
            source_name="ET",
            source_url="https://example.com",
            published_at_ist="2026-11-20T09:00:00+05:30",
            related_symbol=None,
            content_hash="h1",
            sentiment="BEARISH",
            published_epoch=1000.0,
        )
        smap = svc.get_symbol_sentiment_map(["BEL", "RELIANCE"])
        self.assertEqual(smap["BEL"], "NEUTRAL")

    def test_data_health_and_daily_kill_switch_reset(self):
        sim = PaperTradingSimulator()
        at = AutoPaperTrader()
        pos = sim.open_paper_position(
            user_id="owner", symbol="INFY", trading_mode="INTRADAY",
            direction="LONG", quantity=10, planned_entry=Decimal("1500"),
            stop_loss=Decimal("1480"), target_price=Decimal("1540"),
        )
        dt1 = datetime.datetime(2026, 11, 20, 10, 0, tzinfo=IST)
        at.monitor_open_positions("owner", sim, live_ltps={}, now_ist=dt1)
        self.assertFalse(at.data_health["healthy"])
        self.assertIn("INFY", at.data_health["missing_ltp_symbols"])

        at.last_trading_date = "2026-11-20"
        at.kill_switch_active = True
        at.kill_switch_reason = "Consecutive losses"
        self.assertTrue(at.reset_daily_if_new_day("2026-11-21"))
        self.assertFalse(at.kill_switch_active)

    def test_intraday_backtest_never_holds_overnight(self):
        d1 = datetime.datetime(2026, 11, 20, 14, 45, tzinfo=IST)
        d2 = datetime.datetime(2026, 11, 21, 9, 15, tzinfo=IST)
        sig_bar = _candle("SBIN", "15m", d1, 800, 805, 799, 804)
        sub_bars = [
            _candle("SBIN", "15m", d1 + datetime.timedelta(minutes=15), 804, 806, 802, 805),
            _candle("SBIN", "15m", d1 + datetime.timedelta(minutes=30), 805, 807, 803, 806),  # 15:15
            _candle("SBIN", "15m", d2, 810, 815, 808, 812),
        ]
        trade = simulate_single_trade_bars(
            symbol="SBIN", strategy_code="ENGINE_1_ORB", direction="LONG",
            quantity=10, planned_entry=Decimal("804"), stop_loss=Decimal("780"),
            target_price=Decimal("850"), signal_bar=sig_bar, subsequent_bars=sub_bars,
            cost_profile=CostProfile.for_mode("INTRADAY"), trading_mode="INTRADAY",
        )
        self.assertIsNotNone(trade)
        self.assertEqual(trade.exit_reason, "INTRADAY_SQUARE_OFF")
        self.assertTrue(trade.exit_bar_ts.startswith("2026-11-20"))

    def test_csv_backtest_endpoint_and_websocket_no_name_error(self):
        cfg = owner_settings()
        app = create_app(cfg)
        client = TestClient(app)
        token, _ = issue_owner_token(cfg)
        headers = owner_headers(cfg)

        # WebSocket should stream 1 frame cleanly without NameError
        with client.websocket_connect(f"/api/v1/ws/live?token={token}&max_frames=1") as ws:
            frame = ws.receive_json()
            self.assertEqual(frame["type"], "LIVE_TICK")

        # CSV backtest endpoint
        base = datetime.datetime(2026, 1, 1, 15, 30, tzinfo=IST)
        rows = ["timestamp,open,high,low,close,volume"]
        p = Decimal("100.0")
        for i in range(45):
            p += Decimal("1.2") if i % 4 != 0 else Decimal("-2.0")
            ts = (base + datetime.timedelta(days=i)).isoformat()
            rows.append(f"{ts},{p-1},{p+2},{p-2},{p},150000")
        resp = client.post(
            "/api/v1/backtest/csv",
            json={"symbol": "RELIANCE", "timeframe": "1d", "strategy_code": "ENGINE_2B_RSI2", "csv_text": "\n".join(rows)},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["parsed_bars"], 45)
        self.assertIn("max_drawdown_pct", data["backtest"])
        self.assertIn("equity_curve", data["backtest"])


    def test_fifty_fifty_vault_split_and_2pct_risk_1_to_3_rr(self):
        at = AutoPaperTrader()
        cfg = at.update_config({
            "total_capital_inr": 100000,
            "active_capital_pct": 50,
            "risk_per_trade_pct": 2.0,
            "target_rr_ratio": 3.0,
            "max_daily_trades": 3,
        })
        self.assertEqual(cfg["total_capital_inr"], "100000.00")
        self.assertEqual(cfg["starting_balance_inr"], "50000.00")
        self.assertEqual(cfg["backup_vault_inr"], "50000.00")
        self.assertEqual(cfg["risk_per_trade_pct"], "2.00")
        self.assertEqual(cfg["target_rr_ratio"], "3.0")
        self.assertEqual(cfg["max_daily_trades"], 3)

if __name__ == "__main__":
    unittest.main()
