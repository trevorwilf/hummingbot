"""Ten minutes of read-only diagnostics using the dashboard's trading connector."""

import asyncio
import math
import re
from time import monotonic
from typing import Literal

from pydantic import Field, field_validator

from hummingbot.connector.exchange.webull import webull_constants as WEBULL
from hummingbot.connector.exchange.webull.webull_exchange import _number_or_nan, _rows, _rows_in
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.core.data_type.common import MarketDict
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase

CHECK_DURATION = 600
SAMPLE_INTERVAL = 30
WEBULL_READ_INTERVAL = 60
WEBULL_ORDER_SPACING = 2.5  # One list per two seconds, plus the throttler's safety margin.


class ExchangeCheckConfig(ControllerConfigBase):
    controller_name: Literal["exchange_check"] = "exchange_check"
    controller_type: Literal["generic"] = "generic"
    connector_name: Literal["robinhood", "webull", "crypto_com"]
    trading_pairs: list[str] = Field(min_length=1, max_length=2)

    @field_validator("trading_pairs")
    @classmethod
    def validate_pairs(cls, pairs):
        if len(set(pairs)) != len(pairs) or any(
                pair == "USD-USD" or not re.fullmatch(r"[A-Z0-9]+-USD", pair) for pair in pairs):
            raise ValueError("Choose one or two distinct USD pairs such as BTC-USD.")
        return pairs

    def update_markets(self, markets: MarketDict) -> MarketDict:
        return markets.add_or_update(self.connector_name, *self.trading_pairs)


def _yes(value):
    return "yes" if value else "no"


class ExchangeCheck(ControllerBase):
    def __init__(self, config: ExchangeCheckConfig, market_data_provider, actions_queue, update_interval=1.0):
        super().__init__(config, market_data_provider, actions_queue, update_interval)
        self._started = None
        self._sample = -1
        self._complete = False
        self._readiness = None
        self._rules_shown = set()
        self._balance_snapshot = None
        self._last_balance_at = None
        self._webull_due = 0.0

    def determine_executor_actions(self):
        return []

    def to_format_status(self):
        state = "complete" if self._complete else "running"
        return [f"{self.config.connector_name} read-only check {state}"]

    async def control_task(self):
        # The usual controller loop waits for ready, hiding precisely the failures we want to see.
        # Stay idle when done. The dashboard script restarts terminated controllers.
        if self._complete:
            return
        now = monotonic()
        if self._started is None:
            self._started = now
        deadline = self._started + CHECK_DURATION
        remaining = deadline - now
        if remaining > 0:
            limit = asyncio.timeout(remaining)
            try:
                async with limit:
                    await self._check(now)
            except Exception:
                # RunnableBase would log the exception and traceback, possibly including private data.
                if not limit.expired() and monotonic() < deadline:
                    self.logger().warning("Exchange check could not read the connector.")
            if not limit.expired() and monotonic() < deadline:
                return
        self._complete = True
        self._balance_snapshot = None
        self.logger().info(f"{self.config.connector_name} check complete.")

    async def _check(self, now):
        sample = int((now - self._started) // SAMPLE_INTERVAL)
        name = self.config.connector_name
        try:
            connector = self.market_data_provider.get_connector(name)
        except ValueError:
            self._show_readiness(None)
            return
        self._show_readiness(connector)

        # _balances_asked_at advances even on a cancelled poll, which can leave
        # _are_balances_good true. Only _apply_balances replaces the balance map.
        # Compare by identity between samples, even when the amounts are unchanged.
        good = (connector._has_read_balances and connector._are_balances_good
                and math.isfinite(connector._balances_asked_at))
        if good:
            pending = connector._balance_lock.locked()
            if connector._account_balances is not self._balance_snapshot:
                self._balance_snapshot = connector._account_balances
                self._last_balance_at = None if pending else connector._balances_asked_at
            good = self._last_balance_at is not None and (
                pending or self._last_balance_at == connector._balances_asked_at)
        new_sample = sample != self._sample
        if new_sample:
            self._sample = sample
            for pair in self.config.trading_pairs:
                self._show_market(connector, pair)
            self._show_balances(connector, good)
        if connector._is_account_refused:
            if new_sample:
                self.logger().warning("Authentication refused.")
            return
        if name == WEBULL.EXCHANGE_NAME:
            if not connector._is_account_confirmed:
                return
            if now >= self._webull_due:
                await self._show_webull(connector)
        elif name == "robinhood" and not connector._has_read_balances:
            return  # Otherwise the order lookup would itself start a balance poll.
        if not new_sample:
            return
        for index, pair in enumerate(self.config.trading_pairs):
            # Keep the connector's full list validation for each pair. Space Webull's
            # requests outside its per-list timeout, including after a failed first read.
            if index and name == WEBULL.EXCHANGE_NAME:
                await asyncio.sleep(WEBULL_ORDER_SPACING)
            if connector._is_account_refused or self.terminated.is_set():
                return
            if name == WEBULL.EXCHANGE_NAME and not connector._is_account_confirmed:
                return
            try:
                has_order = bool(await connector.open_order_ids_on_exchange(pair))
            except Exception:
                self.logger().warning(f"{pair} open orders could not be read.")
            else:
                self.logger().info(f"{pair} open_order={_yes(has_order)}")

    def _show_readiness(self, connector):
        if self._readiness == "ready":
            return
        if connector is None:
            state = "waiting for the connector"
        elif connector.ready:
            state = "ready"
        else:
            # Only fixed status names. Other entries can describe individual saved orders.
            status = connector.status_dict
            missing = [key for key in ("symbols_mapping_initialized", "order_books_initialized", "account_balance",
                                       "trading_rule_initialized", "user_stream_initialized") if not status[key]]
            state = f"waiting for {', '.join(missing)}"
        if state != self._readiness:
            self._readiness = state
            self.logger().info(f"{self.config.connector_name} {state}.")

    def _show_market(self, connector, pair):
        rule = connector.trading_rules.get(pair)
        if rule is None:
            self.logger().warning(f"{pair} waiting for trading rule.")
        elif pair not in self._rules_shown:
            self.logger().info(
                f"{pair} price_step={rule.min_price_increment:f} amount_step={rule.min_base_amount_increment:f} "
                f"min_amount={rule.min_order_size:f} min_value={rule.min_notional_size:f}")
            self._rules_shown.add(pair)

        quote = connector._orderbook_ds.quote_to_show(pair)
        if quote is not None and rule is not None:
            # get_price rounds both sides down to the pair's price step.
            bid = connector.quantize_order_price(pair, quote.book._best_bid)
            ask = connector.quantize_order_price(pair, quote.book._best_ask)
            if bid > 0 and ask > 0:
                self.logger().info(f"{pair} bid={bid.normalize():f} ask={ask.normalize():f} age={quote.age:.1f}s")
                return
        last = connector._last_good_quote(pair)
        age = "" if last is None else f" Last quote age={last.age:.1f}s."
        self.logger().warning(f"{pair} no usable price.{age}")

    def _show_balances(self, connector, good):
        age = "unavailable" if self._last_balance_at is None else f"{monotonic() - self._last_balance_at:.1f}s"
        if not good:
            self.logger().warning(f"balances_read=no last_good_age={age}")
            return
        assets = ["USD"] + [pair.split("-")[0] for pair in self.config.trading_pairs]
        flags = " ".join(f"{asset}={_yes(connector.get_balance(asset) > 0)}" for asset in assets)
        self.logger().info(f"balances_read=yes last_good_age={age} {flags}")

    async def _show_webull(self, connector):
        # Try again on the next tick if close to a regular poll. Allow for the poll's
        # 2.5s timeout and both 2s limits, and leave a full interval after our own timeout.
        # An outstanding hold can trigger an earlier poll as soon as its outcome is known.
        window = connector.ORDER_POLL_INTERVAL
        age = monotonic() - connector._balances_asked_at
        if (connector._balances_turn.locked() or connector._holds
                or not window <= age < connector.BALANCE_POLL_INTERVAL - 2 * window):
            return

        # The normal poll retains neither the original cash fields nor the non-crypto rows.
        # Use the same signed reads and throttler, without applying anything to the connector.
        flags = []
        try:
            async with asyncio.timeout(window):
                account = await connector._get_account_id()
                answer = await connector._signed_get(WEBULL.BALANCES_PATH_URL, account_id=account)
                flags = self._webull_cash_flags(answer)
                positions = await connector._signed_get(WEBULL.POSITIONS_PATH_URL, account_id=account)
            types = [row.get("instrument_type") for row in _rows(positions)]
            if not all(isinstance(kind, str) and kind.strip() for kind in types):
                raise PolledAnswerIncompleteError("Incomplete position type.")
            other = sum(kind != WEBULL.WEBULL_POSITION_TYPE for kind in types)
            flags.append(f"non_crypto_positions={other}")
        except PolledAnswerIncompleteError:
            self.logger().warning("Webull balance or position answer is incomplete.")
        except Exception:
            self.logger().warning("Webull balance details could not be read.")
        finally:
            self._webull_due = monotonic() + WEBULL_READ_INTERVAL
        if flags:
            self.logger().info(f"webull {' '.join(flags)}")

    def _webull_cash_flags(self, answer):
        try:
            currencies = _rows_in(answer, "account_currency_assets")
            usd, = [row for row in currencies if row.get("currency") == WEBULL.WEBULL_CURRENCY]
        except (PolledAnswerIncompleteError, ValueError):
            self.logger().warning("Webull balance answer needs exactly one USD row.")
            usd = {}
        power = _number_or_nan(usd, "buying_power")
        cash = _number_or_nan(usd, "cash_balance")
        frozen = _number_or_nan(usd, "frozen_amount")
        flags = [f"buying_power={_yes(power.is_finite())}", f"frozen_amount={_yes(frozen.is_finite())}"]
        if power.is_finite() and cash.is_finite():
            flags.append(f"buying_power>cash_balance={_yes(power > cash)}")
        if frozen.is_finite():
            flags.append(f"frozen_amount>0={_yes(frozen > 0)}")
        return flags
