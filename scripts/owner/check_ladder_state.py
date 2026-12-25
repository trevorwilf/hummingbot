"""Would this build load a ladder's state, and what would it make of a wallet that differs a little?

    python check_ladder_state.py --config "copy/ladder.yml" \\
        --state "copy/ladder.json" --journal "copy/ladder.purse.json"

All three are copies. The configuration has to be the one of this ladder, because the state is compared with its id, its
exchange and its pair. The tool copies the state and the journal once more, into a temporary folder, and lets the code
of the ladder load them there. It never starts the controller, writes nothing next to the files it was given, and
refuses a state file or a journal that the ladder itself could be using: one in a folder data, one next to its .owner
file, and the one that the configuration names. If the configuration names a whole path, run the tool where that path is
the same as for the bot.

--quote-difference and --base-difference ask how the ladder reacts at its start to a wallet that does not fit its books.
-0.3 means that the wallet has 0.3 less than the ladder's books say it owns. 0.3 means that it has 0.3 more than the
books and the reserve together. All ladders of an account share the wallet, so what other ladders own hides a shortage.
A difference in the base asset also needs --price. Nothing happens at once: a state that loads does not look at the
wallet, and the seconds below start with the first cycle and only count while no balance is being updated.

There is one exception. If the configuration asks for new start amounts (reseed_fund_from_wallet_once) that the state
does not have yet, the ladder replaces its books with amounts from the wallet. It only does so when it has no open
order, the balances are settled, its journal loads, and the wallet has enough for them. The tool cannot see the wallet,
so it says how much is enough. Until the ladder has taken them, the answer about a difference holds. After that, the
books that it is a difference from are gone.
"""

import os
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import tool_output
from tool_output import ToolError, fixed_texts, say

# isort: split
import yaml

from controllers._shared.purse_ledger import PurseError, PurseLedger, purse_path_for_state
from controllers.market_making.range_inventory_ladder import RangeInventoryLadderConfig, RangeInventoryLadderController

LOADS, MIGRATED, SET_ASIDE = fixed_texts("loads as it is", "would be migrated", "would be set aside")
NOT_JSON, OTHER_LADDER, OTHER_VERSION, INCOMPLETE, FUTURE, BAD_VALUE = fixed_texts(
    "it is damaged", "it belongs to another ladder", "its version is not supported", "it is not complete",
    "it has a time in the future", "a value in it is not valid")
JOURNAL_LOADS, JOURNAL_NEW, JOURNAL_MISSING, JOURNAL_BAD = fixed_texts(
    "loads", "there is none, the ladder would start one", "it is missing, the ladder would place no new orders",
    "it cannot be loaded, the ladder would place no new orders")


def _load_config(data, **changes):
    try:
        return RangeInventoryLadderConfig(**{**yaml.safe_load(data), **changes})
    except Exception:  # its text repeats the values of the configuration
        raise ToolError("the configuration cannot be loaded") from None


def _is_same_file(one, other):
    try:
        return one.samefile(other)  # also under another name
    except OSError:  # one of them does not exist
        return one.resolve() == other.resolve()


def _refuse_a_file_in_place(file, config):
    """The ladder keeps its files in a folder with the name data, or in folders below it. Its configuration can also
    name any other file for the state, with any ending. Next to a state file that it uses, the ladder writes a file with
    the same name and .owner, but only when it saves the state for the first time, and it goes on if that fails. So the
    files that the configuration names are refused as well. The journal has no .owner file, but its name is made from
    the name of the state file."""
    real = file.resolve()
    try:
        states = [marker.with_suffix("") for marker in real.parent.iterdir() if marker.suffix == ".owner"]
    except OSError:
        raise ToolError("the folder of one of the files cannot be read") from None
    in_use = {name for state in states for name in (state.name, purse_path_for_state(state).name)}
    # The same path as in RangeInventoryLadderController.state_path. A whole path takes the place of data.
    configured = Path("data") / (config.state_file_name or f"range_inventory_ladder_{config.id}.json")
    if "data" in real.parent.parts or real.name in in_use or any(
            _is_same_file(real, used) for used in (configured, purse_path_for_state(configured))):
        raise ToolError("this can be the file that the ladder uses, copy it to another folder and name the copy")


def _read(file):
    try:
        return file.read_bytes()
    except OSError:
        raise ToolError("one of the files cannot be read") from None


def _reason(name, error):
    """The error of the ladder can name ids, so only its kind is kept."""
    if name == "corrupt_state":
        return NOT_JSON
    for start, reason in (
        ("State payload", NOT_JSON),
        ("Missing required state keys", INCOMPLETE), ("State initialized flag", INCOMPLETE),
        ("Unsupported state schema_version", OTHER_VERSION), ("Invalid schema_version", OTHER_VERSION),
        ("State controller_", OTHER_LADDER), ("State connector_name", OTHER_LADDER),
        ("State trading_pair", OTHER_LADDER), ("State assets", OTHER_LADDER),
    ):
        if error.startswith(start):
            return reason
    return FUTURE if "in the future" in error else BAD_VALUE


def _load(config_data, state_data, journal_data):
    """Load the copies as the ladder does at its start, in the current folder. Returns the controller, why the ladder
    would set the state aside, and what would become of the journal."""
    config = _load_config(
        config_data, allow_absolute_state_file_name=False, state_file_name="state.json", diagnostic_log_enabled=False)
    controller = RangeInventoryLadderController(
        config, market_data_provider=SimpleNamespace(time=time.time), actions_queue=None)
    controller.state_path.parent.mkdir()
    controller.state_path.write_bytes(state_data)

    reasons = []
    set_aside = controller._quarantine_state_file

    def note_and_set_aside(name, error):
        reasons.append(_reason(name, error))
        set_aside(name, error)

    controller._quarantine_state_file = note_and_set_aside
    controller._emit_structured = lambda *_, **__: None
    controller._load_state()

    if journal_data is None:
        journal = JOURNAL_MISSING if controller._state.get("purse_initialized") else JOURNAL_NEW
    else:
        path = purse_path_for_state(controller.state_path)
        path.write_bytes(journal_data)
        try:
            PurseLedger(path, controller_id=config.id, controller_name=config.controller_name,
                        trading_pair=config.trading_pair).load()
            journal = JOURNAL_LOADS
        except PurseError:
            journal = JOURNAL_BAD
    return controller, reasons[0] if reasons else None, journal


def _report_new_start_amounts(controller, journal):
    """Whether the ladder still has to take new start amounts, and what it waits for: the rules of _maybe_reseed_fund,
    which come before the ladder looks at a difference. Returns whether it still has to."""
    config = controller.config
    target = config.reseed_fund_target_quote
    if target is None:
        target = config.total_amount_quote
    token = f"{int(config.reseed_generation)}:{Decimal(target)}"
    if not config.reseed_fund_from_wallet_once or controller._state.get("last_reseed_token") == token:
        return False
    say("wallet: the configuration asks for new start amounts that the ladder has not taken yet", True)
    say("wallet: it takes them only if the wallet has at least this for them, in the quote asset",
        Decimal(target) * config.reseed_min_claim_fraction)
    say("wallet: it has to wait for its journal first", journal in (JOURNAL_MISSING, JOURNAL_BAD))
    return True


def _report_wallet(controller, quote, base, price):
    """What update_processed_data does with the difference, see "self-heal a persistently over-claimed ledger"."""
    config, state = controller.config, controller._state
    shortage = (min(max(-quote, Decimal(0)), Decimal(state["owned_quote"]))
                + min(max(-base, Decimal(0)), Decimal(state["owned_base"])) * price)
    surplus = max(quote, Decimal(0)) + max(base, Decimal(0)) * price
    lowers_books = shortage > config.ledger_reconcile_threshold_quote
    warns = surplus > config.ledger_reconcile_threshold_quote
    say("wallet: the ladder ignores this difference", not lowers_books and not warns)
    say("wallet: it lowers its books to the wallet", lowers_books)
    if lowers_books:
        say("wallet: it does so after this many seconds", config.ledger_overclaim_reanchor_seconds)
        say("wallet: the journal then has an undeclared outflow", shortage > config.min_order_quote)
    say("wallet: it warns once in its log about a surplus", warns)
    if warns:
        say("wallet: it does so after this many seconds", int(controller.LEDGER_UNDERSTATEMENT_PERSISTENCE_SECONDS))


def main(given=None):
    parser = tool_output.arguments("Check copies of a ladder's state and journal. Starts and changes nothing.")
    parser.add_argument("--state", required=True, type=Path, metavar="FILE", help="a copy of the ladder's state file")
    parser.add_argument("--journal", type=Path, metavar="FILE", help="a copy of its purse journal, if it has one")
    parser.add_argument("--config", required=True, type=Path, metavar="FILE", help="a copy of its configuration")
    parser.add_argument("--quote-difference", type=tool_output.decimal_number, metavar="AMOUNT", default=Decimal(0))
    parser.add_argument("--base-difference", type=tool_output.decimal_number, metavar="AMOUNT", default=Decimal(0))
    parser.add_argument("--price", type=tool_output.decimal_number, help="the price of the base asset")
    options = parser.parse_args(given)
    quote, base, price = options.quote_difference, options.base_difference, options.price
    if (base and price is None) or (price is not None and price <= 0):
        raise ToolError("--base-difference needs the --price of the base asset")

    config_data = _read(options.config)
    config = _load_config(config_data)
    copies = [file for file in (options.state, options.journal) if file is not None]
    for file in copies:
        _refuse_a_file_in_place(file, config)
    before = [_read(file) for file in copies]

    old_folder = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="hbx-state-") as folder:
        os.chdir(folder)  # the ladder writes to a folder data below the current one
        try:
            controller, reason, journal = _load(config_data, before[0], before[1] if options.journal else None)
        finally:
            os.chdir(old_folder)

    migrated = controller._state_migrated_from_version is not None
    say("state", SET_ASIDE if reason else MIGRATED if migrated else LOADS)
    if reason:
        say("reason", reason)
        say("the ladder would take its start amounts from the wallet", True)
    say("journal", journal)
    if not reason:
        has_to_take = _report_new_start_amounts(controller, journal)
        if quote or base:
            if has_to_take:
                say("wallet: the next lines only hold until it has taken them", True)
            _report_wallet(controller, quote, base, price or Decimal(0))
    unchanged = [_read(file) for file in copies] == before
    say("the copies are unchanged", unchanged)
    return not reason and journal in (JOURNAL_LOADS, JOURNAL_NEW) and unchanged


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
