import asyncio
import threading
import time
from typing import TYPE_CHECKING, Optional

from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.remote_iface.mqtt import MQTTGateway

if TYPE_CHECKING:
    from hummingbot.client.hummingbot_application import HummingbotApplication  # noqa: F401


SUBCOMMANDS = ['start', 'stop', 'restart']


class MQTTCommand:
    _mqtt_sleep_rate_connection_check: float = 1.0
    _mqtt_sleep_rate_autostart_retry: float = 10.0
    # The start that owns the bridge. A stop or a newer start takes this away from it, also while it waits to retry.
    _mqtt_current_start: Optional[object] = None

    def mqtt_start(self,  # type: HummingbotApplication
                   timeout: float = 30.0
                   ):
        if threading.current_thread() != threading.main_thread():
            self.ev_loop.call_soon_threadsafe(self.mqtt_start, timeout)
            return
        safe_ensure_future(self.start_mqtt_async(timeout=timeout),
                           loop=self.ev_loop)

    def mqtt_stop(self,  # type: HummingbotApplication
                  ):
        if threading.current_thread() != threading.main_thread():
            self.ev_loop.call_soon_threadsafe(self.mqtt_stop)
            return
        safe_ensure_future(self.stop_mqtt_async(),
                           loop=self.ev_loop)

    def mqtt_restart(self,  # type: HummingbotApplication
                     timeout: float = 30.0
                     ):
        if threading.current_thread() != threading.main_thread():
            self.ev_loop.call_soon_threadsafe(self.mqtt_restart, timeout)
            return
        safe_ensure_future(self.restart_mqtt_async(timeout=timeout),
                           loop=self.ev_loop)

    async def start_mqtt_async(self,  # type: HummingbotApplication
                               timeout: float = 30.0
                               ):
        if self._mqtt is None:
            this_start = self._mqtt_current_start = object()
            while self._mqtt_current_start is this_start:
                try:
                    start_t = time.time()
                    self.logger().info('Connecting MQTT Bridge...')
                    self._mqtt = MQTTGateway(self)
                    self._mqtt.start()
                    if self._forward_market_events:
                        # The gateway that had the forwarder was stopped, or there was none when the strategy started.
                        self._mqtt.start_market_events_fw()
                    while self._mqtt_current_start is this_start:
                        if time.time() - start_t > timeout:
                            raise Exception(
                                f'Connection timed out after {timeout} seconds')
                        if self._mqtt.health:
                            self.logger().info('MQTT Bridge connected with success.')
                            break
                        await asyncio.sleep(self._mqtt_sleep_rate_connection_check)
                    break
                except Exception as e:
                    if self.client_config_map.mqtt_bridge.mqtt_autostart:
                        s = self._mqtt_sleep_rate_autostart_retry
                        self.logger().error(
                            f'Failed to connect MQTT Bridge: {str(e)}. Retrying in {s} seconds.')
                        self.notify(
                            f'MQTT Bridge failed to connect to the broker, retrying in {s} seconds.'
                        )
                    else:
                        self.logger().error(
                            f'Failed to connect MQTT Bridge: {str(e)}')
                        self.notify('MQTT Bridge failed to connect to the broker.')
                    # Guard against a failed construct/connect leaving _mqtt as None
                    # (the aiomqtt gateway can raise before it is assigned).
                    if self._mqtt is not None:
                        self._mqtt.stop()
                        self._mqtt = None

                    if self.client_config_map.mqtt_bridge.mqtt_autostart:
                        await asyncio.sleep(self._mqtt_sleep_rate_autostart_retry)
                    else:
                        break

        else:
            self.logger().warning("MQTT Bridge is already running!")
            self.notify('MQTT Bridge is already running!')

    async def stop_mqtt_async(self,  # type: HummingbotApplication
                              ):
        self._mqtt_current_start = None
        if self._mqtt is not None:
            try:
                self._mqtt.stop()
                self._mqtt = None
                self.logger().info("MQTT Bridge disconnected")
                self.notify('MQTT Bridge disconnected')
            except Exception as e:
                self.logger().error(f'Failed to stop MQTT Bridge: {str(e)}')
        else:
            self.logger().error("MQTT is already stopped!")
            self.notify('MQTT Bridge is already stopped!')

    async def restart_mqtt_async(self,  # type: HummingbotApplication
                                 timeout: float = 2.0
                                 ):
        await self.stop_mqtt_async()
        await self.start_mqtt_async(timeout)
