#!/usr/bin/env python

import asyncio
from typing import TYPE_CHECKING

from hummingbot.client.command.stop_command import revoke_start
from hummingbot.core.utils.async_utils import safe_ensure_future

if TYPE_CHECKING:
    from hummingbot.client.hummingbot_application import HummingbotApplication  # noqa: F401


class ExitCommand:
    def exit(self,  # type: HummingbotApplication
             force: bool = False):
        safe_ensure_future(self.exit_loop(force), loop=self.ev_loop)

    async def exit_loop(self,  # type: HummingbotApplication
                        force: bool = False):
        revoke_start(self)
        async with self.trading_core.stopping() as record:
            # Stop strategy FIRST to prevent new orders during shutdown
            success = await self.trading_core.stop_trading(skip_order_cancellation=force)
            if force is False:
                if not success:
                    # The connectors and the recorder stay, so that another "exit" can cancel what is left.
                    self.notify('Wind down process terminated: Failed to cancel all outstanding orders. '
                                f'\n{record.what_is_left()}'
                                '\nYou may need to manually cancel remaining orders by logging into your chosen exchanges'
                                '\n\nTo force exit the app, enter "exit -f"')
                    return
                # Freeze screen 1 second for better UI
                await asyncio.sleep(1)

            # Keep recorder listeners through cancellation, then close this run before exit.
            await self.trading_core.close_down()
            if force is False and not record.stop_complete:
                # The end of the process would also end what another "exit" can still make up for.
                self.notify('Wind down process terminated: Failed to shut everything down. '
                            f'\n{record.what_is_left()}'
                            '\n\nEnter "exit" to try again. To force exit the app, enter "exit -f"')
                return

        what_is_left = record.what_is_left()
        if what_is_left:
            self.notify(f"\nNot everything went well during the stop:\n{what_is_left}")

        if self.trading_core.gateway_monitor is not None:
            self.trading_core.gateway_monitor.stop_monitor()

        self.notify("Winding down notifiers...")
        for notifier in self.trading_core.notifiers:
            notifier.stop()

        self.app.exit()
        self.mqtt_stop()
