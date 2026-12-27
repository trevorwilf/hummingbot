#!/bin/sh
# Folders and first settings of the Hummingbot stack without a VPN. Runs as root in a container of its own (hummingbot-seed),
# at every start of the stack. It never writes over a file, and opens nothing to other users of the NAS.
set -eu
umask 027
BASE=${1:-/humming_dir}
BOTS="$BASE/api/data/bots"
MASTER="$BOTS/credentials/master_account"

for folder in hummingbot/conf hummingbot/logs hummingbot/data hummingbot/certs hummingbot/scripts hummingbot/controllers \
              postgres/data emqx/data emqx/log dashboard purse_panel; do
  mkdir -p "$BASE/$folder"
done
mkdir -p "$MASTER/connectors" "$BOTS/instances" "$BOTS/archived" "$BOTS/controllers" "$BOTS/scripts" \
         "$BOTS/conf/controllers" "$BOTS/conf/scripts" "$BOTS/gateway-files/certs" "$BOTS/data"

# Without this file Docker would make a folder of that name. Nobody can log in with it: dashboard_login.py sets the login.
[ -s "$BASE/dashboard/credentials.yml" ] || printf 'credentials:\n  usernames: {}\ncookie:\n  expiry_days: 0\n  key: %s\n  name: hummingbot_us\n' \
  "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" > "$BASE/dashboard/credentials.yml"
[ -s "$BASE/purse_panel/purse_panel.py" ] || { echo "[us-seed] ERROR: purse_panel/purse_panel.py is missing"; exit 1; }

# The settings that every new bot starts with. The password of the database is not in here: the database asks for none from inside
# the network that they share, and nobody else gets in there.
CLIENT="$BASE/hummingbot/conf/conf_client.yml"
[ -s "$CLIENT" ] || cat > "$CLIENT" <<'__CONF_CLIENT__'
instance_id: null
fetch_pairs_from_all_exchanges: false
log_level: INFO
debug_console: false
strategy_report_interval: 900.0
logger_override_whitelist:
- hummingbot.strategy.arbitrage
- hummingbot.strategy.cross_exchange_market_making
- conf
log_file_path: /home/hummingbot/logs
kill_switch_mode: {}
autofill_import: disabled
mqtt_bridge:
  mqtt_host: 127.0.0.1
  mqtt_port: 1883
  mqtt_username: ''
  mqtt_password: ''
  mqtt_namespace: hbot
  mqtt_ssl: false
  mqtt_logger: true
  mqtt_notifier: true
  mqtt_commands: true
  mqtt_events: true
  mqtt_external_events: true
  mqtt_autostart: true
send_error_logs: false
db_mode:
  db_engine: postgresql+psycopg2
  db_host: 127.0.0.1
  db_port: 5432
  db_name: hummingbot_api
  db_username: hbot
  db_password: not-asked-for-from-127.0.0.1
balance_asset_limit: {}
manual_gas_price: 50.0
gateway:
  gateway_api_host: 127.0.0.1
  gateway_api_port: '15888'
  gateway_use_ssl: false
anonymized_metrics_mode: {}
rate_oracle_source:
  name: coinbase_advanced_trade
global_token:
  global_token_name: USD
  global_token_symbol: $
rate_limits_share_pct: 100.0
commands_timeout:
  create_command_timeout: 10.0
  other_commands_timeout: 30.0
tables_format: psql
paper_trade:
  paper_trade_exchanges:
  - kraken
  - coinbase_advanced_trade
  paper_trade_account_balance:
    BTC: 1.0
    USD: 100000.0
    USDC: 100000.0
    ETH: 20.0
tick_size: 1.0
market_data_collection:
  market_data_collection_enabled: true
  market_data_collection_interval: 60
  market_data_collection_depth: 20
__CONF_CLIENT__
[ -s "$MASTER/conf_client.yml" ] || cp "$CLIENT" "$MASTER/conf_client.yml"

# Each database runs as a user of its own
chown -R 999:999 "$BASE/postgres/data"
chmod 700 "$BASE/postgres/data"
chown -R 1000:1000 "$BASE/emqx"
echo "[us-seed] ready"
