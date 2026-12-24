from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock

from hummingbot.client.command.lphistory_command import LPHistoryCommand
from hummingbot.model import get_declarative_base
from hummingbot.model.range_position_update import RangePositionUpdate


class LPHistoryCommandTest(IsolatedAsyncioWrapperTestCase):
    """A transaction fee that could not be converted is stored as None. It must not be shown as zero."""

    def setUp(self):
        super().setUp()
        get_declarative_base()  # registers every model, so that the mappers resolve
        self.command = LPHistoryCommand()
        self.command.notify = MagicMock()
        self.command._get_current_price = AsyncMock(return_value=Decimal("100"))

    @staticmethod
    def update(action, fee):
        return RangePositionUpdate(
            hb_id=f"range-{action}", timestamp=1640001112000, tx_hash="tx", token_id=0, trade_fee={},
            market="meteora/clmm", order_action=action, trading_pair="SOL-USDC", position_address="position-1",
            mid_price=100.0, base_amount=1.0, quote_amount=100.0, trade_fee_in_quote=fee)

    async def report(self, add_fee, remove_fee):
        lines = []
        updates = [self.update("ADD", add_fee), self.update("REMOVE", remove_fee)]
        await self.command._report_pair_performance(lines, "meteora/clmm", "SOL-USDC", updates)
        return "\n".join(lines)

    def test_the_list_tells_an_unavailable_fee_from_a_zero_fee(self):
        shown = {}
        for fee in (None, 0.0, 0.15):
            self.command._list_lp_updates([self.update("ADD", fee)])
            shown[fee] = self.command.notify.call_args.args[0].splitlines()[-1].split()[-1]
        self.assertEqual({None: "n/a", 0.0: "-", 0.15: "0.150000"}, shown)

    async def test_the_report_says_that_an_unavailable_fee_is_left_out(self):
        report = await self.report(add_fee=None, remove_fee=0.15)
        self.assertRegex(report, r"Transaction fees\s+0\.150000 USDC")
        self.assertRegex(report, r"Net P&L\s+-0\.150000 USDC")
        self.assertIn("1 transaction fee(s) could not be converted to USDC", report)

    async def test_the_report_has_no_such_note_when_every_fee_is_known(self):
        report = await self.report(add_fee=0.0, remove_fee=0.15)
        self.assertRegex(report, r"Transaction fees\s+0\.150000 USDC")
        self.assertNotIn("could not be converted", report)

    def test_the_json_history_passes_an_unavailable_fee_on_as_none(self):
        self.assertIsNone(self.command._lp_update_to_json(self.update("ADD", None))["trade_fee_in_quote"])
        self.assertEqual(0.0, self.command._lp_update_to_json(self.update("ADD", 0.0))["trade_fee_in_quote"])
