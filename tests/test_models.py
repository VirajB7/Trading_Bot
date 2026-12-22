"""Unit tests for shared domain contracts in models.py."""

from __future__ import annotations

import unittest
from datetime import date, datetime
from decimal import Decimal

from models import (
    IST,
    AccountState,
    BasketFill,
    BasketIntent,
    BasketNumber,
    Candle,
    ClosedBasketResult,
    CostBreakdown,
    DailySessionState,
    EntryReason,
    ExitReason,
    LegFill,
    OpenBasketPosition,
    OptionContract,
    OptionType,
    OrderSide,
    ShutdownReason,
    StraddlePair,
    StrategyConfig,
    SynchronizedMinuteBar,
    Timeframe,
)


def make_contracts(
    *,
    effective: date = date(2025, 3, 25),
    expiry: date = date(2025, 3, 27),
    strike: Decimal = Decimal("23500"),
    lot_size: int = 75,
) -> tuple[OptionContract, OptionContract]:
    ce = OptionContract(
        contract_id=f"NSE:NIFTY25327{strike}CE",
        underlying="NIFTY",
        expiry=expiry,
        strike=strike,
        option_type=OptionType.CE,
        lot_size=lot_size,
        tick_size=Decimal("0.05"),
        effective_date=effective,
    )
    pe = OptionContract(
        contract_id=f"NSE:NIFTY25327{strike}PE",
        underlying="NIFTY",
        expiry=expiry,
        strike=strike,
        option_type=OptionType.PE,
        lot_size=lot_size,
        tick_size=Decimal("0.05"),
        effective_date=effective,
    )
    return ce, pe


class ModelsContractTests(unittest.TestCase):
    def test_candle_requires_ist_and_valid_ohlc(self) -> None:
        naive = datetime(2025, 3, 25, 9, 15)
        with self.assertRaises(ValueError):
            Candle(
                symbol="NSE:NIFTY50-INDEX",
                timeframe=Timeframe.M5,
                timestamp=naive,
                open=Decimal("23500"),
                high=Decimal("23520"),
                low=Decimal("23490"),
                close=Decimal("23510"),
            )

        aware = datetime(2025, 3, 25, 9, 15, tzinfo=IST)
        candle = Candle(
            symbol="NSE:NIFTY50-INDEX",
            timeframe=Timeframe.M5,
            timestamp=aware,
            open=Decimal("23500"),
            high=Decimal("23520"),
            low=Decimal("23490"),
            close=Decimal("23510"),
        )
        self.assertEqual(candle.close_time, datetime(2025, 3, 25, 9, 20, tzinfo=IST))

    def test_candle_rejects_float_prices(self) -> None:
        aware = datetime(2025, 3, 25, 9, 15, tzinfo=IST)
        with self.assertRaises(TypeError):
            Candle(
                symbol="NSE:NIFTY50-INDEX",
                timeframe=Timeframe.M1,
                timestamp=aware,
                open=23500.0,  # type: ignore[arg-type]
                high=Decimal("23520"),
                low=Decimal("23490"),
                close=Decimal("23510"),
            )

    def test_synchronized_bar_does_not_forward_fill_missing_leg(self) -> None:
        ts = datetime(2025, 3, 25, 10, 0, tzinfo=IST)
        spot = Candle(
            symbol="NSE:NIFTY50-INDEX",
            timeframe=Timeframe.M1,
            timestamp=ts,
            open=Decimal("23500"),
            high=Decimal("23505"),
            low=Decimal("23495"),
            close=Decimal("23502"),
        )
        bar = SynchronizedMinuteBar(timestamp=ts, spot=spot, ce=None, pe=None)
        self.assertFalse(bar.has_both_legs)
        self.assertFalse(bar.is_complete)

    def test_straddle_pair_and_basket_intent_invariants(self) -> None:
        ce, pe = make_contracts()
        pair = StraddlePair(ce=ce, pe=pe)
        self.assertEqual(pair.strike, Decimal("23500"))

        pe_wrong_strike = OptionContract(
            contract_id="NSE:NIFTY2532723550PE",
            underlying="NIFTY",
            expiry=date(2025, 3, 27),
            strike=Decimal("23550"),
            option_type=OptionType.PE,
            lot_size=75,
            tick_size=Decimal("0.05"),
            effective_date=date(2025, 3, 25),
        )
        with self.assertRaises(ValueError):
            StraddlePair(ce=ce, pe=pe_wrong_strike)

        intent = BasketIntent(
            intent_id="b1-20250325",
            basket_number=BasketNumber.FIRST,
            ce_contract_id=ce.contract_id,
            pe_contract_id=pe.contract_id,
            ce_contract=ce,
            pe_contract=pe,
            lots=2,
            quantity_per_leg=150,
            entry_reason=EntryReason.BASKET1_BULLISH_EXPANSION,
            decision_time=datetime(2025, 3, 25, 9, 45, tzinfo=IST),
            spot_price_at_signal=Decimal("23512.25"),
        )
        self.assertEqual(intent.side, OrderSide.BUY)

        with self.assertRaises(ValueError):
            BasketIntent(
                intent_id="b1-sell-invalid",
                basket_number=BasketNumber.FIRST,
                ce_contract_id=ce.contract_id,
                pe_contract_id=pe.contract_id,
                ce_contract=ce,
                pe_contract=pe,
                lots=2,
                quantity_per_leg=150,
                entry_reason=EntryReason.BASKET1_BULLISH_EXPANSION,
                decision_time=datetime(2025, 3, 25, 9, 45, tzinfo=IST),
                spot_price_at_signal=Decimal("23512.25"),
                side=OrderSide.SELL,
            )

    def test_pnl_without_double_counting_slippage(self) -> None:
        ce, pe = make_contracts()
        entry_time = datetime(2025, 3, 25, 9, 46, tzinfo=IST)
        exit_time = datetime(2025, 3, 25, 10, 15, tzinfo=IST)
        qty = 150  # 2 lots * 75

        ce_in_charges = CostBreakdown(
            brokerage=Decimal("20"), gst=Decimal("3.60"), slippage=Decimal("45")
        )
        pe_in_charges = CostBreakdown(
            brokerage=Decimal("20"), gst=Decimal("3.60"), slippage=Decimal("45")
        )

        ce_entry = LegFill(
            contract=ce,
            side=OrderSide.BUY,
            lots=2,
            quantity=qty,
            reference_price=Decimal("100.00"),
            fill_price=Decimal("100.30"),
            slippage_per_unit=Decimal("0.30"),
            charges=ce_in_charges,
            fill_time=entry_time,
            order_id="o1",
            stream_id="s1",
        )
        pe_entry = LegFill(
            contract=pe,
            side=OrderSide.BUY,
            lots=2,
            quantity=qty,
            reference_price=Decimal("100.00"),
            fill_price=Decimal("100.30"),
            slippage_per_unit=Decimal("0.30"),
            charges=pe_in_charges,
            fill_time=entry_time,
            order_id="o2",
            stream_id="s1",
        )
        entry_fill = BasketFill(
            basket_id="b1",
            stream_id="s1",
            side=OrderSide.BUY,
            ce_fill=ce_entry,
            pe_fill=pe_entry,
            is_complete=True,
        )
        pos = OpenBasketPosition(
            basket_id="b1",
            basket_number=BasketNumber.FIRST,
            ce_contract=ce,
            pe_contract=pe,
            lots=2,
            quantity_per_leg=qty,
            entry_reason=EntryReason.BASKET1_BULLISH_EXPANSION,
            entry_decision_time=datetime(2025, 3, 25, 9, 45, tzinfo=IST),
            entry_fill=entry_fill,
            planned_risk_inr=Decimal("1500"),
            planned_target_inr=Decimal("3000"),
            max_holding_deadline=datetime(2025, 3, 25, 10, 46, tzinfo=IST),
            entry_cash_outflow_inr=entry_fill.total_gross_value
            + entry_fill.combined_charges.statutory_and_brokerage,
        )

        # Suppose market moves to CE=125, PE=90, with 0.30 exit slippage per unit on each leg
        # Gross at reference prices: 150 * ((125 - 100) + (90 - 100)) = 150 * 15 = 2250
        # Total slippage: 4 * 0.30 * 150 = 180
        # Statutory & brokerage: entry 47.20 + exit 67.20 = 114.40
        # Net PnL = 2250 - 180 - 114.40 = 1955.60
        est_net = pos.estimate_net_pnl(
            ce_liquidation_price=Decimal("124.70"),
            pe_liquidation_price=Decimal("89.70"),
            estimated_exit_statutory_and_brokerage=Decimal("67.20"),
        )
        self.assertEqual(est_net, Decimal("1955.60"))

        ce_exit = LegFill(
            contract=ce,
            side=OrderSide.SELL,
            lots=2,
            quantity=qty,
            reference_price=Decimal("125.00"),
            fill_price=Decimal("124.70"),
            slippage_per_unit=Decimal("0.30"),
            charges=CostBreakdown(
                brokerage=Decimal("20"),
                stt=Decimal("20"),
                gst=Decimal("3.60"),
                slippage=Decimal("45"),
            ),
            fill_time=exit_time,
            order_id="o3",
            stream_id="s2",
        )
        pe_exit = LegFill(
            contract=pe,
            side=OrderSide.SELL,
            lots=2,
            quantity=qty,
            reference_price=Decimal("90.00"),
            fill_price=Decimal("89.70"),
            slippage_per_unit=Decimal("0.30"),
            charges=CostBreakdown(
                brokerage=Decimal("20"), gst=Decimal("3.60"), slippage=Decimal("45")
            ),
            fill_time=exit_time,
            order_id="o4",
            stream_id="s2",
        )
        exit_fill = BasketFill(
            basket_id="b1",
            stream_id="s2",
            side=OrderSide.SELL,
            ce_fill=ce_exit,
            pe_fill=pe_exit,
            is_complete=True,
        )
        closed = ClosedBasketResult(
            position=pos,
            exit_reason=ExitReason.BASKET_TAKE_PROFIT,
            exit_decision_time=datetime(2025, 3, 25, 10, 14, tzinfo=IST),
            exit_fill=exit_fill,
            gross_execution_pnl_inr=Decimal("2070.00"),
            non_slippage_costs_inr=Decimal("114.40"),
            total_slippage_inr=Decimal("180.00"),
            net_pnl_inr=Decimal("1955.60"),
        )
        self.assertEqual(closed.net_pnl_inr, est_net)

    def test_daily_risk_budget_and_account_drawdown(self) -> None:
        cfg = StrategyConfig(starting_capital_inr=Decimal("200000"))
        daily = DailySessionState(session_date=date(2025, 3, 25))
        self.assertEqual(daily.remaining_risk_budget(cfg), Decimal("1500"))

        # After a partial loss of 800, remaining budget (700) cannot fund basket 2 (750)
        daily.realized_pnl_inr = Decimal("-800")
        self.assertEqual(daily.remaining_risk_budget(cfg), Decimal("700"))

        # After hitting +3000 target, floor is +1500 -> remaining budget is 1500 (>= 750)
        daily.realized_pnl_inr = Decimal("3000")
        daily.daily_target_hit = True
        self.assertEqual(daily.remaining_risk_budget(cfg), Decimal("1500"))

        # Locked session allows zero additional risk
        daily.session_locked = True
        daily.lock_reason = ShutdownReason.POST_TARGET_PROFIT_FLOOR
        self.assertEqual(daily.remaining_risk_budget(cfg), Decimal("0"))

        acct = AccountState.initialize(Decimal("200000"))
        acct.high_water_mark_inr = Decimal("220000")
        acct.equity_inr = Decimal("209000")
        self.assertEqual(acct.drawdown_inr, Decimal("11000"))
        self.assertEqual(acct.drawdown_pct, Decimal("0.05"))


if __name__ == "__main__":
    unittest.main()
