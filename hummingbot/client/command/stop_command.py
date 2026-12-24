import platform
import threading
from typing import TYPE_CHECKING

from hummingbot.core.utils.async_utils import safe_ensure_future

if TYPE_CHECKING:
    from hummingbot.client.hummingbot_application import HummingbotApplication  # noqa: F401


class StopCommand:
    def stop(self,  # type: HummingbotApplication
             skip_order_cancellation: bool = False):
        if threading.current_thread() != threading.main_thread():
            self.ev_loop.call_soon_threadsafe(self.stop, skip_order_cancellation)
            return
        self.trading_core.announce_stop(
            safe_ensure_future(self.stop_loop(skip_order_cancellation), loop=self.ev_loop))

    async def stop_loop(self,  # type: HummingbotApplication
                        skip_order_cancellation: bool = False):
        self.logger().info("stop command initiated.")
        self.notify("\nWinding down...")

        # Restore App Nap on macOS.
        if platform.system() == "Darwin":
            import appnope
            appnope.nap()

        async with self.trading_core.stopping() as record:
            await self.trading_core.stop_trading(skip_order_cancellation)
            await self.trading_core.close_down()

        what_is_left = record.what_is_left()
        if what_is_left:
            self.notify(f"\nNot everything went well during the stop:\n{what_is_left}")
        if not record.stop_complete:
            # The caller of a synchronous stop gets this as its answer
            raise RuntimeError(f"The stop is not complete. {'; '.join(record.error_texts)}")
        self.notify("Hummingbot stopped.")
