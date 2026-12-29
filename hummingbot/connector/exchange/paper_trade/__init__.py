from typing import List

from hummingbot.client.config.config_helpers import get_connector_class
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker


def get_order_book_tracker(connector_name: str, trading_pairs: List[str]) -> OrderBookTracker:
    conn_setting = AllConnectorSettings.get_connector_settings()[connector_name]
    try:
        connector_instance = conn_setting.non_trading_connector_instance_with_default_configuration(
            trading_pairs=trading_pairs)
        return connector_instance.order_book_tracker
    except Exception as exception:
        raise Exception(f"Connector {connector_name} OrderBookTracker class not found ({exception})")


def create_paper_trade_market(exchange_name: str, trading_pairs: List[str]):
    """
    Paper trading takes the prices of the exchange, but has no keys. So an exchange whose class says that its prices need
    keys is refused, before anything is built. Most classes say nothing about that. They give their prices to everybody.
    """
    connector_class = get_connector_class(exchange_name)
    if getattr(connector_class, "MARKET_DATA_NEEDS_KEYS", False) is True:
        raise ValueError(
            f"The exchange {exchange_name} gives prices only to a signed request, "
            f"so paper trading on it is not possible.")
    tracker = get_order_book_tracker(connector_name=exchange_name, trading_pairs=trading_pairs)
    return PaperTradeExchange(tracker,
                              connector_class,
                              exchange_name=exchange_name)
