"""B1-P34. Exercise the planner and durable books together over loopback HTTP."""
import asyncio
import json
import time
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComOrdersTestCase
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.test_books_after_a_crash import FileBooks
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_plan import _NonkycRun, _PolledRun

import yaml

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.exchange.nonkyc import nonkyc_constants
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor


class TestWebullTogether(_PolledRun, WebullOrdersTestCase):
    async def test_14_only_the_permanently_unsellable_reserve_is_exempt(self):
        await self.ladder(quote=None, bid=225, ask=226, sell_prices=[250])
        await self.set_position("1")
        # At a bid of 225 the mandatory $2.25 remainder is exactly 0.01.
        order = await self.place(TradeType.SELL, "0.09", "250")
        self.assertEqual(OrderState.OPEN, order.current_state)
        await self.connector._update_balances()
        self.assertEqual(D("0.01"), self.connector.unsellable_amount(self.PAIR))
        self.assertEqual(D("0.90"), self.connector.get_available_balance("BTC"))
        self.assertEqual([], await self.cycle(0))
        self.assertFalse(self.ctrl.state_path.exists())
        self.assertEqual("unavailable_wallet_funds_at_init", self.ctrl.processed_data["initialization_blocked_reason"])
        self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual(D("0.99"), self.connector.get_available_balance("BTC"))
        buy, = await self.cycle(1)
        await self.execute(buy)
        self.assert_book([(100, 1)], 101, 0)

    async def test_mode_change_waits_for_a_balance_newer_than_the_booked_fill(self):
        await self.ladder(quote=0, base=2, sell_prices=[110, 120], sell_amounts_pct=[1, 1],
                          enable_buys=False, out_of_range_action="market_exit", regime_dwell_seconds=0)
        ids = [await self.execute(a) for a in await self.cycle(0)]
        self.assert_book([(110, 1), (120, 1)], 0, 2)
        await self.quote(130, 131)
        self.assertEqual([e.config.id for e in self.executors], [a.executor_id for a in await self.cycle(1)])
        self.stand_in.fill(ids[0], "0.5", 110, "0.55")
        for executor, oid in zip(self.executors, ids):
            executor.early_stop()
            await self.connector._execute_cancel(self.PAIR, oid)
        self.assertTrue(await self.read())
        self.stand_in.set_balance("BTC", "2.5", "2.5")
        await self.connector._update_balances()
        with patch("range_inventory_ladder.time", wraps=time) as clock:
            clock.time.return_value = self.connector.balance_generation("BTC")
            self.assertEqual([], await self.cycle(2))
        self.assert_book([], "54.45", "1.5")
        self.assertEqual([], await self.cycle(3))
        await self.connector._update_balances()
        action, = await self.cycle(4)
        self.assertEqual("sell_oob", action.executor_config.level_id)
        await self.execute(action)
        self.assert_book([(120, D("1.5"))], "54.45", "1.5")

    async def test_reseed_waits_for_a_flat_book_late_fills_and_a_fresh_request(self):
        await self.ladder(quote=None, executor_refresh_time=300)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.ctrl.config.reseed_fund_from_wallet_once = True
        self.ctrl.config.reseed_generation = 1
        self.assertEqual([], await self.cycle(1))
        self.assertNotIn("last_reseed_token", self.ctrl._state)
        self.stand_in.fill(oid, "0.4", 100, "0.4")
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.stand_in.set_balance("USD", "80.8", "80.8")
        await self.connector._update_balances()
        self.assertEqual([], await self.cycle(2))
        self.assert_book([], "60.6", "0.4")
        end = 2 + OrderExecutor._LATE_FILL_WAIT_S
        for t in (end - 1, end):
            self.assertEqual([], await self.cycle(t))
            self.assertNotIn("last_reseed_token", self.ctrl._state)
            self.assertEqual(1, len(self.sent_orders()))
        await self.connector._update_balances()
        replacement, = await self.cycle(end + 1)
        saved = json.loads(self.ctrl.state_path.read_text(encoding="utf-8"))
        self.assertEqual("1:101", saved["last_reseed_token"])
        booked = saved["booked_fill_progress"][first.executor_config.id]
        self.assertEqual((D("0.4"), 40, D("0.4")), tuple(D(booked[k]) for k in ("base", "quote", "fees")))
        await self.execute(replacement)
        self.assertEqual([], await self.cycle(end + 2))
        self.assert_book([(100, D("0.8"))], "80.8", 0)
        self.assertEqual(1, self.ctrl._purse.fills_seen_total())


class TestRobinhoodTogether(_PolledRun, RobinhoodOrdersTestCase):
    PAIR = "BTC-USD"

    async def test_11_incomplete_total_cannot_cut_or_reseed(self):
        await self.ladder(quote=None, ledger_overclaim_reanchor_seconds=0)
        first, = await self.cycle(0)
        self.stand_in.refuse_next(self.PLACE, 503, "server_error", is_carried_out=True)
        oid = await self.execute(first)
        self.assertEqual(self.UNKNOWN, self.connector.in_flight_orders[oid].exchange_order_id)
        self.stand_in.set_balance("USD", 60, 60)
        await self.connector._update_balances()
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertEqual(60, self.connector.get_balance("USD"))
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertFalse(self.connector.in_flight_orders)
        self.ctrl.config.enable_buys = False
        for t in (10, 300, 601):
            self.assertEqual([], await self.cycle(t))
            self.assertIsNone(self.ctrl._overclaim_since)
            self.assert_book([], 101, 0)
        self.ctrl.config.reseed_fund_from_wallet_once = True
        self.ctrl.config.enable_buys = True
        self.assertEqual([], await self.cycle(602))
        self.assertNotIn("last_reseed_token", self.ctrl._state)
        self.stand_in.set_balance("USD", 101, 101)
        await self.connector._update_balances()
        self.assertTrue(self.connector.is_total_complete("USD"))
        retry, = await self.cycle(603)
        self.assertEqual("0:101", self.ctrl._state["last_reseed_token"])
        await self.execute(retry)
        self.assert_book([(100, 1)], 101, 0)

    async def test_hour_of_refusals_keeps_the_share_and_the_purse(self):
        await self.ladder(quote=None, executor_refresh_time=60)
        # The strategy clock advances by an hour while the HTTP requests
        # share one real minute. Shorten the throttler's windows accordingly.
        for limit in self.connector._throttler._rate_limits:
            self.patch(limit, "time_interval", 0.05)
        times = [*range(0, 151, 15), 180, 240, 360, 600, 1080, 1980, 2880]
        sent = []
        for t in sorted(set(times) | {n - 1 for n in times if n} | set(range(60, 3601, 60)) | {3779}):
            actions = await self.cycle(t)
            if t in times:
                action, = actions
                cfg = action.executor_config
                self.assertEqual(("buy_100", 100, 1), (cfg.level_id, cfg.price, cfg.amount))
                self.refuse()
                sent.append(await self.execute(action, OrderState.FAILED))
                await self.connector._update_balances()
            else:
                self.assertEqual([], actions)
            self.assert_book([], 101, 0)
        final, = await self.cycle(3780)
        sent.append(await self.execute(final))
        self.assertEqual(len(times) + 1, len(set(sent)))
        self.assertEqual(sent, [order["client_order_id"] for order in self.sent_orders()])
        self.assertEqual([(3780, "buy_100", 100, 1)], self.history)
        self.assert_book([(100, 1)], 101, 0)


class TestCryptoComTogether(_PolledRun, CryptoComOrdersTestCase):
    async def test_fill_after_executor_report_blocks_the_old_plan_until_booked(self):
        await self.ladder(quote=202, buy_prices=[100, 80], buy_amounts_pct=[1, 1], enable_sells=False)
        near, far = await self.cycle(0)
        oid = await self.execute(near)
        self.assertEqual(D("1.25"), far.executor_config.amount)
        self.ctrl.executors_info = [self.executors[0].executor_info]
        self.stand_in.fill(oid, "0.4", 100, "0.4")
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        await self.execute(far, None)
        self.assertEqual(0, self.ctrl._pace["buy_80"].attempts)

        # The tracker shows the smaller hold already. The executor's previous
        # report still lacks the new fill and its fee.
        await self.ctrl.update_processed_data()
        self.assertEqual([], self.ctrl.determine_executor_actions())
        self.assertEqual({}, self.ctrl._plans)
        self.assert_book([(100, 1)], 202, 0)
        fresh, = await self.cycle(2)
        self.assertEqual((80, 1), (fresh.executor_config.price, fresh.executor_config.amount))
        second = await self.execute(fresh)
        self.assert_book([(100, 1), (80, 1)], "161.6", "0.4")
        self.assert_only_these_were_sent(oid, second)

    async def test_a_named_zero_returns_the_estimate_on_the_next_fill(self):
        await self.ladder(quote=None)
        action, = await self.cycle(0)
        oid = await self.execute(action)
        order = self.connector.in_flight_orders[oid]
        self.stand_in.fill(oid, "0.4", 100)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(1))
        self.assert_book([(100, 1)], "60.8", "0.4")
        self.assertEqual(D("0.2"), D(self.executors[0].get_custom_info()["native_fees"]["USD"]))

        self.stand_in.fill(oid, "0.6", 100)
        self.change_next_row(order, cumulative_fee="0")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        native = self.executors[0].get_custom_info()["native_fees"]
        self.assertEqual({"USD": D(0)}, {k: D(v) for k, v in native.items()})
        for t in (2, 3):
            self.assertEqual([], await self.cycle(t))
            self.assert_book([], 1, 1)
        rollup, = [r for r in self.ctrl._purse.records() if r["kind"] == "fills_rollup"]
        self.assertEqual((2, -100, 0), (rollup["fills_seen"], D(rollup["quote_delta_cum"]),
                                       D(rollup["fees_quote_cum"])))
        self.assert_only_these_were_sent(oid)

    async def test_partial_fill_outside_cancel_and_fill_during_price_outage(self):
        await self.ladder(quote=None, buy_cooldown_time=30)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.dialect.fee_token = "CRO"
        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.stand_in.fill(oid, "0.4", 100, "0.05")
            self.assertTrue(await self.read())
            self.assertEqual([], await self.cycle(1))
            self.assert_book([(100, 1)], 61, "0.4")
            self.stand_in.end_order(oid, self.dialect.CANCELED)
            self.assertTrue(await self.read())
            self.assertEqual([], await self.cycle(2))
            self.assertEqual("cancelled", self.executors[0].get_custom_info()["order_end"])
            self.assertEqual({"CRO": "0.05"}, self.executors[0].get_custom_info()["native_fees"])
        progress = self.ctrl._state["booked_fill_progress"][first.executor_config.id]
        self.assertEqual(D("0.05"), D(progress["native_fees"]["CRO"]))
        self.assertEqual(0, D(progress["fees"]))
        self.stand_in.set_balance("COIN", "3.4", "3.4")
        await self.connector._update_balances()
        sale, = await self.cycle(3)
        sell_id = await self.execute(sale)
        self.assert_book([(110, D("0.396"))], 61, "0.4")

        # Remove the book while the order poll continues. A missing exchange
        # fee becomes the connector's DEFAULT_FEES estimate in USD.
        self.connector.order_book_tracker._order_books.pop(self.PAIR)
        self.assertEqual([], await self.cycle(4))
        self.assertFalse(self.ctrl.processed_data["market_data_ready"])
        self.stand_in.fill(sell_id, "0.396", 110)
        self.assertTrue(await self.read())
        for t in (5, 6):
            self.assertEqual([], await self.cycle(t))
            self.assert_book([], "104.3422", "0.004")
            self.assertEqual(2, self.ctrl._purse.fills_seen_total())
        native = self.executors[1].get_custom_info()["native_fees"]
        self.assertEqual({"USD": D("0.2178")}, {k: D(v) for k, v in native.items()})
        await self.quote(101, 102)
        self.assertEqual([], await self.cycle(7))
        self.assertTrue(self.ctrl._buy_side_dirty)
        await self.connector._update_balances()
        buy, = await self.cycle(8)
        new_id = await self.execute(buy)
        self.assert_book([(100, D("1.033"))], "104.3422", "0.004")
        self.assert_only_these_were_sent(oid, sell_id, new_id)
        self.assertNotIn("unavailable_fees", self.ctrl._state)

    async def test_kill_then_go_on(self):
        await self.interrupted_run(reseed=False)

    async def test_kill_then_reseed(self):
        await self.interrupted_run(reseed=True)

    async def interrupted_run(self, *, reseed):
        await self.ladder(quote=None, ledger_overclaim_reanchor_seconds=0)
        action, = await self.cycle(0)
        path = self.ctrl.state_path
        marker = json.loads(path.read_text(encoding="utf-8"))["run"]
        oid = await self.execute(action)
        self.stand_in.fill(oid, "0.4", 100, "0.4")
        self.assertTrue(await self.read())
        self.assertEqual(D("0.4"), self.executors[0].executed_amount_base)
        self.assertEqual(0, D(json.loads(path.read_text(encoding="utf-8"))["owned_base"]))

        # Discard the running objects before the next booking. The connector
        # restores its saved order from SQLite. The ladder has only its files.
        self.recorder.stop()
        self.stand_in.set_balance("COIN", "0.4", "0.4")
        self.stand_in.set_balance("USD", "70", "70")
        self.dialect.only_accepts_cancels_of.add(oid)
        await self.restart()
        await self.quote(101, 102)
        await self.connector._status_polling_loop_fetch_updates()
        self.assertIn(oid, self.connector.in_flight_orders)
        md = MarketDataProvider({self.connector.name: self.connector})
        md.time = lambda: self.start_time + self.elapsed
        old = self.ctrl
        self.ctrl = type(old)(old.config, md, asyncio.Queue())
        self.ctrl._emit_structured = old._emit_structured
        self.addCleanup(self.ctrl.stop_awaiting_late_fills)
        self.attach_strategy()
        await self.ctrl.on_start()
        with self.assertLogs(self.ctrl.logger(), "ERROR") as logs:
            self.assertEqual([], await self.cycle(1))
            await self.until(lambda: oid in self.connector.accepted_cancellations)
            self.assertEqual([], await self.cycle(2))
        reports = [record.getMessage() for record in logs.records if "waiting for owner" in record.getMessage()]
        report, = reports
        self.assertEqual(report, self.ctrl.to_format_status()[0])
        self.assertEqual(report, self.ctrl.get_custom_info()["after_crash"])
        for fragment in (marker["id"], str(marker["started_at"]), "Purse 0 COIN, 101 USD",
                         "Wallet 0.4 COIN, 70 USD", "may be incomplete", f"{oid} BUY",
                         f"Open or unknown orders ['{oid}']", f"go_on {marker['id']}", "reseed_generation"):
            self.assertIn(fragment, report)
        self.assertEqual(1, len(self.stand_in.requests_for(self.dialect.CANCEL_PATH)))
        if reseed:
            self.ctrl.config.reseed_generation = 1
        else:
            self.ctrl.config.after_crash = f"go_on {marker['id']}"
        self.assertEqual([], await self.cycle(3))
        self.assertEqual(marker["id"], self.ctrl._state["run"]["id"])
        self.assertEqual({}, self.ctrl._plans)
        self.assert_book([(100, 1)], 101, 0)

        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        if reseed:
            self.assertEqual([], await self.cycle(4))
            self.assertEqual([], await self.cycle(4 + OrderExecutor._LATE_FILL_WAIT_S))
            self.assertNotIn("last_reseed_token", self.ctrl._state)
            await self.connector._update_balances()
            due, = await self.cycle(5 + OrderExecutor._LATE_FILL_WAIT_S)
            self.assertEqual("1:101", self.ctrl._state["last_reseed_token"])
            self.assert_book([], 70, 0)
        else:
            await self.connector._update_balances()
            due, = await self.cycle(4)
            self.assertNotIn("last_reseed_token", self.ctrl._state)
            self.assert_book([], 101, 0)
        self.assertEqual((100, D("0.693")), (due.executor_config.price, due.executor_config.amount))
        self.assertNotEqual(marker["id"], self.ctrl._state["run"]["id"])
        self.assertNotIn("waiting for owner", self.ctrl.to_format_status()[0])
        self.assert_only_these_were_sent(oid)
        replacement = await self.execute(due)
        self.assertNotEqual(oid, replacement)
        self.assert_only_these_were_sent(oid, replacement)
        self.assert_book([(100, D("0.693"))], 70 if reseed else 101, 0)


class TestCryptoComCosts(_PolledRun, CryptoComOrdersTestCase):
    TAKER_FEE = D("0.05")

    async def test_buy_rate_and_base_sell_fee_also_count_against_the_ceiling(self):
        self.dialect.instruments[0].update(quantity_decimals=6, qty_tick_size="0.000001")
        await self.connector._update_trading_rules()
        await self.ladder(quote=210, base=2, bid=104, ask=106, total_amount_quote=D(200),
                          max_fund_value_quote=D(210), buy_prices=[100, 80], buy_amounts_pct=[1, 1],
                          sell_prices=[110, 120], sell_amounts_pct=[1, 1])
        self.assertEqual(self.TAKER_FEE, self.connector.buy_reserve_rate(self.PAIR))
        actions = await self.cycle(0)
        expected = [(100, D("0.5")), (80, D("0.625")), (110, D("0.476190")), (120, D("0.476190"))]
        self.assertEqual(expected, [(a.executor_config.price, a.executor_config.amount) for a in actions])
        for action in actions:
            await self.execute(action)
        self.assertEqual([], await self.cycle(1))
        self.assert_book(expected, 210, 2)
        p = self.ctrl.processed_data
        self.assertEqual(D(105), p["active_buy_reserved_quote"])
        self.assertEqual(D("0.999999"), p["active_sell_reserved_base"])
        self.assertEqual(D("0.000105"), p["deploy_headroom_quote"])


class TestNoReserveRate(_PolledRun, CryptoComOrdersTestCase):
    TAKER_FEE = D("0.03")

    async def test_taker_estimate_sets_the_buy_cost_when_the_connector_has_no_reserve_rate(self):
        # The connector cannot compute its floor without a DEFAULT_FEES entry.
        AllConnectorSettings.get_connector_settings().pop("crypto_com")
        await self.restart()
        self.assertIsNone(self.connector.buy_reserve_rate(self.PAIR))
        await self.ladder(quote=206, buy_prices=[100, 80], buy_amounts_pct=[1, 1])
        actions = await self.cycle(0)
        self.assertEqual([(100, 1), (80, D("1.25"))],
                         [(a.executor_config.price, a.executor_config.amount) for a in actions])
        self.assertEqual(206, sum(self.ctrl._order_cost(TradeType.BUY, a.executor_config.amount,
                                                       a.executor_config.price) for a in actions))
        pending = [OrderExecutor(self.strategy, action.executor_config) for action in actions]
        self.executors = pending
        self.assertEqual([], await self.cycle(1))
        self.assertEqual(206, self.ctrl.processed_data["active_buy_reserved_quote"])
        self.assertEqual(0, self.ctrl.processed_data["owned_quote_free"])
        self.executors = []
        # As documented, this connector refuses locally without the floor.
        for action in actions:
            await self.execute(action, OrderState.FAILED)
        self.assert_only_these_were_sent()
        self.assert_book([], 206, 0)


class TestNonkycTogether(_NonkycRun, FileBooks):
    async def test_balance_replaced_between_proposal_and_send(self):
        self.start_ladder(self.market, self.NONKYC_PAIR, D("100.2"), 0, fee_rate=D("0.002"))
        await self.tick_ladder(0)
        buy, = self.nonkyc.orders.values()
        self.nonkyc.add_trade(buy, D(1), self.nonkyc._now_ms())
        buy["trades"][0]["totalWithFee"] = "100.2"
        buy.update(isActive=False, status="Filled")
        await self.read_order(buy)
        sale, = await self.cycle(21)
        self.assertEqual(("sell_110", 1), (sale.executor_config.level_id, sale.executor_config.amount))
        await self.push_balances("XMR")
        vetoed = await self.send(sale)
        self.assertEqual("not_sent", vetoed.get_custom_info()["order_end"])
        self.assertEqual(0, self.ctrl._pace["sell_110"].attempts)
        self.patch(self.market, "SHORT_POLL_INTERVAL", 1.0)
        self.nonkyc.refuse_next(nonkyc_constants.USER_BALANCES_PATH_URL, 503, "unavailable")
        requests = self.balance_requests()
        self.assertEqual([], await self.cycle(22))
        self.assertEqual(requests + 1, self.balance_requests())
        self.assertIsNone(self.market.balance_generation("XMR"))
        self.assert_resting([])
        await self.tick_ladder(23)
        self.assertEqual(requests + 2, self.balance_requests())
        self.assertGreater(self.market.balance_generation("XMR"), self.ctrl._last_fill_wall)
        self.assertEqual([(0, "buy", 100, 1), (23, "sell", 110, 1)], self.history)
        self.assert_resting([("sell", 110, 1)])
        self.assertEqual(2, len(self.nonkyc.bodies(nonkyc_constants.CREATE_ORDER_PATH_URL)))

    async def test_a_stream_update_during_the_refresh_invalidates_the_balance(self):
        self.start_ladder(self.market, self.NONKYC_PAIR, D("100.2"), 1, fee_rate=D("0.002"),
                          post_refresh_settle_seconds=2)
        await self.tick_ladder(0)
        self.assert_resting([("buy", 100, 1), ("sell", 110, 1)])
        buy, = (o for o in self.nonkyc.orders.values() if o["side"] == "buy")
        self.nonkyc.add_trade(buy, D(1), self.nonkyc._now_ms())
        buy["trades"][0]["totalWithFee"] = "100.2"
        buy.update(isActive=False, status="Filled")
        await self.read_order(buy)
        requests = self.balance_requests()
        await self.tick_ladder(20)
        self.assertEqual((20, "cancel", 110, 1), self.history[-1])
        self.assert_resting([])
        self.assertEqual(requests + 1, self.balance_requests())
        self.assertIsNone(self.market.balance_generation("XMR"))

        self.assertEqual([], await self.cycle(21))
        self.assertTrue(self.ctrl._sell_side_dirty)
        self.assertEqual(requests + 2, self.balance_requests())
        self.assertGreater(self.market.balance_generation("XMR"), self.ctrl._last_fill_wall)
        self.assertIsNotNone(self.ctrl._refresh_wave["sell"]["balance_refresh_ts"])
        # Another push arrives after the wave's one post-cancel request.
        await self.push_balances("XMR")
        await self.tick_ladder(22)
        self.assertEqual(requests + 3, self.balance_requests())
        self.assertEqual([0], self.polls)
        self.assertEqual((22, "sell", 110, 2), self.history[-1])
        self.assert_resting([("sell", 110, 2)])
        self.assertEqual((0, 2), (D(self.ctrl._state["owned_quote"]), D(self.ctrl._state["owned_base"])))

    async def test_one_day_of_the_nonkyc_ladder(self):
        path = Path(__file__).resolve().parents[4] / "controllers/market_making/conf_range_inventory_ladder.yml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertEqual(("nonkyc", self.NONKYC_PAIR), (config["connector_name"], config["trading_pair"]))
        settings = {key: config[key] for key in (
            "total_amount_quote", "max_fund_value_quote", "ledger_funded_budgets", "use_wallet_balance",
            "claimed_base_value_quote", "allow_initialize_with_unavailable_wallet_funds", "buy_prices",
            "sell_prices", "buy_amounts_pct", "sell_amounts_pct", "event_refresh_enabled", "executor_refresh_time",
            "cooldown_time", "min_order_quote", "allow_partial_levels", "passive_order_placement",
            "max_session_duration_hours", "cancel_orders_on_session_end", "max_market_data_unavailable_seconds",
            "cancel_orders_on_market_data_hard_pause")}
        await self.book_at(328, 330)
        self.start_ladder(self.market, self.NONKYC_PAIR, None, None, **settings,
                          buy_cooldown_time=None, sell_cooldown_time=None, fee_rate=D("0.002"))
        self.assertEqual(D("0.0015"), self.market.buy_reserve_rate(self.NONKYC_PAIR))
        # Freeze the previous event policy's expected orders in lot units.
        # These are the reference vectors from the original replay calculation,
        # not a capture of a live account or of an earlier binary.
        def orders(side, prices, lots):
            return [(side, D(price), D(count) / 10000) for price, count in zip(prices, lots, strict=True)]

        buys = [327, 324, 321, 318, 315, 312, 305]
        sells = ["331.5", 337, 340, 345, 350, 355, 360, 370, 380]
        opening_buys = orders("buy", buys, [398, 803, 811, 3275, 2892, 834, 426])
        opening_sells = orders("sell", sells, [434, 868, 868, 1736, 1736, 868, 868, 868, 868])
        after_buy = orders("sell", sells, [453, 906, 906, 1812, 1812, 906, 906, 906, 906])
        after_cooldown = orders("buy", buys, [380, 768, 775, 3132, 2767, 798, 408])
        after_timer = orders("buy", buys[1:], [803, 811, 3275, 2892, 834, 426])
        filled, paid = D("0.0398"), D("13.0406292")
        opening_purse = (D("300.0178"), D("0.9118"))
        after_fill = (D("286.9771708"), D("0.9516"))
        # Incorporate a fill, its opposite refresh, the hour cooldown and the
        # two 12-hour timers. With an unchanged book the second timer is quiet.
        expected = {
            0: opening_buys + opening_sells,
            7200: [("cancel", p, q) for _, p, q in opening_sells],
            7201: after_buy,
            10800: [("cancel", p, q) for _, p, q in opening_buys[1:]],
            10801: after_cooldown,
            43200: [("cancel", p, q) for _, p, q in after_cooldown],
            43201: after_timer,
        }
        ticks = set(range(0, 86401, 60)) | {t + dt for t in expected for dt in (-1, 0, 1) if t + dt >= 0}
        # The connector clock starts 40 seconds into a 120-second bucket.
        scheduled = list(range(80, 86401, 120))
        ticks.update(scheduled)
        for t in sorted(ticks):
            if t == 7200:
                first = next(iter(self.nonkyc.orders.values()))
                self.nonkyc.add_trade(first, filled, self.nonkyc._now_ms())
                first["trades"][0]["totalWithFee"] = str(paid)
                first.update(isActive=False, status="Filled")
                await self.read_order(first)
            if t == 43200:
                await self.book_at(327, 331)
            start = len(self.history)
            requests = self.balance_requests()
            await self.tick_ladder(t)
            if t in (7200, 7201):
                self.assertNotIn(t, self.polls)
                self.assertEqual(requests + 1, self.balance_requests())
                if t == 7200:
                    self.assertIsNone(self.market.balance_generation("XMR"))
                else:
                    self.assertGreater(self.market.balance_generation("XMR"), self.ctrl._last_fill_wall)
            self.assertEqual([(t, *order) for order in expected.get(t, [])], self.history[start:], t)
            state = self.ctrl._state
            self.assertEqual(opening_purse if t < 7200 else after_fill,
                             (D(state["owned_quote"]), D(state["owned_base"])), t)
        self.assertEqual([0, *scheduled], self.polls)
        self.assert_resting(after_timer + after_buy)
        self.assertEqual([(side, p, q) for orders in expected.values() for side, p, q in orders if side != "cancel"],
                         [(body["side"], D(body["price"]), D(body["quantity"]))
                          for body in self.nonkyc.bodies(nonkyc_constants.CREATE_ORDER_PATH_URL)])
        rollup, = [r for r in self.ctrl._purse.records() if r["kind"] == "fills_rollup"]
        self.assertEqual((filled, -paid, filled * 327 * D("0.002"), 1),
                         (D(rollup["base_delta_cum"]), D(rollup["quote_delta_cum"]),
                          D(rollup["fees_quote_cum"]), rollup["fills_seen"]))

    async def book_at(self, bid, ask):
        self.nonkyc.prices.update(bids=D(bid), asks=D(ask))
        tracker = self.market.order_book_tracker
        tracker._order_books[self.NONKYC_PAIR] = await self.market._orderbook_ds.get_new_order_book(self.NONKYC_PAIR)
