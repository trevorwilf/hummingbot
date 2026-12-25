
import asyncio
import json
import os
import shutil
import tempfile
import time
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import Field, field_validator, model_validator
from pydantic_core.core_schema import ValidationInfo

from controllers._shared.purse_ledger import PurseError, PurseLedger, purse_path_for_state
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.data_type.common import MarketDict, OrderType, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.event.event_forwarder import SourceInfoEventForwarder
from hummingbot.core.event.events import MarketEvent, OrderFilledEvent
from hummingbot.logger.structured_event_logger import get_structured_logger
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, ExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo


def _parse_comma_list(value):
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return []
        return [item.strip() for item in value.split(",") if item.strip() != ""]
    if value is None:
        return []
    return value


_DATA_DIR_NAME = "data"


def _is_absolute_either_flavor(name: str) -> bool:
    """True when `name` is absolute under POSIX *or* Windows path semantics.

    Both flavors are consulted because each is blind to the other's absolute forms:
    `PurePosixPath("C:\\x")` is a single relative component, and
    `PureWindowsPath("/tmp/x").is_absolute()` is False (rooted but driveless)."""
    return PurePosixPath(name).is_absolute() or PureWindowsPath(name).is_absolute()


def _has_parent_reference(name: str) -> bool:
    """True when `name` contains a `..` component under either path flavor.

    The Windows flavor is required to see backslash separators: POSIX parses
    `a\\..\\b` as one opaque component, so a POSIX-only check misses the traversal."""
    return ".." in PurePosixPath(name).parts or ".." in PureWindowsPath(name).parts


def _validate_data_relative_file_name(value: str, field_name: str, allow_absolute: bool) -> Optional[str]:
    """CONTRACT C1 (CDX-007 / CLA-004) — lexical validation of a controller file name.

    ACCEPT: a str whose stripped value is non-empty and, under BOTH PurePosixPath and
    PureWindowsPath, is not absolute, has no drive and no root/anchor, contains no `..`
    component, is not `.`, and whose POSIX normalization stays a strict descendant of
    `data/` once joined. Empty-after-strip maps to None (unset), which is not fail-open:
    None selects the default state file name.

    REJECT (fail-closed): absolute POSIX or Windows paths, drive letters, UNC paths, any
    `..` component, and `.` — unless `allow_absolute` is set, which permits ABSOLUTE paths
    only and never traversal.

    Purely lexical by contract: no filesystem access at validation time. The runtime
    containment assertion at the use-sites is the belt-and-braces half."""
    name = value.strip()
    if name == "":
        return None

    # Traversal is rejected unconditionally -- the opt-out permits absolute paths, never `..`.
    if _has_parent_reference(name):
        raise ValueError(
            f"{field_name} must not contain a '..' component (got {value!r}): it would escape the "
            f"{_DATA_DIR_NAME}/ directory."
        )

    is_absolute = _is_absolute_either_flavor(name)
    if allow_absolute and is_absolute:
        return name

    posix = PurePosixPath(name)
    windows = PureWindowsPath(name)
    if is_absolute or posix.root or windows.root or windows.drive:
        raise ValueError(
            f"{field_name} must be a relative path inside {_DATA_DIR_NAME}/ (got {value!r}): absolute "
            f"paths, drive letters and UNC paths are rejected. Set allow_absolute_state_file_name=True "
            f"to permit an absolute path."
        )
    if not posix.parts or not windows.parts:
        raise ValueError(
            f"{field_name} must name a file, not a directory reference (got {value!r})."
        )

    joined = PurePosixPath(_DATA_DIR_NAME).joinpath(posix)
    if PurePosixPath(_DATA_DIR_NAME) not in joined.parents:
        raise ValueError(
            f"{field_name} must normalize to a strict descendant of {_DATA_DIR_NAME}/ (got {value!r})."
        )
    return name


def _resolve_allowed_root(configured_name: Optional[str], allow_absolute: bool) -> Path:
    """The directory the composed path must live strictly under: `data/` normally, or the
    parent of the configured absolute path when the operator opted out."""
    if allow_absolute and configured_name is not None:
        stripped = configured_name.strip()
        if stripped != "" and _is_absolute_either_flavor(stripped):
            return Path(stripped).parent.resolve()
    return Path(_DATA_DIR_NAME).resolve()


def _assert_path_contained(composed: Path, configured_name: Optional[str], allow_absolute: bool,
                           field_name: str) -> Path:
    """Runtime half of CONTRACT C1: resolve `composed` and assert it is a strict descendant
    of the allowed root, raising rather than proceeding on violation.

    This exists because the lexical validator can be bypassed: configs are mutated at
    runtime by the is_updatable machinery and can be built with `model_construct`, and
    `Path("data") / name` silently honours an absolute right operand. Resolving also
    catches symlink escapes that no lexical check can see.

    Called on EVERY use of a composed path and deliberately not memoized: the lexical path
    string is not the thing being checked -- its filesystem resolution is, and that is
    mutable. A pass cached on the path string would be served forever after a parent
    directory or the state file itself was later replaced with a symlink pointing out of
    data/. The resolve() cost is noise next to the file I/O every caller is about to do."""
    # Checked independently of the root below: when allow_absolute is set, the root is derived
    # from configured_name itself, so a traversal planted into configured_name would drag the
    # root along with it and "contain" itself. C1 permits absolute paths, never traversal.
    if _has_parent_reference(str(composed)):
        raise ValueError(
            f"{field_name} must not contain a '..' component (composed path: {composed}). "
            f"Refusing to read or write state through a traversing path."
        )
    stripped = configured_name.strip() if configured_name is not None else ""
    if allow_absolute and stripped != "" and _is_absolute_either_flavor(stripped) and not composed.is_absolute():
        # C1's accept set is lexical and platform-agnostic: under the opt-out it admits an
        # absolute path of EITHER flavor. Composition is not platform-agnostic. A name that is
        # absolute only under the foreign flavor is a relative name here -- `Path("data") /
        # "C:\\x.json"` is `data/C:\x.json` on POSIX -- so honouring the opt-out would write
        # state somewhere other than the destination the operator named. Refuse instead of
        # silently reinterpreting it.
        raise ValueError(
            f"{field_name} {stripped!r} is absolute under a foreign path flavor but composes to the "
            f"non-absolute {composed} on this platform. Refusing to write state to a location other "
            f"than the configured one."
        )
    root = _resolve_allowed_root(configured_name, allow_absolute)
    try:
        resolved = composed.resolve()
    except OSError:
        resolved = composed.absolute()
    if resolved == root or root not in resolved.parents:
        raise ValueError(
            f"{field_name} resolves outside its permitted directory: {resolved} is not contained in "
            f"{root}. Refusing to read or write state through an escaping path."
        )
    return resolved


def _safe_decimal(value, field_name: str = "value", default: Optional[str] = None) -> Decimal:
    if value is None or value == "":
        if default is not None:
            return Decimal(default)
        raise ValueError(f"{field_name} cannot be blank")

    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid decimal value for {field_name}: {value}") from exc

    if not parsed.is_finite():
        raise ValueError(f"{field_name} must be a finite decimal value")

    return parsed


class _WalletReadError(Exception):
    """A wallet balance read needed for a PERMANENT purse-journal record failed or produced a
    non-finite/negative value (hbpurse P4, CDX-R02). Deliberately NOT a PurseError: the journal
    is fine -- the OBSERVATION is not -- so the caller defers the record and retries next cycle
    instead of degrading the journal."""


class _ReanchorCuts:
    """What the re-anchors have taken off the ledger, and how much of that the booking has used.

    A re-anchor cuts the ledger down to the wallet. If the wallet has already paid for a fill that is
    not booked yet, the booking must not take that off once more. A cut can only have what filled before
    it: the rest of it, for example a withdrawal, is no credit for what fills later."""

    def __init__(self, events: Any, used: Dict[Tuple[str, float], Decimal]):
        self._events = events if isinstance(events, list) else []
        self.used = dict(used)

    def take(self, asset: str, amount: Decimal, since: float = 0.0,
             newest_first: bool = False) -> Dict[float, Decimal]:
        """Use up to this amount of what was cut since then. Returns how much of it, by the time of the cut."""
        cuts: Dict[float, Decimal] = {}
        for event in self._events:
            ts = float(event.get("ts") or 0)
            cut = (_safe_decimal(event.get(f"old_owned_{asset}"), "old_owned", default="0")
                   - _safe_decimal(event.get(f"new_owned_{asset}"), "new_owned", default="0"))
            if ts >= since and cut > Decimal("0"):
                cuts[ts] = cuts.get(ts, Decimal("0")) + cut
        taken: Dict[float, Decimal] = {}
        for ts in sorted(cuts, reverse=newest_first):
            used = self.used.get((asset, ts), Decimal("0"))
            part = min(amount, cuts[ts] - used)
            if part > Decimal("0"):
                self.used[asset, ts] = used + part
                amount -= part
                taken[ts] = part
        return taken


class RangeInventoryLadderConfig(ControllerConfigBase):
    """
    Spot-only fixed price inventory ladder with managed-fund accounting.

    Key behaviors:
    - Uses wallet balances minus persisted reserve balances to infer the strategy-managed fund.
    - Allows an initial quote allocation cap plus an optional claimed base inventory slice.
    - Lets profits remain in the managed fund up to max_fund_value_quote.
    - Places fixed buy and sell levels as OrderExecutors so your repo's executor/orchestrator logging remains active.
    """
    controller_name: str = "range_inventory_ladder"
    controller_type: str = "market_making"

    connector_name: str = Field(
        default="binance",
        json_schema_extra={
            "prompt": "Enter the connector name (spot only, e.g. mexc, binance): ",
            "prompt_on_new": True,
        },
    )
    trading_pair: str = Field(
        default="ETH-USDT",
        json_schema_extra={
            "prompt": "Enter the trading pair (e.g. ETH-USDT): ",
            "prompt_on_new": True,
        },
    )

    total_amount_quote: Decimal = Field(
        default=Decimal("80"),
        json_schema_extra={
            "prompt": "Enter the initial managed quote amount (e.g. 80): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )
    max_fund_value_quote: Decimal = Field(
        default=Decimal("5000"),
        json_schema_extra={
            "prompt": "Enter the hard cap for total deployable fund value in quote (e.g. 5000): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    shared_account_quote_quota: Optional[Decimal] = Field(
        default=None,
        description=(
            "Maximum quote asset this controller is allowed to assume is available "
            "when multiple controllers share the same connector account. When set, "
            "free_buy_budget_quote is clamped to min(available_quote_balance, quota). "
            "Leave unset (None) to use the current behavior (raw account balance, "
            "which can be reduced by other controllers on the same account)."
        ),
        json_schema_extra={
            "prompt": (
                "Optional cap on quote-asset availability for shared-account runs "
                "(blank = no cap): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    ledger_funded_budgets: bool = Field(
        default=True,
        description=(
            "Fund new buy/sell orders from THIS controller's own managed-fund ledger "
            "(owned_quote/owned_base minus its resting reservations), bounded by the live wallet "
            "as a safety floor, instead of from the raw shared wallet balance. Lets multiple "
            "controllers share one exchange account without `shared_account_quote_quota`. Set "
            "False for legacy wallet-funded behavior."
        ),
        json_schema_extra={
            "prompt": (
                "Fund new orders from this controller's own managed-fund ledger (lets multiple "
                "controllers share one account without quotas)? (True/False): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    use_wallet_balance: bool = Field(
        default=False,
        json_schema_extra={
            "prompt": "Claim starting base inventory from the wallet? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )
    claimed_base_value_quote: Decimal = Field(
        default=Decimal("0"),
        json_schema_extra={
            "prompt": "Enter quote value of base inventory to claim on first start (e.g. 40). Use 0 for none: ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )
    claimed_base_amount: Optional[Decimal] = Field(
        default=None,
        description=(
            "Explicit base amount to claim from wallet on startup. "
            "If set, this overrides claimed_base_value_quote for base-asset seeding. "
            "Use this when you want precise control over the sell-side inventory "
            "without quote-to-base conversion ambiguity."
        ),
        json_schema_extra={"is_updatable": False},
    )

    # NOTE: buy_prices / sell_prices must remain defined before buy_amounts_pct / sell_amounts_pct.
    # The validators below derive default equal weights from the already-validated price lists.
    buy_prices: List[Decimal] = Field(
        default_factory=lambda: [
            Decimal("320"), Decimal("315"), Decimal("310"), Decimal("305"), Decimal("300"),
            Decimal("295"), Decimal("290"), Decimal("285"), Decimal("280"),
        ],
        json_schema_extra={
            "prompt": "Enter comma-separated fixed buy prices, highest to lowest: ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    buy_amounts_pct: Optional[List[Decimal]] = Field(
        default=None,
        json_schema_extra={
            "prompt": "Enter comma-separated buy level weights (blank = equal sizing): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    sell_prices: List[Decimal] = Field(
        default_factory=lambda: [
            Decimal("340"), Decimal("345"), Decimal("350"), Decimal("355"), Decimal("360"),
        ],
        json_schema_extra={
            "prompt": "Enter comma-separated fixed sell prices, lowest to highest: ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    sell_amounts_pct: Optional[List[Decimal]] = Field(
        default=None,
        json_schema_extra={
            "prompt": "Enter comma-separated sell level weights (blank = equal sizing): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )

    executor_refresh_time: int = Field(
        default=60 * 10,
        json_schema_extra={
            # Per-side-refresh model (event_refresh_enabled=True): this is now a GLOBAL periodic
            # timer. It fires every executor_refresh_time seconds from session start / last global
            # fire -- independent of fills and the per-side cooldowns -- and refreshes BOTH ladders
            # (re-pricing to current config and redeploying idle budget). Legacy mode
            # (event_refresh_enabled=False) keeps the original per-executor-age refresh.
            "prompt": "Global ladder refresh interval in seconds (refreshes both sides)? ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    event_refresh_enabled: bool = Field(
        default=True,
        description=(
            "Master toggle for the per-side cooldown + immediate cross-side refresh model. "
            "True (default): a fill on one side immediately refreshes the OPPOSITE ladder "
            "(deploying the new proceeds) and resets that side's cooldown; each side re-centers "
            "only after its own cooldown lapses; executor_refresh_time is a global periodic "
            "refresh of both sides. False: revert to the legacy per-executor-age refresh + "
            "per-level cooldown + directional recycle window."
        ),
        json_schema_extra={
            "prompt": "Enable per-side cooldown + immediate cross-side refresh? (True/False): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    post_refresh_settle_seconds: int = Field(
        default=0,
        json_schema_extra={
            "prompt": (
                "After a refresh cancel wave, pause both cancels and creates for "
                "N seconds to let exchange balances settle. 0 = disabled (default): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # Zero-level deadlock watchdog (event_refresh_enabled=True): if a side has NO live order
    # executors while its effective budget could fund a rebuild (the plan is non-empty), force
    # that side dirty after this many seconds so an empty ladder can never sit idle until the
    # global timer. An armed per-side cooldown is respected (its lapse re-centers the side
    # anyway); cooldowns only arm on fills, so they can never hold an empty side indefinitely.
    empty_side_watchdog_seconds: int = Field(
        default=60,
        json_schema_extra={
            "prompt": (
                "Seconds an empty-but-fundable ladder side may sit idle before the watchdog "
                "forces a re-place (default 60): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # Reconcile-spin fix: terminal backstop for an UNDER-deployed side -- one that still holds
    # some (e.g. fragment) orders, so the empty-side watchdog above never fires, yet has free
    # budget that could fund at least one more full level. After this many seconds of a
    # continuously fundable idle surplus (no pending wave, no cancels in flight, no armed
    # cooldown) the side is forced dirty for a full re-center. Longer than the empty-side
    # default because under-deployment is less urgent than a fully empty side.
    underdeployed_watchdog_seconds: int = Field(
        default=300,
        json_schema_extra={
            "prompt": (
                "Seconds an under-deployed ladder side (idle free budget >= one level) may sit "
                "before the watchdog forces a full re-center (default 300): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # Preflight-retry fix: if the orchestrator's budget preflight would RESIZE an order below
    # this fraction of its intended amount, the order is DROPPED instead and retried at full
    # size once balances settle (a dust-sized order burns its level and defeats the
    # under-placement detection). 0 disables the rule (legacy resize behavior).
    preflight_min_fill_ratio: Decimal = Field(
        default=Decimal("0.25"),
        json_schema_extra={
            "prompt": (
                "Minimum fraction of the intended amount a preflight resize may keep before "
                "the order is dropped for full-size retry instead (default 0.25, 0=disabled): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # Preflight-retry fix: pacing for the intended-vs-live reconciliation. The first heal
    # attempt runs on the next tick; subsequent attempts every reconcile_retry_seconds, up to
    # reconcile_max_attempts per refresh generation, then a WARNING (manual attention). A
    # newer refresh supersedes and resets the retry state.
    reconcile_retry_seconds: int = Field(
        default=15,
        json_schema_extra={
            "prompt": "Seconds between intended-vs-live ladder heal retries (default 15): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # Reconcile-spin fix: a LIVE level whose amount is below this fraction of its PINNED
    # intended amount is size-mismatched (a preflight-resized fragment) -- it is stopped and
    # re-placed at full size once the balance gate is open. Distinct from
    # preflight_min_fill_ratio (0.25, the orchestrator's placement-time dust guard): the
    # reconcile satisfaction bar is deliberately high (0.90) so fragments cannot masquerade
    # as satisfied rungs. 1.0 requires exact size; values in (0, 1].
    reconcile_satisfied_ratio: Decimal = Field(
        default=Decimal("0.90"),
        json_schema_extra={
            "prompt": (
                "Minimum fraction of the pinned intended amount a live rung must hold to count "
                "as satisfied by the ladder reconciliation (default 0.90): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    reconcile_max_attempts: int = Field(
        default=10,
        json_schema_extra={
            "prompt": "Maximum heal retries per refresh generation before warning (default 10): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # Preflight-retry fix: after a refresh wave's cancels finish closing, the controller
    # forces one connector balance refresh and holds that side's creates until the cached
    # available balance shows the freed collateral, or this timeout elapses (then placement
    # is attempted anyway and the reconciliation retries any residual preflight drops).
    # Makes post_refresh_settle_seconds usually unnecessary. 0 disables the gate (the forced
    # refresh still fires).
    post_cancel_balance_timeout_seconds: int = Field(
        default=15,
        json_schema_extra={
            "prompt": (
                "Seconds to hold post-cancel placement waiting for the freed balance to appear "
                "in the connector cache (default 15, 0=no gate): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    cooldown_time: int = Field(
        default=30,
        json_schema_extra={
            # Legacy per-level cooldown (event_refresh_enabled=False only). Also the BACKWARD-COMPAT
            # default for buy_cooldown_time / sell_cooldown_time when those are left blank, so an
            # existing config that only sets cooldown_time keeps working under the per-side model.
            "prompt": "Per-level cooldown / default per-side cooldown after a level closes (seconds): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    # Per-side cooldown timers (event_refresh_enabled=True). After a fill on a side, that side
    # waits its own cooldown with no further fill before re-centering ONCE; a cross-side refresh
    # from the opposite side's fill is immediate and never waits on these. Left blank (None) they
    # default to cooldown_time (see effective_buy_cooldown_time / effective_sell_cooldown_time).
    buy_cooldown_time: Optional[int] = Field(
        default=None,
        json_schema_extra={
            "prompt": "Buy-side cooldown before a quiet buy ladder re-centers (blank = cooldown_time): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    sell_cooldown_time: Optional[int] = Field(
        default=None,
        json_schema_extra={
            "prompt": "Sell-side cooldown before a quiet sell ladder re-centers (blank = cooldown_time): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    min_order_quote: Decimal = Field(
        default=Decimal("5"),
        json_schema_extra={
            "prompt": "Minimum order notional in quote to place any level: ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    allow_partial_levels: bool = Field(
        default=True,
        json_schema_extra={
            "prompt": "Allow the last remaining budget/inventory to partially fill a level? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    passive_order_placement: bool = Field(
        default=True,
        json_schema_extra={
            "prompt": "Only place passive maker orders already outside the spread? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    # Out-of-range market exit. Deliberately NOT part of _runtime_config_signature: it is
    # read live every cycle, so a hot update takes effect next cycle without forcing a full
    # cancel-and-rebuild wave.
    out_of_range_action: str = Field(
        default="dormant",
        description=(
            "What to do when the market moves entirely outside the ladder band. "
            "'dormant' (default): do nothing (current behavior). 'market_exit': cross the "
            "spread with a single order to act on the move -- when the confirmed regime is "
            "above_sell_range, place ONE crossing LIMIT sell for the full available sell "
            "budget; when below_buy_range, place ONE crossing LIMIT buy for the full "
            "available buy budget. The limit price is set to the nearest edge rung, which "
            "acts as a worst-case slippage bound while the order fills at the better current "
            "price."
        ),
        json_schema_extra={
            "prompt": "Action when price exits the ladder band (dormant / market_exit): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # One-sided / graceful wind-down mode. Deliberately NOT part of _runtime_config_signature:
    # all three flags are read live every cycle, so a hot update takes effect next cycle
    # without forcing a full cancel-and-rebuild wave (the cancel_disabled_side_orders cancel
    # is handled directly in stop_actions_proposal, not via the rebuild path). The price
    # lists stay fully populated -- the flags gate PLACEMENT and CANCELLATION only, so every
    # indexer, validator, and regime computation keeps working unchanged. Both sides disabled
    # at once is permitted: a clean soft-pause that keeps all ledger/fund state intact.
    enable_buys: bool = Field(
        default=True,
        description="When False, the buy side places no new orders. Ladder prices are retained.",
        json_schema_extra={
            "prompt": "Enable the buy side? (True/False): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    enable_sells: bool = Field(
        default=True,
        description="When False, the sell side places no new orders. Ladder prices are retained.",
        json_schema_extra={
            "prompt": "Enable the sell side? (True/False): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    cancel_disabled_side_orders: bool = Field(
        default=True,
        description=(
            "When True, disabling a side also cancels that side's resting orders (bypassing "
            "cooldown). When False, existing orders on a disabled side are left to fill "
            "naturally and only NEW placement is frozen."
        ),
        json_schema_extra={
            "prompt": "Cancel resting orders when a side is disabled? (True/False): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # CONTRACT C1 opt-out. Declared BEFORE state_file_name: pydantic v2 validates fields in
    # declaration order, so the state_file_name validator only sees this in validation_info.data
    # if it is already validated. If it is missing or itself invalid, the validator reads False
    # (fail-closed).
    allow_absolute_state_file_name: bool = Field(
        default=False,
        json_schema_extra={
            "prompt": "Permit an ABSOLUTE state_file_name outside data/? (True/False, default False): ",
            "prompt_on_new": False,
            "is_updatable": False,
        },
    )
    state_file_name: Optional[str] = Field(
        default=None,
        json_schema_extra={
            "prompt": "Optional state file name (blank = auto-generated, must be relative to data/): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )

    allow_initialize_with_unavailable_wallet_funds: bool = Field(
        default=False,
        json_schema_extra={
            "prompt": "Allow first-time initialization while some wallet funds are already unavailable/reserved? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )

    max_session_duration_hours: Decimal = Field(
        default=Decimal("192"),
        json_schema_extra={
            "prompt": "Maximum unattended session duration in hours before the controller winds down (default 192 = 8 days): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    cancel_orders_on_session_end: bool = Field(
        default=True,
        json_schema_extra={
            "prompt": "Cancel active ladder orders when the maximum session duration is reached? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    max_market_data_unavailable_seconds: int = Field(
        default=900,
        json_schema_extra={
            "prompt": "Maximum seconds of unavailable market data before the controller hard-pauses and cancels active ladder orders (default 900): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    cancel_orders_on_market_data_hard_pause: bool = Field(
        default=True,
        json_schema_extra={
            "prompt": "Cancel active ladder orders when the controller hard-pauses due to prolonged market-data unavailability? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    diagnostic_log_enabled: bool = Field(
        default=True,
        json_schema_extra={
            "prompt": "Write a dedicated JSONL diagnostic log for later review? (True/False): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )
    diagnostic_log_file_name: Optional[str] = Field(
        default=None,
        json_schema_extra={
            "prompt": "Optional diagnostic JSONL log file name (blank = auto-generated): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )
    diagnostic_heartbeat_interval_seconds: int = Field(
        default=300,
        json_schema_extra={
            "prompt": "How often to emit a detailed diagnostic heartbeat event in seconds (default 300): ",
            "prompt_on_new": True,
            "is_updatable": True,
        },
    )
    # Rotation for the diagnostic JSONL: without a cap, multi-week sessions on the same
    # file grow unbounded (synchronous appends in the async loop get slower with size).
    diagnostic_log_max_bytes: int = Field(
        default=52_428_800,  # 50 MB
        description=(
            "Rotate the diagnostic JSONL when it exceeds this many bytes "
            "(name.jsonl -> name.jsonl.1, shifting older backups up)."
        ),
        json_schema_extra={
            "prompt": "Maximum diagnostic JSONL size in bytes before rotation (default 52428800 = 50 MB): ",
            "prompt_on_new": False,
            "is_updatable": False,
        },
    )
    diagnostic_log_backup_count: int = Field(
        default=3,
        description="How many rotated diagnostic JSONL backups (.1, .2, ...) to keep.",
        json_schema_extra={
            "prompt": "How many rotated diagnostic JSONL backups to keep (default 3): ",
            "prompt_on_new": False,
            "is_updatable": False,
        },
    )

    # v12 Part B: fast directional recycle window. While open, the targeted side's
    # per-level cooldowns are bypassed so the offsetting order from the proceeds of a
    # fill on the OTHER side is created within this many seconds of that fill.
    recycle_max_latency_seconds: int = Field(
        default=60,
        json_schema_extra={
            "prompt": (
                "Maximum seconds to wait before recycling fill proceeds into the opposite side "
                "(directional cooldown bypass window, default 60): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # v12 Issue 1: grace period an over-claim must persist before the fills-only ledger
    # is self-healed (re-anchored DOWN) to wallet truth.
    ledger_overclaim_reanchor_seconds: int = Field(
        default=120,
        json_schema_extra={
            "prompt": (
                "Grace period (seconds) an over-claim must persist before the ledger is "
                "re-anchored down to the wallet (default 120): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # v15: settle grace after a booked fill. A freshly booked fill credits the ledger
    # instantly while the wallet snapshot lags one balance poll (up to ~120s on connectors
    # without push balances, e.g. Kraken). Treat that window like balance settling so the
    # over-claim re-anchor/warnings and the wallet-floor warning do not false-positive.
    # hbpurse P3 (F21/A4): default raised 90 -> 150 so the grace exceeds the code's own
    # documented ~120s poll lag. Kraken is poll-only (A4), so its false over-claim window
    # lived here; a deployed yml that PINS 90 keeps 90 (an explicit value overrides this
    # default -- no auto-change to existing deployments).
    fill_settle_grace_seconds: int = Field(
        default=150,
        json_schema_extra={
            "prompt": (
                "Grace period (seconds) after a booked fill during which ledger/wallet "
                "over-claim checks are deferred (default 150): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # v12 Issue 1: over-claim magnitude (in quote) above which re-anchoring/warning applies.
    ledger_reconcile_threshold_quote: Decimal = Field(
        default=Decimal("0.5"),
        json_schema_extra={
            "prompt": (
                "Over-claim magnitude in quote above which ledger reconciliation/re-anchoring "
                "applies (default 0.5): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    # hbpurse P1 (F5): a re-anchor can cut owned_* for a fill the wallet already reflects;
    # the cut amounts become offset credits the booking loop consumes instead of debiting
    # owned_* a second time when the late fill books. Credits expire after this many seconds
    # so a stale credit cannot absorb genuine future debits.
    reanchor_offset_expiry_seconds: int = Field(
        default=600,
        json_schema_extra={
            "prompt": (
                "Seconds a re-anchor offset credit stays consumable by late-booking fills "
                "before it expires (default 600): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    # Understatement growth gate (2026-07-12): once a sustained wallet-over-ledger surplus has
    # been warned about ONCE (the baseline), re-warn only when the surplus GROWS beyond the
    # baseline by more than this many quote units AND a fill has been booked since -- a stable
    # surplus (reserve/deposit) stays silent at WARNING level. Blank/None falls back to
    # ledger_reconcile_threshold_quote.
    understatement_growth_threshold_quote: Optional[Decimal] = Field(
        default=None,
        json_schema_extra={
            "prompt": (
                "Re-warn about a suspected ledger understatement only when the surplus grows "
                "past the baseline by more than this many quote units (blank = use "
                "ledger_reconcile_threshold_quote): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    # LOG-6 (CSF-V1 Phase 5): hysteresis on price-regime transitions. Production showed 133
    # regime flaps in 38h (median 12s apart) with the price parked exactly on a band edge --
    # every sub-tick oscillation announced a regime change. A new regime must now HOLD for
    # this many seconds before the switch is confirmed (logged / emitted / reported in
    # processed_data). Diagnostic-path only: fills and safety paths never consult the regime.
    regime_dwell_seconds: int = Field(
        default=30,
        json_schema_extra={
            "prompt": (
                "Seconds a new price regime must hold before the transition is confirmed "
                "(hysteresis against band-edge flapping, default 30; 0 = immediate): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    # v13 Part A: fallback per-fill fee rate (fraction of filled quote) used ONLY when the
    # connector does not report an actual fee for an order. NonKYC's order object carries no
    # fee field; a silent 0 would slowly overstate the fund. Ledger-accuracy only -- this
    # NEVER affects order sizing or prices.
    fee_rate: Decimal = Field(
        default=Decimal("0.002"),
        json_schema_extra={
            "prompt": (
                "Fallback per-fill fee rate (fraction of filled quote, e.g. 0.002 = 0.2%) used "
                "only when the connector does not report an actual fee: "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    # v13 Part C: guarded one-shot managed-fund re-seed. When True AND this exact reseed token
    # (reseed_generation + reseed_fund_target_quote) has not already been applied, the fund is
    # re-seeded from the CURRENT wallet and the booking progress is cleared. Idempotent: it
    # never repeats for the same token even if left True. Bump reseed_generation to re-arm.
    reseed_fund_from_wallet_once: bool = Field(
        default=False,
        description=(
            "One-shot managed-fund re-seed from the current wallet, idempotent per "
            "(reseed_generation, reseed_fund_target_quote) token. The re-seed WAITS FOR A "
            "FLAT BOOK: while any of this controller's order executors are active or "
            "shutting down it is deferred (funds held in resting orders would be excluded "
            "from the wallet-based claim and stranded), and it applies automatically on the "
            "first cycle with no live order executors."
        ),
        json_schema_extra={
            "prompt": (
                "Re-seed the managed fund from the current wallet once on next start? "
                "(True/False, idempotent per reseed_generation): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    reseed_fund_target_quote: Optional[Decimal] = Field(
        default=None,
        description=(
            "Optional quote value to target when reseed_fund_from_wallet_once runs. If set, the "
            "re-seed claims up to this quote value from the wallet (mirroring total_amount_quote "
            "seed logic). If unset, it re-runs the normal seed claim against total_amount_quote."
        ),
        json_schema_extra={
            "prompt": (
                "Optional quote value to target on re-seed (blank = use total_amount_quote): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    reseed_generation: int = Field(
        default=0,
        json_schema_extra={
            "prompt": (
                "Re-seed generation counter -- bump this integer to re-arm a one-shot re-seed "
                "with reseed_fund_from_wallet_once left True (default 0): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # hbpurse P3 (F19): claim-plausibility floor for the one-shot re-seed. A re-seed claims from
    # the CURRENT wallet; if the connector is mid-reconnect or a poll is stale the wallet reads
    # low/zero and the claim would rebaseline the fund to that transient. Refuse (DEFER, token NOT
    # consumed) when the computed seed_value_quote is zero or below this fraction of the target,
    # so a stale read cannot silently shrink the managed fund. Fail-closed: the deferral warns and
    # the operator re-arms (bump reseed_generation) or lowers this floor once the wallet is sane.
    reseed_min_claim_fraction: Decimal = Field(
        default=Decimal("0.5"),
        json_schema_extra={
            "prompt": (
                "Minimum fraction of the re-seed target the wallet claim must reach before the "
                "one-shot re-seed applies (default 0.5): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    # hbpurse P4 (F1 / A6): operator-declared PURSE OPENING BASIS, consumed ONLY by the one-shot
    # purse-journal bootstrap. When purse_opening_contributed_quote is set, the bootstrap opening
    # epoch records the declared contributed/earned figures with
    # opening_basis_quality="reconstructed"; when unset, the bootstrap records the CURRENT equity
    # as contributed (earned 0) with opening_basis_quality="current_equity_only" -- pre-purse
    # history must never be fabricated. Edits AFTER the bootstrap are ignored with a warning
    # (the journal is the permanent record). Defaults reproduce current behavior for every
    # deployed yml (no field -> current_equity_only bootstrap).
    purse_opening_contributed_quote: Optional[Decimal] = Field(
        default=None,
        description=(
            "Operator-declared inception 'contributed' figure (quote) recorded by the one-shot "
            "purse bootstrap with opening_basis_quality='reconstructed'. Blank = record current "
            "equity as contributed (opening_basis_quality='current_equity_only')."
        ),
        json_schema_extra={
            "prompt": "Declared inception contributed quote for the purse bootstrap (blank = current equity): ",
            "prompt_on_new": False,
        },
    )
    purse_opening_earned_quote: Optional[Decimal] = Field(
        default=None,
        description=(
            "Operator-declared inception 'earned to date' figure (quote, may be negative) for "
            "the purse bootstrap. Only honored together with purse_opening_contributed_quote; "
            "blank defaults to 0."
        ),
        json_schema_extra={
            "prompt": "Declared inception earned quote for the purse bootstrap (blank = 0): ",
            "prompt_on_new": False,
        },
    )
    purse_opening_note: Optional[str] = Field(
        default=None,
        description="Free-form operator note recorded on the purse bootstrap opening epoch.",
        json_schema_extra={
            "prompt": "Optional note for the purse bootstrap opening epoch: ",
            "prompt_on_new": False,
        },
    )

    # hbpurse P5 (F15/CLA-M04/A6): OPERATOR-DECLARED FLOWS via a generation token. A deposit or
    # withdrawal is not an order, so the fills-only trading ledger (owned_*) never sees it
    # (deposit-exclusion invariant, safety rule 6); the purse JOURNAL records the flow so the
    # inception contributed/withdrawn metrics stay correct. The declaration is a token
    # (flow_generation:flow_kind:flow_asset:flow_amount); bump flow_generation to arm a new flow.
    # Idempotent per token (state key last_flow_token). Confirmation happens only in a QUIET
    # booking window (no booked fills for flow_confirm_quiet_cycles consecutive cycles AND
    # balances settled) and sanity-checks that the wallet moved in the declared direction; a
    # contradicting/absent move is recorded confirmation="drift", never force-matched. Defaults
    # (flow_kind="none") reproduce current behavior for every deployed yml -- no flow, no record.
    flow_generation: int = Field(
        default=0,
        json_schema_extra={
            "prompt": (
                "Declared-flow generation counter -- bump this integer to arm a new declared "
                "deposit/withdrawal (default 0): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    flow_kind: str = Field(
        default="none",
        description=(
            "Declared-flow kind: 'none' (no flow, default), 'deposit', or 'withdrawal'. Only "
            "recorded in the purse journal (the trading ledger is never resized by a flow)."
        ),
        json_schema_extra={
            "prompt": "Declared-flow kind (none / deposit / withdrawal): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    flow_asset: str = Field(
        default="quote",
        description="Which asset the declared flow moved: 'base' or 'quote' (default 'quote').",
        json_schema_extra={
            "prompt": "Declared-flow asset (base / quote): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    flow_amount: Decimal = Field(
        default=Decimal("0"),
        description=(
            "Native amount of the declared flow (in flow_asset units). A base flow is valued at "
            "the current reference price for the purse record's quote_valuation."
        ),
        json_schema_extra={
            "prompt": "Declared-flow native amount (default 0): ",
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    flow_confirm_quiet_cycles: int = Field(
        default=3,
        json_schema_extra={
            "prompt": (
                "Consecutive quiet (no booked fill, balances settled) cycles required before a "
                "declared flow is confirmed and journaled (default 3): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )
    # hbpurse P5: wallet-observation checkpoints. A checkpoint {owned_*, ref, equity, wallet
    # totals, external holds} is appended every purse_checkpoint_interval_seconds and once after
    # every flow/reseed_epoch/reanchor append, so stopped-window ambiguity and ledger-vs-wallet
    # gaps land as surfaced drift on the next resume instead of vanishing. 0 = interval-driven
    # checkpoints disabled (event-driven checkpoints still fire).
    purse_checkpoint_interval_seconds: int = Field(
        default=3600,
        json_schema_extra={
            "prompt": (
                "Seconds between wallet-observation purse checkpoints (default 3600; 0 = only "
                "after flow/reseed/re-anchor events): "
            ),
            "prompt_on_new": False,
            "is_updatable": True,
        },
    )

    @field_validator("buy_prices", "sell_prices", mode="before")
    @classmethod
    def parse_price_lists(cls, value, validation_info: ValidationInfo):
        parsed = _parse_comma_list(value)
        field_name = validation_info.field_name
        return [_safe_decimal(item, f"{field_name} item") for item in parsed]

    @field_validator("buy_amounts_pct", "sell_amounts_pct", mode="before")
    @classmethod
    def parse_weight_lists(cls, value, validation_info: ValidationInfo):
        related_prices_field = validation_info.field_name.replace("amounts_pct", "prices")
        prices = validation_info.data.get(related_prices_field)

        if prices is None:
            raise ValueError(
                f"Cannot resolve {related_prices_field} while validating {validation_info.field_name}. "
                f"Ensure {related_prices_field} is defined before {validation_info.field_name} in the config class."
            )

        if value is None or value == "":
            return [Decimal("1") for _ in prices]

        parsed = [_safe_decimal(item, f"{validation_info.field_name} item") for item in _parse_comma_list(value)]
        if len(parsed) != len(prices):
            raise ValueError(
                f"{validation_info.field_name} must have the same length as {related_prices_field}."
            )
        return parsed

    @field_validator(
        "claimed_base_value_quote",
        "total_amount_quote",
        "max_fund_value_quote",
        "min_order_quote",
        "max_session_duration_hours",
        "ledger_reconcile_threshold_quote",
        "fee_rate",
        mode="before",
    )
    @classmethod
    def parse_decimals(cls, value, validation_info: ValidationInfo):
        if isinstance(value, str):
            value = value.strip()
        return _safe_decimal(value, validation_info.field_name, default="0")

    @field_validator("reseed_fund_target_quote", mode="before")
    @classmethod
    def parse_optional_reseed_target(cls, value):
        # Blank / unset -> None (re-seed falls back to total_amount_quote).
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
        return _safe_decimal(value, "reseed_fund_target_quote")

    @field_validator("purse_opening_contributed_quote", "purse_opening_earned_quote", mode="before")
    @classmethod
    def parse_optional_purse_opening_decimals(cls, value, validation_info: ValidationInfo):
        # Blank / unset -> None (undeclared -> current_equity_only bootstrap).
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
        return _safe_decimal(value, validation_info.field_name)

    @field_validator("purse_opening_contributed_quote")
    @classmethod
    def validate_purse_opening_contributed_quote(cls, value):
        # Contributed is a sum of money put in -- never negative. (Earned may be negative.)
        if value is not None and value < Decimal("0"):
            raise ValueError("purse_opening_contributed_quote cannot be negative")
        return value

    @field_validator("purse_opening_note", mode="before")
    @classmethod
    def parse_optional_purse_opening_note(cls, value):
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
        return str(value)

    @field_validator("flow_kind", mode="before")
    @classmethod
    def validate_flow_kind(cls, value):
        # Blank / unset -> "none" (no declared flow -> no journal record; current behavior).
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return "none"
        value = str(value).strip().lower()
        if value not in ("none", "deposit", "withdrawal"):
            raise ValueError("flow_kind must be 'none', 'deposit', or 'withdrawal'")
        return value

    @field_validator("flow_asset", mode="before")
    @classmethod
    def validate_flow_asset(cls, value):
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return "quote"
        value = str(value).strip().lower()
        if value not in ("base", "quote"):
            raise ValueError("flow_asset must be 'base' or 'quote'")
        return value

    @field_validator("flow_amount", mode="before")
    @classmethod
    def parse_flow_amount(cls, value):
        if isinstance(value, str):
            value = value.strip()
        parsed = _safe_decimal(value, "flow_amount", default="0")
        # A declared flow amount is a magnitude (the direction is flow_kind) -- never negative.
        if parsed < Decimal("0"):
            raise ValueError("flow_amount cannot be negative")
        return parsed

    @field_validator("understatement_growth_threshold_quote", mode="before")
    @classmethod
    def parse_optional_understatement_growth_threshold(cls, value):
        # Blank / unset -> None (falls back to ledger_reconcile_threshold_quote).
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
        return _safe_decimal(value, "understatement_growth_threshold_quote")

    @field_validator("buy_cooldown_time", "sell_cooldown_time", mode="before")
    @classmethod
    def parse_optional_cooldown(cls, value):
        # Blank / unset -> None (falls back to cooldown_time via the effective_* properties).
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
            return int(value)
        return value

    @field_validator(
        "executor_refresh_time",
        "cooldown_time",
        "max_market_data_unavailable_seconds",
        "diagnostic_heartbeat_interval_seconds",
        "recycle_max_latency_seconds",
        "ledger_overclaim_reanchor_seconds",
        "fill_settle_grace_seconds",
        "reanchor_offset_expiry_seconds",
        "regime_dwell_seconds",
        "reseed_generation",
        mode="before",
    )
    @classmethod
    def parse_int_fields(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                raise ValueError("Integer field cannot be blank")
            return int(value)
        return value

    @field_validator("state_file_name", "diagnostic_log_file_name", mode="after")
    @classmethod
    def normalize_state_file_name(cls, value, validation_info: ValidationInfo):
        """CONTRACT C1 (CDX-007 / CLA-004). Runs in mode="after", so `value` is already
        Optional[str] and no type coercion can smuggle a non-str past the lexical check.

        The `allow_absolute_state_file_name` opt-out is honoured for the field it names.
        diagnostic_log_file_name composes an identical `Path("data") / name` at
        range_inventory_ladder.py:diagnostic_log_path and shares this validator, so it gets
        the same relative-only rules with no absolute opt-out (fail-closed: C1 defines an
        opt-out for the state file only, and none is invented here)."""
        if value is None:
            return None
        allow_absolute = bool(validation_info.data.get("allow_absolute_state_file_name", False))
        if validation_info.field_name != "state_file_name":
            allow_absolute = False
        return _validate_data_relative_file_name(value, validation_info.field_name, allow_absolute)

    @field_validator("total_amount_quote")
    @classmethod
    def validate_total_amount_quote(cls, value: Decimal):
        if not value.is_finite() or value < Decimal("0"):
            raise ValueError("total_amount_quote must be a finite non-negative value")
        return value

    @field_validator("max_fund_value_quote")
    @classmethod
    def validate_max_fund_value_quote(cls, value: Decimal, validation_info: ValidationInfo):
        if not value.is_finite() or value <= Decimal("0"):
            raise ValueError("max_fund_value_quote must be a finite value greater than zero")
        total_amount_quote = validation_info.data.get("total_amount_quote")
        if total_amount_quote is not None and value < total_amount_quote:
            raise ValueError("max_fund_value_quote must be greater than or equal to total_amount_quote")
        return value

    @field_validator("claimed_base_value_quote")
    @classmethod
    def validate_claimed_base_value_quote(cls, value: Decimal):
        if not value.is_finite() or value < Decimal("0"):
            raise ValueError("claimed_base_value_quote must be a finite non-negative value")
        return value

    @field_validator("claimed_base_value_quote")
    @classmethod
    def validate_claimed_base_vs_total_amount_quote(cls, value: Decimal, validation_info: ValidationInfo):
        total_amount_quote = validation_info.data.get("total_amount_quote")
        if total_amount_quote is not None and value > total_amount_quote:
            raise ValueError("claimed_base_value_quote cannot be greater than total_amount_quote")
        return value

    @field_validator("claimed_base_amount")
    @classmethod
    def validate_claimed_base_amount(cls, value):
        if value is not None:
            if not value.is_finite() or value < Decimal("0"):
                raise ValueError("claimed_base_amount must be a finite non-negative value")
        return value

    @field_validator("shared_account_quote_quota")
    @classmethod
    def _validate_shared_account_quote_quota(cls, value):
        if value is None:
            return value
        if not value.is_finite() or value < Decimal("0"):
            raise ValueError("shared_account_quote_quota must be a non-negative finite decimal or null")
        return value

    @field_validator("min_order_quote")
    @classmethod
    def validate_min_order_quote(cls, value: Decimal):
        if not value.is_finite() or value <= Decimal("0"):
            raise ValueError("min_order_quote must be a finite value greater than zero")
        return value

    @field_validator("reseed_min_claim_fraction")
    @classmethod
    def validate_reseed_min_claim_fraction(cls, value: Decimal):
        # A fraction of the target: finite and within [0, 1]. 0 disables the plausibility floor
        # (any positive claim applies); >1 would make every claim implausible (a permanent defer).
        if not value.is_finite() or value < Decimal("0") or value > Decimal("1"):
            raise ValueError("reseed_min_claim_fraction must be a finite value in [0, 1]")
        return value

    @field_validator("executor_refresh_time")
    @classmethod
    def validate_executor_refresh_time(cls, value: int):
        if value <= 0:
            raise ValueError("executor_refresh_time must be greater than zero")
        return value

    @field_validator("post_refresh_settle_seconds")
    @classmethod
    def validate_post_refresh_settle_seconds(cls, value: int):
        if value is None or value < 0:
            raise ValueError("post_refresh_settle_seconds must be >= 0")
        return value

    @field_validator("cooldown_time")
    @classmethod
    def validate_cooldown_time(cls, value: int):
        if value < 0:
            raise ValueError("cooldown_time cannot be negative")
        return value

    @field_validator("buy_cooldown_time", "sell_cooldown_time")
    @classmethod
    def validate_optional_cooldown(cls, value, validation_info: ValidationInfo):
        if value is not None and value < 0:
            raise ValueError(f"{validation_info.field_name} cannot be negative")
        return value

    @field_validator("empty_side_watchdog_seconds", "underdeployed_watchdog_seconds")
    @classmethod
    def validate_empty_side_watchdog_seconds(cls, value: int, info: ValidationInfo):
        if value <= 0:
            raise ValueError(f"{info.field_name} must be greater than zero")
        return value

    @field_validator("reconcile_satisfied_ratio")
    @classmethod
    def validate_reconcile_satisfied_ratio(cls, value: Decimal):
        if not value.is_finite() or value <= Decimal("0") or value > Decimal("1"):
            raise ValueError("reconcile_satisfied_ratio must be a finite fraction in (0, 1]")
        return value

    @field_validator("preflight_min_fill_ratio")
    @classmethod
    def validate_preflight_min_fill_ratio(cls, value: Decimal):
        if not value.is_finite() or value < Decimal("0") or value >= Decimal("1"):
            raise ValueError("preflight_min_fill_ratio must be a finite fraction in [0, 1)")
        return value

    @field_validator("reconcile_retry_seconds", "reconcile_max_attempts")
    @classmethod
    def validate_reconcile_settings(cls, value: int, info: ValidationInfo):
        if value <= 0:
            raise ValueError(f"{info.field_name} must be greater than zero")
        return value

    @field_validator("post_cancel_balance_timeout_seconds")
    @classmethod
    def validate_post_cancel_balance_timeout_seconds(cls, value: int):
        if value < 0:
            raise ValueError("post_cancel_balance_timeout_seconds cannot be negative")
        return value

    @field_validator("max_session_duration_hours")
    @classmethod
    def validate_max_session_duration_hours(cls, value: Decimal):
        if not value.is_finite() or value <= Decimal("0"):
            raise ValueError("max_session_duration_hours must be a finite value greater than zero")
        return value

    @field_validator("max_market_data_unavailable_seconds")
    @classmethod
    def validate_max_market_data_unavailable_seconds(cls, value: int):
        if value <= 0:
            raise ValueError("max_market_data_unavailable_seconds must be greater than zero")
        return value

    @field_validator("diagnostic_heartbeat_interval_seconds")
    @classmethod
    def validate_diagnostic_heartbeat_interval_seconds(cls, value: int):
        if value <= 0:
            raise ValueError("diagnostic_heartbeat_interval_seconds must be greater than zero")
        return value

    @field_validator("recycle_max_latency_seconds")
    @classmethod
    def validate_recycle_max_latency_seconds(cls, value: int):
        if value <= 0:
            raise ValueError("recycle_max_latency_seconds must be greater than zero")
        return value

    @field_validator("diagnostic_log_max_bytes", "diagnostic_log_backup_count")
    @classmethod
    def validate_diagnostic_log_rotation(cls, value: int, info: ValidationInfo):
        if value <= 0:
            raise ValueError(f"{info.field_name} must be greater than zero")
        return value

    @field_validator("ledger_overclaim_reanchor_seconds")
    @classmethod
    def validate_ledger_overclaim_reanchor_seconds(cls, value: int):
        if value < 0:
            raise ValueError("ledger_overclaim_reanchor_seconds cannot be negative")
        return value

    @field_validator("fill_settle_grace_seconds")
    @classmethod
    def validate_fill_settle_grace_seconds(cls, value: int):
        if value < 0:
            raise ValueError("fill_settle_grace_seconds cannot be negative")
        return value

    @field_validator("reanchor_offset_expiry_seconds")
    @classmethod
    def validate_reanchor_offset_expiry_seconds(cls, value: int):
        if value < 0:
            raise ValueError("reanchor_offset_expiry_seconds cannot be negative")
        return value

    @field_validator("regime_dwell_seconds")
    @classmethod
    def validate_regime_dwell_seconds(cls, value: int):
        if value < 0:
            raise ValueError("regime_dwell_seconds cannot be negative")
        return value

    @field_validator("out_of_range_action")
    @classmethod
    def validate_out_of_range_action(cls, value: str):
        normalized = str(value).strip().lower()
        if normalized not in ("dormant", "market_exit"):
            raise ValueError(
                f"out_of_range_action must be 'dormant' or 'market_exit', got {value!r}"
            )
        return normalized

    @field_validator("ledger_reconcile_threshold_quote")
    @classmethod
    def validate_ledger_reconcile_threshold_quote(cls, value: Decimal):
        if not value.is_finite() or value <= Decimal("0"):
            raise ValueError("ledger_reconcile_threshold_quote must be a finite value greater than zero")
        return value

    @field_validator("fee_rate")
    @classmethod
    def validate_fee_rate(cls, value: Decimal):
        if not value.is_finite() or value < Decimal("0") or value >= Decimal("1"):
            raise ValueError("fee_rate must be a finite fraction in [0, 1)")
        return value

    @field_validator("reseed_fund_target_quote")
    @classmethod
    def validate_reseed_fund_target_quote(cls, value):
        if value is None:
            return value
        if not value.is_finite() or value < Decimal("0"):
            raise ValueError("reseed_fund_target_quote must be a non-negative finite decimal or null")
        return value

    @field_validator("reseed_generation")
    @classmethod
    def validate_reseed_generation(cls, value: int):
        if value < 0:
            raise ValueError("reseed_generation cannot be negative")
        return value

    @field_validator("buy_prices")
    @classmethod
    def validate_buy_prices(cls, value: List[Decimal]):
        if len(value) == 0:
            raise ValueError("buy_prices cannot be empty")
        if any((not price.is_finite()) or price <= Decimal("0") for price in value):
            raise ValueError("buy_prices must contain only finite positive prices")
        if any(value[i] <= value[i + 1] for i in range(len(value) - 1)):
            raise ValueError("buy_prices must be strictly ordered highest to lowest (no duplicates)")
        return value

    @field_validator("sell_prices")
    @classmethod
    def validate_sell_prices(cls, value: List[Decimal]):
        if len(value) == 0:
            raise ValueError("sell_prices cannot be empty")
        if any((not price.is_finite()) or price <= Decimal("0") for price in value):
            raise ValueError("sell_prices must contain only finite positive prices")
        if any(value[i] >= value[i + 1] for i in range(len(value) - 1)):
            raise ValueError("sell_prices must be strictly ordered lowest to highest (no duplicates)")
        return value

    @field_validator("buy_amounts_pct", "sell_amounts_pct")
    @classmethod
    def validate_weight_lists(cls, value: List[Decimal], validation_info: ValidationInfo):
        field_name = validation_info.field_name
        if value is None or len(value) == 0:
            raise ValueError(f"{field_name} cannot be empty")
        if any((not weight.is_finite()) or weight <= Decimal("0") for weight in value):
            raise ValueError(f"{field_name} must contain only finite positive weights")
        if sum(value) <= Decimal("0"):
            raise ValueError(f"{field_name} must have a positive sum")
        return value

    @model_validator(mode="after")
    def validate_no_cross_side_overlap(self):
        if self.buy_prices and self.sell_prices:
            highest_buy = self.buy_prices[0]
            lowest_sell = self.sell_prices[0]
            if highest_buy >= lowest_sell:
                raise ValueError(
                    f"Highest buy price ({highest_buy}) must be below lowest sell price ({lowest_sell}) "
                    "to avoid overlap and potential self-trading."
                )
        return self

    def update_markets(self, markets: MarketDict) -> MarketDict:
        return markets.add_or_update(self.connector_name, self.trading_pair)

    @property
    def effective_buy_cooldown_time(self) -> int:
        """Buy-side cooldown actually in force: the explicit buy_cooldown_time when set,
        else the legacy cooldown_time default (backward compatible)."""
        return int(self.buy_cooldown_time if self.buy_cooldown_time is not None else self.cooldown_time)

    @property
    def effective_sell_cooldown_time(self) -> int:
        """Sell-side cooldown actually in force: the explicit sell_cooldown_time when set,
        else the legacy cooldown_time default (backward compatible)."""
        return int(self.sell_cooldown_time if self.sell_cooldown_time is not None else self.cooldown_time)

    @property
    def normalized_buy_weights(self) -> List[Decimal]:
        total = sum(self.buy_amounts_pct)
        if total <= Decimal("0"):
            return [Decimal("0") for _ in self.buy_amounts_pct]
        return [Decimal(x) / Decimal(total) for x in self.buy_amounts_pct]

    @property
    def normalized_sell_weights(self) -> List[Decimal]:
        total = sum(self.sell_amounts_pct)
        if total <= Decimal("0"):
            return [Decimal("0") for _ in self.sell_amounts_pct]
        return [Decimal(x) / Decimal(total) for x in self.sell_amounts_pct]


class RangeInventoryLadderController(ControllerBase):
    """
    Fixed-price accumulation/distribution ladder for spot inventory management.

    Repo-specific compatibility notes:
    - Uses OrderExecutor so your fork's executor/orchestrator structured logging stays active.
    - Emits additional structured events from the controller itself for easier reconciliation in your custom logs.
    - Surfaces both managed-fund equity metrics and native inventory PnL metrics in status/custom_info.

    V9 hardening:
    - Fixes LIMIT_MAKER capability detection for controller mode and falls back safely on connectors like NonKYC.
    - Sizes new orders from free remaining budgets instead of total deployable balances.
    - Adds sequential redistribution so quantization/min-notional skips do not strand capital for a full cycle.
    - Adds session-duration and prolonged-market-data-outage safety pauses for short unattended runs.
    - Writes a dedicated JSONL diagnostic log with heartbeat snapshots for post-run review.

    V12 changes (ledger reconciliation + fast directional recycle):
    - Issue 1: self-healing ledger re-anchor. A persistent over-claim (the fills-only
      ledger believing it holds more than the wallet physically does) is corrected DOWN to
      wallet truth after `ledger_overclaim_reanchor_seconds`. Only ever corrects downward;
      a wallet that exceeds the ledger stays a no-op (legitimate under the self-balance model).
    - Issue 2: a refresh cancel now bypass-marks its level, so re-pricing an order never
      parks the level on cooldown (only genuine fills/closes do).
    - Issue 3: create deferral after a stop is now side-specific -- a stop on one side no
      longer blocks creates on the other.
    - Issue 4: status eligible-price lists index levels via enumerate (no O(n^2) value lookup).
    - Issue 5: `owned_quote`/`owned_base`/`seed_value_quote` and `tracked_fill_executor_ids`
      are validated/coerced on state load (corrupt values quarantine instead of loading).
    - Part B: fast directional recycle. A fill on one side raises the TOTAL balance of the
      asset received (immune to our own refresh cancels, which only move reserved->available);
      that opens a short `recycle_max_latency_seconds` window during which the OPPOSITE side's
      per-level cooldowns are bypassed, so freed funds redeploy within ~1 minute. A one-sided
      wobble with no offsetting fill opens no window, so its cooldown (over-accumulation
      protection) stays fully intact. STATE_SCHEMA_VERSION is intentionally unchanged (10).

    V13 changes (robust fill booking + self-growing managed fund):
    - Part A: fills are now booked per-order from each of OUR orders' cumulative executed
      amounts (sampled every cycle via _book_fills_from_orders), not from transient custom_info
      at close. Partial fills accrue; external transfers are ignored by construction (a deposit
      is not an order); per-order progress lives in the new optional state key
      "booked_fill_progress" (no schema bump). Base comes from the in-flight order's
      executed_amount_base; quote prefers executed_amount_quote and else derives
      filled_base*price; fee prefers the connector's actual fee and else falls back to the new
      `fee_rate` (NonKYC orders carry no fee field). Fees in a third asset (alternateFeeAsset)
      are recorded but never subtracted from the two-asset ledger. Monotonic guards prevent a
      momentary 0 read from un-booking. Booking now runs AFTER the balance reads and BEFORE
      managed_* so the deploy ceiling reflects fills the same cycle.
    - Part B: the fund grows with realized success off the now-accurate ledger
      (managed_fund_value_quote -> deploy_ceiling, capped at max_fund_value_quote). Deposits do
      NOT inflate it; a withdrawal of fund money shrinks it via the v12 re-anchor. The recycle
      windows are now driven by BOOKED fills (sell fill -> buy window, buy fill -> sell window),
      with only a two-sided wallet backstop -- a pure one-sided deposit/withdrawal opens NO
      window (replacing the v12 one-sided-total heuristic).
    - Part C: a guarded, one-shot `reseed_fund_from_wallet_once` (+ optional
      `reseed_fund_target_quote`, re-armable via `reseed_generation`) re-seeds the managed
      baseline from the CURRENT wallet and clears the booking progress. Idempotent per token.

    Per-side cooldown + immediate cross-side refresh (event_refresh_enabled=True, the default):
    - A "refresh" is a per-side operation: cancel the side's resting orders (bypass-marked so no
      residual cooldown) and recreate that side from its CURRENT managed budget (free + the budget
      its own cancelled orders return), distributed by the YAML weights welded to their configured
      price rungs, with min-notional compression dropping the FARTHEST rung from price first (so a
      small budget lands nearest the market -- the 305->312 re-center).
    - Five triggers: (1) a booked BUY fill immediately refreshes the SELL ladder (deploy the new
      base) and arms the buy cooldown; (2) a booked SELL fill immediately refreshes the BUY ladder
      (deploy the new quote) and arms the sell cooldown; (3) buy_cooldown_time lapsing with no buy
      fill re-centers the BUY ladder once; (4) sell_cooldown_time lapsing re-centers the SELL
      ladder once; (5) executor_refresh_time is a GLOBAL periodic timer that refreshes BOTH sides
      independent of fills/cooldowns. A fill NEVER refreshes its own side, and a placement is not a
      fill, so the loop cannot self-trigger. Two guards apply to every refresh: a no-op guard (skip
      the cancel/recreate when the rebuild would reproduce the resting book within tolerance) and a
      dust guard (a sub-min_order_quote freed amount changes nothing -> skip), preventing churn.
    - Setting event_refresh_enabled=False reverts cleanly to the legacy per-executor-age refresh +
      per-level cooldown + directional recycle window.

    Ledger-funded budgets (ledger_funded_budgets=True, the default): new buy/sell orders are sized
    from THIS controller's own managed-fund ledger -- its un-reserved owned quote/base (owned minus
    its own resting reservations) -- bounded by the live wallet as a safety floor, instead of from
    the raw shared wallet balance. This lets MULTIPLE CONTROLLERS SHARE ONE EXCHANGE ACCOUNT WITHOUT
    `shared_account_quote_quota` (each spends only what it owns), and lets a controller redeploy its
    own proceeds (e.g. re-buying with the USDT it just sold into) with no quota change because its
    own ledger grew. `shared_account_quote_quota` remains available as an optional additional hard
    cap. Deposits still raise only the wallet floor, never owned, so deposit-exclusion is preserved.
    Set ledger_funded_budgets=False for the legacy raw-wallet-funded behavior (byte-for-byte).

    OPERATOR NOTE: the fund deliberately ignores deposits, so simply transferring money in will
    NOT raise the managed baseline. To change the baseline: deposit to the intended amount, then
    either set reseed_fund_from_wallet_once=True (bump reseed_generation to re-arm), or stop the
    bot, fund the wallet, quarantine/remove the state file, and restart (re-init from wallet).

    REFRESH BUDGET FIX (2026-07, after the 2026-07-07 live Kraken XMR-USD deadlock):
    - Fix 1 (deterministic refresh budget): every refresh cancel wave records the cancelled
      executors' reservations in a per-side "refresh wave" record. While the wave is
      unresolved, the deploy budgets credit back (a) the reservations of the cancelled
      executors still live/shutting down (exact, from the controller's own reservation
      ledger) and (b) up to the recorded release against the CACHED wallet hold
      (min(released, held)) -- so the rebuild is sized from the funds the cancels return,
      never waiting on the exchange balance poll. Both credits shrink automatically as the
      cancels complete and the wallet cache refreshes, so nothing is ever double-counted.
      Logged at INFO as `refresh budget: free=X + released_reservations=Y = effective=Z`.
    - Fix 2 (`post_refresh_settle_seconds`, default 0): the already-wired settle window
      (cancel wave first, quiet period, then re-place) is verified and covered by tests;
      the primary fix works with this at 0.
    - Fix 3 (zero-level watchdog, `empty_side_watchdog_seconds`, default 60): a side with
      zero live order executors whose effective budget could fund a rebuild is forced
      dirty after the watchdog interval (WARNING + structured event). An armed per-side
      cooldown is respected at most once -- cooldowns only arm on fills, so they can never
      hold an empty ladder empty indefinitely.
    - Fix 4 (deferred creates re-proposed): issued rebuilds are tracked on the wave record;
      if the orchestrator drops the creates (stop/create conflict deferral), the side is
      re-marked dirty and the ladder re-proposed on the next cycle once the conflicting
      stops have cleared -- newest refresh always supersedes older pending proposals.
    - Fix 5 (compression guard): a refresh whose candidate set is EMPTY while live orders
      exist and the effective budget could fund at least one level ABORTS (keeps the
      resting orders, WARNING) instead of cancelling into nothing.

    PREFLIGHT RETRY FIX (2026-07, after the 2026-07-07 19:18 Kraken dust-sell failure --
    the orchestrator's budget preflight consulted the connector's stale cached balance
    right after a confirmed cancel wave, resized the first sell to dust and dropped the
    other 8 terminally; the dust order defeated the zero-level watchdog):
    - Intended-vs-live reconciliation (primary): each issued rebuild records its intended
      ladder (level -> amount) on the wave record. A level is satisfied once any executor
      materialized for it (a fill is success, never re-placed); levels never observed live
      are re-proposed with backoff (`reconcile_retry_seconds`, default 15) up to
      `reconcile_max_attempts` (default 10) per refresh generation, then a WARNING (manual
      attention). Healing marks the side dirty with reason "ladder_reconcile": survivors are
      NEVER cancelled -- the create path fills only the missing rungs, sized from the
      CURRENT effective budget. A newer refresh supersedes and resets the retry state. This
      subsumes the deferred-create re-propose and generalizes the zero-level watchdog: a
      "1 dust order out of 9" state heals exactly like "0 orders".
    - Preflight feedback loop: create actions carry `min_fill_ratio`
      (`preflight_min_fill_ratio`, default 0.25); the orchestrator's budget preflight DROPS
      a resize below that fraction instead of placing dust, and notifies the originating
      controller via on_budget_preflight_result() (best-effort) so the reconciliation
      retries immediately. A live dust order that slips through is stopped and its level
      retried at full size (controller-side backstop).
    - Post-cancel balance refresh: once a wave's cancels finish closing, the controller
      fires one connector._update_balances() (connector-agnostic, best-effort) and holds
      that side's creates until the cached available balance shows the freed collateral or
      `post_cancel_balance_timeout_seconds` (default 15) elapses -- then places anyway and
      the reconciliation heals any residual preflight drops. Makes
      `post_refresh_settle_seconds` usually unnecessary (both remain available).
    - Plan/budget invariant (2026-07-08 addendum): every refresh plan and every issued
      create batch is checked against sum(amounts) <= effective side budget + epsilon
      (quote notional for buys, base for sells). Expected to always hold -- the planner
      sizes FROM the budget -- so a violation is a WARNING + structured event only
      (rate-limited, never blocks placement): a tripwire for future sizing bugs, added
      after the retracted "plans one rung more than owned" analysis of the 2026-07-08
      session logs.

    RECONCILE-SPIN FIX (2026-07-08, after the 12:58 UTC Kraken XMR/USD spin loop -- the
    round-2 gate timed out against a still-stale balance, then the reconciliation retried
    ~every second, placing one preflight-resized SELL fragment per pass and inflating the
    remaining rungs each re-plan until 88% of sell inventory sat idle for 1.5h+):
    - Backoff integrity (bug 1): on_budget_preflight_result records the drop (counter +
      structured event) but NEVER resets next_retry_ts. The old `next_retry_ts = 0.0` reset
      turned reconcile_retry_seconds into a tick-rate (1s) spin; heal retries now honor the
      full flat 15s backoff unconditionally, so the cap-10 window spans >=150s.
    - Re-arming balance gate/refresh (bug 2): the post-cancel gate and forced
      _update_balances() were one-shot per wave. They now RE-ARM per heal attempt -- each
      attempt requests a fresh balance snapshot and holds placement until the freed
      collateral is actually visible (or that attempt's gate window elapses). Default
      `post_cancel_balance_timeout_seconds` raised 5 -> 15 (REST-poll connectors like kraken
      routinely need >5s; NonKYC's WS push is unaffected).
    - Pinned intent (bug 3): the intended ladder (level -> amount) is pinned ONCE at wave
      issuance. A heal re-proposes exactly the pinned missing levels at their pinned amounts
      via `_create_pinned_heal_actions` -- never re-planned or re-normalized from the shrunken
      effective budget (the old path inflated the far rungs 0.195 -> 0.227 every attempt).
      Pins adjust DOWNWARD only for confirmed fills against those levels during the heal
      window (a dust-stopped fragment that partially filled trims its pin and the wave's
      released credit; a fully consumed pin counts as satisfied). A genuinely newer refresh
      trigger supersedes and re-pins.
    - Satisfaction threshold split (bug 4): the reconcile now judges a live rung against
      `reconcile_satisfied_ratio` (default 0.90), NOT preflight_min_fill_ratio (0.25) -- the
      0.25 bar let 81/40/38%-of-intent fragments pass as "satisfied" and hide forever. A rung
      below 0.90 of its pinned amount is stopped and re-placed at full size. During the stale
      window (freed collateral not yet confirmed visible) wave creates go ALL-OR-NONE
      (min_fill_ratio=1) so a preflight resize DROPS instead of leaving a fragment; normal
      resize behavior resumes once the balance is confirmed.
    - Under-deployment watchdog (bug 5, `underdeployed_watchdog_seconds`, default 300): the
      empty-side watchdog required ZERO executors, which the fragments defeated. It now also
      forces a full re-center on a NON-empty side whose free budget could fund another full
      level continuously for the window (no pending wave, no cancels in flight, no armed
      cooldown) -- the terminal backstop that guarantees stranded budget recovers once
      balances settle.
    - Log-volume bounds (bug 6): the orchestrator collapses per-level preflight WARNINGs into
      one summary WARNING per pass (dropped + resized inline); the controller's per-level
      feedback drops to DEBUG with a single INFO summary per heal attempt. Per-level
      structured JSONL events keep full granularity.
    """

    # The stop of the bot waits a moment for late fills, and on_stop() books them.
    keeps_books = True

    STATE_SCHEMA_VERSION = 10
    SUPPORTED_STATE_SCHEMA_VERSIONS = {6, 7, 8, 9, 10}
    STATE_MAX_FUTURE_SKEW_SECONDS = Decimal("86400")  # 1 day
    INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE = Decimal("0.00000001")
    # A refresh-wave record older than this is dropped regardless of state -- a backstop so
    # a wave that never resolves (e.g. plan permanently empty) cannot credit budgets forever.
    REFRESH_WAVE_TTL_SECONDS = 900.0
    # How long a wallet-over-ledger surplus must persist (not settling) before the
    # understatement diagnostic warns. Diagnostic only -- the ledger is never raised.
    LEDGER_UNDERSTATEMENT_PERSISTENCE_SECONDS = 1800.0
    # Reduced cadence for the understatement jsonl diagnostic event once the one-shot
    # baseline WARNING has fired (growth-gate fix, 2026-07-12): offline analysis keeps
    # visibility without the 5-minute warning spam that trained operators to ignore it.
    LEDGER_UNDERSTATEMENT_DIAG_INTERVAL_SECONDS = 1800.0
    # LOG-8 (CSF-V1 Phase 5): settle-grace on the over-claim WARNING (not the re-anchor).
    # Production 2026-07-14 13:35: a WS balance delta landed ~1s before the fill event
    # reached the ledger, reading as a momentary over-claim that self-healed in 1s -- but
    # the warning had already fired. Warn only when the over-claim persists longer than
    # this OR across two consecutive evaluations.
    OVERCLAIM_WARNING_GRACE_SECONDS = 10.0
    # hbpurse P1 (CLA-M02): newest re-anchor events kept in the OPTIONAL state list
    # `reanchor_events` (state file, not the purse journal -- the P4 journal has no cap).
    # The cumulative cut counters are never capped, so the total is always reconstructable.
    REANCHOR_EVENTS_MAX = 50
    # Watchdog fire/skip loop fix rule 4 (2026-07-12): how long after the forced balance
    # refresh request the under-deployment condition must STILL hold before the re-center
    # actually fires (gives the async REST refresh a moment to land in the cached balances).
    _UNDERDEPLOYED_FRESH_BALANCE_GRACE_S = 5.0
    # hbpurse P5 (F15/A6): a declared flow confirms only after a QUIET booking window (mirrors
    # the reseed flat-book deferral); at confirmation the wallet must have moved in the declared
    # direction by at least this fraction of the declared amount to be recorded
    # "wallet_delta_matched" -- otherwise it is recorded "drift" (surfaced, never force-matched,
    # never silently dropped).
    _FLOW_MATCH_FRACTION = Decimal("0.5")
    # Throttle for the "flow armed but cannot confirm on a busy ladder" deferral event so a
    # starved flow stays observable without per-cycle spam.
    _FLOW_CONFIRM_DEFER_LOG_INTERVAL_S = 300.0


    def __init__(self, config: RangeInventoryLadderConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.config = config
        self._state: Dict = {}
        self._state_loaded = False
        self._startup_logged = False
        self._cycles_seen = 0
        self._last_drift_warning_time: float = 0.0
        self._drift_warning_interval: float = 300.0  # warn at most every 5 minutes
        self._last_drift_above_threshold: bool = False
        # LOG-8: persistence tracking for the over-claim warning settle-grace. Timestamp of
        # the first non-settling evaluation that observed the over-claim, and the count of
        # consecutive such evaluations. Reset whenever the over-claim clears.
        self._overclaim_warn_since: Optional[float] = None
        self._overclaim_warn_streak: int = 0
        self._positions_empty_warning_emitted = False
        self._state_recovery_reason: Optional[str] = None
        self._state_recovery_backup_path: Optional[Path] = None
        self._state_migrated_from_version: Optional[int] = None

        # hbpurse P2 (CDX-M01): commit-before-advance discipline. A money-state mutation is
        # applied to a CANDIDATE copy, durably saved, and only adopted (self._state = candidate)
        # ON SUCCESS. A failed save leaves the in-memory ledger UNCHANGED (so the next cycle
        # recomputes the SAME deltas and retries -> booking/reseed/re-anchor are retry-idempotent),
        # counts a state_io_failure, and raises accounting_degraded so NO new orders are proposed
        # until the next successful save clears it. Existing resting orders are never touched.
        self._accounting_degraded: bool = False
        self._state_io_failures: int = 0
        self._last_state_error: str = ""  # why the last commit that failed did so
        # The executors whose whole fee the final booking could not know, so that it took an estimate.
        self._unavailable_fees: List[str] = []
        # The orders that an earlier run has left open, by order ID: their entries in the state, and the
        # connector's own orders, which go on adding up what they fill (see _take_over_orders_left_open).
        self._earlier_orders: Dict[str, Dict[str, Any]] = {}
        self._earlier_in_flight_orders: Dict[str, Any] = {}
        self._order_tracker = None  # of the connector
        # Those that the connector does not know, as the database has them, and whether its amounts are exact.
        self._recorded_orders: Dict[str, InFlightOrder] = {}
        self._are_records_exact = False
        # Those that could not be read from the database, by order ID, with the reason (see _find_recorded_order).
        self._unread_orders: Dict[str, str] = {}
        # Those that the connector does not know, but that have ended by the database (see _has_recorded_end).
        self._recorded_ends: Set[str] = set()
        # The state in memory names orders of a run that was killed, and the file does not have them yet.
        self._has_unsaved_entries = False
        # The connector reports their fills to this. It has only a weak reference (see stop_awaiting_late_fills).
        self._earlier_fill_forwarder = SourceInfoEventForwarder(self._did_fill_earlier_order)
        self._earlier_fill_source = None  # the connector, as long as it does so
        # What is known of the fee of each of their fills, and whether that is all of it, by order ID, trade ID
        # and whether it is in quote (see fee_of_earlier_fill).
        self._earlier_fees: Dict[Tuple[str, str, bool], Tuple[Decimal, bool]] = {}
        # Which of their fills this run has booked, by order ID and trade ID.
        self._booked_earlier_trades: Set[Tuple[str, str]] = set()
        # What this run has used of the cuts of the re-anchors (see _ReanchorCuts).
        self._used_cuts: Dict[Tuple[str, float], Decimal] = {}
        # What the final booking needs of the executors that the strategy may archive although their whole
        # fee is not available, by executor ID (see has_booked).
        self._archived_executors: Dict[str, SimpleNamespace] = {}

        # Same-pair orders present in the connector but absent from this controller's live
        # executors are an ownership break, not spare wallet inventory. This is the exact
        # cross-run failure that can duplicate a ladder after a restart. The create path
        # fails closed while any such order exists and publishes a compact operator summary.
        self._unowned_order_signature: Optional[tuple] = None
        self._unowned_order_last_warning_ts: float = 0.0
        self._unowned_order_summary: Dict[str, Any] = {
            "count": 0,
            "buy_quote": Decimal("0"),
            "sell_base": Decimal("0"),
            "client_order_ids": [],
            "exchange_order_ids": [],
        }

        # hbpurse P4: the append-only purse journal (contract v1). The journal is adopted or
        # bootstrapped by _ensure_purse each cycle; ANY load/save failure fails CLOSED via
        # _purse_degraded (its own flag -- a successful STATE commit must not clear a purse
        # failure), which suppresses new-order proposals exactly like _accounting_degraded.
        # While the journal is un-adoptable, booked rollup deltas and re-anchor records are
        # RETAINED in the pending buffers below and drained on recovery (contract: the pending
        # journal delta is retained in memory and retried every cycle; a crash in that window
        # is surfaced later by checkpoint reconciliation as drift, never fabricated away).
        self._purse: Optional[PurseLedger] = None
        self._purse_degraded: bool = False
        self._purse_degraded_reason: str = ""
        self._purse_degraded_logged: bool = False
        self._purse_pending_records: List[tuple] = []
        self._purse_pending_rollup: Optional[Dict[str, Any]] = None
        self._purse_declaration_ignored_warned: bool = False
        self._purse_last_ref_price: Decimal = Decimal("0")
        self._reseed_deferred_purse_token: Optional[str] = None
        # CDX-R02: once-latch for the wallet-unreadable adopt/bootstrap deferral (reset on the
        # next successful adopt/bootstrap so a recurrence logs again).
        self._purse_wallet_unreadable_logged: bool = False

        # hbpurse P5 (F15/F18/CLA-M04): declared-flow confirmation, wallet checkpoints, and
        # carried-prune drift surfacing.
        # - _flow_quiet_cycles: consecutive quiet (no booked fill, balances settled) cycles the
        #   currently-armed flow has waited; reset on any booked fill or while settling. In-memory
        #   only (a restart just re-accrues the window -- never a double-fire, since the token
        #   idempotency lives in the persisted last_flow_token).
        # - _flow_confirm_deferred_last_ts: throttle for the "armed flow starving on a busy
        #   ladder" deferral event.
        self._flow_quiet_cycles: int = 0
        self._flow_confirm_deferred_last_ts: float = 0.0
        # Wallet-observation checkpoints. _last_checkpoint_ts is None until the first checkpoint
        # opportunity (then the interval counts from there); _purse_checkpoint_due is set by
        # every flow/reseed_epoch/reanchor append and drained by the end-of-cycle checkpoint.
        self._last_checkpoint_ts: Optional[float] = None
        self._purse_checkpoint_due: bool = False
        # Carried progress: the booked_fill_progress ids LOADED from disk this
        # session (a prior session's executors) and the subset OBSERVED live in executors_info.
        # A loaded-but-never-observed id contains already committed amounts, not a lost delta.
        # Retirement is observable, but cannot establish whether any later fill was missed.
        self._loaded_progress_ids: Optional[Set[str]] = None
        self._observed_progress_ids: Set[str] = set()
        self._carried_prune_drift_quote_cum: Decimal = Decimal("0")
        # hbpurse P5 (CDX-R02, DEFERRED from P2 -> folded into the P5 drift surfacing per the
        # P2 adjudication): booking retry is recompute-based (from executors_info), so a fill whose
        # commit FAILED and whose executor then LEAVES executors_info before a successful retry
        # loses its exact delta silently. Capture the last-known ACTUAL cumulative of any executor
        # booked in a FAILED-commit cycle here; if that executor then vanishes before the delta
        # commits, the loss (actual - last durable progress) is surfaced as drift, never dropped.
        # Cleared entirely on any successful commit (every pending delta is then durable).
        self._uncommitted_fill_actuals: Dict[str, Dict[str, str]] = {}

        self._config_rebuild_pending: bool = False
        self._config_rebuild_reason: str = ""
        self._pending_runtime_config_signature: Optional[tuple] = None
        self._applied_runtime_config_signature: Optional[tuple] = None

        self._last_buy_compression_signature: Optional[tuple] = None
        self._last_sell_compression_signature: Optional[tuple] = None
        self._last_price_regime: Optional[str] = None
        # LOG-6: regime-hysteresis state. The candidate regime observed while a change is
        # dwelling, and when it was first observed. Cleared on confirmation or when the
        # price returns to the confirmed regime.
        self._pending_price_regime: Optional[str] = None
        self._pending_regime_since: Optional[float] = None
        self._cooldown_bypass_until_by_level: Dict[str, float] = {}

        # Per-level last filter reason (None = eligible, "blocked", "not_passive").
        # Filter events are emitted only on reason TRANSITIONS, not every cycle --
        # per-cycle emission produced ~271 MB/day of diagnostic JSONL.
        self._buy_level_filter_reasons: Dict[str, Optional[str]] = {}
        self._sell_level_filter_reasons: Dict[str, Optional[str]] = {}

        self._initialization_blocked_reason: Optional[str] = None
        self._initialization_blocked_logged: bool = False
        self._last_market_data_error: Optional[str] = None
        self._limit_maker_fallback_warned: bool = False
        self._supports_limit_maker_cache: Optional[bool] = None

        self._buy_reservation_sources: Dict[str, int] = {}
        self._sell_reservation_sources: Dict[str, int] = {}

        self._market_data_unavailable_since: Optional[float] = None
        self._market_data_hard_pause: bool = False

        self._session_started_ts: Optional[float] = None
        self._session_expired: bool = False
        self._session_expired_reason: str = ""
        self._session_expired_logged: bool = False

        self._last_diagnostic_heartbeat_ts: float = 0.0
        self._refresh_quiet_until: float = 0.0
        self._last_live_runtime_settings_signature: Optional[tuple] = None

        # v12 Issue 1: timestamp at which a persistent ledger over-claim was first
        # observed above threshold. Reset to None whenever the over-claim clears or is
        # re-anchored; used to enforce the ledger_overclaim_reanchor_seconds grace period.
        self._overclaim_since: Optional[float] = None

        # v12 Issue 3: per-cycle, side-specific create-deferral flags. Set when a stop is
        # proposed on that side this cycle so creates on the SAME side are skipped while
        # the unaffected side is still free to place. Reset every determine_executor_actions.
        self._defer_buy_creates_this_cycle: bool = False
        self._defer_sell_creates_this_cycle: bool = False

        # v12 Part B: previous-cycle TOTAL balances + directional recycle windows.
        # A rise in TOTAL balance (immune to our own refresh cancels, which only move
        # reserved->available with no total change) signals a fill/deposit and opens a
        # short window during which the targeted side's level cooldowns are bypassed.
        self._prev_total_quote_balance: Optional[Decimal] = None
        self._prev_total_base_balance: Optional[Decimal] = None
        self._recycle_bypass_buy_until: float = 0.0
        self._recycle_bypass_sell_until: float = 0.0

        # v13 Part A: which side(s) had a fill BOOKED this cycle (set by _book_fills_from_orders).
        # These drive the recycle windows (a booked sell fill funds buys; a booked buy fill funds
        # sells) -- a deposit is not an order, so it never sets these and opens no window.
        self._booked_buy_fill_this_cycle: bool = False
        self._booked_sell_fill_this_cycle: bool = False
        # v15: time of the most recent BOOKED fill. The wallet snapshot lags a fill by up to one
        # balance poll (~120s on poll-only connectors), so over-claim checks defer within
        # fill_settle_grace_seconds of this timestamp (see _within_fill_settle_grace).
        self._last_fill_booked_ts: Optional[float] = None
        # v13 Part C: set for one cycle right after a guarded re-seed so booking re-baselines
        # open orders to their current cumulative executed amount instead of retroactively
        # re-booking already-realized fills.
        self._reseed_just_applied: bool = False

        # Per-side cooldown + immediate cross-side refresh model (event_refresh_enabled=True).
        # A booked fill on one side immediately marks the OPPOSITE side dirty (deploy the new
        # proceeds) and arms its OWN cooldown; that side re-centers only after its cooldown
        # lapses with no further fill; executor_refresh_time is a global periodic refresh of both
        # sides. A placement is NOT a fill -- only booked fills touch the *_fill_ts / *_armed
        # state, so recreating orders can never self-trigger a loop.
        self._last_buy_fill_ts: float = 0.0
        self._last_sell_fill_ts: float = 0.0
        self._buy_cooldown_armed: bool = False
        self._sell_cooldown_armed: bool = False
        self._last_global_refresh_ts: float = 0.0
        self._buy_side_dirty: bool = False
        self._sell_side_dirty: bool = False
        # Why each side is currently dirty (surfaced on the range_ladder_side_refresh event).
        self._buy_dirty_reason: str = ""
        self._sell_dirty_reason: str = ""
        # First fully-processed cycle seeds the global timer and places both ladders.
        self._refresh_timers_initialized: bool = False

        # One-sided / wind-down mode: previous cycle's enable_buys/enable_sells so the
        # side-disabled / side-reenabled info events fire once per transition, not every
        # cycle. Seeded True/True so a controller STARTED with a side disabled still emits
        # the disabled event once on its first cycle.
        self._prev_side_enabled: Dict[str, bool] = {"buy": True, "sell": True}

        # Ledger-funded budgets: per-side latch for the wallet-floor-binding diagnostic so it
        # warns once per binding episode (transition-based), not every cycle.
        self._buy_wallet_floor_bound: bool = False
        self._sell_wallet_floor_bound: bool = False

        # Buy-side fee headroom reserved by the most recent _compute_deploy_budgets call
        # (quote withheld so the exchange's notional + fee hold fits the budget).
        self._last_buy_fee_headroom_quote: Decimal = Decimal("0")

        # Re-seed deferral latches: each "deferred" warning/event fires once per reseed token,
        # not per cycle. hbpurse P3 (F19) adds the freshness and plausibility deferral reasons;
        # they are tracked SEPARATELY from the active-orders latch so a later reason still warns
        # on the same token (a shared latch would swallow the second warning).
        self._reseed_deferred_warned_token: Optional[str] = None
        self._reseed_deferred_unsettled_token: Optional[str] = None
        self._reseed_deferred_implausible_token: Optional[str] = None

        # Ledger-understatement diagnostic (the inverse of the over-claim): timestamp the
        # wallet-over-ledger surplus first exceeded the threshold, plus its own warning
        # rate-limit timestamp. Deliberately NOT shared with the over-claim warning state.
        self._understatement_since: Optional[float] = None
        self._last_understatement_warning_time: float = 0.0
        # Growth gate (2026-07-12): surplus value at the last WARNING (the baseline) and when
        # it was set. A stable surplus warns ONCE per episode/session; re-warns require growth
        # past understatement_growth_threshold_quote PLUS a booked fill since the baseline.
        # The jsonl diagnostic event keeps flowing at a reduced cadence for offline analysis.
        self._understatement_baseline: Optional[Decimal] = None
        self._understatement_baseline_ts: float = 0.0
        self._understatement_last_diag_ts: float = 0.0

        # Diagnostic JSONL rotation: last time the file size was stat()ed (throttled to
        # once per _DIAG_SIZE_CHECK_INTERVAL_S so the stat doesn't run on every event).
        self._diag_last_size_check_ts: float = 0.0

        # Diagnostic filename session stamp (2026-07-12): generated ONCE per controller
        # session from local container wall-clock time, so every restart opens a NEW
        # diagnostic jsonl and files from multiple runs can be harvested into one analysis
        # directory without colliding. ONLY the diagnostic file is stamped -- the state
        # .json and its .owner marker keep their fixed names (resume/ownership relies on
        # finding them at the same path across restarts).
        self._diagnostic_session_stamp: str = time.strftime("%Y%m%d-%H%M%S", time.localtime())

        # State-path anchoring: the relative Path("data") default resolved to an absolute
        # path once at first use (logged so an unexpected CWD is visible post-mortem), and
        # a flag for the <state>.owner contention-marker check. It is set once the marker is
        # written. The other two keep the warnings to one each if that takes more than one try.
        self._state_path_abs: Optional[Path] = None
        self._state_owner_checked: bool = False
        self._state_contention_reported: bool = False
        self._state_owner_failure_logged: bool = False

        # Refresh-wave records (refresh budget fix 1 + deferred-create re-propose fix 4).
        # Per side: None, or a dict with
        #   released       Decimal -- sum of the cancelled executors' reservations at cancel
        #                  time (quote for buys, base for sells); fixed for the wave's life.
        #   cancelled_ids  set     -- executor ids cancelled by this wave.
        #   started_ts     float   -- wave start (cancel emission), for the TTL backstop. Moved on
        #                  by the length of every interruption (see _note_wave_time).
        #   issued_ts      float|None -- when the rebuild's creates were last emitted.
        #   issued_count   int     -- how many creates the last emission carried.
        #   attempts       int     -- re-propose attempts after the orchestrator dropped them.
        #   last_log       tuple|None -- latch for the INFO budget log (log on change only).
        self._refresh_wave: Dict[str, Optional[dict]] = {"buy": None, "sell": None}
        # When _note_wave_time was called last.
        self._wave_time_noted_ts: Optional[float] = None
        # Wallet/ledger credits applied by the CURRENT cycle's budget computation (read by
        # _side_rebuild_budget_* so the planner never double-counts the wave's reservations).
        self._wave_ledger_credit_quote: Decimal = Decimal("0")
        self._wave_ledger_credit_base: Decimal = Decimal("0")

        # Zero-level deadlock watchdog (fix 3): per side, when the side first became
        # empty-but-fundable (None while healthy).
        self._side_empty_since: Dict[str, Optional[float]] = {"buy": None, "sell": None}

        # Reconcile-spin fix (bug 5): terminal under-deployment backstop. Per side, when the
        # side first became under-deployed-but-fundable (non-empty, yet idle free budget can
        # fund another full level). None while fully deployed or empty.
        self._side_underdeployed_since: Dict[str, Optional[float]] = {"buy": None, "sell": None}

        # Watchdog fire/skip loop fix (2026-07-12, the 234-fires-in-20h loop):
        # - noop streak/budget: consecutive watchdog-forced refreshes the planner skipped as
        #   noop_or_dust; each one doubles the next fire's threshold (capped at 8x) for the
        #   SAME free-budget value -- any budget change resets the backoff.
        # - suppressed latch: once-per-episode emission of the fully-deployed suppression
        #   diagnostic (rule 1), so the condition stays observable without log spam.
        # - fresh-balance ts: rule 4 -- the FIRST fire of an episode requests a connector
        #   balance refresh and the re-center is deferred until the condition persists on
        #   fresh data (stale cached budgets were implicated in production).
        self._underdeployed_noop_streak: Dict[str, int] = {"buy": 0, "sell": 0}
        self._underdeployed_noop_budget: Dict[str, Optional[Decimal]] = {"buy": None, "sell": None}
        self._underdeployed_suppressed_logged: Dict[str, bool] = {"buy": False, "sell": False}
        self._underdeployed_fresh_balance_ts: Dict[str, Optional[float]] = {"buy": None, "sell": None}

        # Intended-vs-live reconciliation (preflight-retry fix): executor ids of live
        # dust-sized orders (preflight-resized below preflight_min_fill_ratio of their
        # intended amount) queued for a targeted stop so their levels retry at full size.
        self._reconcile_stop_ids: Set[str] = set()

        # Plan/budget invariant (2026-07-08 addendum): per-side rate-limit latch for the
        # sum(planned) <= effective budget safety-net warning.
        self._plan_invariant_last_warn: Dict[str, float] = {"buy": 0.0, "sell": 0.0}
        # Plan/budget invariant fix (2026-07-12): per-side rate-limit latch for the
        # range_ladder_plan_budget_shaved diagnostic (the planner runs several times per tick).
        self._plan_shave_last_emit: Dict[str, float] = {"buy": 0.0, "sell": 0.0}


    @property
    def state_path(self) -> Path:
        file_name = self.config.state_file_name or f"range_inventory_ladder_{self.config.id}.json"
        composed = Path("data") / file_name
        _assert_path_contained(
            composed,
            self.config.state_file_name,
            # `is True` rather than bool(): fail closed on a config that lacks the field or
            # returns something merely truthy for it. Only a literal True opts out.
            getattr(self.config, "allow_absolute_state_file_name", False) is True,
            "state_file_name",
        )
        return composed

    @property
    def state_path_abs(self) -> Path:
        """state_path resolved to an absolute path ONCE at first use, so post-mortems can
        tell which file a controller actually wrote when the CWD was not the expected one."""
        if self._state_path_abs is None:
            try:
                self._state_path_abs = self.state_path.resolve()
            except OSError:
                self._state_path_abs = self.state_path.absolute()
        return self._state_path_abs

    @property
    def purse_path(self) -> Path:
        """hbpurse P4 (contract v1): the purse journal lives NEXT TO the state file --
        `<state_stem>.purse.json` -- so it inherits state_path's containment assertion and
        survives the state-file quarantine rename untouched (F2/F3: the quarantine only ever
        moves state_path itself)."""
        return purse_path_for_state(self.state_path)

    @property
    def diagnostic_log_path(self) -> Path:
        """The diagnostic jsonl path, stamped with the session-start datetime (2026-07-12):
        `<name>.jsonl` -> `<name>_{YYYYMMDD-HHMMSS}.jsonl`. The stamp is fixed for the
        session, so every restart opens a fresh file and harvested files never collide.
        Derived INDEPENDENTLY of state_path -- the state .json / .json.owner names must
        stay byte-identical across restarts."""
        file_name = self.config.diagnostic_log_file_name or f"range_inventory_ladder_{self.config.id}.diagnostic.jsonl"
        stem, dot, ext = file_name.rpartition(".")
        if dot:
            stamped = f"{stem}_{self._diagnostic_session_stamp}.{ext}"
        else:
            stamped = f"{file_name}_{self._diagnostic_session_stamp}"
        composed = Path("data") / stamped
        # Sibling use-site of state_path: same Path("data") / <name> composition, same escape.
        # No opt-out here -- C1 defines one for the state file only.
        _assert_path_contained(composed, self.config.diagnostic_log_file_name, False, "diagnostic_log_file_name")
        return composed

    @staticmethod
    def _json_safe(value: Any):
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, dict):
            return {str(k): RangeInventoryLadderController._json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [RangeInventoryLadderController._json_safe(v) for v in value]
        return value

    _DIAG_SIZE_CHECK_INTERVAL_S = 60.0

    def _maybe_rotate_diagnostic_log(self):
        """Rotate the diagnostic JSONL when it exceeds diagnostic_log_max_bytes:
        name.jsonl -> .1, shifting .1 -> .2 etc., deleting beyond
        diagnostic_log_backup_count. The size stat is throttled to once per
        _DIAG_SIZE_CHECK_INTERVAL_S. Exception-safe by contract: any failure is swallowed
        and the append proceeds against the current file."""
        try:
            now = self.market_data_provider.time()
            if (now - self._diag_last_size_check_ts) < self._DIAG_SIZE_CHECK_INTERVAL_S:
                return
            self._diag_last_size_check_ts = now
            path = self.diagnostic_log_path
            if not path.exists() or path.stat().st_size <= int(self.config.diagnostic_log_max_bytes):
                return
            keep = int(self.config.diagnostic_log_backup_count)
            oldest = Path(f"{path}.{keep}")
            if oldest.exists():
                oldest.unlink()
            for n in range(keep - 1, 0, -1):
                rotated = Path(f"{path}.{n}")
                if rotated.exists():
                    os.replace(str(rotated), f"{path}.{n + 1}")
            os.replace(str(path), f"{path}.1")
        except Exception:
            pass

    def _write_diagnostic_event(self, event_type: str, **payload):
        if not self.config.diagnostic_log_enabled:
            return
        try:
            self.diagnostic_log_path.parent.mkdir(parents=True, exist_ok=True)
            self._maybe_rotate_diagnostic_log()
            record = {
                "ts_ms": int(self.market_data_provider.time() * 1e3),
                "event_type": event_type,
                "controller_id": self.config.id,
                "controller_name": self.config.controller_name,
                "connector": self.config.connector_name,
                "trading_pair": self.config.trading_pair,
                **self._json_safe(payload),
            }
            with self.diagnostic_log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
        except Exception:
            pass

    _DIAGNOSTIC_SKIP_EVENTS = frozenset({
        "range_ladder_cycle",
        "range_ladder_noop_cycle",
    })

    def _emit_structured(self, event_type: str, **payload):
        safe_payload = self._json_safe(payload)
        try:
            get_structured_logger().emit(event_type, controller_id=self.config.id, **safe_payload)
        except Exception:
            pass
        if event_type not in self._DIAGNOSTIC_SKIP_EVENTS:
            self._write_diagnostic_event(event_type, **safe_payload)

    def _safe_get_balance(self, asset: str) -> Decimal:
        try:
            return _safe_decimal(
                self.market_data_provider.get_balance(self.config.connector_name, asset),
                f"balance_{asset}",
                default="0",
            )
        except Exception:
            return Decimal("0")

    def _safe_get_available_balance(self, asset: str) -> Decimal:
        try:
            return _safe_decimal(
                self.market_data_provider.get_available_balance(self.config.connector_name, asset),
                f"available_balance_{asset}",
                default="0",
            )
        except Exception:
            return Decimal("0")

    def _strict_get_balance(self, asset: str) -> Decimal:
        """hbpurse P4 (CDX-R02): a wallet read destined for a PERMANENT journal record must
        never absorb a failed read as zero (the _safe_* helpers exist for budget clamps, where
        zero fails closed; in an opening epoch zero is a fabricated observation). Raises
        _WalletReadError on any exception, unparseable/non-finite value, or negative balance."""
        try:
            value = _safe_decimal(
                self.market_data_provider.get_balance(self.config.connector_name, asset),
                f"balance_{asset}",
            )
        except Exception as exc:
            raise _WalletReadError(f"balance_{asset}: {exc}") from exc
        if value < Decimal("0"):
            raise _WalletReadError(f"balance_{asset} is negative: {value}")
        return value

    def _strict_get_available_balance(self, asset: str) -> Decimal:
        try:
            value = _safe_decimal(
                self.market_data_provider.get_available_balance(self.config.connector_name, asset),
                f"available_balance_{asset}",
            )
        except Exception as exc:
            raise _WalletReadError(f"available_balance_{asset}: {exc}") from exc
        if value < Decimal("0"):
            raise _WalletReadError(f"available_balance_{asset} is negative: {value}")
        return value

    def _emit_diagnostic_heartbeat_if_due(self):
        if not self.config.diagnostic_log_enabled or not self.processed_data:
            return
        now = self.market_data_provider.time()
        if now - self._last_diagnostic_heartbeat_ts < self.config.diagnostic_heartbeat_interval_seconds:
            return
        self._last_diagnostic_heartbeat_ts = now
        p = self.processed_data
        session_elapsed_s = 0.0 if self._session_started_ts is None else max(0.0, now - self._session_started_ts)
        self._emit_structured(
            "range_ladder_diagnostic_heartbeat",
            session_elapsed_s=round(session_elapsed_s, 3),
            session_expired=self._session_expired,
            session_expired_reason=self._session_expired_reason,
            market_data_hard_pause=self._market_data_hard_pause,
            market_data_error=p.get("market_data_error", ""),
            market_data_ready=p.get("market_data_ready", True),
            initialization_ready=p.get("initialization_ready", True),
            initialization_blocked_reason=p.get("initialization_blocked_reason", ""),
            reference_price=p.get("reference_price", Decimal("0")),
            best_bid=p.get("best_bid", Decimal("0")),
            best_ask=p.get("best_ask", Decimal("0")),
            price_regime=p.get("price_regime", ""),
            managed_quote_total=p.get("managed_quote_total", Decimal("0")),
            managed_base_total=p.get("managed_base_total", Decimal("0")),
            managed_fund_value_quote=p.get("managed_fund_value_quote", Decimal("0")),
            free_buy_budget_quote=p.get("free_buy_budget_quote", Decimal("0")),
            free_sell_budget_base=p.get("free_sell_budget_base", Decimal("0")),
            buy_fee_headroom_quote=p.get("buy_fee_headroom_quote", Decimal("0")),
            ledger_surplus_quote=p.get("ledger_surplus_quote", Decimal("0")),
            refresh_wave_release_buy_quote=p.get("refresh_wave_release_buy_quote", Decimal("0")),
            refresh_wave_release_sell_base=p.get("refresh_wave_release_sell_base", Decimal("0")),
            ledger_funded_budgets=p.get("ledger_funded_budgets", bool(self.config.ledger_funded_budgets)),
            owned_quote_free=p.get("owned_quote_free", Decimal("0")),
            owned_base_free=p.get("owned_base_free", Decimal("0")),
            available_quote_balance=p.get("available_quote_balance", Decimal("0")),
            available_base_balance=p.get("available_base_balance", Decimal("0")),
            active_buy_reserved_quote=p.get("active_buy_reserved_quote", Decimal("0")),
            active_sell_reserved_base=p.get("active_sell_reserved_base", Decimal("0")),
            active_order_executors=len(self._active_order_executors()),
            tracked_positions=len(self.positions_held or []),
            blocked_level_ids=sorted(list(p.get("blocked_level_ids", set()))),
            not_passive_buy_level_ids=sorted(
                lid for lid, reason in self._buy_level_filter_reasons.items() if reason == "not_passive"
            ),
            not_passive_sell_level_ids=sorted(
                lid for lid, reason in self._sell_level_filter_reasons.items() if reason == "not_passive"
            ),
            reconciliation_gap_quote=p.get("reconciliation_gap_quote", Decimal("0")),
            inventory_global_pnl_quote=p.get("inventory_global_pnl_quote", Decimal("0")),
            reservation_sources_buy=self._buy_reservation_sources,
            reservation_sources_sell=self._sell_reservation_sources,
            diagnostic_log_path=self.diagnostic_log_path,
        )

    def _runtime_config_signature(self) -> tuple:
        return (
            tuple(str(price) for price in self.config.buy_prices),
            tuple(str(weight) for weight in self.config.buy_amounts_pct),
            tuple(str(price) for price in self.config.sell_prices),
            tuple(str(weight) for weight in self.config.sell_amounts_pct),
            str(self.config.max_fund_value_quote),
            str(self.config.min_order_quote),
            bool(self.config.allow_partial_levels),
            bool(self.config.passive_order_placement),
        )

    def _live_runtime_settings_signature(self) -> tuple:
        return (
            int(self.config.executor_refresh_time),
            int(self.config.cooldown_time),
            str(self.config.max_session_duration_hours),
            int(self.config.max_market_data_unavailable_seconds),
            int(self.config.recycle_max_latency_seconds),
        )

    def _handle_live_runtime_settings_update(self):
        current_signature = self._live_runtime_settings_signature()
        if self._last_live_runtime_settings_signature is None:
            self._last_live_runtime_settings_signature = current_signature
            return
        if current_signature == self._last_live_runtime_settings_signature:
            return

        previous_signature = self._last_live_runtime_settings_signature
        self._last_live_runtime_settings_signature = current_signature
        self.logger().warning(
            f"{self.config.id}: detected hot-updated live runtime settings. "
            f"executor_refresh_time={self.config.executor_refresh_time}, "
            f"cooldown_time={self.config.cooldown_time}, "
            f"max_session_duration_hours={self.config.max_session_duration_hours}, "
            f"max_market_data_unavailable_seconds={self.config.max_market_data_unavailable_seconds}, "
            f"recycle_max_latency_seconds={self.config.recycle_max_latency_seconds}"
        )
        self._emit_structured(
            "range_ladder_live_runtime_settings_updated",
            previous_signature=list(previous_signature),
            current_signature=list(current_signature),
            executor_refresh_time=self.config.executor_refresh_time,
            cooldown_time=self.config.cooldown_time,
            max_session_duration_hours=self.config.max_session_duration_hours,
            max_market_data_unavailable_seconds=self.config.max_market_data_unavailable_seconds,
            recycle_max_latency_seconds=self.config.recycle_max_latency_seconds,
        )

    def _cleanup_cooldown_bypass(self):
        now = self.market_data_provider.time()
        self._cooldown_bypass_until_by_level = {
            level_id: expiry_ts
            for level_id, expiry_ts in self._cooldown_bypass_until_by_level.items()
            if expiry_ts > now
        }

    def _mark_bypass_cooldown_for_level(self, level_id: Optional[str]):
        if not level_id:
            return
        # The bypass must outlive the SIDE's real cooldown: with a per-side cooldown
        # configured longer than the legacy cooldown_time, a flat cooldown_time+1 bypass
        # would expire before the side's cooldown lapsed. Derive from the level's side;
        # an unknown prefix conservatively takes the longer of the two.
        if level_id.startswith("buy_"):
            side_cooldown = self.config.effective_buy_cooldown_time
        elif level_id.startswith("sell_"):
            side_cooldown = self.config.effective_sell_cooldown_time
        else:
            side_cooldown = max(
                self.config.effective_buy_cooldown_time,
                self.config.effective_sell_cooldown_time,
            )
        self._cooldown_bypass_until_by_level[level_id] = (
            self.market_data_provider.time() + max(1, side_cooldown + 1)
        )

    def _should_bypass_level_cooldown(self, level_id: Optional[str]) -> bool:
        if not level_id:
            return False
        self._cleanup_cooldown_bypass()
        expiry_ts = self._cooldown_bypass_until_by_level.get(level_id)
        return expiry_ts is not None and expiry_ts > self.market_data_provider.time()

    def _desired_level_ids(self) -> Set[str]:
        return {
            *(self._buy_level_id(idx) for idx in range(len(self.config.buy_prices))),
            *(self._sell_level_id(idx) for idx in range(len(self.config.sell_prices))),
        }

    def _current_price_regime(self, reference_price: Decimal) -> str:
        highest_buy = self.config.buy_prices[0]
        lowest_buy = self.config.buy_prices[-1]
        lowest_sell = self.config.sell_prices[0]
        highest_sell = self.config.sell_prices[-1]

        if reference_price < lowest_buy:
            return "below_buy_range"
        if reference_price > highest_sell:
            return "above_sell_range"
        if reference_price > highest_buy and reference_price < lowest_sell:
            return "between_ladders"
        if lowest_buy <= reference_price <= highest_buy:
            return "inside_buy_band"
        if lowest_sell <= reference_price <= highest_sell:
            return "inside_sell_band"
        return "between_bands"

    def _build_state_backup_path(self, reason: str) -> Path:
        timestamp_ms = int(self.market_data_provider.time() * 1e3)
        return self.state_path.with_name(
            f"{self.state_path.stem}.{reason}.{timestamp_ms}{self.state_path.suffix}"
        )

    def _quarantine_state_file(self, reason: str, error: str):
        backup_path = self._build_state_backup_path(reason)
        self._state_recovery_reason = reason
        self._state_recovery_backup_path = backup_path

        self.logger().warning(
            f"Rejecting state file {self.state_path} ({reason}), moving it to {backup_path}: {error}"
        )
        self._emit_structured(
            "range_ladder_state_rejected",
            state_file=str(self.state_path),
            backup_file=str(backup_path),
            reason=reason,
            error=str(error),
        )
        if reason == "corrupt_state":
            self._emit_structured(
                "range_ladder_corrupt_state_recovered",
                state_file=str(self.state_path),
                backup_file=str(backup_path),
                error=str(error),
            )
        try:
            os.replace(self.state_path, backup_path)
        except OSError as move_error:
            # hbpurse P2 (A2 carry-along + CDX-R04): the backup MOVE failed (e.g. a Windows file
            # lock). Do NOT swallow it. The quarantine is followed by a re-initialization that
            # os.replace()s a FRESH state onto state_path -- which would DESTROY the only copy of
            # the rejected ledger. So first make a BEST-EFFORT COPY of the rejected bytes to the
            # backup path (copy2 does not use os.replace, so it survives a rename-only lock). If
            # even the copy fails, leave the original in place and record the loss loudly -- and
            # note that re-init's own save is now commit-disciplined (CDX-R01), so a still-locked
            # path fails closed rather than silently overwriting the rejected ledger.
            preserved = False
            try:
                shutil.copy2(self.state_path, backup_path)
                preserved = True
            except OSError as copy_error:
                self.logger().error(
                    f"{self.config.id}: could ALSO not copy rejected state file {self.state_path} "
                    f"to {backup_path}: {copy_error}. The rejected ledger may be overwritten by the "
                    f"recovery initialization only if that write succeeds despite this failure.",
                    exc_info=True,
                )
            self.logger().error(
                f"{self.config.id}: FAILED to move rejected state file {self.state_path} to "
                f"{backup_path}: {move_error}. "
                + (f"Preserved a recoverable copy of the rejected ledger at {backup_path}; "
                   if preserved else "Could NOT preserve a backup copy; ")
                + "the original is left in place and re-initialization is commit-disciplined so it "
                "cannot silently overwrite a still-locked ledger; the ledger is NOT deleted or "
                "truncated here.",
                exc_info=True,
            )
            self._emit_structured(
                "range_ladder_state_backup_failed",
                state_file=str(self.state_path),
                backup_file=str(backup_path),
                reason=reason,
                error=str(move_error),
                preserved_backup=str(preserved),
            )

    @staticmethod
    def _d(value, default: str = "0") -> Decimal:
        return _safe_decimal(value, "numeric value", default=default)


    def _validate_loaded_state(self, raw: Dict) -> Dict:
        if not isinstance(raw, dict):
            raise ValueError("State payload must be a JSON object")

        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        required_keys = {
            "schema_version",
            "controller_name",
            "controller_type",
            "controller_id",
            "connector_name",
            "trading_pair",
            "base_asset",
            "quote_asset",
            "initialized",
            "reserve_quote_balance",
            "reserve_base_balance",
            "initial_managed_quote",
            "initial_claimed_base_amount",
            "initial_reference_price",
            "initialized_timestamp",
        }
        missing_keys = sorted(required_keys - set(raw.keys()))
        if missing_keys:
            if "schema_version" in missing_keys:
                self.logger().warning(
                    f"State file {self.state_path} appears to be from a pre-v6 controller version "
                    "(missing schema_version). It will be quarantined and the controller will re-initialize "
                    "from current wallet balances."
                )
            raise ValueError(f"Missing required state keys: {', '.join(missing_keys)}")

        try:
            schema_version = int(raw.get("schema_version"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid schema_version: {raw.get('schema_version')}") from exc

        if schema_version not in self.SUPPORTED_STATE_SCHEMA_VERSIONS:
            raise ValueError(
                f"Unsupported state schema_version {schema_version}; supported versions: "
                f"{sorted(self.SUPPORTED_STATE_SCHEMA_VERSIONS)}"
            )

        if raw.get("controller_name") != self.config.controller_name:
            raise ValueError(
                f"State controller_name {raw.get('controller_name')} does not match {self.config.controller_name}"
            )
        if raw.get("controller_type") != self.config.controller_type:
            raise ValueError(
                f"State controller_type {raw.get('controller_type')} does not match {self.config.controller_type}"
            )
        if raw.get("controller_id") != self.config.id:
            raise ValueError(
                f"State controller_id {raw.get('controller_id')} does not match {self.config.id}"
            )
        if raw.get("connector_name") != self.config.connector_name:
            raise ValueError(
                f"State connector_name {raw.get('connector_name')} does not match {self.config.connector_name}"
            )
        if raw.get("trading_pair") != self.config.trading_pair:
            raise ValueError(
                f"State trading_pair {raw.get('trading_pair')} does not match {self.config.trading_pair}"
            )
        if raw.get("base_asset") != base_asset or raw.get("quote_asset") != quote_asset:
            raise ValueError(
                f"State assets {raw.get('base_asset')}-{raw.get('quote_asset')} do not match {base_asset}-{quote_asset}"
            )
        if raw.get("initialized") is not True:
            raise ValueError("State initialized flag must be true")

        validated = dict(raw)
        for key in [
            "reserve_quote_balance",
            "reserve_base_balance",
            "initial_managed_quote",
            "initial_claimed_base_amount",
            "initial_reference_price",
            "initialized_timestamp",
        ]:
            try:
                parsed = _safe_decimal(raw.get(key), f"state field '{key}'")
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            if parsed < Decimal("0"):
                raise ValueError(f"State field '{key}' must be non-negative")
            validated[key] = str(parsed)

        initialized_timestamp = Decimal(validated["initialized_timestamp"])
        now_ts = Decimal(str(self.market_data_provider.time()))
        if initialized_timestamp > (now_ts + self.STATE_MAX_FUTURE_SKEW_SECONDS):
            raise ValueError(
                f"State initialized_timestamp {initialized_timestamp} is unreasonably far in the future"
            )

        # Migration from v9 → v10: derive owned_quote/owned_base from existing fields
        if "owned_quote" not in validated:
            initial_managed = Decimal(validated.get("initial_managed_quote", "0"))
            validated["owned_quote"] = str(initial_managed)
        if "owned_base" not in validated:
            initial_base = Decimal(validated.get("initial_claimed_base_amount", "0"))
            validated["owned_base"] = str(initial_base)
        # Self-balance hardening: derive the seed value (deploy-ceiling floor) for
        # states written before seed_value_quote existed. The realized seed value is
        # the initial managed quote plus the initial claimed base valued at the
        # initial reference price.
        if "seed_value_quote" not in validated:
            initial_managed = Decimal(validated.get("initial_managed_quote", "0"))
            initial_base = Decimal(validated.get("initial_claimed_base_amount", "0"))
            initial_ref = Decimal(validated.get("initial_reference_price", "0"))
            validated["seed_value_quote"] = str(initial_managed + initial_base * initial_ref)

        # v12 Issue 5: validate the ledger fields now that the v9->v10 migration defaults
        # guarantee the keys exist. A corrupt (negative / NaN / non-numeric) ledger value
        # must trip the quarantine path instead of loading silently and corrupting every
        # reported figure (managed fund value, PnL, deploy ceiling, reconciliation gap).
        for key in ["owned_quote", "owned_base", "seed_value_quote"]:
            try:
                parsed = _safe_decimal(validated.get(key), f"state field '{key}'")
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            if parsed < Decimal("0"):
                raise ValueError(f"State field '{key}' must be non-negative")
            validated[key] = str(parsed)

        # v12 Issue 5: tracked_fill_executor_ids must be a list; coerce anything else
        # (missing, null, scalar, dict) to an empty list so the fills-loop never crashes.
        if not isinstance(validated.get("tracked_fill_executor_ids"), list):
            validated["tracked_fill_executor_ids"] = []

        # hbpurse P2 (CLA-M03): validate booked_fill_progress with the SAME discipline as the
        # monetary fields. It is an OPTIONAL v10 key, so missing/None -> {}. But a value that
        # loads clean yet is unbookable (a non-dict payload, a non-string key, or a base/quote/
        # fees that is non-numeric / non-finite / negative) would raise EVERY booking cycle into
        # the blanket except -- booking silently dies while trading continues, and the poison
        # rides copy-forward to the next deploy. Refuse it here (quarantine) instead.
        progress_raw = validated.get("booked_fill_progress")
        if progress_raw is None:
            # Missing/None is a valid absence -> treated as {} by the booking read (the existing
            # `isinstance(progress_raw, dict)` guard). Leave the state UNTOUCHED (do NOT materialize
            # the key) so a pre-progress v10 file round-trips byte-identically -- the existing
            # test_v10_state_without_progress_loads_and_books_forward regression pins this.
            pass
        elif not isinstance(progress_raw, dict):
            raise ValueError("State field 'booked_fill_progress' must be a JSON object")
        else:
            for entry_key, entry_val in progress_raw.items():
                if not isinstance(entry_key, str):
                    raise ValueError(
                        f"State 'booked_fill_progress' key {entry_key!r} must be a string"
                    )
                if not isinstance(entry_val, dict):
                    raise ValueError(
                        f"State 'booked_fill_progress[{entry_key}]' entry must be a JSON object"
                    )
                for money_key in ("base", "quote", "fees"):
                    # default="0" mirrors the booking read (self._d(entry.get(k), "0")): a MISSING
                    # sub-key is fine (defaults to 0), a PRESENT non-numeric/non-finite one raises.
                    parsed = _safe_decimal(
                        entry_val.get(money_key),
                        f"booked_fill_progress[{entry_key}].{money_key}",
                        default="0",
                    )
                    if parsed < Decimal("0"):
                        raise ValueError(
                            f"State 'booked_fill_progress[{entry_key}].{money_key}' must be non-negative"
                        )
            # A valid progress map is left UNTOUCHED (loads byte-identically).

        # hbpurse P2 (CLA-M03): validate the P1 (F5/CLA-M02) optional keys too. MISSING keys are
        # fine -- a pre-P1 state file must still load, and each use-site applies its own default
        # (backward compat is pinned by test_pre_p1_state_without_reanchor_keys_loads; materializing
        # defaults here would break that byte-round-trip). A PRESENT but corrupt value trips the
        # quarantine (same discipline as the money fields).
        events_raw = validated.get("reanchor_events")
        if events_raw is not None:
            if not isinstance(events_raw, list):
                raise ValueError("State field 'reanchor_events' must be a list")
            # CDX-R03: a list is not enough -- each ELEMENT must be a well-formed event dict with
            # FINITE numeric fields. A malformed element (a bare string, a NaN amount) would ride
            # the load clean and later crash the reporting/journal read that iterates these events.
            for idx, event in enumerate(events_raw):
                if not isinstance(event, dict):
                    raise ValueError(f"State 'reanchor_events[{idx}]' must be a JSON object")
                for num_key in (
                    "ts", "old_owned_quote", "old_owned_base", "new_owned_quote",
                    "new_owned_base", "overclaim_quote", "wallet_quote_total", "wallet_base_total",
                ):
                    if num_key in event:
                        _safe_decimal(event.get(num_key), f"reanchor_events[{idx}].{num_key}")
        for offset_key in (
            "reanchor_offset_quote", "reanchor_offset_base",
            "reanchor_cut_quote_cum", "reanchor_cut_base_cum",
        ):
            if validated.get(offset_key) is None:
                continue
            parsed = _safe_decimal(validated.get(offset_key), f"state field '{offset_key}'", default="0")
            if parsed < Decimal("0"):
                raise ValueError(f"State field '{offset_key}' must be non-negative")
        # hbpurse P3 (F11): the optional init-time hold keys follow the SAME discipline -- MISSING is
        # fine (a pre-P3 state file loads), a PRESENT corrupt/negative value quarantines. Do NOT
        # materialize defaults (a clean file must round-trip byte-identically).
        for hold_key in ("init_unavailable_quote", "init_unavailable_base"):
            if validated.get(hold_key) is None:
                continue
            parsed = _safe_decimal(validated.get(hold_key), f"state field '{hold_key}'", default="0")
            if parsed < Decimal("0"):
                raise ValueError(f"State field '{hold_key}' must be non-negative")
        # CDX-R03: an offset timestamp is a CREATION time -- never negative, never in the future. A
        # far-future ts makes `now - ts` negative, so the expiry test `(now - ts) >= expiry` never
        # fires and the credit becomes IMMORTAL, absorbing genuine future debits and over-stating
        # owned_*. Bound it to the same skew window as initialized_timestamp (fail closed: a corrupt
        # clock is quarantined at load; _load_reanchor_offsets also drops a future ts at consumption
        # as defense in depth).
        offsets_now_ts = Decimal(str(self.market_data_provider.time()))
        for offset_ts_key in ("reanchor_offset_quote_ts", "reanchor_offset_base_ts"):
            if validated.get(offset_ts_key) is None:
                continue
            parsed_ts = _safe_decimal(validated.get(offset_ts_key), f"state field '{offset_ts_key}'")
            if parsed_ts < Decimal("0"):
                raise ValueError(f"State field '{offset_ts_key}' must be non-negative")
            if parsed_ts > (offsets_now_ts + self.STATE_MAX_FUTURE_SKEW_SECONDS):
                raise ValueError(
                    f"State field '{offset_ts_key}' {parsed_ts} is unreasonably far in the future"
                )

        # hbpurse P5 (F15): the OPTIONAL declared-flow state keys follow the SAME discipline as
        # the P1/P3 optional keys -- MISSING is a valid absence (a pre-P5 file loads untouched),
        # a PRESENT but corrupt value quarantines. The flow token strings must be strings; the
        # armed wallet baseline must be finite non-negative decimals; the arm ts is bounded to
        # the same future-skew window (a far-future arm ts would keep a stale baseline forever).
        for token_key in ("last_flow_token", "flow_arm_token"):
            token_val = validated.get(token_key)
            if token_val is not None and not isinstance(token_val, str):
                raise ValueError(f"State field '{token_key}' must be a string")
        for flow_amount_key in ("flow_arm_wallet_quote", "flow_arm_wallet_base"):
            if validated.get(flow_amount_key) is None:
                continue
            parsed = _safe_decimal(validated.get(flow_amount_key), f"state field '{flow_amount_key}'", default="0")
            if parsed < Decimal("0"):
                raise ValueError(f"State field '{flow_amount_key}' must be non-negative")
        if validated.get("flow_arm_ts") is not None:
            parsed_flow_ts = _safe_decimal(validated.get("flow_arm_ts"), "state field 'flow_arm_ts'")
            if parsed_flow_ts < Decimal("0"):
                raise ValueError("State field 'flow_arm_ts' must be non-negative")
            if parsed_flow_ts > (offsets_now_ts + self.STATE_MAX_FUTURE_SKEW_SECONDS):
                raise ValueError("State field 'flow_arm_ts' is unreasonably far in the future")
        # hbpurse P5 (CDX-R01): the pending flow intent -- MISSING/None is the healthy default; a
        # PRESENT value must be a dict carrying at least a non-empty string token (it is replayed
        # into the purse until durable, so a mangled intent must trip the quarantine, not silently
        # drain garbage). The other fields are re-validated by the purse append itself.
        pending_flow = validated.get("pending_flow_record")
        if pending_flow is not None:
            if not isinstance(pending_flow, dict):
                raise ValueError("State field 'pending_flow_record' must be an object or null")
            if not isinstance(pending_flow.get("token"), str) or not pending_flow.get("token"):
                raise ValueError("State field 'pending_flow_record' must carry a non-empty string token")
        # hbpurse P5 (CDX-R07): the carried-prune drift running total -- MISSING coerces to 0; a
        # PRESENT value must be a finite non-negative decimal (a corrupt one quarantines).
        if validated.get("carried_prune_drift_quote_cum") is not None:
            parsed_cum = _safe_decimal(validated.get("carried_prune_drift_quote_cum"),
                                       "state field 'carried_prune_drift_quote_cum'", default="0")
            if parsed_cum < Decimal("0"):
                raise ValueError("State field 'carried_prune_drift_quote_cum' must be non-negative")

        # hbpurse P4: the OPTIONAL v10 bridge marker `purse_initialized` (no schema bump).
        # MISSING is a valid absence (pre-purse file loads untouched); a PRESENT value must be a
        # strict bool -- anything else is corruption and trips the quarantine like the money
        # fields (the marker gates the fail-closed missing-purse abort, so a mangled value must
        # never load as accidentally-truthy or -falsy).
        if "purse_initialized" in validated and not isinstance(validated.get("purse_initialized"), bool):
            raise ValueError(
                f"State field 'purse_initialized' must be a boolean, got "
                f"{validated.get('purse_initialized')!r}"
            )

        validated["schema_version"] = self.STATE_SCHEMA_VERSION
        if schema_version != self.STATE_SCHEMA_VERSION:
            validated["migrated_from_schema_version"] = schema_version
        return validated


    def _load_state(self):
        if self._state_loaded:
            return

        self._state_recovery_reason = None
        self._state_recovery_backup_path = None
        self._state_migrated_from_version = None

        if self.state_path.exists():
            try:
                with self.state_path.open("r", encoding="utf-8") as f:
                    raw = json.load(f)
            except (json.JSONDecodeError, ValueError) as e:
                self._quarantine_state_file("corrupt_state", str(e))
                self._state = {}
            else:
                try:
                    validated_state = self._validate_loaded_state(raw)
                except ValueError as e:
                    self._quarantine_state_file("invalid_state", str(e))
                    self._state = {}
                else:
                    self._state = validated_state
                    migrated_from = validated_state.get("migrated_from_schema_version")
                    if migrated_from is not None:
                        self._state_migrated_from_version = int(migrated_from)
                        self.logger().warning(
                            f"Migrating state file {self.state_path} from schema v{migrated_from} "
                            f"to v{self.STATE_SCHEMA_VERSION}."
                        )
                        self._emit_structured(
                            "range_ladder_state_migrated",
                            state_file=str(self.state_path),
                            from_schema_version=str(migrated_from),
                            to_schema_version=str(self.STATE_SCHEMA_VERSION),
                        )
                        self._state.pop("migrated_from_schema_version", None)
                        self._save_state()
        else:
            self._state = {}

        self._adopt_loaded_state()

    def _load_state_at_the_stop(self) -> Optional[str]:
        """The bot is being stopped before the first cycle of this ladder, for example because there was no
        price. The state can name orders of an earlier run, so it is read all the same. Returns why that is
        not possible, or None. The file stays where it is then: the next start sets it aside and says so."""
        try:
            if not self.state_path.exists():
                return None  # it has never run, so there is nothing to book
            with self.state_path.open("r", encoding="utf-8") as f:
                state = self._validate_loaded_state(json.load(f))
        except Exception as e:
            self.logger().error(f"{self.config.id}: the state cannot be read at the stop", exc_info=True)
            return f"the state could not be read ({e!r})"
        state.pop("migrated_from_schema_version", None)
        self._state = state
        self._adopt_loaded_state()
        return None

    def _adopt_loaded_state(self) -> None:
        self._state_loaded = True
        # hbpurse P5 (CDX-R07): seed the carried-prune drift running total from the persisted state
        # key so the reported total survives restart (the derived `drift` from the purse records is
        # authoritative regardless; this is the supplementary reporting marker).
        self._carried_prune_drift_quote_cum = self._d(
            self._state.get("carried_prune_drift_quote_cum"), "0"
        )
        self._take_over_orders_left_open()
        self._report_orders_left_open()
        self._take_over_orders_of_a_killed_run()

    def _report_orders_left_open(self) -> None:
        """Name the orders that an earlier run could not resolve, with what was booked of them. The state
        keeps them until the bot stops again. Nothing is booked or queried here."""
        orders = self._state.get("unresolved_orders")
        if not orders:
            return
        self.logger().warning(
            f"{self.config.id}: these orders could still be open when an earlier run of the bot ended. What they "
            f"have filled after that is not in the ledger. It is booked when the bot stops, as far as the "
            f"connector or the database has it: {orders!r}"
        )
        self._emit_structured("range_ladder_orders_left_open", orders=orders)

    def _take_over_orders_of_a_killed_run(self) -> None:
        """A run that was killed leaves orders that no stop has put into the state. The connector takes them over all
        the same. Those that are ours get an entry like the ones of a stop, so that the next stop books what they have
        filled. They are ours if their row in the database names this ladder and an executor that this run does not
        have. An order whose creation was not answered yet has no row, but it gets one with the names that it has itself
        (see get_origin_of_order). This has to see the state as that run has left it: the first booking pass drops the
        progress of its executors, and writes the entries in the same commit."""
        if not self._state.get("initialized"):
            return  # there is no ledger yet, and it will be made from the wallet
        from hummingbot.connector.markets_recorder import MarketsRecorder

        self._find_order_tracker()
        own_executors = [executor.id for executor in self.executors_info]
        set_aside = [entry.get("order_id") for entry in self._state.get("unreadable_orders") or []
                     if isinstance(entry, dict)]
        entries, unattributed = [], []
        for order_id, order in self._earlier_in_flight_orders.items():
            if (order.trading_pair != self.config.trading_pair or order_id in self._earlier_orders
                    or order_id in set_aside):
                continue
            try:
                origin = MarketsRecorder._shared_instance.get_origin_of_order(order)
            except Exception:  # there is no recorder, or its database does not answer
                self.logger().error(
                    f"{self.config.id}: it cannot be looked up whose order {order_id} is", exc_info=True)
                origin = None
            if origin is None or origin.controller_id is None or origin.executor_id is None:
                if order.controller_id in (None, self.config.id):
                    unattributed.append(order_id)
            elif origin.controller_id == self.config.id and origin.executor_id not in own_executors:
                entries.append(self._entry_of_order(order, origin))
                self._earlier_orders[order_id] = entries[-1]
        if unattributed:
            self.logger().warning(
                f"{self.config.id}: the connector has taken over these orders on {self.config.trading_pair} from an "
                f"earlier run, and the database does not say which controller has placed them. If they are of this "
                f"ladder, what they have filled since is not in the ledger, and it will not be booked: {unattributed!r}"
            )
        if entries:
            self._state = {**self._state, "unresolved_orders": list(self._earlier_orders.values())}
            self._has_unsaved_entries = True
            self.logger().warning(
                f"{self.config.id}: an earlier run has ended without a stop and has left these orders. What they have "
                f"filled, and the ledger does not have, is booked when the bot stops. An order without a list of "
                f"trades is only named, because it cannot be told how much of it is in the ledger: {entries!r}"
            )
        if entries or unattributed:
            self._emit_structured(
                "range_ladder_orders_of_a_killed_run", orders=entries, unattributed_order_ids=unattributed)

    def _entry_of_order(self, order: InFlightOrder, origin) -> Dict[str, Any]:
        """What a stop would have written of an order of a run that was killed (see OrderOrigin). If it cannot be
        told which of its trades the ledger has, there are no trade_ids, as in an entry of an earlier fund, and
        is_booking_unknown says why. can_lack_trades is about the whole executor (see _can_lack_trades). A build that
        does not know these names reads the entry all the same."""
        booked = (self._state.get("booked_fill_progress") or {}).get(origin.executor_id)
        trade_ids = self._trades_in_the_ledger(order, origin, booked)
        fills = [fill for trade_id, fill in order.order_fills.items() if trade_ids is None or trade_id in trade_ids]
        return {
            "connector": self.config.connector_name,
            "order_id": order.client_order_id,
            "executor_id": origin.executor_id,
            "filled_base": str(sum((fill.fill_base_amount for fill in fills), Decimal("0"))),
            "filled_quote": str(sum((fill.fill_quote_amount for fill in fills), Decimal("0"))),
            **({"is_booking_unknown": True} if trade_ids is None else {"trade_ids": trade_ids}),
            **({"can_lack_trades": True} if self._can_lack_trades(origin, booked, trade_ids) else {}),
            **{f"booked_{key}": str((booked or {}).get(key, "0")) for key in ("base", "quote", "fees")},
        }

    def _has_another_entry(self, executor_id: str) -> bool:
        return any(entry["executor_id"] == executor_id for entry in self._earlier_orders.values())

    def _can_lack_trades(self, origin, booked: Optional[Dict[str, str]], trade_ids: Optional[List[str]]) -> bool:
        """Whether the ledger can lack trades of the orders that the executor had before this one. The stop has to say
        so even if this order itself never fills. That is so if its progress does not add up. It is also so if nothing
        was booked of the executor, but the database has trades of those orders. An executor that was archived had all
        of its trades booked before that, so nothing is wrong if only its progress is gone."""
        if booked is None:
            return trade_ids is not None and bool(origin.other_fills)
        return trade_ids is None and not self._has_another_entry(origin.executor_id)

    def _trades_in_the_ledger(self, order: InFlightOrder, origin,
                              booked: Optional[Dict[str, str]]) -> Optional[List[str]]:
        """Which trades of an order of a run that was killed are booked, or None if that cannot be told. `booked` is
        the progress of its executor: the sum of the trades that were booked, in the order in which they came. So the
        ledger has the first trades of the order that add up to it, and the sum has to come out even.

        If the executor had other orders before, the progress need not be a sum of trades: while the bot runs, it is
        the largest amount that any of the orders had, in base, in quote and in fees, each for itself. Then all three
        have to come out even together with the trades of those orders, which only the database has.

        All of these numbers are exact, so even means equal. A difference that is small beside the whole can be a
        trade."""
        if self._has_another_entry(origin.executor_id):
            return None  # the final booking adds the fills of one order to the progress of an executor
        if booked is None:
            # Either nothing was booked, or the progress was dropped: that of an executor that was archived, and that
            # of all executors by a later run. A later run can also have made a new fund from the wallet.
            has_traded = bool(origin.other_fills) or any(
                trade_id not in origin.later_trade_ids for trade_id in order.order_fills)
            if (origin.is_executor_stored and has_traded) or not self._is_state_older_than(origin.next_run_started):
                return None
            return []
        if origin.other_fills and not self._has_exact_records():
            return None  # what the columns cut off can be a whole step of this market
        booked_base, booked_quote, booked_fees = (self._d(booked.get(key)) for key in ("base", "quote", "fees"))
        base = sum((amount for amount, _, _ in origin.other_fills), Decimal("0"))
        quote = sum((amount for _, amount, _ in origin.other_fills), Decimal("0"))
        trade_ids = []
        for trade_id, fill in order.order_fills.items():
            if base >= booked_base:
                break
            if trade_id in origin.later_trade_ids:
                return None
            trade_ids.append(trade_id)
            base += fill.fill_base_amount
            quote += fill.fill_quote_amount
        if base != booked_base or quote != booked_quote:
            return None
        if origin.other_fills:
            fees = [fee for _, _, fee in origin.other_fills]
            fees.extend(order.order_fills[trade_id].fee for trade_id in trade_ids)
            if self._sum_of_charges(fees, order.quote_asset) != booked_fees:
                return None
        return trade_ids

    @staticmethod
    def _sum_of_charges(fees, asset: str) -> Optional[Decimal]:
        """What the exchange has charged in this asset, or None if a fee cannot be read or is not a plain amount of it.
        Such a fee was converted when the ladder booked it, and nobody can tell afterwards at which rate."""
        total = Decimal("0")
        for fee in fees:
            if fee is None or fee.percent != 0:
                return None
            for charge in fee.flat_fees:
                if charge.token == asset:
                    total += charge.amount
                elif charge.amount != 0:
                    return None
        return total

    def _is_state_older_than(self, run_started: Optional[float]) -> bool:
        """Whether the run that has written the state last began before the given one. Its owner file says so."""
        if run_started is None:
            return True
        try:
            marker = json.loads(Path(f"{self.state_path}.owner").read_text(encoding="utf-8"))
            return float(marker["started_at"]) < run_started
        except Exception:
            self.logger().debug(f"{self.config.id}: the owner file of the state cannot be read", exc_info=True)
            return False

    def _take_over_orders_left_open(self) -> None:
        """Keep the orders at hand that the state names. The entries stay as they are during this run: what
        the final booking adds to them is always the difference to the end of the run before."""
        self._earlier_orders = {}
        unreadable = []
        entries = self._state.get("unresolved_orders") or []
        for entry in entries if isinstance(entries, list) else [entries]:
            try:
                for key in ("filled_base", "filled_quote", "booked_base", "booked_quote", "booked_fees"):
                    _safe_decimal(entry[key], key)
                if not all(isinstance(entry[key], str) for key in ("connector", "order_id", "executor_id")):
                    raise ValueError("an ID is not a string")
                if not isinstance(entry.get("trade_ids", []), list):
                    raise ValueError("trade_ids is not a list")
                self._earlier_orders[entry["order_id"]] = entry
            except (KeyError, TypeError, ValueError):
                self.logger().error(
                    f"{self.config.id}: an order that was left open cannot be read and is set aside: {entry!r}",
                    exc_info=True)
                unreadable.append(entry)
        if unreadable:
            # The final booking replaces the list of the orders, so they move to one of their own. The next
            # write of the state has both.
            self._state = {
                **self._state, "unresolved_orders": list(self._earlier_orders.values()),
                "unreadable_orders": [*(self._state.get("unreadable_orders") or []), *unreadable]}
        self._find_earlier_orders()

    async def on_start(self):
        """The connector has taken over the orders of the run before by now. The state, which says which of
        them are ours, is read with the first price. The connector can have let go of an order by then."""
        await super().on_start()
        self._find_order_tracker()

    def _find_order_tracker(self) -> None:
        if self._order_tracker is not None:
            return
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            tracker = connector._order_tracker
            self._earlier_in_flight_orders = dict(tracker.all_fillable_orders)
            self._order_tracker = tracker
            connector.add_listener(MarketEvent.OrderFilled, self._earlier_fill_forwarder)
            self._earlier_fill_source = connector
        except Exception:  # it has none, or there is no such connector
            self.logger().debug(f"{self.config.id}: the orders of the connector cannot be read", exc_info=True)

    def stop_awaiting_late_fills(self) -> None:
        """The connector is gone. Its listener must not be left to the garbage collector (see OrderExecutor)."""
        if self._earlier_fill_source is not None:
            self._earlier_fill_source.remove_listener(MarketEvent.OrderFilled, self._earlier_fill_forwarder)
            self._earlier_fill_source = None

    def _did_fill_earlier_order(self, _, market, event: OrderFilledEvent) -> None:
        """Convert the fee of the fill at once. The recorder does so on the same event, so both use the same
        rate, however much later the ladder books the fill."""
        order = self._earlier_in_flight_orders.get(event.order_id)
        fill = order.order_fills.get(event.exchange_trade_id) if order is not None else None
        if fill is not None:
            from hummingbot.strategy_v2.executors.executor_base import ExecutorBase  # it needs the strategy

            for to_quote in (True, False):
                key = (order.client_order_id, fill.trade_id, to_quote)
                if key not in self._earlier_fees:
                    self._earlier_fees[key] = ExecutorBase._convert_fee(order, fill, to_quote)

    def fee_of_earlier_fill(self, order: InFlightOrder, fill: TradeUpdate, to_quote: bool) -> Tuple[Decimal, bool]:
        """What is known of the fee in the quote or the base asset, and whether that is all of it, by the rule of
        the executors. It is converted once: a later rate does not change what a fill has cost, and a fee that
        had no rate then stays unavailable."""
        key = (order.client_order_id, fill.trade_id, to_quote)
        if key not in self._earlier_fees:
            self._earlier_fees[key] = self._fee_by_the_record(order, fill, to_quote)
        return self._earlier_fees[key]

    def _fee_by_the_record(self, order: InFlightOrder, fill: TradeUpdate, to_quote: bool) -> Tuple[Decimal, bool]:
        """The same for a fill that was reported before this ladder listened, for example in the run that was killed.
        A charge in a third asset needs a rate, and only the recorder has converted it with the one of that moment. If
        the recorder could not, or its record cannot be read, only the other charges are known."""
        from hummingbot.strategy_v2.executors.executor_base import ExecutorBase  # it needs the strategy

        charges = getattr(fill.fee, "flat_fees", None) or []
        own_charges = [charge for charge in charges
                       if charge.token in (order.base_asset, order.quote_asset) or charge.amount == 0]
        if len(own_charges) == len(charges):
            return ExecutorBase._convert_fee(order, fill, to_quote)
        recorded_fee = self._recorded_fees(order.client_order_id).get(fill.trade_id)
        if recorded_fee is not None and fill.fill_price > 0:
            return recorded_fee if to_quote else recorded_fee / fill.fill_price, True
        own_part = fill._replace(fee=replace(fill.fee, flat_fees=own_charges))
        return ExecutorBase._convert_fee(order, own_part, to_quote)[0], False

    def _recorded_fees(self, order_id: str) -> Dict[str, Optional[Decimal]]:
        """The fees of an order in quote, as the recorder has converted them when it wrote its trades."""
        from hummingbot.connector.markets_recorder import MarketsRecorder

        try:
            return MarketsRecorder._shared_instance.get_recorded_fees(order_id)
        except Exception:  # there is no recorder, or its database does not answer
            self.logger().debug(f"{self.config.id}: the fees of order {order_id} cannot be looked up", exc_info=True)
            return {}

    def get_earlier_orders(self) -> List[Tuple[str, InFlightOrder]]:
        """A fund that was seeded again does not have what they fill (see _without_trade_ids), but their executors
        have traded it all the same, so they are here too."""
        self._find_earlier_orders()
        return [(entry["executor_id"], self._earlier_in_flight_orders[order_id])
                for order_id, entry in self._earlier_orders.items() if order_id in self._earlier_in_flight_orders]

    def _find_earlier_orders(self) -> None:
        """Get the connector's own orders. They stay readable when the connector has let go of them, or is
        gone itself at the end of a stop. An order that it does not know can have ended in a run that was killed
        after that. The database has its trades, also one that the connector finds only now."""
        if self._earlier_orders:
            self._find_order_tracker()
        if self._order_tracker is None:
            return
        for order_id in self._earlier_orders:
            if order_id not in self._earlier_in_flight_orders:
                order = self._order_tracker.all_fillable_orders.get(order_id)
                if order is not None:
                    self._earlier_in_flight_orders[order_id] = order
                else:
                    self._find_recorded_order(order_id)

    def _find_recorded_order(self, order_id: str) -> None:
        from hummingbot.connector.markets_recorder import MarketsRecorder

        try:
            order = MarketsRecorder._shared_instance.get_recorded_order(order_id)
        except Exception as e:  # there is no recorder, its database does not answer, or a record cannot be read
            self.logger().debug(f"{self.config.id}: order {order_id} cannot be looked up", exc_info=True)
            self._unread_orders[order_id] = repr(e)
            return
        self._unread_orders.pop(order_id, None)
        if order is not None:
            self._recorded_orders[order_id] = order

    def _is_recorded_exactly(self, entry: Dict[str, Any], order: InFlightOrder) -> bool:
        """The database has six decimals of a price and of an amount. An order can only be booked from there if no
        price and no amount of its market has more, and if the trades that the entry names add up to what it says."""
        known = sum((fill.fill_base_amount for trade_id, fill in order.order_fills.items()
                     if trade_id in entry["trade_ids"]), Decimal("0"))
        return known == self._d(entry["filled_base"]) and self._has_exact_records()

    def _has_exact_records(self) -> bool:
        """Whether no price and no amount of this market has more than the six decimals of the database."""
        if not self._are_records_exact:
            try:
                connector = self.market_data_provider.get_connector(self.config.connector_name)
                rule = connector.trading_rules[self.config.trading_pair]
                self._are_records_exact = all(
                    step > 0 and step % Decimal("0.000001") == 0
                    for step in (rule.min_price_increment, rule.min_base_amount_increment))
            except Exception:
                self.logger().debug(f"{self.config.id}: the trading rule cannot be read", exc_info=True)
        return self._are_records_exact

    def _order_of(self, entry: Dict[str, Any]) -> Optional[InFlightOrder]:
        order_id = entry["order_id"]
        return self._earlier_in_flight_orders.get(order_id) or self._recorded_orders.get(order_id)

    def _new_fills(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """What an order of an earlier run has filled since that run ended, by trade ID. An entry without
        trade IDs is only named (see _maybe_reseed_fund and _trades_in_the_ledger)."""
        order = self._order_of(entry)
        known = entry.get("trade_ids")
        if order is None or known is None:
            return {}
        fills = {trade_id: fill for trade_id, fill in order.order_fills.items() if trade_id not in known}
        is_from_database = entry["order_id"] not in self._earlier_in_flight_orders
        if fills and is_from_database and not self._is_recorded_exactly(entry, order):
            return {}
        return fills

    def _orders_that_cannot_be_booked(self) -> List[str]:
        """The orders that have filled something of which it cannot be told whether the ledger has it, or how much
        it was. Those of an earlier fund are not among them: it is known that the ledger does not have it. Those that
        have ended, but whose trades cannot be read, are: nobody knows whether there is something to book."""
        order_ids = []
        for entry in self._earlier_orders.values():
            order_id, order = entry["order_id"], self._order_of(entry)
            if order is None:
                if order_id in self._unread_orders and self._has_recorded_end(order_id):
                    order_ids.append(order_id)
                continue
            if "trade_ids" not in entry and not entry.get("is_booking_unknown") or self._new_fills(entry):
                continue
            if any(trade_id not in entry.get("trade_ids", []) for trade_id in order.order_fills):
                order_ids.append(order_id)
        return order_ids

    def _with_new_fills(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """The entry with everything that the order is known to have filled by now."""
        order = self._order_of(entry)
        if order is not None and entry.get("is_booking_unknown"):
            return {**entry, "filled_base": str(order.executed_amount_base),
                    "filled_quote": str(order.executed_amount_quote)}
        fills = self._new_fills(entry)
        if not fills:
            return entry
        return {
            **entry,
            "filled_base": str(self._d(entry["filled_base"]) + sum(f.fill_base_amount for f in fills.values())),
            "filled_quote": str(self._d(entry["filled_quote"]) + sum(f.fill_quote_amount for f in fills.values())),
            "trade_ids": [*entry["trade_ids"], *fills],
        }

    def read_earlier_orders(self) -> List[Tuple[Dict[str, Any], bool]]:
        """The orders that an earlier run has left open, and whether they can still be open."""
        self._find_earlier_orders()
        return [(self._with_new_fills(entry), self._can_still_be_open(entry["order_id"]))
                for entry in self._earlier_orders.values()]

    def _ensure_state_owner_marker(self):
        """First-save sidecar `<state>.owner` marker (controller id + PID + start timestamp).
        A marker already written by a DIFFERENT controller id means two controllers are
        pointed at ONE state file and are corrupting each other's ledger -- warn loudly and
        emit range_ladder_state_file_contention, but do NOT block (warn-only by design).
        Exception-safe: marker problems never block a state save. A marker that could not be
        read or written is tried again with the next write of the state."""
        if self._state_owner_checked:
            return
        try:
            marker = Path(f"{self.state_path}.owner")
            try:
                content = marker.read_bytes()
            except FileNotFoundError:
                content = None
            # Any other error of the disk ends this try. The marker may name another owner, so it must
            # not be replaced unread. One that can be read but makes no sense names nobody.
            if content is not None:
                try:
                    existing = json.loads(content.decode("utf-8"))
                except ValueError:
                    existing = {}
                if not isinstance(existing, dict):
                    existing = {}
                existing_id = existing.get("controller_id")
                if existing_id and existing_id != self.config.id and not self._state_contention_reported:
                    self._state_contention_reported = True
                    self.logger().warning(
                        f"{self.config.id}: STATE FILE CONTENTION -- {self.state_path_abs} is marked "
                        f"as owned by controller '{existing_id}' (pid={existing.get('pid')}, "
                        f"started_at={existing.get('started_at')}). Two controllers sharing one "
                        "state file corrupt each other's ledger. Continuing anyway (warn-only)."
                    )
                    self._emit_structured(
                        "range_ladder_state_file_contention",
                        state_file=str(self.state_path),
                        state_file_abs=str(self.state_path_abs),
                        marker_controller_id=existing_id,
                        marker_pid=existing.get("pid"),
                        marker_started_at=existing.get("started_at"),
                    )
            self._write_json_atomically(marker, {
                "controller_id": self.config.id,
                "pid": os.getpid(),
                "started_at": self.market_data_provider.time(),
            })
            self._state_owner_checked = True
        except Exception as e:
            if not self._state_owner_failure_logged:
                self._state_owner_failure_logged = True
                self.logger().warning(
                    f"{self.config.id}: the owner file of the state {self.state_path_abs} could not be read "
                    f"or written ({e!r}). Until it is, nobody notices if another controller uses the same state "
                    f"file. Every write of the state tries it again."
                )

    def _write_state_to_disk(self, state: Dict) -> None:
        """Atomically persist the GIVEN state dict (see _write_json_atomically). Raises on any IO
        failure so the caller decides how to react. It operates on the PASSED dict -- not
        self._state -- so _commit_state can persist a CANDIDATE state BEFORE it becomes self._state
        (the CDX-M01 commit discipline)."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_state_owner_marker()
        self._write_json_atomically(self.state_path, state)

    @staticmethod
    def _write_json_atomically(path: Path, content: Dict) -> None:
        """Temp file + flush + fsync + os.replace, plus a best-effort parent-dir fsync. Raises on any
        IO failure, and leaves the file that was there as it is then."""
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(content, f, indent=2, sort_keys=True)
                # Flush + fsync BEFORE the atomic replace: without it, a host power loss can
                # leave a torn/zero-length state file, and the quarantine path would then
                # re-initialize from the current wallet -- silently resetting seed_value_quote
                # and the ledger baseline.
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, str(path))
            # Also fsync the parent directory so the rename itself is durable (POSIX). On
            # platforms where directories cannot be opened/fsynced (e.g. Windows), this is a
            # silent no-op -- the file-content fsync above is the load-bearing part.
            try:
                dir_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise

    def _save_state(self):
        """Persist the CURRENT in-memory state. Used by the NON-money save sites (first-init and
        schema migration) where there is no prior committed state to preserve. The money sites
        (booking, reseed, re-anchor) go through _commit_state for the CDX-M01 commit discipline."""
        self._write_state_to_disk(self._state)

    def _commit_state(self, mutations: Dict[str, Any], *, reason: str) -> bool:
        """hbpurse P2 (CDX-M01): advance in-memory money state ONLY after a durable save.

        Build a CANDIDATE (a shallow copy of self._state with `mutations` applied; every mutation
        VALUE is a freshly-built object, so the copy never aliases a nested dict the caller still
        mutates), persist the candidate via the atomic writer, and ONLY on success adopt it
        (self._state = candidate). On failure self._state is UNCHANGED -- the next cycle recomputes
        the SAME deltas and retries naturally (retry-idempotent booking/reseed/re-anchor);
        state_io_failures increments, accounting_degraded is raised (new-order proposals suppressed
        while degraded, EXISTING orders untouched), and a structured event is emitted. A successful
        commit clears accounting_degraded. Returns True on a durable commit, False otherwise."""
        candidate = dict(self._state)
        candidate.update(mutations)
        # hbpurse P4: once the purse journal is durably on disk, the bridge marker
        # `purse_initialized: true` rides EVERY state commit until it lands (piggyback -- no
        # extra write). _purse_marker_due() is False until the journal content is clean on
        # disk, so a crash can never leave a marker pointing at a journal that was never
        # written (which would trip the fail-closed missing-purse abort forever).
        if self._purse_marker_due() and "purse_initialized" not in candidate:
            candidate["purse_initialized"] = True
        try:
            self._write_state_to_disk(candidate)
        except Exception as exc:
            self._state_io_failures += 1
            self._accounting_degraded = True
            self._last_state_error = repr(exc)
            self.logger().error(
                f"{self.config.id}: state commit FAILED ({reason}); the in-memory ledger is left "
                f"UNCHANGED and new orders are suppressed until the next durable save "
                f"(state_io_failures={self._state_io_failures}): {exc}",
                exc_info=True,
            )
            self._emit_structured(
                "range_ladder_state_commit_failed",
                reason=reason,
                error=str(exc),
                state_io_failures=self._state_io_failures,
                accounting_degraded=True,
                state_file=str(self.state_path),
            )
            return False
        self._state = candidate
        if self._accounting_degraded:
            self._accounting_degraded = False
            self.logger().info(
                f"{self.config.id}: state commit recovered ({reason}); accounting_degraded cleared "
                f"and new-order proposals resume (state_io_failures={self._state_io_failures})."
            )
            self._emit_structured(
                "range_ladder_accounting_degraded_cleared",
                reason=reason,
                state_io_failures=self._state_io_failures,
                state_file=str(self.state_path),
            )
        return True

    # ------------------------------------------------------------------ #
    # hbpurse P4 -- purse journal wiring (contract v1)
    # ------------------------------------------------------------------ #

    def _purse_marker_due(self) -> bool:
        """True when the OPTIONAL v10 bridge marker `purse_initialized: true` should be
        committed: the journal content is durably ON DISK (loaded and not dirty) and the
        initialized state does not carry the marker yet. Gating on `not dirty` is load-bearing:
        a marker committed ahead of the journal bytes would, after a crash, trip the
        fail-closed missing-purse abort against a journal that never existed."""
        purse = self._purse
        return (
            purse is not None
            and purse.loaded
            and not purse.dirty
            and bool(self._state.get("initialized"))
            and self._state.get("purse_initialized") is not True
        )

    def _finalize_purse_marker(self) -> None:
        """End-of-cycle backstop for the bridge marker: normally it piggybacks on the next
        money commit (no extra write); on a quiet cycle with a due marker, commit it directly.

        CDX-R04: this backstop must keep retrying while _accounting_degraded is set -- on a
        QUIET controller the failed marker write is the only commit there is, so gating on
        the flag it itself raised would deadlock the degradation forever (the flag clears only
        inside a successful _commit_state). The marker commit IS the recovery probe: it writes
        the same prior state plus the marker, and success clears the degradation. Only a
        degraded PURSE skips it -- a marker must never point at a journal that is not clean
        on disk (_purse_marker_due is False then anyway; the flag check makes it explicit)."""
        if self._purse_degraded:
            return
        if self._purse_marker_due():
            self._commit_state({"purse_initialized": True}, reason="purse_bootstrap_marker")

    @staticmethod
    def _note_init_stamp(note) -> Optional[str]:
        """Extract the `init_ts=<initialized_timestamp>` stamp every opening-epoch note starts
        with. The stamp ties an opening epoch to ONE state incarnation, which is what makes the
        bootstrap idempotent across a crash between the purse save and the marker commit
        (matching stamp -> just re-arm the marker; mismatch -> a genuinely new incarnation ->
        append a re-init epoch)."""
        if not isinstance(note, str) or not note.startswith("init_ts="):
            return None
        return note.split(";", 1)[0][len("init_ts="):].strip()

    def _build_opening_epoch_fields(self, *, reference_price: Decimal, contributed: Decimal,
                                    earned: Decimal, quality: str, predecessor: Optional[str],
                                    note_suffix: Optional[str]) -> Dict[str, Any]:
        """Contract v1 `opening_epoch` fields from the CURRENT state and wallet. The
        unavailable_* fields prefer the P3 init-hold keys (the holds recorded AT init, F11);
        a pre-P3 state falls back to the current wallet total-minus-available.

        Wallet reads are STRICT (CDX-R02): an opening epoch is a permanent inception record,
        so a failed/garbage read raises _WalletReadError (caller defers and retries) instead
        of journaling a fabricated zero observation. Raises BEFORE any purse mutation."""
        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        total_quote = self._strict_get_balance(quote_asset)
        total_base = self._strict_get_balance(base_asset)
        available_quote = self._strict_get_available_balance(quote_asset)
        available_base = self._strict_get_available_balance(base_asset)
        if self._state.get("init_unavailable_quote") is not None or \
                self._state.get("init_unavailable_base") is not None:
            unavailable_quote = self._d(self._state.get("init_unavailable_quote"), "0")
            unavailable_base = self._d(self._state.get("init_unavailable_base"), "0")
        else:
            unavailable_quote = max(Decimal("0"), total_quote - available_quote)
            unavailable_base = max(Decimal("0"), total_base - available_base)
        note = f"init_ts={self._state.get('initialized_timestamp')}"
        if note_suffix:
            note = f"{note}; {note_suffix}"
        return {
            "owned_quote": str(self._d(self._state.get("owned_quote"), "0")),
            "owned_base": str(self._d(self._state.get("owned_base"), "0")),
            "seed_value_quote": str(self._d(self._state.get("seed_value_quote"), "0")),
            "reference_price": str(reference_price),
            "wallet_quote_total": str(total_quote),
            "wallet_base_total": str(total_base),
            "unavailable_quote": str(unavailable_quote),
            "unavailable_base": str(unavailable_base),
            "contributed_opening_quote": str(contributed),
            "earned_opening_quote": str(earned),
            "opening_basis_quality": quality,
            "predecessor": predecessor,
            "note": note,
        }

    def _bootstrap_purse(self, reference_price: Decimal) -> None:
        """One-shot migration bootstrap: no journal exists and the state does not claim one --
        create the journal with an opening epoch from the current state/wallet. The operator
        declarations (purse_opening_*) are consumed HERE and only here."""
        purse = self._purse
        owned_quote = self._d(self._state.get("owned_quote"), "0")
        owned_base = self._d(self._state.get("owned_base"), "0")
        equity = owned_quote + owned_base * reference_price
        declared = self.config.purse_opening_contributed_quote is not None
        if declared:
            contributed = Decimal(self.config.purse_opening_contributed_quote)
            earned = (
                Decimal(self.config.purse_opening_earned_quote)
                if self.config.purse_opening_earned_quote is not None else Decimal("0")
            )
            quality = "reconstructed"
        else:
            if (self.config.purse_opening_earned_quote is not None
                    and not self._purse_declaration_ignored_warned):
                # An earned figure without the contributed anchor is not a usable basis.
                self._purse_declaration_ignored_warned = True
                self.logger().warning(
                    f"{self.config.id}: purse_opening_earned_quote is set without "
                    "purse_opening_contributed_quote; the declaration is IGNORED and the "
                    "bootstrap records current equity (current_equity_only)."
                )
                self._emit_structured(
                    "range_ladder_purse_opening_declaration_incomplete",
                    purse_opening_earned_quote=str(self.config.purse_opening_earned_quote),
                )
            contributed = equity
            earned = Decimal("0")
            quality = "current_equity_only"
        # F16: an init that followed a quarantine records the recovery reason as predecessor.
        predecessor = self._state_recovery_reason or None
        # CDX-R02: build the fields (strict wallet reads -- may raise _WalletReadError) BEFORE
        # create(), so a failed read leaves the ledger un-adopted and the bootstrap retries
        # whole next cycle -- never an adopted-but-empty journal.
        fields = self._build_opening_epoch_fields(
            reference_price=reference_price,
            contributed=contributed,
            earned=earned,
            quality=quality,
            predecessor=predecessor,
            note_suffix=self.config.purse_opening_note,
        )
        purse.create()
        fields["epoch_id"] = purse.next_epoch_id()
        record = purse.append("opening_epoch", fields, ts=self.market_data_provider.time())
        self.logger().info(
            f"{self.config.id}: purse journal bootstrapped at {self.purse_path} -- epoch "
            f"{record['epoch_id']}, basis={quality}, contributed={contributed}, earned={earned}"
            + (f", predecessor={predecessor}" if predecessor else "")
        )
        self._emit_structured(
            "range_ladder_purse_bootstrapped",
            purse_file=str(self.purse_path),
            epoch_id=record["epoch_id"],
            opening_basis_quality=quality,
            contributed_opening_quote=str(contributed),
            earned_opening_quote=str(earned),
            predecessor=predecessor or "",
            declared=str(declared),
        )

    def _on_purse_adopted(self, reference_price: Decimal, marker: bool) -> None:
        """An existing journal was loaded. Warn (once) if opening declarations are set -- they
        are consumed only by the bootstrap. When the state lost its marker, decide between the
        crashed-marker retry (same incarnation -> no new record) and the quarantine/redeploy
        re-init (new incarnation -> append a re-init opening epoch; history accumulates,
        never resets -- F2/F16)."""
        # hbpurse P5 (CDX-R07): seed the checkpoint clock from the persisted history so the
        # reported checkpoint age reflects the real last checkpoint (not a fresh zero) and an
        # overdue interval checkpoint fires immediately after a restart. None (never checkpointed)
        # keeps the "first opportunity" behavior (age reported None until the first checkpoint).
        persisted_cp_ts = self._purse.latest_checkpoint_ts()
        if persisted_cp_ts is not None:
            self._last_checkpoint_ts = persisted_cp_ts
        if (self.config.purse_opening_contributed_quote is not None
                and not self._purse_declaration_ignored_warned):
            self._purse_declaration_ignored_warned = True
            self.logger().warning(
                f"{self.config.id}: purse opening declarations are set but the purse journal "
                f"already exists; they are consumed at bootstrap only and are IGNORED now."
            )
            self._emit_structured(
                "range_ladder_purse_opening_declaration_ignored",
                purse_file=str(self.purse_path),
                purse_opening_contributed_quote=str(self.config.purse_opening_contributed_quote),
            )
        if marker:
            return
        latest = self._purse.latest_opening_epoch()
        stamp = self._note_init_stamp(latest.get("note") if latest else None)
        state_ts = self._state.get("initialized_timestamp")
        same_incarnation = False
        if stamp is not None and state_ts is not None:
            try:
                same_incarnation = (
                    _safe_decimal(stamp, "purse note init_ts")
                    == _safe_decimal(state_ts, "initialized_timestamp")
                )
            except ValueError:
                same_incarnation = False
        if same_incarnation:
            # The journal already reflects THIS state incarnation; only the marker commit was
            # lost. _purse_marker_due re-arms it (piggyback / end-of-cycle) -- appending another
            # opening epoch here would duplicate history.
            return
        predecessor = self._state_recovery_reason or "state_reinitialized"
        fields = self._build_opening_epoch_fields(
            reference_price=reference_price,
            contributed=Decimal("0"),
            earned=Decimal("0"),
            quality="current_equity_only",
            predecessor=predecessor,
            note_suffix=f"reinitialized_after={predecessor}",
        )
        fields["epoch_id"] = self._purse.next_epoch_id()
        record = self._purse.append("opening_epoch", fields, ts=self.market_data_provider.time())
        self.logger().warning(
            f"{self.config.id}: state was re-initialized ({predecessor}) while the purse "
            f"journal survived; appended re-init epoch {record['epoch_id']} -- inception "
            "history accumulates, it is never reset."
        )
        self._emit_structured(
            "range_ladder_purse_epoch_appended",
            kind="opening_epoch",
            epoch_id=record["epoch_id"],
            predecessor=predecessor,
            purse_file=str(self.purse_path),
        )

    def _ensure_purse(self, reference_price: Decimal) -> None:
        """Per-cycle purse maintenance: adopt or bootstrap the journal once, drain any pending
        deltas buffered during a degraded window, flush unsaved content, and clear/raise the
        purse-degraded flag. Exception-safe: every failure degrades (fail closed -- new orders
        halt via create_actions_proposal) instead of raising into the control loop."""
        # hbpurse P5: keep the last good reference price current so the booking-loop carried-prune
        # drift valuation and the stop-path booking (neither has a reference_price of its own)
        # mark base at a real price rather than zero.
        if reference_price is not None and reference_price > Decimal("0"):
            self._purse_last_ref_price = reference_price
        try:
            if self._purse is None:
                self._purse = PurseLedger(
                    self.purse_path,
                    controller_id=self.config.id,
                    controller_name=self.config.controller_name,
                    trading_pair=self.config.trading_pair,
                    logger=self.logger(),
                )
            purse = self._purse
            if not purse.loaded:
                marker = self._state.get("purse_initialized") is True
                if purse.file_exists():
                    try:
                        purse.load()
                    except PurseError as exc:
                        self._set_purse_degraded("purse_load_failed", str(exc))
                        return
                    try:
                        self._on_purse_adopted(reference_price, marker)
                    except _WalletReadError as exc:
                        # CDX-R02: the adoption may need a re-init opening epoch built from
                        # wallet truth it cannot read yet. Adoption is all-or-nothing: discard
                        # the (untouched) loaded document and retry the WHOLE adoption next
                        # cycle -- the create gate blocks new orders while nothing is adopted.
                        self._purse = None
                        self._note_purse_wallet_unreadable("adopt", exc)
                        return
                elif marker:
                    # POST-BOOTSTRAP MISSING (contract): the state says a journal exists but
                    # the file is gone. NEVER silently re-bootstrap -- that would fabricate a
                    # fresh history over the permanent record. Halt new orders and keep
                    # checking every cycle until the operator restores the journal.
                    self._set_purse_degraded(
                        "purse_missing_post_bootstrap",
                        f"state has purse_initialized=true but {self.purse_path} is absent",
                    )
                    return
                else:
                    if not self._connector_ready():
                        # Defer the one-shot bootstrap until the connector can serve honest
                        # wallet totals for the opening epoch. Not degraded -- just not yet;
                        # the create gate (CDX-R01) blocks new orders until it lands.
                        return
                    try:
                        self._bootstrap_purse(reference_price)
                    except _WalletReadError as exc:
                        # CDX-R02: a wallet read failed or returned garbage. NEVER journal a
                        # zero in its place -- the purse stays un-created (fields are built
                        # before create()) and the bootstrap retries next cycle; the create
                        # gate keeps new orders blocked meanwhile.
                        self._note_purse_wallet_unreadable("bootstrap", exc)
                        return
                self._purse_wallet_unreadable_logged = False
            # Deltas booked while the journal was un-adoptable drain now, before the flush.
            self._drain_purse_pending()
            if purse.dirty:
                self._purse_try_save()
            elif self._purse_degraded:
                # Loaded and clean with nothing pending -> a prior failure fully recovered.
                self._clear_purse_degraded()
        except Exception as exc:
            # Fail closed, never crash the cycle: whatever went wrong, the journal cannot be
            # trusted to be current, so suppress new orders until a clean pass.
            self.logger().exception(f"{self.config.id}: purse journal maintenance failed")
            self._set_purse_degraded("purse_internal_error", str(exc))

    def _drain_purse_pending(self) -> None:
        """Apply records/rollup deltas buffered while the journal was un-adoptable. An entry is
        popped only AFTER it applied cleanly, so a failure retains it for the next cycle."""
        purse = self._purse
        if purse is None or not purse.loaded:
            return
        while self._purse_pending_records:
            self._purse_apply_entry(self._purse_pending_records[0])
            self._purse_pending_records.pop(0)
        if self._purse_pending_rollup is not None:
            pending = self._purse_pending_rollup
            purse.update_fills_rollup(
                epoch_id=purse.current_epoch_id(),
                d_base=pending["d_base"],
                d_quote=pending["d_quote"],
                d_fees=pending["d_fees"],
                fills=pending["fills"],
                ts=self.market_data_provider.time(),
            )
            self._purse_pending_rollup = None

    def _purse_apply_entry(self, entry) -> None:
        """Append one buffered/live record, resolving epoch ids AT APPEND TIME (an epoch-opening
        record takes the next seq's id; others default to the current epoch)."""
        kind, fields, opens_epoch = entry
        purse = self._purse
        fields = dict(fields)
        if opens_epoch:
            if kind == "reseed_epoch" and "prev_epoch_id" not in fields:
                fields["prev_epoch_id"] = purse.current_epoch_id()
            fields["epoch_id"] = purse.next_epoch_id()
        elif "epoch_id" not in fields:
            fields["epoch_id"] = purse.current_epoch_id() or ""
        purse.append(kind, fields, ts=self.market_data_provider.time())

    def _purse_append_record(self, kind: str, fields: Dict[str, Any], *,
                             opens_epoch: bool = False) -> None:
        """Guarded journal append + save from the money sites (reseed epoch, re-anchor, flow).
        Un-adoptable journal -> the record is BUFFERED (retained in memory, drained on
        recovery); append/save failures degrade. Never raises into the control loop."""
        entry = (kind, dict(fields), opens_epoch)
        purse = self._purse
        if purse is None or not purse.loaded:
            # hbpurse P5 (CDX-R05): the contract's per-event checkpoint cannot land while the
            # journal is un-adoptable -- arm the due flag so the end-of-cycle path retries it once
            # the journal is healthy (the drift-reconciliation depends on the checkpoint stream).
            if kind in ("flow", "reseed_epoch", "reanchor"):
                self._purse_checkpoint_due = True
            self._purse_pending_records.append(entry)
            self.logger().warning(
                f"{self.config.id}: purse journal unavailable; buffered a {kind} record "
                f"({len(self._purse_pending_records)} pending) for replay on recovery."
            )
            return
        try:
            self._purse_apply_entry(entry)
        except PurseError as exc:
            # A record one of our own sites built failed validation -- a coding bug, but money
            # discipline still applies: keep it pending is wrong (it will never validate), so
            # record the loss loudly and degrade.
            self.logger().error(
                f"{self.config.id}: purse {kind} record failed validation and was NOT "
                f"journaled: {exc}",
                exc_info=True,
            )
            self._set_purse_degraded("purse_append_failed", str(exc))
            return
        self._purse_try_save()
        # hbpurse P5 (CDX-R05): contract -- ONE wallet checkpoint immediately after EVERY
        # flow/reseed_epoch/reanchor append. Doing it HERE covers every such site uniformly
        # (including the stop-path booking's drift records and two events in one cycle) and gives
        # one checkpoint per event, not one coalesced per cycle. "checkpoint" is not a trigger
        # kind, so this never recurses. A failed strict wallet read defers via the due flag.
        if kind in ("flow", "reseed_epoch", "reanchor"):
            self._append_wallet_checkpoint(self._purse_last_ref_price,
                                           self.market_data_provider.time())

    def _append_wallet_checkpoint(self, reference_price: Optional[Decimal], now: float) -> None:
        """hbpurse P5: append ONE wallet-observation checkpoint (contract fields). CDX-R04: the
        wallet totals are STRICT reads -- a failed read DEFERS (arms the due flag + a structured
        event) rather than journaling a fabricated zero, which would corrupt the ledger-
        reconciliation drift. Skipped while the journal is un-adoptable/degraded so a degraded
        checkpoint can never spin. Advances the interval clock and clears the due flag on success."""
        purse = self._purse
        if purse is None or not purse.loaded or self._purse_degraded:
            self._purse_checkpoint_due = True
            return
        try:
            wallet_quote, wallet_base = self._strict_wallet_totals()
        except _WalletReadError as exc:
            self._purse_checkpoint_due = True
            self._emit_structured("range_ladder_checkpoint_wallet_unreadable", error=str(exc))
            return
        owned_quote = self._d(self._state.get("owned_quote"), "0")
        owned_base = self._d(self._state.get("owned_base"), "0")
        ref = reference_price if (reference_price is not None
                                  and reference_price > Decimal("0")) else self._purse_last_ref_price
        equity = owned_quote + owned_base * ref
        external_quote_hold, external_base_hold = self._external_order_holds()
        self._purse_append_record(  # kind "checkpoint" is not a trigger -> no recursion
            "checkpoint",
            {
                "owned_quote": str(owned_quote),
                "owned_base": str(owned_base),
                "reference_price": str(ref),
                "equity_quote": str(equity),
                "wallet_quote_total": str(wallet_quote),
                "wallet_base_total": str(wallet_base),
                "external_holds_quote": str(external_quote_hold),
                "external_holds_base": str(external_base_hold),
            },
        )
        self._purse_checkpoint_due = False
        self._last_checkpoint_ts = now

    def _purse_update_rollup(self, *, d_base: Decimal, d_quote: Decimal, d_fees: Decimal,
                             fills: int) -> None:
        """Guarded fills_rollup update + save, called AFTER the booking state commit succeeded
        (save ordering: state first, then purse). Un-adoptable journal -> the delta accumulates
        in the pending buffer (contract: retained in memory, retried every cycle)."""
        purse = self._purse
        now = self.market_data_provider.time()
        if purse is None or not purse.loaded:
            pending = self._purse_pending_rollup or {
                "d_base": Decimal("0"), "d_quote": Decimal("0"),
                "d_fees": Decimal("0"), "fills": 0,
            }
            pending["d_base"] += d_base
            pending["d_quote"] += d_quote
            pending["d_fees"] += d_fees
            pending["fills"] += int(fills)
            self._purse_pending_rollup = pending
            self.logger().warning(
                f"{self.config.id}: purse journal unavailable; booked-fill rollup delta "
                f"buffered for replay on recovery (d_base={d_base} d_quote={d_quote} "
                f"d_fees={d_fees})."
            )
            return
        try:
            purse.update_fills_rollup(
                epoch_id=purse.current_epoch_id(),
                d_base=d_base, d_quote=d_quote, d_fees=d_fees, fills=int(fills), ts=now,
            )
        except PurseError as exc:
            self.logger().error(
                f"{self.config.id}: purse fills_rollup update failed: {exc}", exc_info=True,
            )
            self._set_purse_degraded("purse_rollup_failed", str(exc))
            return
        self._purse_try_save()

    def _purse_try_save(self) -> bool:
        """Persist the journal; on failure degrade (the in-memory document IS the pending
        delta and is retried every cycle by _ensure_purse)."""
        try:
            self._purse.save()
        except PurseError as exc:
            self._set_purse_degraded("purse_save_failed", str(exc))
            return False
        if self._purse_degraded:
            self._clear_purse_degraded()
        return True

    def _note_purse_wallet_unreadable(self, phase: str, exc: Exception) -> None:
        """CDX-R02 deferral visibility: the adopt/bootstrap could not read the wallet for a
        permanent record. Logged once per outage (latch resets on the next successful adopt/
        bootstrap); the create gate independently blocks new orders every affected cycle."""
        if self._purse_wallet_unreadable_logged:
            return
        self._purse_wallet_unreadable_logged = True
        self.logger().warning(
            f"{self.config.id}: purse {phase} deferred -- wallet unreadable for the opening "
            f"record ({exc}). Nothing was journaled; new-order proposals stay blocked until "
            "the journal is adopted. Retrying every cycle."
        )
        self._emit_structured(
            "range_ladder_purse_wallet_unreadable",
            phase=phase,
            error=str(exc),
            purse_file=str(self.purse_path),
        )

    def _set_purse_degraded(self, reason: str, error: str) -> None:
        self._purse_degraded = True
        self._purse_degraded_reason = reason
        if not self._purse_degraded_logged:
            self._purse_degraded_logged = True
            self.logger().error(
                f"{self.config.id}: PURSE JOURNAL DEGRADED ({reason}): {error}. New-order "
                "proposals are suppressed (existing orders untouched) until the journal "
                "recovers; pending deltas are retained in memory and retried every cycle."
            )
            self._emit_structured(
                "range_ladder_purse_degraded",
                reason=reason,
                error=str(error),
                purse_file=str(self.purse_path),
                purse_io_failures=self._purse.io_failures if self._purse is not None else 0,
                pending_records=len(self._purse_pending_records),
                pending_rollup=self._purse_pending_rollup is not None,
            )

    def _clear_purse_degraded(self) -> None:
        if not self._purse_degraded:
            return
        self._purse_degraded = False
        reason = self._purse_degraded_reason
        self._purse_degraded_reason = ""
        self._purse_degraded_logged = False
        self.logger().info(
            f"{self.config.id}: purse journal recovered (was: {reason}); new-order proposals "
            "resume."
        )
        self._emit_structured(
            "range_ladder_purse_recovered",
            was_reason=reason,
            purse_io_failures=self._purse.io_failures if self._purse is not None else 0,
        )

    # ------------------------------------------------------------------ #
    # hbpurse P5 -- declared flows + wallet checkpoints (contract v1)
    # ------------------------------------------------------------------ #

    def _flow_token(self) -> str:
        """The generation token for the CURRENT declared flow (A6): idempotency key persisted in
        state as last_flow_token so the same declaration never records twice."""
        return (
            f"{int(self.config.flow_generation)}:{self.config.flow_kind}:"
            f"{self.config.flow_asset}:{self._d(self.config.flow_amount, '0')}"
        )

    def _strict_wallet_totals(self) -> Tuple[Decimal, Decimal]:
        """hbpurse P5 (CDX-R04): (quote_total, base_total) via STRICT reads for every PERMANENT
        purse observation -- flow baselines/confirmations and wallet checkpoints. The _safe_*
        helpers fabricate a zero on a failed read (fine for a conservative budget clamp, fatal
        for a permanent record: a zero baseline manufactures a false wallet_delta_matched when
        reads recover; a zero checkpoint fabricates ledger drift). Raises _WalletReadError so the
        caller DEFERS rather than journaling a guessed value."""
        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        return self._strict_get_balance(quote_asset), self._strict_get_balance(base_asset)

    def _reconcile_pending_flow(self) -> None:
        """hbpurse P5 (CDX-R01): drain a persisted pending flow intent. A declared flow's terminal
        idempotency marker (last_flow_token) must NOT outlive its purse record -- otherwise a crash
        between the state commit and the purse save consumes the token while the operator-declared
        deposit/withdrawal is lost forever (contributed/withdrawn silently understated). So the
        confirmation persists the FULL flow record as `pending_flow_record` (commit-coupled), and
        only here -- once the record is DURABLE on disk -- is the token marked terminal and the
        pending intent cleared. Idempotent across restarts: replay the record if the journal lacks
        it, skip the append if a prior save already landed it, never duplicate."""
        rec = self._state.get("pending_flow_record")
        if not isinstance(rec, dict):
            return
        # CDX-R03 (fail closed): do not commit through the flow path while a money mutation is
        # unresolved (a failed booking commit left the ledger degraded / an uncommitted fill
        # pending). Retry once booking recovers; the pending intent stays durable meanwhile.
        if self._accounting_degraded or self._uncommitted_fill_actuals:
            return
        token = rec.get("token")
        if not isinstance(token, str) or not token:
            self._commit_state({"pending_flow_record": None}, reason="flow_pending_clear")
            return
        purse = self._purse
        if purse is None or not purse.loaded or self._purse_degraded:
            return  # journal unavailable -> new orders already halt; retry next cycle
        if not purse.has_flow_token(token):
            self._purse_append_record("flow", {
                "token": token,
                "flow_kind": rec.get("flow_kind"),
                "asset": rec.get("asset"),
                "native_amount": rec.get("native_amount"),
                "quote_valuation": rec.get("quote_valuation"),
                "valuation_price": rec.get("valuation_price"),
                "valuation_ts": rec.get("valuation_ts"),
                "confirmation": rec.get("confirmation"),
            })
        # Finalize only once the record is DURABLE (on disk: the token is present AND nothing is
        # dirty/degraded). Until then the pending intent is retained and retried.
        if purse.loaded and not purse.dirty and not self._purse_degraded and purse.has_flow_token(token):
            self._commit_state(
                {"last_flow_token": token, "pending_flow_record": None},
                reason="flow_finalize",
            )

    def _maybe_confirm_declared_flow(self, reference_price: Decimal, total_quote: Decimal,
                                     total_base: Decimal, balance_settling: bool) -> None:
        """hbpurse P5 (F15/CLA-M04/A6): confirm and journal an operator-declared flow.

        A deposit/withdrawal is NOT an order, so the fills-only trading ledger (owned_*) is never
        resized by this path (deposit-exclusion invariant, safety rule 6) -- only the purse
        journal records the flow. The declaration is idempotent per token (last_flow_token).
        Confirmation happens ONLY in a QUIET booking window (no booked fills for
        flow_confirm_quiet_cycles consecutive cycles AND balances settled -- mirrors the reseed
        flat-book deferral) so a mid-trade wallet swing is not mistaken for the flow. At
        confirmation the wallet must have moved in the DECLARED direction (by >= half the declared
        amount) to record confirmation="wallet_delta_matched"; a contradicting/absent move records
        confirmation="drift" with a warning -- the flow is ALWAYS recorded, never force-matched,
        never silently dropped. CDX-R01: the token is made terminal only after the record is
        durable (via the persisted pending intent), so a crash can never drop the flow."""
        # CDX-R01: always drain a pending intent first (a prior confirmation whose purse record
        # was not yet durable), regardless of the current declaration.
        self._reconcile_pending_flow()
        kind = str(self.config.flow_kind or "none")
        amount = self._d(self.config.flow_amount, "0")
        if kind not in ("deposit", "withdrawal") or amount <= Decimal("0"):
            return  # no flow declared -> nothing to confirm (default behavior)
        token = self._flow_token()
        # A pending intent for a flow is still draining -> let the reconcile finish it; do NOT
        # re-arm (a fresh arm would re-baseline against the post-flow wallet and fabricate a drift).
        if isinstance(self._state.get("pending_flow_record"), dict):
            return
        if self._state.get("last_flow_token") == token:
            return  # this exact declaration already recorded -> idempotent no-op
        # CDX-R03 (fail closed): never advance/clear the ledger gate through the flow path while a
        # money mutation is unresolved -- a failed booking commit leaves _accounting_degraded set
        # and/or an uncommitted fill pending, and a flow arm/confirm commit succeeding here would
        # otherwise clear _accounting_degraded and re-open new-order proposals with a stale ledger.
        if self._accounting_degraded or self._uncommitted_fill_actuals:
            return
        # The flow record and its idempotency token must stay coupled, so confirm only against an
        # adopted, healthy journal (mirrors the reseed purse-unavailable deferral). While the
        # journal is un-adoptable or degraded the create gate already halts new orders.
        if self._purse is None or not self._purse.loaded or self._purse_degraded:
            return

        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        # CDX-R04: a flow baseline / confirmation is a PERMANENT record -> read the wallet strictly.
        # A failed read DEFERS (never baselines/compares against a fabricated zero, which would
        # manufacture a false wallet_delta_matched when reads recover).
        try:
            total_quote, total_base = self._strict_wallet_totals()
        except _WalletReadError as exc:
            self._emit_structured("range_ladder_flow_wallet_unreadable", error=str(exc))
            return
        now = self.market_data_provider.time()

        # ARM a newly-declared token: capture the PRE-flow wallet baseline, persisted (commit-
        # coupled) so a restart mid-confirmation cannot re-baseline against the post-flow wallet
        # and manufacture a false drift. Reset the quiet-cycle counter.
        if self._state.get("flow_arm_token") != token:
            if not self._commit_state(
                {
                    "flow_arm_token": token,
                    "flow_arm_wallet_quote": str(total_quote),
                    "flow_arm_wallet_base": str(total_base),
                    "flow_arm_ts": now,
                },
                reason="flow_arm",
            ):
                return  # save failed -> not armed; retry next cycle
            self._flow_quiet_cycles = 0
            self.logger().info(
                f"{self.config.id}: declared flow armed (token={token}); will confirm after "
                f"{max(1, int(self.config.flow_confirm_quiet_cycles))} quiet cycles with a wallet "
                f"move in the declared direction. Baseline wallet quote={total_quote} "
                f"base={total_base}."
            )
            self._emit_structured(
                "range_ladder_flow_armed",
                token=token,
                flow_kind=kind,
                flow_asset=str(self.config.flow_asset),
                flow_amount=str(amount),
                baseline_wallet_quote=str(total_quote),
                baseline_wallet_base=str(total_base),
            )
            return

        # Already armed for THIS token: gate on the quiet window. A booked fill this cycle or a
        # settling wallet resets the counter (and surfaces the deferral, throttled) so a starving
        # flow on a busy ladder stays observable.
        booked_this_cycle = self._booked_buy_fill_this_cycle or self._booked_sell_fill_this_cycle
        if balance_settling or booked_this_cycle:
            self._flow_quiet_cycles = 0
            if (now - self._flow_confirm_deferred_last_ts) >= self._FLOW_CONFIRM_DEFER_LOG_INTERVAL_S:
                self._flow_confirm_deferred_last_ts = now
                self.logger().info(
                    f"{self.config.id}: declared flow (token={token}) confirmation deferred -- the "
                    f"booking window is not quiet (balance_settling={balance_settling}, "
                    f"booked_this_cycle={booked_this_cycle}). Will confirm once the ladder is quiet."
                )
                self._emit_structured(
                    "range_ladder_flow_confirm_deferred",
                    token=token,
                    balance_settling=balance_settling,
                    booked_this_cycle=booked_this_cycle,
                )
            return
        self._flow_quiet_cycles += 1
        if self._flow_quiet_cycles < max(1, int(self.config.flow_confirm_quiet_cycles)):
            return

        # QUIET WINDOW satisfied -> CONFIRM. Compare the current wallet against the armed baseline
        # in the declared direction; value a base flow at the current reference price.
        baseline_quote = self._d(self._state.get("flow_arm_wallet_quote"), str(total_quote))
        baseline_base = self._d(self._state.get("flow_arm_wallet_base"), str(total_base))
        valuation_price = reference_price if (reference_price is not None
                                              and reference_price > Decimal("0")) else Decimal("0")
        if str(self.config.flow_asset) == "base":
            asset_symbol = base_asset
            observed_delta = total_base - baseline_base
            quote_valuation = amount * valuation_price
        else:
            asset_symbol = quote_asset
            observed_delta = total_quote - baseline_quote
            quote_valuation = amount
        min_move = amount * self._FLOW_MATCH_FRACTION
        if kind == "deposit":
            matched = observed_delta >= min_move
        else:  # withdrawal
            matched = observed_delta <= -min_move
        confirmation = "wallet_delta_matched" if matched else "drift"

        # CDX-R01: persist the FULL flow record as a pending intent and clear the arm state; the
        # terminal last_flow_token is NOT set here. _reconcile_pending_flow appends the coupled
        # purse record and, only after it is DURABLE, marks the token terminal -- so a crash in
        # between replays the record from state (never drops it) and re-confirms nothing.
        pending_record = {
            "token": token,
            "flow_kind": kind,
            "asset": asset_symbol,
            "native_amount": str(amount),
            "quote_valuation": str(quote_valuation),
            "valuation_price": str(valuation_price),
            "valuation_ts": now,
            "confirmation": confirmation,
        }
        if not self._commit_state(
            {
                "pending_flow_record": pending_record,
                "flow_arm_token": None,
                "flow_arm_wallet_quote": None,
                "flow_arm_wallet_base": None,
                "flow_arm_ts": None,
            },
            reason="flow_confirm",
        ):
            return  # save failed -> arm state intact; retry next cycle (nothing consumed)
        self._flow_quiet_cycles = 0
        log = self.logger().info if matched else self.logger().warning
        log(
            f"{self.config.id}: declared {kind} of {amount} {asset_symbol} recorded "
            f"(token={token}, confirmation={confirmation}, quote_valuation={quote_valuation}). "
            f"Observed wallet delta {observed_delta} vs required move {min_move} in the declared "
            f"direction. The trading ledger (owned_*) is unchanged -- flows are deposit-excluded."
        )
        self._emit_structured(
            "range_ladder_flow_recorded",
            token=token,
            flow_kind=kind,
            asset=asset_symbol,
            native_amount=str(amount),
            quote_valuation=str(quote_valuation),
            valuation_price=str(valuation_price),
            confirmation=confirmation,
            observed_delta=str(observed_delta),
            required_move=str(min_move),
        )
        # Append + finalize this cycle when the journal is healthy (the common single-cycle path).
        self._reconcile_pending_flow()

    def _maybe_append_checkpoint(self, reference_price: Decimal, now: float) -> None:
        """hbpurse P5: the INTERVAL-driven checkpoint plus the deferred due-flag fallback (a
        per-event checkpoint whose strict wallet read failed, or a record buffered while the
        journal was un-adoptable). Per-event checkpoints themselves land IMMEDIATELY after their
        triggering append in _purse_append_record (CDX-R05); this end-of-cycle pass only covers
        the interval and the retry of a deferred event checkpoint. Skipped while degraded so a
        degraded checkpoint can never spin (the next healthy cycle captures a fresh observation)."""
        purse = self._purse
        if purse is None or not purse.loaded or self._purse_degraded:
            return
        interval = int(self.config.purse_checkpoint_interval_seconds)
        if self._last_checkpoint_ts is None:
            # First opportunity: start the interval clock without an immediate checkpoint unless an
            # event already armed one (a fresh bootstrap already has the opening epoch as its
            # observation).
            self._last_checkpoint_ts = now
            if not self._purse_checkpoint_due:
                return
        interval_due = interval > 0 and (now - self._last_checkpoint_ts) >= interval
        if not (self._purse_checkpoint_due or interval_due):
            return
        self._append_wallet_checkpoint(reference_price, now)

    def _purse_status_block(self, reference_price: Optional[Decimal] = None) -> Dict[str, Any]:
        """The `purse` reporting block (F13/F9/F1): inception metrics per the contract
        formulas plus epoch markers, exposed through processed_data/custom_info/status so
        `controller_performance_snapshots` become retroactively segmentable."""
        purse = self._purse
        ready = purse is not None and purse.loaded
        if reference_price is not None and reference_price > Decimal("0"):
            self._purse_last_ref_price = reference_price
        ref = self._purse_last_ref_price
        zero = Decimal("0")
        metrics = {
            "contributed": zero, "withdrawn": zero, "earned_realized": zero,
            "earned_total": zero, "unrealized": zero, "drift": zero, "equity_quote": zero,
        }
        if ready:
            try:
                metrics = purse.derived_metrics(
                    reference_price=ref,
                    owned_quote=self._d(self._state.get("owned_quote"), "0"),
                    owned_base=self._d(self._state.get("owned_base"), "0"),
                )
            except Exception as exc:
                self.logger().warning(
                    f"{self.config.id}: purse derived-metrics computation failed ({exc}); "
                    "reporting zeros this cycle."
                )
        # Inception return as a percentage of gross contributions. Presentation-only
        # (NOT part of the pinned contract-v1 derived set, so it lives here rather than
        # in PurseLedger.derived_metrics); zero when nothing was contributed yet.
        contributed = metrics.get("contributed", zero)
        earned_total_pct = (
            metrics.get("earned_total", zero) / contributed * Decimal("100")
            if contributed > zero else zero
        )
        # hbdash P1 (findings CLA-2A-01 / CDX-007): additive, read-only activity read-out.
        # These are BOOKED FILL EVENTS -- one per executor per cycle with any positive
        # base/quote/fee delta (incl. fee-only) -- NOT exchange trades; the panel/API label them
        # and derive a per-week rate from the span. Fail-safe (safety invariant 3): a SEPARATE
        # guard defaulting to 0 / None, so the activity read can never raise into the status path
        # and never widens the money-metrics except above. The accessors are themselves defensive
        # (a malformed fills_seen is skipped, not raised); this guard is the belt-and-suspenders.
        fills_seen_total = 0
        fills_first_ts = None
        fills_last_ts = None
        if ready:
            try:
                fills_seen_total = int(purse.fills_seen_total())
                fills_first_ts, fills_last_ts = purse.activity_span()
            except Exception as exc:
                self.logger().warning(
                    f"{self.config.id}: purse activity read-out failed ({exc}); "
                    "reporting 0/None this cycle."
                )
                fills_seen_total = 0
                fills_first_ts = fills_last_ts = None
        return {
            "earned_total_pct": earned_total_pct,
            "purse_ready": ready,
            "purse_initialized": self._state.get("purse_initialized") is True,
            "purse_path": str(self.purse_path),
            "accounting_degraded": bool(self._accounting_degraded or self._purse_degraded),
            "purse_degraded": self._purse_degraded,
            "purse_degraded_reason": self._purse_degraded_reason,
            "purse_io_failures": purse.io_failures if purse is not None else 0,
            "purse_pending_writes": (
                bool(purse is not None and purse.dirty)
                or bool(self._purse_pending_records)
                or self._purse_pending_rollup is not None
            ),
            "epoch_id": (purse.current_epoch_id() if ready else None) or "",
            "opening_basis_quality": (purse.opening_basis_quality() if ready else None) or "",
            "reanchor_count": purse.reanchor_count() if ready else 0,
            # booked fill events (once per executor per cycle w/ any positive base/quote/fee
            # delta, incl. fee-only) -- NOT exchange trades; fills_first_ts/fills_last_ts let a
            # consumer derive a since-inception per-week rate without a new stored field (hbdash P1).
            "fills_seen_total": fills_seen_total,
            "fills_first_ts": fills_first_ts,
            "fills_last_ts": fills_last_ts,
            "last_reseed_token": self._state.get("last_reseed_token") or "",
            "reseed_generation": int(self.config.reseed_generation),
            # hbpurse P5: declared-flow + checkpoint markers.
            "last_flow_token": self._state.get("last_flow_token") or "",
            "armed_flow_token": self._state.get("flow_arm_token") or "",
            "flow_generation": int(self.config.flow_generation),
            "checkpoint_age_s": (
                max(0.0, self.market_data_provider.time() - self._last_checkpoint_ts)
                if self._last_checkpoint_ts is not None else None
            ),
            "carried_prune_drift_quote": self._carried_prune_drift_quote_cum,
            **metrics,
        }

    def _compute_seed_claim(self, *, reference_price: Decimal, available_quote_balance: Decimal,
                            available_base_balance: Decimal, target_quote: Decimal):
        """Compute the one-time seed claim as a SUBSET of target_quote. The base sleeve is
        carved OUT of target_quote (not additive); claimed_base_value_quote / claimed_base_amount
        is a one-time STARTING seed only -- after seeding, deployment tracks the live wallet.

            base_seed_value  = min(available_base * ref, claimed_base_value_quote)
            base_seed_amount = base_seed_value / ref   (quantized)
            quote_seed       = min(available_quote, target_quote - base_seed_value)
            total seed value = quote_seed + base_seed_value  <=  target_quote

        Shared by first-init (_ensure_initialized) and the v13 guarded re-seed (_maybe_reseed_fund).
        Returns (managed_quote_claim, claimed_base_amount, base_seed_value, quote_seed,
        seed_value_quote, claim_source).
        """
        base_seed_value = Decimal("0")
        claimed_base_amount = Decimal("0")
        claim_source = "none"
        if self.config.use_wallet_balance and reference_price > Decimal("0"):
            available_base_value = available_base_balance * reference_price
            if self.config.claimed_base_amount is not None and self.config.claimed_base_amount > Decimal("0"):
                # Explicit base amount claim, still bounded as a subset of target_quote.
                desired_base_value = min(available_base_balance, self.config.claimed_base_amount) * reference_price
                base_seed_value = min(desired_base_value, Decimal(target_quote))
                claim_source = "claimed_base_amount"
            elif self.config.claimed_base_value_quote > Decimal("0"):
                base_seed_value = min(available_base_value, Decimal(self.config.claimed_base_value_quote))
                claim_source = "claimed_base_value_quote"
            base_seed_value = max(Decimal("0"), base_seed_value)
            if base_seed_value > Decimal("0"):
                claimed_base_amount = Decimal(
                    self.market_data_provider.quantize_order_amount(
                        self.config.connector_name, self.config.trading_pair, base_seed_value / reference_price
                    )
                )
                # Re-derive value from the quantized amount so seed_value stays consistent.
                base_seed_value = claimed_base_amount * reference_price

        quote_seed = min(
            available_quote_balance,
            max(Decimal("0"), Decimal(target_quote) - base_seed_value),
        )
        managed_quote_claim = quote_seed
        seed_value_quote = quote_seed + base_seed_value
        return managed_quote_claim, claimed_base_amount, base_seed_value, quote_seed, seed_value_quote, claim_source

    def _ensure_initialized(self, reference_price: Decimal) -> bool:
        self._load_state()
        if self._state.get("initialized"):
            self._initialization_blocked_reason = None
            self._initialization_blocked_logged = False
            return True

        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        # hbpurse P2 (F10): parse the four wallet reads with the safe Decimal helper instead of
        # raw Decimal(...). This kills the float-dust hazard (Decimal(str(x)) is exact) AND fails
        # CLOSED on a non-finite / unparseable balance (NaN, Infinity, garbage): rather than
        # seeding the reconcile-critical baseline from a bogus value (or crashing the cycle on a
        # TypeError), REFUSE init this cycle, write no state, and retry next cycle once the read is
        # sane.
        try:
            total_quote_balance = self._d(self.market_data_provider.get_balance(self.config.connector_name, quote_asset))
            total_base_balance = self._d(self.market_data_provider.get_balance(self.config.connector_name, base_asset))
            available_quote_balance = self._d(
                self.market_data_provider.get_available_balance(self.config.connector_name, quote_asset)
            )
            available_base_balance = self._d(
                self.market_data_provider.get_available_balance(self.config.connector_name, base_asset)
            )
        except (ValueError, InvalidOperation, TypeError) as balance_error:
            self._initialization_blocked_reason = "unparseable_wallet_balance_at_init"
            if not self._initialization_blocked_logged:
                self._initialization_blocked_logged = True
                self.logger().error(
                    f"{self.config.id}: refusing first-time initialization -- a wallet balance read "
                    f"was non-finite or unparseable ({balance_error}). No state is written; the "
                    "controller will retry next cycle once the balances are sane."
                )
                self._emit_structured(
                    "range_ladder_initialization_blocked_bad_balance",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    error=str(balance_error),
                )
            return False

        unavailable_quote_balance = max(Decimal("0"), total_quote_balance - available_quote_balance)
        unavailable_base_balance = max(Decimal("0"), total_base_balance - available_base_balance)

        if (
            not self.config.allow_initialize_with_unavailable_wallet_funds
            and (
                unavailable_quote_balance > self.INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE
                or unavailable_base_balance > self.INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE
            )
        ):
            self._initialization_blocked_reason = "unavailable_wallet_funds_at_init"
            if not self._initialization_blocked_logged:
                self._initialization_blocked_logged = True
                self.logger().warning(
                    f"{self.config.id}: refusing first-time initialization because some wallet funds are already "
                    f"unavailable/reserved on the exchange. available_quote={available_quote_balance} "
                    f"total_quote={total_quote_balance} | available_base={available_base_balance} "
                    f"total_base={total_base_balance}. Clear the external reservations first or explicitly "
                    "set allow_initialize_with_unavailable_wallet_funds=true if you accept the accounting risk."
                )
                self._emit_structured(
                    "range_ladder_initialization_blocked_unavailable_funds",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    available_quote=str(available_quote_balance),
                    total_quote=str(total_quote_balance),
                    unavailable_quote=str(unavailable_quote_balance),
                    available_base=str(available_base_balance),
                    total_base=str(total_base_balance),
                    unavailable_base=str(unavailable_base_balance),
                )
            return False

        self._initialization_blocked_reason = None
        self._initialization_blocked_logged = False

        # hbpurse P3 (F11 / A6): do NOT flip allow_initialize_with_unavailable_wallet_funds. When
        # init proceeds WITH unavailable (exchange-held) wallet funds, persist the held amounts as
        # OPTIONAL v10 state keys and emit an event, so a later hold-release is classifiable
        # (P4's opening epoch records them) instead of being mis-read as a deposit that inflates
        # the fund. Reaching here with holds present implies allow_...=true (the block above already
        # refused init otherwise), but the flag is checked explicitly so the intent is self-evident.
        record_init_holds = bool(self.config.allow_initialize_with_unavailable_wallet_funds) and (
            unavailable_quote_balance > self.INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE
            or unavailable_base_balance > self.INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE
        )

        # Seed claim (one-time, first init only). The base sleeve is carved OUT of
        # total_amount_quote -- it is a SUBSET, not additive (see _compute_seed_claim).
        (managed_quote_claim, claimed_base_amount, base_seed_value,
         quote_seed, seed_value_quote, claim_source) = self._compute_seed_claim(
            reference_price=reference_price,
            available_quote_balance=available_quote_balance,
            available_base_balance=available_base_balance,
            target_quote=Decimal(self.config.total_amount_quote),
        )

        initial_state = {
            "schema_version": self.STATE_SCHEMA_VERSION,
            "controller_name": self.config.controller_name,
            "controller_type": self.config.controller_type,
            "controller_id": self.config.id,
            "connector_name": self.config.connector_name,
            "trading_pair": self.config.trading_pair,
            "base_asset": base_asset,
            "quote_asset": quote_asset,
            "initialized": True,
            "reserve_quote_balance": str(max(Decimal("0"), total_quote_balance - managed_quote_claim)),
            "reserve_base_balance": str(max(Decimal("0"), total_base_balance - claimed_base_amount)),
            "initial_managed_quote": str(managed_quote_claim),
            "initial_claimed_base_amount": str(claimed_base_amount),
            "initial_reference_price": str(reference_price),
            "initialized_timestamp": str(self.market_data_provider.time()),
            "allow_initialized_with_unavailable_wallet_funds": str(
                bool(self.config.allow_initialize_with_unavailable_wallet_funds)
            ),
            "owned_quote": str(managed_quote_claim),
            "owned_base": str(claimed_base_amount),
            "seed_value_quote": str(seed_value_quote),
            "tracked_fill_executor_ids": [],
        }
        # hbpurse P3 (F11): persist the init-time exchange-held amounts as OPTIONAL v10 keys so the
        # later hold-release is classifiable. Absent when there are no material holds (a clean init
        # round-trips byte-identically -- the keys are never materialized to defaults).
        if record_init_holds:
            initial_state["init_unavailable_quote"] = str(unavailable_quote_balance)
            initial_state["init_unavailable_base"] = str(unavailable_base_balance)
        # hbpurse P2 (CDX-M01 / CDX-R01): first-init CREATES every authoritative money field, so it
        # obeys the SAME commit-before-adopt discipline as booking/reseed/re-anchor. Build the
        # initial state as a CANDIDATE and adopt it into self._state ONLY after a durable save. If
        # the save fails, self._state is left at its prior (uninitialized {}) value -- the
        # `initialized` fast-path at the top stays false so the NEXT cycle retries a fresh init
        # instead of trading from an in-memory-only ledger with nothing on disk (which a restart
        # would silently re-seed from the then-current wallet -- a hidden accounting-epoch reset).
        # _commit_state raises accounting_degraded (new orders suppressed), increments
        # state_io_failures and emits the commit-failure event on failure.
        if not self._commit_state(initial_state, reason="first_init"):
            self._initialization_blocked_reason = "state_commit_failed_at_init"
            return False

        if self._state_recovery_reason:
            self.logger().warning(
                f"Re-initialized {self.config.id} after {self._state_recovery_reason}. "
                "Reserve balances are based on current wallet state, not the original initialization."
            )
            self._emit_structured(
                "range_ladder_reinitialized_after_state_recovery",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                recovery_reason=self._state_recovery_reason,
                backup_file=str(self._state_recovery_backup_path) if self._state_recovery_backup_path else "",
                reserve_quote=str(self._state["reserve_quote_balance"]),
                reserve_base=str(self._state["reserve_base_balance"]),
                state_file=str(self.state_path),
            )
            if self._state_recovery_reason == "corrupt_state":
                self._emit_structured(
                    "range_ladder_reinitialized_after_corrupt_recovery",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    reserve_quote=str(self._state["reserve_quote_balance"]),
                    reserve_base=str(self._state["reserve_base_balance"]),
                    state_file=str(self.state_path),
                )

        self.logger().info(
            f"Initialized {self.config.id}: managed_quote={managed_quote_claim} {quote_asset}, "
            f"claimed_base={claimed_base_amount} {base_asset} (claim_source={claim_source}), "
            f"wallet_base_available={available_base_balance}, reference_price={reference_price}"
        )
        self._emit_structured(
            "range_ladder_initialized",
            connector=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            managed_quote=str(managed_quote_claim),
            claimed_base=str(claimed_base_amount),
            claim_source=claim_source,
            wallet_base_available=str(available_base_balance),
            reference_price=str(reference_price),
            reserve_quote=str(self._state["reserve_quote_balance"]),
            reserve_base=str(self._state["reserve_base_balance"]),
            state_file=str(self.state_path),
            schema_version=str(self.STATE_SCHEMA_VERSION),
            seed_value_quote=str(seed_value_quote),
        )

        # hbpurse P3 (F11): init proceeded with material exchange-held (unavailable) wallet funds.
        # Emit the recorded holds so the later release is classifiable and never mis-read as a
        # deposit. The config default is UNCHANGED (A6) -- this only observes and records.
        if record_init_holds:
            self._emit_structured(
                "range_ladder_init_unavailable_holds_recorded",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                init_unavailable_quote=str(unavailable_quote_balance),
                init_unavailable_base=str(unavailable_base_balance),
                available_quote=str(available_quote_balance),
                total_quote=str(total_quote_balance),
                available_base=str(available_base_balance),
                total_base=str(total_base_balance),
                tolerance=str(self.INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE),
            )

        # Diagnostics: surface a side that starts essentially unfunded so that
        # "no buys" / "no sells" is never a silent mystery. A side is unfunded when
        # the wallet cannot fund even a single minimum-notional order on that side.
        # This is EXPECTED for a lopsided wallet (policy 3.6: wait for fills to
        # convert), not an error -- the strategy will run one-sided until the market
        # moves a fill into the starved side.
        unfunded_threshold = self.config.min_order_quote
        available_base_value = available_base_balance * reference_price if reference_price > Decimal("0") else Decimal("0")
        if available_quote_balance < unfunded_threshold:
            self.logger().warning(
                f"{self.config.id}: BUY side initializes essentially unfunded "
                f"(available_quote={available_quote_balance} {quote_asset} < min_order_quote="
                f"{unfunded_threshold}). No buy orders will be placed until quote balance grows "
                "(e.g. via a sell fill or deposit). This is expected for a one-sided wallet."
            )
            self._emit_structured(
                "range_ladder_side_unfunded_at_init",
                side="buy",
                claimed_value=str(quote_seed),
                available_balance=str(available_quote_balance),
                available_value_quote=str(available_quote_balance),
                min_order_quote=str(unfunded_threshold),
            )
        if available_base_value < unfunded_threshold:
            self.logger().warning(
                f"{self.config.id}: SELL side initializes essentially unfunded "
                f"(available_base={available_base_balance} {base_asset}, value={available_base_value} "
                f"{quote_asset} < min_order_quote={unfunded_threshold}). No sell orders will be placed "
                "until base inventory grows (e.g. via a buy fill or deposit). This is expected for a "
                "one-sided wallet."
            )
            self._emit_structured(
                "range_ladder_side_unfunded_at_init",
                side="sell",
                claimed_value=str(base_seed_value),
                available_balance=str(available_base_balance),
                available_value_quote=str(available_base_value),
                min_order_quote=str(unfunded_threshold),
            )

        # Startup feasibility check: warn if no sell level is placeable after quantization
        if claimed_base_amount > Decimal("0"):
            try:
                eligible_sell_prices = [
                    p for p in self.config.sell_prices
                    if p > reference_price
                ]
                feasible_sell_found = False
                for sp in eligible_sell_prices:
                    q_price = Decimal(
                        self.market_data_provider.quantize_order_price(
                            self.config.connector_name, self.config.trading_pair, sp
                        )
                    )
                    q_amount = Decimal(
                        self.market_data_provider.quantize_order_amount(
                            self.config.connector_name, self.config.trading_pair, claimed_base_amount
                        )
                    )
                    notional = q_amount * q_price
                    if q_amount > Decimal("0") and notional >= self.config.min_order_quote:
                        feasible_sell_found = True
                        break
                if not feasible_sell_found and eligible_sell_prices:
                    q_amount_diag = Decimal(
                        self.market_data_provider.quantize_order_amount(
                            self.config.connector_name, self.config.trading_pair, claimed_base_amount
                        )
                    )
                    self.logger().warning(
                        f"{self.config.id}: STARTUP SELL FEASIBILITY WARNING — "
                        f"claimed_base={claimed_base_amount} {base_asset} quantizes to {q_amount_diag}, "
                        f"which cannot satisfy min_order_quote={self.config.min_order_quote} "
                        f"at any eligible sell level {[str(p) for p in eligible_sell_prices]}. "
                        f"No sell orders will be placed until base inventory increases. "
                        f"Consider raising claimed_base_value_quote or using claimed_base_amount."
                    )
                    self._emit_structured(
                        "range_ladder_startup_sell_infeasible",
                        claimed_base=str(claimed_base_amount),
                        quantized_base=str(q_amount_diag),
                        eligible_sell_prices=[str(p) for p in eligible_sell_prices],
                        min_order_quote=str(self.config.min_order_quote),
                        reference_price=str(reference_price),
                    )
            except Exception as e:
                self.logger().debug(f"Startup sell feasibility check failed (non-critical): {e}")
        return True

    @staticmethod
    def _safe_order_decimal(obj, attr) -> Optional[Decimal]:
        """Read a numeric attribute off an order/fee object, returning None if it is missing,
        None, or non-numeric (so a weird/absent value never crashes the booking sweep)."""
        if obj is None:
            return None
        value = getattr(obj, attr, None)
        if value is None:
            return None
        try:
            return _safe_decimal(value, attr)
        except (ValueError, TypeError, InvalidOperation):
            return None

    def _order_fee_breakdown(self, order, info: Dict, quote_asset: str, base_asset: str,
                             exec_quote: Decimal, order_price: Decimal = Decimal("0")):
        """Cumulative fee for an order, source-robust. Returns (fee_in_quote, alt_fees) where
        alt_fees maps any NON-quote fee asset -> cumulative NATIVE amount (recorded for visibility).

        Preference: per-fill TradeUpdate fee tokens (NonKYC: quote-denominated flat fees; a
        base-denominated fee is valued at order_price and folded in -- hbpurse P3/F6) ->
        connector cumulative_fee_paid(quote) -> property-style cumulative fee ->
        custom_info.cum_fees_quote -> fee_rate percent estimate.

        hbpurse P3 (F6): when an order HAS fills but no recognized quote/base fee is present, the
        fee is UNKNOWN (fee_in_quote stays None) so the fallback chain -- ending in the fee_rate
        percent estimate -- runs. The prior code pinned fee_in_quote=0 the moment order_fills was
        non-empty, which blocked every fallback and understated fees (earnings overstated). Live
        NonKYC carries a flat QUOTE fee on every fill, so recognized_fee>0 there and this path is
        byte-identical; the estimate fires only when a recognized quote/base fee is genuinely
        absent (base-only or third-asset-only fees, or a fee not yet reported for the fill).
        """
        alt_fees: Dict[str, Decimal] = {}
        fee_in_quote: Optional[Decimal] = None
        quote_fee_from_fills = Decimal("0")
        base_fee_native = Decimal("0")
        saw_fills = False

        order_fills = getattr(order, "order_fills", None) if order is not None else None
        if isinstance(order_fills, dict) and order_fills:
            saw_fills = True
            for trade_update in order_fills.values():
                fee_obj = getattr(trade_update, "fee", None)
                flat_fees = getattr(fee_obj, "flat_fees", None) or []
                for token_amount in flat_fees:
                    token = getattr(token_amount, "token", None)
                    amount = self._safe_order_decimal(token_amount, "amount") or Decimal("0")
                    if amount <= Decimal("0"):
                        continue
                    if token == quote_asset:
                        quote_fee_from_fills += amount
                    else:
                        # Non-quote fee: record the NATIVE amount for visibility. A base-asset fee
                        # is additionally valued into quote (below) and IS a recognized cost; a
                        # third asset cannot be valued from this pair, so it stays alt_fees-only.
                        alt_fees[str(token)] = alt_fees.get(str(token), Decimal("0")) + amount
                        if token == base_asset:
                            base_fee_native += amount

        # hbpurse P3 (F6): a base-denominated fee is a real cost -- value it at the order price and
        # fold it into the recognized quote fee (alt_fees keeps the native amount informational).
        base_fee_in_quote = Decimal("0")
        if base_fee_native > Decimal("0") and order_price > Decimal("0"):
            base_fee_in_quote = base_fee_native * order_price

        recognized_fee = quote_fee_from_fills + base_fee_in_quote
        if saw_fills and recognized_fee > Decimal("0"):
            # Fills carried a usable (quote and/or base-valued) fee -> authoritative; no fallback.
            fee_in_quote = recognized_fee
        # else: no fills, OR fills with NO recognized quote/base fee -> leave fee_in_quote None so
        # the fallback chain below (ending in the fee_rate percent estimate) runs.

        # hbpurse P3 (F6 / CDX-R01): the cumulative-fee fallbacks are authoritative ONLY when they
        # report a STRICTLY POSITIVE fee. A zero-valued cumulative reading is NOT proof of a
        # zero-fee fill: the real InFlightOrder.cumulative_fee_paid initializes its accumulator to
        # Decimal("0") and returns it whenever it cannot derive a fee (no fills, an unconvertible
        # third-asset fee, a fee not yet reported, or an internal error), and
        # OrderExecutor.get_custom_info ALWAYS publishes cum_fees_quote (Decimal("0") by default).
        # Accepting either zero as authoritative would defeat F6's percent-estimate fallback on the
        # exact real-object path F6 was written to fix (fills present, no recognized quote/base
        # fee). So a zero cumulative reading falls THROUGH to the percent estimate; a legitimately
        # zero-fee deployment sets fee_rate=0 and the estimate is 0 anyway. Live NonKYC is
        # unaffected -- recognized_fee>0 there sets fee_in_quote above and these fallbacks are
        # skipped.
        if fee_in_quote is None and order is not None:
            method = getattr(order, "cumulative_fee_paid", None)
            if callable(method):
                try:
                    paid = method(quote_asset)
                except Exception:
                    paid = None
                paid_quote = self._d(paid, "0") if paid is not None else None
                if paid_quote is not None and paid_quote > Decimal("0"):
                    fee_in_quote = paid_quote

        if fee_in_quote is None:
            for attr in ("cumulative_fee_in_quote", "cum_fees_quote"):
                val = self._safe_order_decimal(order, attr)
                if val is not None and val > Decimal("0"):
                    fee_in_quote = val
                    break

        if fee_in_quote is None and info.get("cum_fees_quote") is not None:
            cust_fee = self._d(info.get("cum_fees_quote"), "0")
            if cust_fee > Decimal("0"):
                fee_in_quote = cust_fee

        if fee_in_quote is None:
            # Fallback: no fills carried a recognized fee and no cumulative source reported a
            # positive fee; derive from the configured rate so a silent 0 never slowly overstates
            # the fund.
            fee_in_quote = max(Decimal("0"), exec_quote * Decimal(self.config.fee_rate))

        return fee_in_quote, alt_fees

    def _sample_order_execution(self, executor: ExecutorInfo, quote_asset: str, base_asset: str,
                                is_final: bool = False):
        """Sample one of OUR orders' CUMULATIVE executed figures, source-robust.

        Returns (exec_base, exec_quote, exec_fees_quote, alt_fees). These are cumulative
        totals (not increments); the booking loop diffs them against the persisted progress.

        is_final: the executor has ended and its own totals are final. They cover every order that
        it has had, while the connector may still track the last of them, so they come first.
        """
        info = getattr(executor, "custom_info", {}) or {}
        order = None
        if not is_final or info.get("filled_amount_base") is None:
            order = self._get_executor_in_flight_order(executor)
        order_price = self._d(getattr(executor.config, "price", "0") or "0")

        # exec_base: in-flight executed_amount_base -> custom_info.filled_amount_base
        #            -> derive from custom_info.filled_amount_quote / price -> 0
        exec_base = self._safe_order_decimal(order, "executed_amount_base")
        if exec_base is None and info.get("filled_amount_base") is not None:
            exec_base = self._d(info.get("filled_amount_base"), "0")
        if exec_base is None and info.get("filled_amount_quote") is not None and order_price > Decimal("0"):
            exec_base = self._d(info.get("filled_amount_quote"), "0") / order_price
        if exec_base is None:
            exec_base = Decimal("0")
        exec_base = max(Decimal("0"), exec_base)

        # exec_quote: in-flight executed_amount_quote -> custom_info.filled_amount_quote
        #             -> exec_base * order_price (exact for resting maker fills)
        exec_quote = self._safe_order_decimal(order, "executed_amount_quote")
        if exec_quote is None and info.get("filled_amount_quote") is not None:
            exec_quote = self._d(info.get("filled_amount_quote"), "0")
        if exec_quote is None:
            exec_quote = exec_base * order_price
        exec_quote = max(Decimal("0"), exec_quote)

        exec_fees, alt_fees = self._order_fee_breakdown(
            order, info, quote_asset, base_asset, exec_quote, order_price
        )
        return exec_base, exec_quote, exec_fees, alt_fees

    # (amount state key, creation-timestamp state key) per asset -- quote first, base second.
    REANCHOR_OFFSET_KEYS = (
        ("reanchor_offset_quote", "reanchor_offset_quote_ts"),
        ("reanchor_offset_base", "reanchor_offset_base_ts"),
    )

    def _load_reanchor_offsets(self, now: float) -> Tuple[Decimal, Decimal, bool]:
        """hbpurse P1 (F5): current re-anchor offset credits, honoring PER-ASSET expiry.

        Each credit ages from its OWN creation timestamp (CDX-R01): a later re-anchor on
        the other asset -- or a later cut merged into this asset's surviving credit -- must
        never rejuvenate an old credit's expiry clock.

        Returns (offset_quote, offset_base, cleared) where cleared=True means a non-zero
        stored credit was expired (older than reanchor_offset_expiry_seconds) or unreadable
        and now reads as zero -- the caller persists the cleared zeros on its next save.
        Zero is the fail-closed direction: an offset only ever REDUCES a debit, so dropping
        a doubtful credit means the debit applies in full and equity is never fabricated.
        """
        expiry = Decimal(self.config.reanchor_offset_expiry_seconds)
        now_d = None  # converted lazily: with no live credit the clock is never read
        loaded = []
        cleared = False
        for amount_key, ts_key in self.REANCHOR_OFFSET_KEYS:
            try:
                amount = max(Decimal("0"), _safe_decimal(
                    self._state.get(amount_key), amount_key, default="0"))
            except ValueError:
                loaded.append(Decimal("0"))
                cleared = True
                continue
            if amount <= Decimal("0"):
                loaded.append(Decimal("0"))
                continue
            try:
                offset_ts = _safe_decimal(self._state.get(ts_key), ts_key)
            except ValueError:
                # Unknown age -> treat as stale rather than immortal.
                loaded.append(Decimal("0"))
                cleared = True
                continue
            if now_d is None:
                now_d = Decimal(str(now))
            age = now_d - offset_ts
            # CDX-R03 defense-in-depth: a credit stamped in the FUTURE (age negative beyond the skew
            # window) can never be a real creation time -- treat it as stale rather than immortal (a
            # negative age would otherwise defeat the `age >= expiry` expiry test and let the credit
            # absorb genuine future debits). Load validation already quarantines such a ts; this is
            # the belt-and-suspenders at the consumption site.
            if age >= expiry or age < -self.STATE_MAX_FUTURE_SKEW_SECONDS:
                loaded.append(Decimal("0"))
                cleared = True
                continue
            loaded.append(amount)
        return loaded[0], loaded[1], cleared

    def _build_reanchor_mutations(self, *, now: float, old_owned_quote: Decimal, old_owned_base: Decimal,
                                  new_owned_quote: Decimal, new_owned_base: Decimal,
                                  overclaim_quote: Decimal, wallet_quote_total: Decimal,
                                  wallet_base_total: Decimal) -> Dict[str, Any]:
        """hbpurse P1 (CLA-M02 + F5), P2 (CDX-M01): compute the re-anchor visibility + offset-credit
        state deltas as a MUTATION SET, reading self._state read-only (never writing it). The caller
        merges owned_* and commits everything in ONE candidate via _commit_state -- so a failed save
        leaves ALL of this metadata, and owned_*, at their prior values (no partial re-anchor).

        CLA-M02: the total-wallet trigger inherently nets external flows (a deposit plus an equal
        withdrawal is invisible to it), so every cut is appended to the OPTIONAL state list
        `reanchor_events` (newest REANCHOR_EVENTS_MAX kept) with wallet totals, plus uncapped
        cumulative cut counters -- the netting is at least VISIBLE until declared-flow accounting
        lands (P5; P4 journals from this same site).

        F5: the per-asset cut amounts become offset credits. The booking loop consumes them BEFORE
        debiting owned_* again, so a fill the wallet already reflected (and this re-anchor already
        deducted) cannot double-debit when it books late.
        """
        cut_quote = max(Decimal("0"), old_owned_quote - new_owned_quote)
        cut_base = max(Decimal("0"), old_owned_base - new_owned_base)
        mutations: Dict[str, Any] = {}

        events_raw = self._state.get("reanchor_events")
        events = list(events_raw) if isinstance(events_raw, list) else []
        events.append({
            "ts": float(now),
            "old_owned_quote": str(old_owned_quote),
            "old_owned_base": str(old_owned_base),
            "new_owned_quote": str(new_owned_quote),
            "new_owned_base": str(new_owned_base),
            "overclaim_quote": str(overclaim_quote),
            "wallet_quote_total": str(wallet_quote_total),
            "wallet_base_total": str(wallet_base_total),
        })
        mutations["reanchor_events"] = events[-self.REANCHOR_EVENTS_MAX:]

        for key, cut in (("reanchor_cut_quote_cum", cut_quote), ("reanchor_cut_base_cum", cut_base)):
            try:
                prior = max(Decimal("0"), _safe_decimal(self._state.get(key), key, default="0"))
            except ValueError:
                # A corrupt diagnostic counter must not abort the re-anchor itself (the
                # safety action); restart the cumulative from this cut and say so.
                self.logger().warning(
                    f"{self.config.id}: resetting unreadable {key}={self._state.get(key)!r} to 0"
                )
                prior = Decimal("0")
            mutations[key] = str(prior + cut)

        prior_offset_quote, prior_offset_base, _cleared = self._load_reanchor_offsets(now)
        for cut, prior, (amount_key, ts_key) in (
                (cut_quote, prior_offset_quote, self.REANCHOR_OFFSET_KEYS[0]),
                (cut_base, prior_offset_base, self.REANCHOR_OFFSET_KEYS[1])):
            mutations[amount_key] = str(prior + cut)
            if prior > Decimal("0"):
                # CDX-R01: a cut merged into a surviving credit keeps the credit's ORIGINAL
                # timestamp (fail closed: the merged-in portion may expire early, but a later
                # re-anchor can never rejuvenate a stale credit); the other asset's clock is
                # per-asset state and is not touched at all.
                continue
            if cut > Decimal("0"):
                mutations[ts_key] = float(now)
        return mutations

    def _orders_left_open(self, progress: Any) -> List[Dict[str, Any]]:
        """The orders that the stop of the bot could not resolve, each with what `progress` (see
        booked_fill_progress) has of its executor. An order that an earlier stop has left open is still
        one of them until something shows how it has ended. `progress` has its executor only if the order
        has filled since."""
        progress = progress if isinstance(progress, dict) else {}
        orders = list(self.unresolved_orders)
        orders.extend(self._with_new_fills(entry) for entry in self._earlier_orders.values()
                      if self._can_still_be_open(entry["order_id"]))
        left_open = []
        for order in orders:
            booked = progress.get(order["executor_id"]) or {}
            left_open.append({**order, **{f"booked_{key}": str(booked.get(key, order.get(f"booked_{key}", "0")))
                                          for key in ("base", "quote", "fees")}})
        return left_open

    def _can_still_be_open(self, order_id: str) -> bool:
        """Whether nobody has resolved an order from before this run. The connector takes over the open and
        the lost ones when it starts, and lets go of an order when it has ended. If the connector cannot say
        which orders it follows, or never had this one, only the database can show that it has ended. If its trades
        cannot be read there, the state has to go on naming it, because nothing else says that they are not booked."""
        if self._order_tracker is None or order_id in self._order_tracker.all_updatable_orders:
            return True
        return order_id not in self._earlier_in_flight_orders and (
            not self._has_recorded_end(order_id) or order_id in self._unread_orders)

    def _has_recorded_end(self, order_id: str) -> bool:
        """Whether the database says how the order has ended. If it cannot be read, nobody knows that."""
        if order_id in self._recorded_ends:
            return True
        from hummingbot.connector.markets_recorder import MarketsRecorder

        try:
            end = MarketsRecorder._shared_instance.get_recorded_end(order_id)
        except Exception:  # there is no recorder, or its database does not answer
            self.logger().debug(f"{self.config.id}: the end of order {order_id} cannot be looked up", exc_info=True)
            return False
        if end is None:
            return False
        self._recorded_ends.add(order_id)
        if order_id in self._unread_orders:
            self.logger().error(
                f"{self.config.id}: order {order_id} could still be open when an earlier run of the bot ended. The "
                f"connector does not know it, and by the database it has ended ({end}), but the trades that the "
                f"database has of it cannot be read ({self._unread_orders[order_id]}). They are not booked, and the "
                f"state goes on naming the order.")
            return True
        self.logger().warning(
            f"{self.config.id}: order {order_id} could still be open when an earlier run of the bot ended. The "
            f"connector does not know it, and by the database it has ended ({end}), so it is not named any more. The "
            f"ledger gets the trades that the database has of it."
        )
        return True

    def _executors_of_earlier_orders(self, progress: Dict[str, Dict[str, str]]) -> List[SimpleNamespace]:
        """The orders of an earlier run that have filled since it ended, each in the form of the executor
        that it had then. Like those of an executor its amounts are cumulative: they start with what was
        booked by the end of that run, and `progress` gets that too. A fee that cannot be converted gets the
        estimate of the ladder for that fill, but not less than the known part of it."""
        self._find_earlier_orders()
        executors = []
        for entry in self._earlier_orders.values():
            fills = self._new_fills(entry)
            if not fills:
                continue
            executor_id, order_id = entry["executor_id"], entry["order_id"]
            order = self._order_of(entry)
            price = self._safe_order_decimal(order, "price") or Decimal("0")
            base = quote = fees = Decimal("0")
            is_fee_available = True
            # What the fills that are not booked yet take from the ledger, by asset, each with its time.
            debits: Dict[str, List[Tuple[float, Decimal]]] = {"quote": [], "base": []}
            for trade_id, fill in fills.items():
                fee, is_whole_fee = self.fee_of_earlier_fill(order, fill, to_quote=True)
                if not is_whole_fee:
                    fee = max(fee, fill.fill_quote_amount * Decimal(self.config.fee_rate))
                    is_fee_available = False
                base += fill.fill_base_amount
                quote += fill.fill_quote_amount
                fees += fee
                if (order_id, trade_id) not in self._booked_earlier_trades:
                    debits["quote"].append((fill.fill_timestamp, fill.fill_quote_amount + fee))
                    debits["base"].append((fill.fill_timestamp, fill.fill_base_amount))
            if not is_fee_available:
                self._unavailable_fees.append(executor_id)
            progress.setdefault(executor_id, {key: entry[f"booked_{key}"] for key in ("base", "quote", "fees")})
            executors.append(SimpleNamespace(
                id=executor_id,
                config=SimpleNamespace(
                    level_id=order.level_id or entry["order_id"], side=order.trade_type, price=price),
                custom_info={
                    "filled_amount_base": self._d(entry["booked_base"]) + base,
                    "filled_amount_quote": self._d(entry["booked_quote"]) + quote,
                    "cum_fees_quote": self._d(entry["booked_fees"]) + fees,
                },
                debits=debits,
                trades=[(order_id, trade_id) for trade_id in fills],
            ))
        return executors

    def _already_cut(self, asset: str, debits: List[Tuple[float, Decimal]],
                     cuts: _ReanchorCuts) -> Tuple[Decimal, Decimal]:
        """What the re-anchors have already taken off the ledger of these debits, and how much of that the offset
        still has. An offset expires, because a fill is booked a moment after it. An order of an earlier run is
        booked only at the stop, so here it counts which re-anchor came after which fill."""
        offset_since = float(self._state.get(f"reanchor_offset_{asset}_ts") or 0)
        taken = [part for fill_ts, debit in sorted(debits) for part in cuts.take(asset, debit, since=fill_ts).items()]
        return (sum((amount for _, amount in taken), Decimal("0")),
                sum((amount for ts, amount in taken if ts >= offset_since), Decimal("0")))

    def has_booked(self, executor_info: ExecutorInfo) -> bool:
        """A ladder that was stopped while the bot runs on books nothing until it is started again or the
        bot stops. Until then the strategy has to keep an executor that has filled something since.

        If the whole fee of an executor is not available, only the final booking completes it (see
        _book_fills_from_orders). The executor can be gone by then, so what that needs is kept here."""
        if getattr(executor_info.config, "level_id", None) is None:
            return True  # not ours, so it is never booked
        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        filled = self._sample_order_execution(executor_info, quote_asset, base_asset)
        booked = (self._state.get("booked_fill_progress") or {}).get(executor_info.id) or {}
        if not all(amount <= self._d(booked.get(key), "0") for key, amount in zip(("base", "quote", "fees"), filled)):
            return False
        if filled[0] > Decimal("0") and executor_info.custom_info.get("cum_fees_quote", "0") is None:
            self._archived_executors[executor_info.id] = SimpleNamespace(
                id=executor_info.id,
                config=SimpleNamespace(
                    level_id=executor_info.config.level_id, side=executor_info.config.side,
                    price=executor_info.config.price),
                custom_info={
                    "filled_amount_base": filled[0],
                    "filled_amount_quote": filled[1],
                    "cum_fees_quote": max(self._d(booked.get("fees"), "0"), self._d(executor_info.cum_fees_quote, "0")),
                },
                booked=dict(booked),
            )
        return True

    def _write_purse_at_last(self) -> Optional[str]:
        """The last chance of this run to write what the purse journal lacks. Returns why it still
        lacks something, or None if it is complete."""
        # An entry that the journal has refused is lost, and a clean pass of _ensure_purse forgets it.
        refused = self._purse_degraded_reason in ("purse_append_failed", "purse_rollup_failed")

        def is_incomplete() -> bool:
            return bool(self._purse_pending_records) or self._purse_pending_rollup is not None or (
                self._purse is not None and self._purse.loaded and self._purse.dirty)

        reason = self._purse_degraded_reason
        # A new journal, or a new epoch in it, needs a price. One that the state knows of is only read.
        can_adopt = self._purse_last_ref_price > Decimal("0") or self._state.get("purse_initialized") is True
        if is_incomplete() and can_adopt:
            self._ensure_purse(self._purse_last_ref_price)
            reason = self._purse_degraded_reason or reason
        if refused or is_incomplete():
            return f"the purse journal lacks what was booked last ({reason or 'it is not available'})"
        return None

    def _book_fills_from_orders(self, is_final: bool = False):
        """v13 Part A: robust per-order incremental fill booking.

        Book each of OUR OWN orders' CUMULATIVE executed amounts (sampled every cycle) into
        owned_quote / owned_base. Partial fills accrue correctly; external transfers (a deposit
        or withdrawal is not an order) are ignored by construction; only orders carrying a
        level_id are booked, so a shared account's other activity is irrelevant.

        Per-order cumulative progress is persisted in state under "booked_fill_progress" (a new
        OPTIONAL key -- no schema bump). Monotonic guards mean a momentary 0/missing read never
        un-books. A closing executor gets a final sampling pass before its progress entry is
        pruned (so the map never grows unbounded).

        is_final: the bot is being stopped and every executor has ended. The orders that could not
        be resolved are then kept in the same commit under "unresolved_orders" (OPTIONAL as well),
        in place of those of the stop before that are resolved now. What such an order of the stop
        before has filled since is booked too. The executors for whose fee the ledger has an estimate
        are kept under "unavailable_fees" (OPTIONAL), each with the fee that was booked. That includes
        those that the strategy has archived while the bot ran.
        """
        if not self._state.get("initialized"):
            return
        if is_final:
            self._unavailable_fees = []

        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        owned_quote = self._d(self._state.get("owned_quote"), "0")
        owned_base = self._d(self._state.get("owned_base"), "0")
        progress_raw = self._state.get("booked_fill_progress")
        progress: Dict[str, Dict[str, str]] = dict(progress_raw) if isinstance(progress_raw, dict) else {}

        # hbpurse P5 (F15/CLA-M04): the FIRST booking pass of the session snapshots the
        # booked_fill_progress ids loaded from disk -- a prior session's executors. On resume
        # executors_info does not re-attach them, so they get pruned below before any final
        # sampling. These cumulative amounts have already been committed to owned_*; their
        # retirement alone is not evidence of lost money or of a successful final sampling.
        if self._loaded_progress_ids is None:
            self._loaded_progress_ids = set(progress.keys())

        # hbpurse P1 (F5): re-anchor offset credits. A re-anchor may already have deducted
        # the money a late-booking fill is about to debit (the wallet reflected the fill
        # before booking observed it); the matching offset absorbs that debit exactly once.
        # Only DEBITS are offset (BUY's owned_quote debit, SELL's owned_base debit) --
        # credits always book in full. Expired/unreadable credits read as zero (fail
        # closed) and the cleared zeros persist on this cycle's save.
        now_ts = self.market_data_provider.time()
        offset_quote, offset_base, offset_dirty = self._load_reanchor_offsets(now_ts)
        if offset_dirty:
            self._emit_structured(
                "range_ladder_reanchor_offset_expired",
                offset_quote=str(self._state.get("reanchor_offset_quote")),
                offset_base=str(self._state.get("reanchor_offset_base")),
                offset_quote_ts=str(self._state.get("reanchor_offset_quote_ts")),
                offset_base_ts=str(self._state.get("reanchor_offset_base_ts")),
                expiry_seconds=self.config.reanchor_offset_expiry_seconds,
            )

        # Reset the per-cycle booked-fill side flags (drive the recycle windows).
        self._booked_buy_fill_this_cycle = False
        self._booked_sell_fill_this_cycle = False

        # One cycle after a re-seed, re-baseline open orders to their current cumulative WITHOUT
        # booking, so already-realized fills (already reflected in the re-seeded wallet) are not
        # retroactively re-booked. Subsequent cycles book normally from that baseline.
        reseed_priming = self._reseed_just_applied
        # hbpurse P2 (CDX-M01): _reseed_just_applied is cleared ONLY alongside a SUCCESSFUL commit
        # below -- if the priming save fails, we re-prime next cycle instead of double-booking the
        # already-realized fills the re-seed's wallet already reflects.

        changed = False
        current_ids = set()
        # hbpurse P5 (CDX-R02): ids that booked a NON-ZERO delta this cycle -- captured into
        # _uncommitted_fill_actuals if this cycle's commit fails, so a later vanish surfaces as drift.
        cycle_booked_ids: Set[str] = set()

        # hbpurse P4: per-cycle signed fill deltas for the purse journal's per-epoch
        # fills_rollup -- "the same signed deltas" the booking derives: BUY base +d_base /
        # quote -(d_quote + d_fees); SELL base -d_base / quote +(d_quote - d_fees). These are
        # the fills' ECONOMIC flows (received-spent, fees netted), deliberately PRE-offset:
        # an offset credit only marks that a re-anchor already debited owned_* for this fill,
        # and that cut is journaled by its own reanchor record -- folding the offset in here
        # would erase the fill's real spend from the realized-flow history.
        purse_base_delta = Decimal("0")
        purse_quote_delta = Decimal("0")
        purse_fees_delta = Decimal("0")
        purse_fills = 0

        cuts = _ReanchorCuts(self._state.get("reanchor_events"), self._used_cuts)
        earlier_executors = self._executors_of_earlier_orders(progress) if is_final else []
        earlier_debits = {executor.id: executor.debits for executor in earlier_executors}
        archived_executors = []
        if is_final:
            reported_ids = {executor.id for executor in self.executors_info}
            archived_executors = [
                executor for eid, executor in self._archived_executors.items() if eid not in reported_ids]
            for executor in archived_executors:
                progress.setdefault(executor.id, executor.booked)
                self._unavailable_fees.append(executor.id)

        for executor in [*self.executors_info, *archived_executors, *earlier_executors]:
            level_id = getattr(executor.config, "level_id", None)
            if level_id is None:
                continue  # not ours
            eid = executor.id
            current_ids.add(eid)
            # hbpurse P5: an id seen live this session is NOT a carried orphan -- a routine
            # prune of it later (its executor completed after a final capture pass) stays silent.
            self._observed_progress_ids.add(eid)
            side = getattr(executor.config, "side", None)

            exec_base, exec_quote, exec_fees, alt_fees = self._sample_order_execution(
                executor, quote_asset, base_asset, is_final
            )
            if is_final and exec_base > Decimal("0") and executor.custom_info.get("cum_fees_quote", "0") is None:
                # The executor cannot convert a part of its fee. The sample has an estimate then, which
                # must not be less than the part that is known, and final_booking says what it is.
                exec_fees = max(exec_fees, self._d(executor.cum_fees_quote, "0"))
                self._unavailable_fees.append(eid)

            entry = progress.get(eid) or {}
            booked_base = self._d(entry.get("base"), "0")
            booked_quote = self._d(entry.get("quote"), "0")
            booked_fees = self._d(entry.get("fees"), "0")

            # Monotonic: never let a momentary low/missing read un-book a prior sample.
            exec_base = max(exec_base, booked_base)
            exec_quote = max(exec_quote, booked_quote)
            exec_fees = max(exec_fees, booked_fees)

            if reseed_priming:
                # Establish the post-reseed baseline; book nothing this cycle.
                progress[eid] = {"base": str(exec_base), "quote": str(exec_quote), "fees": str(exec_fees)}
                continue

            d_base = max(Decimal("0"), exec_base - booked_base)
            d_quote = max(Decimal("0"), exec_quote - booked_quote)
            d_fees = max(Decimal("0"), exec_fees - booked_fees)

            if d_base <= Decimal("0") and d_quote <= Decimal("0") and d_fees <= Decimal("0"):
                continue  # nothing new for this order
            # hbpurse P3 (F6): a fee-only delta (d_fees>0, d_base==d_quote==0) reaches here and
            # BOOKS the fee debit below instead of early-continuing -- a late-reported fee on an
            # already-booked fill must still reduce the fund.

            offset_quote_consumed = Decimal("0")
            offset_base_consumed = Decimal("0")
            if side == TradeType.BUY:
                quote_debit = d_quote + d_fees
                if eid in earlier_debits:
                    already_cut, from_offset = self._already_cut("quote", earlier_debits[eid]["quote"], cuts)
                    offset_quote_consumed = min(quote_debit, already_cut)
                    offset_quote = max(Decimal("0"), offset_quote - from_offset)
                    quote_debit -= offset_quote_consumed
                else:
                    offset_quote_consumed = min(quote_debit, offset_quote)
                    if offset_quote_consumed > Decimal("0"):
                        offset_quote -= offset_quote_consumed
                        quote_debit -= offset_quote_consumed
                        offset_dirty = True
                        cuts.take("quote", offset_quote_consumed, newest_first=True)
                owned_base += d_base
                owned_quote -= quote_debit
                self._booked_buy_fill_this_cycle = True
                purse_base_delta += d_base
                purse_quote_delta -= d_quote + d_fees
                purse_fees_delta += d_fees
                purse_fills += 1
            elif side == TradeType.SELL:
                base_debit = d_base
                if eid in earlier_debits:
                    already_cut, from_offset = self._already_cut("base", earlier_debits[eid]["base"], cuts)
                    offset_base_consumed = min(base_debit, already_cut)
                    offset_base = max(Decimal("0"), offset_base - from_offset)
                    base_debit -= offset_base_consumed
                else:
                    offset_base_consumed = min(base_debit, offset_base)
                    if offset_base_consumed > Decimal("0"):
                        offset_base -= offset_base_consumed
                        base_debit -= offset_base_consumed
                        offset_dirty = True
                        cuts.take("base", offset_base_consumed, newest_first=True)
                owned_base -= base_debit
                owned_quote += (d_quote - d_fees)
                self._booked_sell_fill_this_cycle = True
                purse_base_delta -= d_base
                purse_quote_delta += d_quote - d_fees
                purse_fees_delta += d_fees
                purse_fills += 1
            else:
                continue  # unknown side -- do not book

            # hbpurse P3 (F20): surface a non-dust clamp truncation in LEGACY budgeting
            # (ledger_funded_budgets=False), where owned_* is NOT the budget source, so a
            # max(0, ...) here can silently swallow a reserve/deposit spend that drove owned_*
            # negative (deposit-as-profit). Behavior is UNCHANGED (still clamp to zero); only a
            # diagnostic event is added, and only in legacy mode -- the live default
            # ledger_funded_budgets=True never emits it. Dust threshold is min_order_quote (a
            # truncation below the minimum tradeable notional is accounting noise, not absorption).
            pre_clamp_quote = owned_quote
            pre_clamp_base = owned_base
            owned_quote = max(Decimal("0"), owned_quote)
            owned_base = max(Decimal("0"), owned_base)
            if not self.config.ledger_funded_budgets:
                dust_quote = max(Decimal("0"), self.config.min_order_quote)
                exec_price = self._d(getattr(executor.config, "price", "0") or "0")
                truncated_quote = (owned_quote - pre_clamp_quote) if pre_clamp_quote < Decimal("0") else Decimal("0")
                truncated_base = (owned_base - pre_clamp_base) if pre_clamp_base < Decimal("0") else Decimal("0")
                truncated_base_value = truncated_base * exec_price if exec_price > Decimal("0") else Decimal("0")
                if truncated_quote > dust_quote or truncated_base_value > dust_quote:
                    self._emit_structured(
                        "range_ladder_legacy_clamp_truncation",
                        executor_id=eid,
                        side=(side.name if side is not None else ""),
                        pre_clamp_owned_quote=str(pre_clamp_quote),
                        pre_clamp_owned_base=str(pre_clamp_base),
                        truncated_quote=str(truncated_quote),
                        truncated_base=str(truncated_base),
                        truncated_base_value_quote=str(truncated_base_value),
                        reference_price=str(exec_price),
                        min_order_quote=str(dust_quote),
                    )
            progress[eid] = {"base": str(exec_base), "quote": str(exec_quote), "fees": str(exec_fees)}
            changed = True
            cycle_booked_ids.add(eid)

            self._emit_structured(
                "range_ladder_fill_booked",
                executor_id=eid,
                level_id=level_id,
                side=(side.name if side is not None else ""),
                d_base=str(d_base),
                d_quote=str(d_quote),
                d_fees=str(d_fees),
                owned_quote=str(owned_quote),
                owned_base=str(owned_base),
                offset_quote_consumed=str(offset_quote_consumed),
                offset_base_consumed=str(offset_base_consumed),
                alt_fees={k: str(v) for k, v in alt_fees.items()},
            )

        # Prune progress entries for executors that have left executors_info (after the final
        # capture pass above), so the map does not grow without bound.
        pruned_ids = [eid for eid in progress if eid not in current_ids]
        # hbpurse P5 (F15/CLA-M04): split the prune into ROUTINE (an executor observed live this
        # session that completed after its final capture -- silent, as today) and CARRIED (an
        # entry loaded from disk that this session NEVER saw in executors_info). Capture the
        # already-booked cumulative values BEFORE deletion for an informational event AFTER the
        # state commit. A missing final sample is unknown, not the entire booked cumulative.
        carried_pruned = {
            eid: dict(progress[eid])
            for eid in pruned_ids
            if self._loaded_progress_ids is not None
            and eid in self._loaded_progress_ids
            and eid not in self._observed_progress_ids
        }
        # hbpurse P5 (CDX-R02): a within-session executor whose booking commit FAILED and that has
        # now LEFT executors_info -- its delta (last-known actual minus the last durable progress)
        # never booked and cannot be recomputed. Compute the lost delta BEFORE the prune deletes
        # the durable baseline; journal it as drift after the commit succeeds. Detected off the
        # _uncommitted_fill_actuals tracker, so it also covers a never-committed first fill (no
        # progress entry at all -> pruned_ids would miss it).
        uncommitted_lost: Dict[str, Dict[str, Decimal]] = {}
        for eid, actual in self._uncommitted_fill_actuals.items():
            if eid in current_ids:
                continue  # still live -> the recompute-based retry will re-book it
            baseline = progress.get(eid, {})
            lost_base = self._d(actual.get("base"), "0") - self._d(baseline.get("base"), "0")
            lost_quote = self._d(actual.get("quote"), "0") - self._d(baseline.get("quote"), "0")
            lost_fees = self._d(actual.get("fees"), "0") - self._d(baseline.get("fees"), "0")
            # CDX-R06: a fee-only lost delta (base/quote flat, fees > 0) is still an unbooked
            # QUOTE debit -- retain it so it is surfaced as drift, not silently dropped when the
            # tracker is cleared on the recovery commit.
            if lost_base > Decimal("0") or lost_quote > Decimal("0") or lost_fees > Decimal("0"):
                uncommitted_lost[eid] = {
                    "base": max(Decimal("0"), lost_base),
                    "quote": max(Decimal("0"), lost_quote),
                    "fees": max(Decimal("0"), lost_fees),
                }
        for eid in pruned_ids:
            del progress[eid]

        left_open = self._orders_left_open(progress) if is_final else []
        is_left_open_new = is_final and left_open != (self._state.get("unresolved_orders") or [])
        # The ledger keeps the estimate for good, so the executors of the stops before stay in there.
        old_fees = self._state.get("unavailable_fees")
        unavailable_fees = dict(old_fees) if isinstance(old_fees, dict) else {}
        if is_final:
            unavailable_fees.update({eid: None for eid in self._unavailable_fees})
            unavailable_fees = {eid: (progress.get(eid) or {}).get("fees", fees)
                                for eid, fees in unavailable_fees.items()}
        is_fee_new = is_final and unavailable_fees != (old_fees or {})
        # Nothing comes after the final pass, so it also tries a commit again that has failed before.
        is_last_try = is_final and self._accounting_degraded

        if (changed or pruned_ids or reseed_priming or offset_dirty or uncommitted_lost
                or is_left_open_new or is_fee_new or is_last_try or self._has_unsaved_entries):
            # Keep the legacy cumulative marker unchanged for retirement of durable progress.
            # Only an observed, uncommitted delta establishes a quantifiable loss. Persist that
            # addition in the same commit as the prune so it survives restart exactly once.
            uncommitted_drift = self._uncommitted_fill_drift_quote(uncommitted_lost) \
                if uncommitted_lost else Decimal("0")
            new_carried_cum = (self._d(self._state.get("carried_prune_drift_quote_cum"), "0")
                               + uncommitted_drift)
            # hbpurse P2 (CDX-M01): commit the booked ledger to disk BEFORE advancing the
            # in-memory owned_*/progress/offsets. `owned_quote`, `owned_base` and `progress` are
            # LOCALS up to here -- self._state still holds the PRIOR values -- so a failed save
            # leaves the ledger untouched and the next cycle recomputes the SAME deltas and
            # re-books this fill exactly once.
            booking_mutations = {
                "owned_quote": str(owned_quote),
                "owned_base": str(owned_base),
                "booked_fill_progress": progress,
                "reanchor_offset_quote": str(offset_quote),
                "reanchor_offset_base": str(offset_base),
            }
            if uncommitted_lost:
                booking_mutations["carried_prune_drift_quote_cum"] = str(new_carried_cum)
            if is_left_open_new:
                booking_mutations["unresolved_orders"] = left_open
            if is_fee_new:
                booking_mutations["unavailable_fees"] = unavailable_fees
            committed = self._commit_state(booking_mutations, reason="fill_booking")
            if not committed:
                # Degraded: owned_*/progress/offsets and _reseed_just_applied stay at their prior
                # values, and we do NOT arm the settle-grace on an unpersisted book. Also roll back
                # the per-cycle booked-fill flags so the refresh machine cannot cancel/rebuild
                # EXISTING orders on a fill that did not durably book (existing orders untouched
                # while degraded). Retry next cycle.
                self._booked_buy_fill_this_cycle = False
                self._booked_sell_fill_this_cycle = False
                # hbpurse P5 (CDX-R02): remember this cycle's ACTUAL cumulatives for the ids that
                # booked, so if one of them vanishes before a successful retry its lost delta is
                # still quantifiable and surfaced as drift.
                for eid in cycle_booked_ids:
                    self._uncommitted_fill_actuals[eid] = dict(progress[eid])
                return
            # The baseline (priming) or the booked deltas are now durable.
            self._has_unsaved_entries = False
            self._used_cuts = cuts.used
            self._booked_earlier_trades.update(trade for executor in earlier_executors for trade in executor.trades)
            if reseed_priming:
                self._reseed_just_applied = False
            # hbpurse P5 (CDX-R07): the drift running total is now durable in state -> mirror it
            # in the live counter (kept in sync with the persisted value; seeded from state on load).
            if uncommitted_lost:
                self._carried_prune_drift_quote_cum = new_carried_cum
            # The carried entries are now durably retired. Report their known booked amounts
            # without inventing a loss, resizing ownership, or adding a financial journal record.
            if carried_pruned:
                self._report_carried_progress_retired(carried_pruned)
            # hbpurse P5 (CDX-R02): surface any within-session vanished-before-commit lost deltas.
            if uncommitted_lost:
                self._journal_uncommitted_fill_drift(uncommitted_lost)
            # Every pending delta is now durable in state -> the uncommitted tracker is spent.
            self._uncommitted_fill_actuals.clear()
            if changed:
                # hbpurse P4 (contract save ordering): the STATE committed first; only now does
                # the purse journal take the same signed deltas into the current epoch's
                # fills_rollup. A purse failure here retains the delta in memory (degraded,
                # retried every cycle); a crash in that window is surfaced later by checkpoint
                # reconciliation as drift -- never re-derived, never fabricated (the progress
                # baseline advanced with the state, so the deltas cannot be recomputed).
                self._purse_update_rollup(
                    d_base=purse_base_delta,
                    d_quote=purse_quote_delta,
                    d_fees=purse_fees_delta,
                    fills=purse_fills,
                )
                # v15: arm the fill-settle grace window — the wallet snapshot will lag this fill
                # by up to one balance poll, so over-claim checks defer until it re-syncs.
                self._last_fill_booked_ts = self.market_data_provider.time()
                self.logger().info(
                    f"{self.config.id}: ledger updated from fills. "
                    f"owned_quote={owned_quote} owned_base={owned_base}"
                )
                self._emit_structured(
                    "range_ladder_ledger_updated",
                    owned_quote=str(owned_quote),
                    owned_base=str(owned_base),
                    booked_orders=len(progress),
                )

    def _uncommitted_fill_drift_quote(self, uncommitted_lost: Dict[str, Dict[str, Decimal]]) -> Decimal:
        """Quote-valued magnitude of an uncommitted-fill loss. CDX-R06: the lost FEE is an unbooked
        quote debit, so it is folded into the quote side of the surfaced drift."""
        ref = self._purse_last_ref_price
        lost_base = sum((v["base"] for v in uncommitted_lost.values()), Decimal("0"))
        lost_quote = sum((v["quote"] for v in uncommitted_lost.values()), Decimal("0"))
        lost_fees = sum((v["fees"] for v in uncommitted_lost.values()), Decimal("0"))
        return (lost_quote + lost_fees) + lost_base * ref

    def _drift_record_wallet_totals(self) -> Tuple[Decimal, Decimal, bool]:
        """hbpurse P5 (CDX-R04): the drift reanchor record's wallet totals are CONTEXT (the derived
        drift comes from old_owned/new_owned, not these). A loss-surfacing record cannot be deferred
        (unlike a checkpoint), so read strictly and, on failure, fall back to zero but FLAG it so the
        zero is a loudly-noted read failure, never a silent fabrication."""
        try:
            wallet_quote, wallet_base = self._strict_wallet_totals()
            return wallet_quote, wallet_base, True
        except _WalletReadError:
            return Decimal("0"), Decimal("0"), False

    def _report_carried_progress_retired(self, carried_pruned: Dict[str, dict]) -> None:
        """Report retirement of durable booking baselines, not an accounting adjustment.

        The baseline proves what was booked, not the final exchange cumulative. Any delta after
        it is unknown without external reconciliation; neither zero loss nor a loss equal to the
        baseline can be inferred. Actual failed-commit deltas and wallet discrepancies retain
        their separate error/drift paths. Existing journal records and counters are untouched.
        """
        pruned_base = sum((self._d(entry.get("base"), "0") for entry in carried_pruned.values()),
                          Decimal("0"))
        pruned_quote = sum((self._d(entry.get("quote"), "0") for entry in carried_pruned.values()),
                           Decimal("0"))
        pruned_fees = sum((self._d(entry.get("fees"), "0") for entry in carried_pruned.values()),
                          Decimal("0"))
        self.logger().info(
            f"{self.config.id}: retired {len(carried_pruned)} prior-session booked progress "
            f"entry(ies) ({sorted(carried_pruned)}). Their cumulative amounts were already "
            "committed; final exchange deltas are unverified by this controller. "
            "No accounting adjustment was made."
        )
        self._emit_structured(
            "range_ladder_carried_progress_retired",
            pruned_ids=sorted(carried_pruned),
            booked_base=str(pruned_base),
            booked_quote=str(pruned_quote),
            booked_fees=str(pruned_fees),
            final_execution_verified=False,
            accounting_adjustment=False,
        )

    def _journal_uncommitted_fill_drift(self, uncommitted_lost: Dict[str, Dict[str, Decimal]]) -> None:
        """hbpurse P5 (CDX-R02): journal ONE drift reanchor record for within-session fill deltas
        that could not be booked -- an executor whose booking commit FAILED and that then left
        executors_info before a successful recompute-based retry. The lost delta (last-known
        actual minus the last durable progress) cannot be recomputed from the controller, so it is
        surfaced as drift (never silent). CDX-R06: a fee-only loss is folded into the quote side of
        old_owned so the unbooked fee debit is surfaced too. owned_* is NOT resized (safety rule 6)."""
        ref = self._purse_last_ref_price
        lost_base = sum((v["base"] for v in uncommitted_lost.values()), Decimal("0"))
        lost_quote = sum((v["quote"] for v in uncommitted_lost.values()), Decimal("0"))
        lost_fees = sum((v["fees"] for v in uncommitted_lost.values()), Decimal("0"))
        drift_quote = self._uncommitted_fill_drift_quote(uncommitted_lost)
        # CDX-R06: the unbooked fee is a quote debit -> fold it into old_owned_quote so the derived
        # drift (old_owned - new_owned, valued at ref) equals drift_quote and the fee is surfaced.
        old_owned_quote = lost_quote + lost_fees
        wallet_quote, wallet_base, wallet_read_ok = self._drift_record_wallet_totals()
        self.logger().warning(
            f"{self.config.id}: {len(uncommitted_lost)} fill delta(s) failed to commit and their "
            f"executor(s) left before retry ({sorted(uncommitted_lost)}); the unbooked delta "
            f"base={lost_base} quote={lost_quote} fees={lost_fees} cannot be recomputed. Surfacing "
            f"drift {drift_quote} at ref {ref} -- the trading ledger is unchanged."
        )
        self._emit_structured(
            "range_ladder_uncommitted_fill_drift",
            executor_ids=sorted(uncommitted_lost),
            lost_base=str(lost_base),
            lost_quote=str(lost_quote),
            lost_fees=str(lost_fees),
            drift_quote=str(drift_quote),
            reference_price=str(ref),
            wallet_read_ok=wallet_read_ok,
        )
        self._purse_append_record(
            "reanchor",
            {
                "old_owned_quote": str(old_owned_quote),
                "old_owned_base": str(lost_base),
                "new_owned_quote": "0",
                "new_owned_base": "0",
                "overclaim_quote": str(drift_quote),
                "classification": "drift",
                "wallet_quote_total": str(wallet_quote),
                "wallet_base_total": str(wallet_base),
            },
        )

    def on_stop(self):
        """hbpurse P5 (F15/CLA-M04): a FINAL booking + save pass on the controller stop path.

        The framework calls on_stop after the control loop terminates (RunnableBase.control_loop),
        so a fill that arrived after the last update_processed_data would otherwise never book.
        This pass books trailing fills from the last-known executors_info and flushes the purse --
        it ONLY books (state commit + purse rollup); it proposes NO executor actions (the loop is
        already gone). Fail-safe: it never raises out of the stop hook, so a booking/IO error can
        never wedge shutdown; an unbooked trailing fill is caught on resume by checkpoint drift.

        When the BOT stops, finish() calls this instead, once every executor has ended, with their
        final executors_info and the orders that could not be resolved."""
        try:
            super().on_stop()
        except Exception:
            self.logger().error(f"{self.config.id}: base on_stop failed", exc_info=True)
        self._book_at_the_stop()

    def book_late_fills(self, executors_info: List[ExecutorInfo],
                        unresolved_orders: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The booking of on_stop once more. The amounts of an executor are cumulative, so only what
        it has filled since is booked."""
        self.executors_info = executors_info
        self.unresolved_orders = unresolved_orders
        self._book_at_the_stop()
        return self.final_booking

    def _book_at_the_stop(self) -> None:
        """The booking and save pass of on_stop. If the bot is being stopped, final_booking says how it
        went: a state or a purse that could not be written is a failure, with the reason."""
        is_final = self.unresolved_orders is not None
        failures: List[str] = []
        try:
            if is_final and not self._state_loaded:
                load_failure = self._load_state_at_the_stop()
                if load_failure is not None:
                    failures.append(load_failure)
            if self._state.get("initialized"):
                self._book_and_save(is_final, failures)
                not_booked = self._orders_that_cannot_be_booked() if is_final else []
                if not_booked:
                    failures.append(f"it cannot be told how much of these orders is in the ledger, so what they have "
                                    f"filled is not booked: {', '.join(not_booked)}")
                    self.logger().error(f"{self.config.id}: {failures[-1]}")
                uneven = [order_id for order_id, entry in self._earlier_orders.items()
                          if entry.get("can_lack_trades") and order_id not in not_booked] if is_final else []
                if uneven:
                    failures.append(f"the ledger can lack trades of the orders that the executors of these orders had "
                                    f"before, because the sums do not come out even: {', '.join(uneven)}")
                    self.logger().error(f"{self.config.id}: {failures[-1]}")
        except Exception as e:
            self.logger().error(
                f"{self.config.id}: stop-path final booking pass failed", exc_info=True
            )
            failures.append(repr(e))
        if is_final:
            has_booked = self._booked_buy_fill_this_cycle or self._booked_sell_fill_this_cycle
            self.final_booking = {
                "result": "failed" if failures else "booked" if has_booked else "nothing_to_book",
                "reason": "; ".join(failures) or None,
                "unresolved_orders": self._orders_left_open(self._state.get("booked_fill_progress")),
            }
            if self.final_booking["unresolved_orders"]:
                self.logger().warning(
                    f"{self.config.id}: these orders can still be open, and the bot is being stopped. What they "
                    f"fill after that is not in the ledger before the bot has run and stopped again: "
                    f"{self.final_booking['unresolved_orders']!r}"
                )
            if self._unavailable_fees:
                self.final_booking["unavailable_fees"] = self._unavailable_fees
                self.logger().warning(
                    f"{self.config.id}: the whole fee of these executors is not available, because a part of it "
                    f"cannot be converted. The ledger has an estimate for it: {self._unavailable_fees!r}"
                )

    def _book_and_save(self, is_final: bool, failures: List[str]) -> None:
        """Book, and write the state and the purse. `failures` gets what could not be written."""
        self._emit_structured("range_ladder_stop_book_pass_started")
        self._book_fills_from_orders(is_final)
        if is_final and self._accounting_degraded:
            self._book_fills_from_orders(is_final)  # there is no next cycle that would try again
        if is_final and self._accounting_degraded:
            failures.append(f"the state could not be written ({self._last_state_error})")
        # hbpurse P5 (CDX-R05): a stop-path drift reanchor already gets its per-event checkpoint
        # inside _purse_append_record; drain any DEFERRED checkpoint intent (a strict wallet read
        # that failed mid-pass) before the final save so the stop observation is not dropped.
        if self._purse_checkpoint_due:
            self._append_wallet_checkpoint(self._purse_last_ref_price,
                                           self.market_data_provider.time())
        # Flush any purse content the booking produced but could not persist (the state
        # committed inside booking; the purse rollup may still be dirty). A degraded purse
        # retains the delta in memory for the next resume's drift reconciliation.
        if self._purse is not None and self._purse.loaded and self._purse.dirty \
                and not self._purse_degraded:
            self._purse_try_save()
        if is_final:
            purse_failure = self._write_purse_at_last()
            if purse_failure is not None:
                failures.append(purse_failure)
        self._emit_structured(
            "range_ladder_stop_book_pass_complete",
            owned_quote=str(self._d(self._state.get("owned_quote"), "0")),
            owned_base=str(self._d(self._state.get("owned_base"), "0")),
            purse_degraded=self._purse_degraded,
        )

    def _update_ledger_from_completed_executors(self):
        """Deprecated v12 name; thin alias for the v13 per-order booking. Kept so any external
        caller (and the existing integration tests) still resolve."""
        return self._book_fills_from_orders()

    def _evaluate_refresh_triggers(self, now: float):
        """Per-side cooldown + immediate cross-side refresh state machine (control-flow steps
        1-4). Called once per fully-processed cycle, AFTER _book_fills_from_orders has set the
        per-cycle booked-fill flags. Only sets the *_side_dirty intents; the cancel/recreate is
        applied later in stop_actions_proposal / create_actions_proposal.

        Contract:
          - Buy fill  -> dirty the SELL side (deploy the new base) + arm the BUY cooldown.
          - Sell fill -> dirty the BUY side (deploy the new quote) + arm the SELL cooldown.
          - buy_cooldown lapses (no buy fill for its duration) -> re-center the BUY side once.
          - sell_cooldown lapses -> re-center the SELL side once.
          - executor_refresh_time elapses -> global refresh of BOTH sides.
        A fill NEVER dirties its own side; a placement is not a fill (see _book_fills_from_orders),
        so this can never self-trigger a loop.
        """
        if not self.config.event_refresh_enabled:
            return

        triggers: List[str] = []

        # Step 4: initial placement -- both sides start dirty; seed the global timer so its
        # first fire is one full interval after session start (not immediately).
        if not self._refresh_timers_initialized:
            self._refresh_timers_initialized = True
            self._last_global_refresh_ts = now
            self._mark_side_dirty("buy", "initial_placement")
            self._mark_side_dirty("sell", "initial_placement")
            triggers.append("initial_placement")

        # Step 1: fills -> reset own cooldown (arm it) + dirty the OPPOSITE side immediately.
        if self._booked_buy_fill_this_cycle:
            self._last_buy_fill_ts = now
            self._buy_cooldown_armed = True
            self._mark_side_dirty("sell", "buy_fill")
            triggers.append("buy_fill->sell_refresh")
        if self._booked_sell_fill_this_cycle:
            self._last_sell_fill_ts = now
            self._sell_cooldown_armed = True
            self._mark_side_dirty("buy", "sell_fill")
            triggers.append("sell_fill->buy_refresh")

        # Step 2: cooldown lapse -> dirty the SAME side once, then disarm (re-arms on next fill).
        if self._buy_cooldown_armed and (now - self._last_buy_fill_ts) >= float(self.config.effective_buy_cooldown_time):
            self._buy_cooldown_armed = False
            self._mark_side_dirty("buy", "buy_cooldown_lapsed")
            triggers.append("buy_cooldown_lapsed")
        if self._sell_cooldown_armed and (now - self._last_sell_fill_ts) >= float(self.config.effective_sell_cooldown_time):
            self._sell_cooldown_armed = False
            self._mark_side_dirty("sell", "sell_cooldown_lapsed")
            triggers.append("sell_cooldown_lapsed")

        # Step 3: global periodic timer -> dirty BOTH sides.
        if (now - self._last_global_refresh_ts) >= float(self.config.executor_refresh_time):
            self._last_global_refresh_ts = now
            self._mark_side_dirty("buy", "global_timer")
            self._mark_side_dirty("sell", "global_timer")
            triggers.append("global_timer")

        if triggers:
            self._emit_structured(
                "range_ladder_refresh_triggers",
                triggers=triggers,
                buy_side_dirty=self._buy_side_dirty,
                sell_side_dirty=self._sell_side_dirty,
                buy_cooldown_armed=self._buy_cooldown_armed,
                sell_cooldown_armed=self._sell_cooldown_armed,
            )

    def _side_enabled(self, side: str) -> bool:
        return self.config.enable_buys if side == "buy" else self.config.enable_sells

    def _track_side_enable_transitions(self):
        """One-sided / wind-down mode observability: emit an info event ONCE when a side
        transitions enabled<->disabled (the flags are hot-updatable, read live every cycle)."""
        for side_name, enabled in (("buy", bool(self.config.enable_buys)),
                                   ("sell", bool(self.config.enable_sells))):
            if self._prev_side_enabled[side_name] == enabled:
                continue
            self._prev_side_enabled[side_name] = enabled
            if enabled:
                self.logger().info(
                    f"{self.config.id}: {side_name} side re-enabled; it rebuilds on the next "
                    f"refresh trigger from its current budget."
                )
                self._emit_structured("range_ladder_side_reenabled", side=side_name)
            else:
                cancel_mode = ("resting orders will be cancelled"
                               if self.config.cancel_disabled_side_orders
                               else "resting orders are left to fill naturally")
                self.logger().info(
                    f"{self.config.id}: {side_name} side disabled (winding down / off); "
                    f"no new orders will be placed, {cancel_mode}."
                )
                self._emit_structured(
                    "range_ladder_side_disabled",
                    side=side_name,
                    cancel_disabled_side_orders=bool(self.config.cancel_disabled_side_orders),
                )

    def _mark_side_dirty(self, side: str, reason: str):
        """Mark a side as needing a refresh. The FIRST reason in a cycle wins for the event
        label (initial/fill reasons fire before cooldown/global, which is the useful ordering)."""
        if not self._side_enabled(side):
            # One-sided / wind-down mode: a DISABLED side is never marked dirty, so no
            # trigger (initial placement, cross-side fill, cooldown lapse, global timer,
            # watchdogs, reconcile/heal) can schedule a (re)build for it. Existing behavior
            # is otherwise untouched.
            return
        if side == "buy":
            if not self._buy_side_dirty:
                self._buy_dirty_reason = reason
            self._buy_side_dirty = True
        else:
            if not self._sell_side_dirty:
                self._sell_dirty_reason = reason
            self._sell_side_dirty = True

    def _refresh_status_fields(self, now: float) -> Dict[str, Any]:
        """Per-side refresh state surfaced in processed_data (and thence status / custom_info):
        the toggle, effective per-side cooldowns, seconds-until each cooldown lapse (None when a
        side is not armed / not counting down), both dirty flags, and the global-timer clock."""
        buy_cd = self.config.effective_buy_cooldown_time
        sell_cd = self.config.effective_sell_cooldown_time
        buy_cd_remaining = (
            max(0.0, float(buy_cd) - (now - self._last_buy_fill_ts))
            if self._buy_cooldown_armed else None
        )
        sell_cd_remaining = (
            max(0.0, float(sell_cd) - (now - self._last_sell_fill_ts))
            if self._sell_cooldown_armed else None
        )
        global_remaining = max(
            0.0, float(self.config.executor_refresh_time) - (now - self._last_global_refresh_ts)
        )
        return {
            "event_refresh_enabled": bool(self.config.event_refresh_enabled),
            "buy_cooldown_time": buy_cd,
            "sell_cooldown_time": sell_cd,
            "buy_cooldown_armed": self._buy_cooldown_armed,
            "sell_cooldown_armed": self._sell_cooldown_armed,
            "buy_cooldown_remaining_s": buy_cd_remaining,
            "sell_cooldown_remaining_s": sell_cd_remaining,
            "buy_side_dirty": self._buy_side_dirty,
            "sell_side_dirty": self._sell_side_dirty,
            "buy_dirty_reason": self._buy_dirty_reason,
            "sell_dirty_reason": self._sell_dirty_reason,
            "last_global_refresh_ts": self._last_global_refresh_ts,
            "global_refresh_remaining_s": global_remaining,
        }

    def _without_trade_ids(self) -> Dict[str, Any]:
        """The change of the state by which a re-seed parts with the orders of an earlier run. The new fund is
        made from the available balance, so it has neither the money in such an order nor what the order has
        bought. The state goes on naming the order, but the final booking does not book its fills."""
        if not self._earlier_orders:
            return {}
        return {"unresolved_orders": [
            {key: value for key, value in entry.items()
             if key not in ("trade_ids", "is_booking_unknown", "can_lack_trades")}
            for entry in self._earlier_orders.values()]}

    def _maybe_reseed_fund(self, reference_price: Decimal):
        """v13 Part C: guarded, one-shot managed-fund re-seed from the CURRENT wallet.

        Re-seeding is the intended way to change the managed baseline, because deposits are
        deliberately ignored by the fund (a transfer is not an order). Idempotent per
        (reseed_generation, reseed_fund_target_quote) token: it never repeats for the same token
        even if reseed_fund_from_wallet_once is left True. Bump reseed_generation to re-arm once.
        """
        if not self.config.reseed_fund_from_wallet_once:
            return
        if not self._state.get("initialized"):
            return  # first init handles the seed; nothing to re-seed yet
        if reference_price <= Decimal("0"):
            return

        target_quote = (
            Decimal(self.config.reseed_fund_target_quote)
            if self.config.reseed_fund_target_quote is not None
            else Decimal(self.config.total_amount_quote)
        )
        reseed_token = f"{int(self.config.reseed_generation)}:{target_quote}"
        if self._state.get("last_reseed_token") == reseed_token:
            return  # this exact re-seed already applied -> idempotent no-op

        # hbpurse P4: a re-seed OPENS a new accounting epoch and must be journaled in the same
        # cycle with the old values captured. While the purse journal is KNOWN un-adoptable
        # (an instance exists but load failed / missing post-bootstrap) the epoch boundary
        # would be lost to the permanent record -- DEFER (token NOT consumed), warn once per
        # token; the re-seed applies on the first cycle with a healthy journal. A purse of
        # None means the purse machinery has not engaged (in a live cycle _ensure_purse always
        # runs first); then the reseed proceeds and its epoch record rides the pending buffer.
        if self._purse is not None and not self._purse.loaded:
            if self._reseed_deferred_purse_token != reseed_token:
                self._reseed_deferred_purse_token = reseed_token
                self.logger().warning(
                    f"{self.config.id}: re-seed (token={reseed_token}) deferred: the purse "
                    "journal is unavailable, so the reseed epoch could not be recorded. The "
                    "token is NOT consumed; the re-seed applies once the journal recovers."
                )
                self._emit_structured(
                    "range_ladder_reseed_deferred_purse_unavailable",
                    reseed_token=reseed_token,
                    purse_degraded_reason=self._purse_degraded_reason,
                )
            return

        # The re-seed claims from AVAILABLE balances only, so funds held in this controller's
        # own resting orders would be excluded from the new seed; when those orders later cancel
        # the money returns to the wallet, but a cancel is not a fill, so the ledger never
        # re-grows and the capital strands outside the fund. Defer until the book is flat: the
        # re-seed applies automatically on the first cycle with no live order executors (e.g.
        # after a session-end cancel wave). The token is NOT consumed by a deferral.
        active_executors = self._order_executors_active_or_shutting_down()
        if active_executors:
            if self._reseed_deferred_warned_token != reseed_token:
                self._reseed_deferred_warned_token = reseed_token
                self.logger().warning(
                    f"{self.config.id}: re-seed (token={reseed_token}) deferred: "
                    f"{len(active_executors)} order executor(s) still active or shutting down "
                    "hold funds that the wallet-based claim would strand. The re-seed applies "
                    "automatically on the first cycle with a flat book."
                )
                self._emit_structured(
                    "range_ladder_reseed_deferred_active_orders",
                    reseed_token=reseed_token,
                    active_executor_count=len(active_executors),
                )
            return

        # hbpurse P3 (F19): claim only from a FRESH wallet snapshot. Defer (token NOT consumed)
        # while the connector is still warming up, while a post-fill/post-reconnect balance sync
        # is in flight, or within the settle-grace window of a booked fill -- in any of those the
        # cached wallet can read transiently low and the claim would rebaseline the fund to that
        # transient. This runs BEFORE booking each cycle, so _within_fill_settle_grace reflects a
        # PRIOR cycle's fill.
        now = self.market_data_provider.time()
        if (not self._connector_ready()) or self._is_balance_settling() or self._within_fill_settle_grace(now):
            if self._reseed_deferred_unsettled_token != reseed_token:
                self._reseed_deferred_unsettled_token = reseed_token
                self.logger().warning(
                    f"{self.config.id}: re-seed (token={reseed_token}) deferred: the wallet "
                    "snapshot is not settled (connector warming up, a balance sync is in flight, "
                    "or a fill just booked). The re-seed applies automatically on the first cycle "
                    "with a fresh wallet; the token is NOT consumed."
                )
                self._emit_structured(
                    "range_ladder_reseed_deferred_unsettled",
                    reseed_token=reseed_token,
                    connector_ready=self._connector_ready(),
                    balance_settling=self._is_balance_settling(),
                    within_fill_settle_grace=self._within_fill_settle_grace(now),
                )
            return

        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        total_quote_balance = self._safe_get_balance(quote_asset)
        total_base_balance = self._safe_get_balance(base_asset)
        available_quote_balance = self._safe_get_available_balance(quote_asset)
        available_base_balance = self._safe_get_available_balance(base_asset)

        (managed_quote_claim, claimed_base_amount, base_seed_value,
         quote_seed, seed_value_quote, claim_source) = self._compute_seed_claim(
            reference_price=reference_price,
            available_quote_balance=available_quote_balance,
            available_base_balance=available_base_balance,
            target_quote=target_quote,
        )

        # hbpurse P3 (F19): plausibility floor. A zero or implausibly-small claim means the wallet
        # read is not trustworthy (stale/zero balances, mid-reconnect) -- rebaselining owned_* to it
        # would shrink the managed fund on a transient. DEFER (token NOT consumed) so the re-seed
        # retries when the wallet is sane; the operator path out is to fix the balances, lower
        # reseed_min_claim_fraction, or re-arm with a fresh reseed_generation.
        min_claim_fraction = max(Decimal("0"), self._d(self.config.reseed_min_claim_fraction, "0.5"))
        min_claim_quote = target_quote * min_claim_fraction
        if seed_value_quote <= Decimal("0") or seed_value_quote < min_claim_quote:
            if self._reseed_deferred_implausible_token != reseed_token:
                self._reseed_deferred_implausible_token = reseed_token
                self.logger().warning(
                    f"{self.config.id}: re-seed (token={reseed_token}) deferred: the wallet claim "
                    f"seed_value_quote={seed_value_quote} is zero or below "
                    f"{min_claim_fraction} x target_quote={target_quote} (floor {min_claim_quote}). "
                    "The token is NOT consumed; fix the wallet balances, lower "
                    "reseed_min_claim_fraction, or bump reseed_generation to re-arm."
                )
                self._emit_structured(
                    "range_ladder_reseed_deferred_implausible_claim",
                    reseed_token=reseed_token,
                    seed_value_quote=str(seed_value_quote),
                    target_quote=str(target_quote),
                    min_claim_fraction=str(min_claim_fraction),
                    min_claim_quote=str(min_claim_quote),
                    claim_source=claim_source,
                )
            return

        old_owned_quote = self._d(self._state.get("owned_quote"), "0")
        old_owned_base = self._d(self._state.get("owned_base"), "0")
        old_seed_value = self._d(self._state.get("seed_value_quote"), "0")

        # Recompute owned_*/seed_value/initial_*/reserve_* from the current wallet; clear the
        # fills bookkeeping so the new baseline books forward cleanly. Never wipe unrelated state.
        reserve_quote = str(max(Decimal("0"), total_quote_balance - managed_quote_claim))
        reserve_base = str(max(Decimal("0"), total_base_balance - claimed_base_amount))
        # hbpurse P2 (CDX-M01): the reseed token is consumed ONLY inside the committed candidate.
        # If the save fails, self._state is UNCHANGED -- the token is NOT consumed and owned_* is
        # NOT rebaselined -- so the reseed retries and applies next cycle exactly once (and
        # _reseed_just_applied is set only after the successful commit, as it always has been).
        committed = self._commit_state(
            {
                "reserve_quote_balance": reserve_quote,
                "reserve_base_balance": reserve_base,
                "initial_managed_quote": str(managed_quote_claim),
                "initial_claimed_base_amount": str(claimed_base_amount),
                "initial_reference_price": str(reference_price),
                "owned_quote": str(managed_quote_claim),
                "owned_base": str(claimed_base_amount),
                "seed_value_quote": str(seed_value_quote),
                "booked_fill_progress": {},
                "tracked_fill_executor_ids": [],
                # hbpurse P1 (F5): the re-seed re-baselines owned_* from the live wallet and
                # re-primes every open order's cumulative baseline, so an outstanding re-anchor
                # offset credit no longer corresponds to a pending late fill. Leaving it live would
                # let it absorb a genuine post-reseed debit (fabricated equity) -- clear it with
                # the re-baseline.
                "reanchor_offset_quote": "0",
                "reanchor_offset_base": "0",
                "last_reseed_token": reseed_token,
                **self._without_trade_ids(),
            },
            reason="reseed",
        )
        if not committed:
            return  # save failed -> token NOT consumed; the reseed retries next cycle.
        self._take_over_orders_left_open()
        self._archived_executors.clear()  # the wallet that the new fund is made from has paid their fees

        # Next booking pass re-baselines open orders to their current cumulative WITHOUT booking,
        # so already-realized fills (already reflected in the re-seeded wallet) are not re-booked.
        self._reseed_just_applied = True

        # hbpurse P4: journal the reseed epoch in the SAME cycle, old values captured before the
        # overwrite became observable (state committed first per the save-ordering contract; the
        # journal record follows immediately). The record opens the new epoch -- subsequent
        # fills roll up under its epoch_id.
        self._purse_append_record(
            "reseed_epoch",
            {
                "token": reseed_token,
                "old_owned_quote": str(old_owned_quote),
                "old_owned_base": str(old_owned_base),
                "old_seed_value_quote": str(old_seed_value),
                "new_owned_quote": str(managed_quote_claim),
                "new_owned_base": str(claimed_base_amount),
                "new_seed_value_quote": str(seed_value_quote),
                "reference_price": str(reference_price),
            },
            opens_epoch=True,
        )

        self.logger().warning(
            f"{self.config.id}: managed fund RE-SEEDED from wallet (token={reseed_token}, "
            f"claim_source={claim_source}). owned_quote {old_owned_quote}->{managed_quote_claim} "
            f"owned_base {old_owned_base}->{claimed_base_amount} "
            f"seed_value {old_seed_value}->{seed_value_quote}"
        )
        self._emit_structured(
            "range_ladder_fund_reseeded",
            reseed_token=reseed_token,
            reseed_generation=int(self.config.reseed_generation),
            target_quote=str(target_quote),
            claim_source=claim_source,
            old_owned_quote=str(old_owned_quote),
            new_owned_quote=str(managed_quote_claim),
            old_owned_base=str(old_owned_base),
            new_owned_base=str(claimed_base_amount),
            old_seed_value_quote=str(old_seed_value),
            new_seed_value_quote=str(seed_value_quote),
            reserve_quote=self._state["reserve_quote_balance"],
            reserve_base=self._state["reserve_base_balance"],
            reference_price=str(reference_price),
        )

    def _set_unavailable_processed_data(
        self,
        *,
        base_asset: str,
        quote_asset: str,
        reference_price: Decimal,
        best_bid: Decimal,
        best_ask: Decimal,
        market_data_ready: bool,
        market_data_error: str = "",
        initialization_ready: bool = True,
        initialization_blocked_reason: str = "",
    ):
        perf = self._performance_snapshot()
        reserve_quote_balance = self._d(self._state.get("reserve_quote_balance"), "0") if self._state_loaded else Decimal("0")
        reserve_base_balance = self._d(self._state.get("reserve_base_balance"), "0") if self._state_loaded else Decimal("0")
        total_quote_balance = self._safe_get_balance(quote_asset)
        total_base_balance = self._safe_get_balance(base_asset)
        available_quote_balance = self._safe_get_available_balance(quote_asset)
        available_base_balance = self._safe_get_available_balance(base_asset)
        # Use controller-owned ledger instead of wallet-derived totals
        owned_quote = self._d(self._state.get("owned_quote"), "0") if self._state_loaded else Decimal("0")
        owned_base = self._d(self._state.get("owned_base"), "0") if self._state_loaded else Decimal("0")
        managed_quote_total = max(Decimal("0"), owned_quote)
        managed_base_total = max(Decimal("0"), owned_base)
        managed_fund_value_quote = managed_quote_total + (managed_base_total * reference_price if reference_price > Decimal("0") else Decimal("0"))
        now = self.market_data_provider.time()
        market_data_unavailable_duration_s = (
            Decimal(str(max(0.0, now - self._market_data_unavailable_since)))
            if self._market_data_unavailable_since is not None else Decimal("0")
        )
        self.processed_data = {
            "reference_price": reference_price,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "base_asset": base_asset,
            "quote_asset": quote_asset,
            "total_quote_balance": total_quote_balance,
            "total_base_balance": total_base_balance,
            "available_quote_balance": available_quote_balance,
            "available_base_balance": available_base_balance,
            "reserve_quote_balance": reserve_quote_balance,
            "reserve_base_balance": reserve_base_balance,
            "managed_quote_total": managed_quote_total,
            "managed_base_total": managed_base_total,
            "managed_fund_value_quote": managed_fund_value_quote,
            "cap_factor": Decimal("0"),
            "seed_value_quote": self._seed_value_quote() if self._state_loaded else Decimal("0"),
            "deploy_ceiling_quote": Decimal("0"),
            "deploy_headroom_quote": Decimal("0"),
            "deployable_quote_total": Decimal("0"),
            "deployable_base_total": Decimal("0"),
            "active_buy_reserved_quote": Decimal("0"),
            "active_sell_reserved_base": Decimal("0"),
            "free_buy_budget_quote": Decimal("0"),
            "free_sell_budget_base": Decimal("0"),
            "buy_fee_headroom_quote": Decimal("0"),
            "ledger_surplus_quote": Decimal("0"),
            "refresh_wave_release_buy_quote": Decimal("0"),
            "refresh_wave_release_sell_base": Decimal("0"),
            "blocked_level_ids": self._recently_closed_level_ids(),
            "initial_fund_value_quote": Decimal("0"),
            "fund_growth_quote": Decimal("0"),
            "reconciliation_gap_quote": Decimal("0"),
            "price_regime": "unavailable",
            "config_rebuild_pending": self._config_rebuild_pending,
            "state_migrated_from_version": self._state_migrated_from_version,
            "market_data_ready": market_data_ready,
            "market_data_error": market_data_error,
            "market_data_unavailable_duration_s": market_data_unavailable_duration_s,
            "market_data_hard_pause": self._market_data_hard_pause,
            "initialization_ready": initialization_ready,
            "initialization_blocked_reason": initialization_blocked_reason,
            "session_expired": self._session_expired,
            "session_expired_reason": self._session_expired_reason,
            **perf,
        }

    def _safe_market_price(self, price_type: PriceType, field_name: str) -> Decimal:
        raw_price = self.market_data_provider.get_price_by_type(
            self.config.connector_name, self.config.trading_pair, price_type
        )
        parsed = _safe_decimal(raw_price, field_name)
        if parsed <= Decimal("0"):
            raise ValueError(f"{field_name} must be greater than zero")
        return parsed

    def _connector_supports_limit_maker(self) -> bool:
        if self._supports_limit_maker_cache is not None:
            return self._supports_limit_maker_cache
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
        except Exception:
            self._supports_limit_maker_cache = False
            return False
        try:
            supported = connector.supported_order_types()
        except Exception:
            self._supports_limit_maker_cache = False
            return False
        self._supports_limit_maker_cache = OrderType.LIMIT_MAKER in supported
        return self._supports_limit_maker_cache

    def _passive_execution_strategy(self) -> ExecutionStrategy:
        if not self.config.passive_order_placement:
            return ExecutionStrategy.LIMIT
        if self._connector_supports_limit_maker():
            return ExecutionStrategy.LIMIT_MAKER
        if not self._limit_maker_fallback_warned:
            self._limit_maker_fallback_warned = True
            self.logger().warning(
                f"{self.config.id}: connector {self.config.connector_name} does not support LIMIT_MAKER. "
                "Passive placement will use LIMIT orders with best-effort passivity checks instead."
            )
            self._emit_structured(
                "range_ladder_limit_maker_unsupported_fallback",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
            )
        return ExecutionStrategy.LIMIT


    def _active_executors(self) -> List[ExecutorInfo]:
        return [executor for executor in self.executors_info if executor.is_active]

    def _active_order_executors(self) -> List[ExecutorInfo]:
        return [
            executor for executor in self._active_executors()
            if getattr(executor.config, "type", "") == "order_executor"
        ]

    def _order_executors_active_or_shutting_down(self) -> List[ExecutorInfo]:
        """
        Return order executors that still have a real claim on exchange capital
        and level identity -- i.e. RUNNING, NOT_STARTED, or SHUTTING_DOWN.

        This is deliberately broader than _active_order_executors(), which uses
        ExecutorInfo.is_active (RUNNING + NOT_STARTED only). We must include
        SHUTTING_DOWN here because:

          1. OrderExecutor.control_shutdown_process() sleeps 5s after cancel,
             during which the executor is SHUTTING_DOWN and its order may still
             be open on the exchange (funds still held).
          2. ExecutorOrchestrator.execute_actions() refuses new creates for
             the same (connector, pair, side) while ANY executor in that key
             is SHUTTING_DOWN (see executor_orchestrator.py _shutdown_in_flight_keys).

        If we exclude SHUTTING_DOWN here, the controller proposes new creates
        that the orchestrator immediately defers, and the controller's internal
        reservation & level-blocking go out of sync with the orchestrator's
        actual behavior.
        """
        live_statuses = {
            RunnableStatus.NOT_STARTED,
            RunnableStatus.RUNNING,
            RunnableStatus.SHUTTING_DOWN,
        }
        return [
            executor for executor in self.executors_info
            if getattr(executor, "status", None) in live_statuses
            and getattr(executor.config, "type", "") == "order_executor"
        ]

    def _recently_closed_level_ids(self) -> Set[str]:
        now = self.market_data_provider.time()
        self._cleanup_cooldown_bypass()
        live_statuses = {
            RunnableStatus.NOT_STARTED,
            RunnableStatus.RUNNING,
            RunnableStatus.SHUTTING_DOWN,  # still blocked during shutdown
        }
        blocked: Set[str] = set()
        event_mode = bool(self.config.event_refresh_enabled)
        for executor in self.executors_info:
            level_id = getattr(executor.config, "level_id", None)
            if level_id is None:
                continue
            status = getattr(executor, "status", None)
            if status in live_statuses:
                # An order already exists at this level -- always blocked from a duplicate create
                # (in BOTH modes), whether RUNNING, NOT_STARTED, or still SHUTTING_DOWN.
                blocked.add(level_id)
                continue
            if event_mode:
                # Per-side model: a CLOSED level carries no per-level cooldown. When (and whether)
                # its side rebuilds is governed entirely by the per-side cooldown + immediate
                # cross-side refresh -- a filled buy level does not re-buy until the BUY cooldown
                # lapses or the global timer fires, not via a per-level block here. This replaces
                # (does not double-act with) the legacy cooldown + recycle window below.
                continue
            if self._should_bypass_level_cooldown(level_id):
                continue
            # v12 Part B (legacy): directional recycle window bypass. Level IDs are buy_<token> /
            # sell_<token>; if this level's side has an open recycle window (opened by a
            # TOTAL-balance increase from a fill on the OTHER side), skip its cooldown so the
            # offsetting order deploys within recycle_max_latency_seconds.
            if level_id.startswith("buy_") and now < self._recycle_bypass_buy_until:
                continue
            if level_id.startswith("sell_") and now < self._recycle_bypass_sell_until:
                continue
            if executor.close_timestamp is not None and (now - executor.close_timestamp) < self.config.cooldown_time:
                blocked.add(level_id)
        return blocked

    @staticmethod
    def _executor_side(executor: ExecutorInfo) -> Optional[TradeType]:
        return getattr(executor.config, "side", None)

    @staticmethod
    def _executor_order_id(executor: ExecutorInfo) -> Optional[str]:
        custom_info = getattr(executor, "custom_info", {}) or {}
        order_id = custom_info.get("order_id")
        if order_id:
            return order_id
        order_ids = custom_info.get("order_ids")
        if isinstance(order_ids, list) and len(order_ids) > 0:
            return order_ids[-1]
        return None

    def _get_executor_in_flight_order(self, executor: ExecutorInfo):
        order_id = self._executor_order_id(executor)
        if not order_id:
            return None
        try:
            connector = self.market_data_provider.get_connector(executor.connector_name)
            in_flight_orders = getattr(connector, "in_flight_orders", {}) or {}
            return in_flight_orders.get(order_id)
        except Exception:
            return None

    def _has_order_ended(self, order) -> bool:
        """Whether nothing more of a connector order can fill. Its tracked state decides, and not
        InFlightOrder.is_done: that is also true for an open order of which a tradable remainder
        is left, if that is small beside the whole (199999.9999 of 200000). An open order has
        only ended if what is missing is less than the smallest quantity step, or a difference
        from about the 15th digit on. An executor ends then too, and the tracker may follow later."""
        state = getattr(order, "current_state", None)
        if not isinstance(state, OrderState):
            return bool(getattr(order, "is_done", False))
        if state in (OrderState.CANCELED, OrderState.FILLED, OrderState.COMPLETED, OrderState.FAILED):
            return True
        missing = order.amount - order.executed_amount_base
        if missing <= Decimal("0"):
            return True
        if order.executed_amount_base <= Decimal("0"):
            return False
        step = self._rule_decimal(self._exchange_trading_rule(), "min_base_amount_increment")
        return missing < max(step, order.amount * Decimal("1e-15"))

    def _same_pair_unowned_connector_orders(self) -> List[Any]:
        """Return open same-pair connector orders not claimed by a live executor.

        Orders explicitly tagged to another controller are left alone; that supports accounts
        intentionally sharing a connector. Untagged orders fail closed because they cannot be
        distinguished from a prior-run orphan and therefore must never be treated as available
        capital for a replacement ladder.
        """
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            in_flight_orders = getattr(connector, "in_flight_orders", {}) or {}
        except Exception:
            return []

        owned_client_ids = {
            order_id
            for executor in self._order_executors_active_or_shutting_down()
            for order_id in [self._executor_order_id(executor)]
            if order_id
        }
        unowned = []
        for order in in_flight_orders.values():
            if getattr(order, "trading_pair", None) != self.config.trading_pair:
                continue
            if self._has_order_ended(order):
                continue
            client_order_id = getattr(order, "client_order_id", None)
            if client_order_id in owned_client_ids:
                continue
            tagged_controller = getattr(order, "controller_id", None)
            if tagged_controller and tagged_controller != self.config.id:
                continue
            unowned.append(order)
        return unowned

    def _refresh_unowned_order_guard(self) -> bool:
        """Refresh ownership diagnostics and return True when creates must be blocked."""
        orders = self._same_pair_unowned_connector_orders()
        buy_quote = Decimal("0")
        sell_base = Decimal("0")
        client_order_ids = []
        exchange_order_ids = []
        for order in orders:
            client_order_id = str(getattr(order, "client_order_id", "") or "")
            exchange_order_id = str(getattr(order, "exchange_order_id", "") or "")
            if client_order_id:
                client_order_ids.append(client_order_id)
            if exchange_order_id:
                exchange_order_ids.append(exchange_order_id)
            try:
                amount = max(Decimal("0"), self._d(getattr(order, "amount", "0"), "0"))
                executed = max(Decimal("0"), self._d(getattr(order, "executed_amount_base", "0"), "0"))
                remaining = max(Decimal("0"), amount - executed)
                if getattr(order, "trade_type", None) == TradeType.BUY:
                    price = max(Decimal("0"), self._d(getattr(order, "price", "0"), "0"))
                    buy_quote += remaining * price
                elif getattr(order, "trade_type", None) == TradeType.SELL:
                    sell_base += remaining
            except Exception:
                # The count/id guard remains authoritative even if a malformed restored
                # order prevents a notional estimate.
                pass

        client_order_ids.sort()
        exchange_order_ids.sort()
        self._unowned_order_summary = {
            "count": len(orders),
            "buy_quote": buy_quote,
            "sell_base": sell_base,
            "client_order_ids": client_order_ids,
            "exchange_order_ids": exchange_order_ids,
        }
        signature = tuple(client_order_ids)
        now = self.market_data_provider.time()
        if signature:
            if signature != self._unowned_order_signature or (now - self._unowned_order_last_warning_ts) >= 300.0:
                self.logger().error(
                    f"{self.config.id}: BLOCKING NEW ORDERS: found {len(orders)} open "
                    f"{self.config.trading_pair} connector order(s) with no live executor ownership "
                    f"(buy_quote={buy_quote}, sell_base={sell_base}, ids={client_order_ids})."
                )
                self._emit_structured(
                    "range_ladder_create_blocked_unowned_connector_orders",
                    count=len(orders),
                    buy_quote=str(buy_quote),
                    sell_base=str(sell_base),
                    client_order_ids=client_order_ids,
                    exchange_order_ids=exchange_order_ids,
                )
                self._unowned_order_last_warning_ts = now
        elif self._unowned_order_signature:
            self.logger().info(
                f"{self.config.id}: connector order ownership recovered; new-order proposals may resume."
            )
            self._emit_structured("range_ladder_unowned_connector_orders_cleared")
        self._unowned_order_signature = signature or None
        return bool(signature)

    def _remaining_open_order_amounts(self, executor: ExecutorInfo):
        configured_price = self._d(getattr(executor.config, "price", "0") or "0")
        configured_amount = self._d(getattr(executor.config, "amount", "0") or "0")
        order = self._get_executor_in_flight_order(executor)

        if order is None:
            return configured_price, configured_amount, max(Decimal("0"), configured_price * configured_amount), "config_fallback"

        try:
            live_amount = _safe_decimal(getattr(order, "amount", configured_amount), "live order amount")
        except ValueError:
            live_amount = configured_amount
        try:
            raw_price = order.price if getattr(order, "price", None) is not None else configured_price
            live_price = _safe_decimal(raw_price, "live order price")
        except ValueError:
            live_price = configured_price

        if self._has_order_ended(order):
            return live_price, Decimal("0"), Decimal("0"), "in_flight_done"

        try:
            executed_base = _safe_decimal(getattr(order, "executed_amount_base", Decimal("0")), "executed_amount_base", default="0")
        except ValueError:
            executed_base = Decimal("0")

        remaining_base = max(Decimal("0"), live_amount - executed_base)
        remaining_quote = max(Decimal("0"), remaining_base * live_price)
        return live_price, remaining_base, remaining_quote, "in_flight"

    def _active_reserved_quote_for_buys(self) -> Decimal:
        total = Decimal("0")
        counts: Dict[str, int] = {}
        # Use the shutdown-aware set -- SHUTTING_DOWN executors still hold quote on
        # the exchange until the cancel settles.
        for executor in self._order_executors_active_or_shutting_down():
            if self._executor_side(executor) == TradeType.BUY:
                _, _, remaining_quote, source = self._remaining_open_order_amounts(executor)
                total += remaining_quote
                counts[source] = counts.get(source, 0) + 1
        self._buy_reservation_sources = counts
        return total

    def _active_reserved_base_for_sells(self) -> Decimal:
        total = Decimal("0")
        counts: Dict[str, int] = {}
        # Use the shutdown-aware set -- SHUTTING_DOWN executors still hold base on
        # the exchange until the cancel settles.
        for executor in self._order_executors_active_or_shutting_down():
            if self._executor_side(executor) == TradeType.SELL:
                _, remaining_base, _, source = self._remaining_open_order_amounts(executor)
                total += remaining_base
                counts[source] = counts.get(source, 0) + 1
        self._sell_reservation_sources = counts
        return total

    # ------------------------------------------------------------------ refresh-wave budget fix
    # A refresh cancel wave releases the cancelled orders' collateral, but the release is
    # visible only asynchronously: the executors linger in SHUTTING_DOWN (still counted as
    # reserved) and the CACHED wallet balances lag the exchange by up to a balance poll.
    # Sizing the rebuild from the raw free budget in that window collapsed the live Kraken
    # ladder (free_sell_budget_base=7E-8 while 1.06 XMR sat in the outgoing orders). The wave
    # record lets the budget computation credit back exactly what the wave releases, from the
    # controller's OWN ledger -- never waiting on exchange balance updates.

    def _wave_reservation_of(self, executor: ExecutorInfo, side: TradeType) -> Decimal:
        """The reservation a wave credits for one executor: remaining quote for buys,
        remaining base for sells (same source as _active_reserved_*)."""
        _, remaining_base, remaining_quote, _ = self._remaining_open_order_amounts(executor)
        return remaining_quote if side == TradeType.BUY else remaining_base

    def _record_refresh_wave_cancels(self, side: TradeType, executors: List[ExecutorInfo],
                                     now: float, accumulate: bool = False):
        """Start (or, for the legacy per-executor path, extend) the side's wave record with
        the reservations of the executors being cancelled by this refresh."""
        side_name = "buy" if side == TradeType.BUY else "sell"
        released = Decimal("0")
        cancelled_ids: Set[str] = set()
        for executor in executors:
            released += max(Decimal("0"), self._wave_reservation_of(executor, side))
            cancelled_ids.add(executor.id)
        existing = self._refresh_wave.get(side_name)
        if accumulate and existing is not None:
            existing["released"] += released
            existing["cancelled_ids"] |= cancelled_ids
            existing["started_ts"] = now
            # More collateral is coming back: re-open the post-cancel balance gate.
            existing["balance_refresh_ts"] = None
            existing["balance_gate_done"] = False
            existing["balance_confirmed"] = False
            return
        self._refresh_wave[side_name] = self._new_wave_record(now, released, cancelled_ids)

    @staticmethod
    def _new_wave_record(now: float, released: Decimal, cancelled_ids: Set[str]) -> dict:
        return {
            "released": released,
            "cancelled_ids": cancelled_ids,
            "started_ts": now,
            "issued_ts": None,
            "issued_count": 0,
            "attempts": 0,
            "last_log": None,
            # Intended-vs-live reconciliation (preflight-retry fix)
            "intended": {},          # level_id -> intended amount, pruned as levels satisfy
            "fill_adjusted_ids": set(),  # executors whose heal-window fills already trimmed the pins
            "next_retry_ts": 0.0,    # backoff for heal retries
            "cap_warned": False,     # retry-cap WARNING latch
            "preflight_drops": 0,    # feedback events received from the budget preflight
            # Post-cancel balance refresh/gate (preflight-retry fix). balance_confirmed flips
            # True the moment the connector's CACHED available balance actually shows the freed
            # collateral; it stays False if the gate only opened by TIMEOUT (balance still
            # stale) -- that is the "stale suspected" window in which wave creates go all-or-
            # none (min_fill_ratio=1) so a preflight resize DROPS instead of leaving a fragment.
            # Re-armed per heal attempt (reconcile-spin fix).
            "balance_refresh_ts": None,
            "balance_gate_done": False,
            "balance_confirmed": False,
        }

    def _note_side_creates_issued(self, side_name: str, actions: List[CreateExecutorAction], now: float):
        """Record an emitted rebuild for a side: issuance timestamp/count plus the INTENDED
        ladder (level -> amount) that the intended-vs-live reconciliation heals toward.
        Creates a released=0 wave record for cancel-less rebuilds (initial placement,
        watchdog re-place) so a dropped proposal is retried there too.

        A heal issuance (dirty reason "ladder_reconcile") keeps the retry counters and the
        ALREADY-PINNED per-level amounts (reconcile-spin fix): a heal re-proposes the pinned
        ladder, so its issued amounts equal the pins and must NOT overwrite them (the
        2026-07-08 moving-target bug re-normalized every attempt over a shrinking budget,
        inflating the far rungs). setdefault only records a level not seen before (defensive;
        a heal never introduces a brand-new level). Any other issuance is a NEW refresh
        generation -- intent re-pinned, retry state reset (a newer refresh supersedes)."""
        record = self._refresh_wave.get(side_name)
        if record is None:
            record = self._new_wave_record(now, Decimal("0"), set())
            self._refresh_wave[side_name] = record
        reason = self._buy_dirty_reason if side_name == "buy" else self._sell_dirty_reason
        issued_intent = {
            a.executor_config.level_id: a.executor_config.amount
            for a in actions
            if getattr(a.executor_config, "level_id", None)
        }
        if reason == "ladder_reconcile" and record["intended"]:
            for level_id, amount in issued_intent.items():
                record["intended"].setdefault(level_id, amount)  # pin once; never re-normalize
        else:
            record["intended"] = issued_intent
            record["attempts"] = 0
            record["next_retry_ts"] = 0.0
            record["cap_warned"] = False
            record["preflight_drops"] = 0
        record["issued_ts"] = now
        record["issued_count"] = len(actions)

    def _wave_cancels_in_flight(self, side_name: str) -> bool:
        """True while any executor cancelled by this side's refresh wave is still
        live/shutting down. The side's rebuild must WAIT for them: their levels are still
        blocked, so placing early would concentrate the whole credited budget into the few
        unblocked rungs and deform the ladder into one oversized order."""
        record = self._refresh_wave.get(side_name)
        if not record or not record["cancelled_ids"]:
            return False
        side = TradeType.BUY if side_name == "buy" else TradeType.SELL
        return any(
            executor.id in record["cancelled_ids"] and self._executor_side(executor) == side
            for executor in self._order_executors_active_or_shutting_down()
        )

    def _maybe_request_post_cancel_balance_refresh(self, side_name: str, record: dict, now: float):
        """One-shot per wave: once the cancels have closed, ask the connector to refresh its
        cached balances so the budget preflight sees the freed collateral within a REST
        round-trip instead of a full polling cycle. Connector-agnostic and best-effort: a
        connector without _update_balances (or no running loop) is skipped silently -- the
        gate timeout and the reconciliation retries cover it."""
        if record.get("balance_refresh_ts") is not None:
            return
        if not record["cancelled_ids"] or record["released"] <= Decimal("0"):
            return
        record["balance_refresh_ts"] = now
        if int(self.config.post_cancel_balance_timeout_seconds) <= 0:
            record["balance_gate_done"] = True  # gate disabled; the refresh below still fires
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            updater = getattr(connector, "_update_balances", None)
            if callable(updater):
                result = updater()
                if asyncio.iscoroutine(result):
                    try:
                        asyncio.get_running_loop()
                        asyncio.ensure_future(result)
                    except RuntimeError:
                        result.close()  # no running loop (unit test): don't leak the coroutine
            self.logger().info(
                f"{self.config.id}: post-cancel balance refresh requested for the "
                f"{side_name} side (released={record['released']})."
            )
            self._emit_structured(
                "range_ladder_post_cancel_balance_refresh",
                side=side_name,
                released=str(record["released"]),
            )
        except Exception as e:
            self.logger().debug(f"{self.config.id}: post-cancel balance refresh failed: {e}")

    def _wave_balance_gate_active(self, side_name: str) -> bool:
        """True while this side's creates should wait for the freed collateral to appear in
        the connector's CACHED available balance (or the timeout). The first placement attempt
        after a cancel wave otherwise races the balance snapshot and gets dropped/resized by
        the budget preflight (the 2026-07-07 19:18 dust-sell failure)."""
        record = self._refresh_wave.get(side_name)
        if not record or record.get("balance_gate_done") or record.get("balance_refresh_ts") is None:
            return False
        now = self.market_data_provider.time()
        if (now - record["balance_refresh_ts"]) >= float(self.config.post_cancel_balance_timeout_seconds):
            record["balance_gate_done"] = True
            self.logger().info(
                f"{self.config.id}: post-cancel balance gate ({side_name}) timed out after "
                f"{self.config.post_cancel_balance_timeout_seconds}s -- placing anyway; the "
                "reconciliation retries any residual preflight drops."
            )
            self._emit_structured(
                "range_ladder_post_cancel_balance_gate_timeout",
                side=side_name,
                timeout_s=self.config.post_cancel_balance_timeout_seconds,
            )
            return False
        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        asset = quote_asset if side_name == "buy" else base_asset
        if self._safe_get_available_balance(asset) >= record["released"]:
            # The freed collateral is actually visible: open the gate AND clear the stale
            # suspicion so normal preflight resize behavior resumes for this side.
            record["balance_gate_done"] = True
            record["balance_confirmed"] = True
            return False
        return True

    def on_budget_preflight_result(self, action=None, result: str = "", original_amount=None,
                                   adjusted_amount=None, reason: str = "", **_kwargs):
        """Called (best-effort) by the executor orchestrator when its budget preflight drops
        or resizes one of THIS controller's create actions. Records the failure on the side's
        refresh wave (a counter + a structured event) so the intended-vs-live reconciliation
        SEES it -- but never accelerates the retry. Resetting next_retry_ts here was the
        2026-07-08 spin loop: a drop right after placement means the balance is still stale, so
        retrying sooner than reconcile_retry_seconds is guaranteed to fail and only fragments
        the ladder + floods the log. The heal backoff is honored unconditionally; the per-level
        detail lands in the structured event and a DEBUG line, with a single INFO summary
        emitted once per heal attempt from _reconcile_refresh_waves. Never raises."""
        try:
            config = getattr(action, "executor_config", None)
            level_id = getattr(config, "level_id", None) or ""
            side = getattr(config, "side", None)
            side_name = ("buy" if side == TradeType.BUY
                         else "sell" if side == TradeType.SELL else None)
            self.logger().debug(
                f"{self.config.id}: budget preflight {result} for {side_name or '?'} level "
                f"{level_id or '?'} (amount {original_amount} -> {adjusted_amount}, "
                f"reason={reason}); the ladder reconciliation will retry on backoff."
            )
            self._emit_structured(
                "range_ladder_preflight_feedback",
                side=side_name or "",
                level_id=level_id,
                result=result,
                reason=reason,
                original_amount=str(original_amount),
                adjusted_amount=str(adjusted_amount),
            )
            if side_name is None:
                return
            record = self._refresh_wave.get(side_name)
            if record is not None:
                # Record the drop for visibility only; DO NOT touch next_retry_ts -- the full
                # reconcile_retry_seconds backoff must be honored (fixes the tick-rate spin).
                record["preflight_drops"] = record.get("preflight_drops", 0) + 1
        except Exception:
            pass

    def _wave_still_held(self, side_name: str) -> Decimal:
        """EXACT ledger-side credit: the reservations of this wave's cancelled executors that
        are STILL live/shutting down (i.e. still counted inside active_*_reserved). Shrinks to
        zero on its own as the cancels complete."""
        record = self._refresh_wave.get(side_name)
        if not record or not record["cancelled_ids"]:
            return Decimal("0")
        side = TradeType.BUY if side_name == "buy" else TradeType.SELL
        total = Decimal("0")
        for executor in self._order_executors_active_or_shutting_down():
            if executor.id in record["cancelled_ids"] and self._executor_side(executor) == side:
                total += max(Decimal("0"), self._wave_reservation_of(executor, side))
        return total

    def _apply_wave_fill_adjustment(self, record: dict, intended: Dict[str, Decimal],
                                    level_id: str, executor: ExecutorInfo, side: TradeType):
        """Bug-3 clause (reconcile-spin fix): the pinned intent adjusts DOWNWARD for base
        confirmed filled against a level during the heal window. A dust-stopped fragment that
        partially filled before its cancel completed must not be re-proposed at the full pin --
        that base was already traded. Original wave cancels close BEFORE issuance, so the
        close_ts >= issued_ts guard naturally excludes them (their remaining reservations
        funded the pins in the first place). One-shot per executor; the wave's `released`
        credit is trimmed by the same fill (quote for buys, base for sells) so the balance
        gate waits for the amount that is actually coming back."""
        status = getattr(executor, "status", None)
        if status in (RunnableStatus.RUNNING, RunnableStatus.NOT_STARTED, RunnableStatus.SHUTTING_DOWN):
            return  # fills are not final until the executor closes
        issued_ts = record.get("issued_ts")
        close_ts = getattr(executor, "close_timestamp", None)
        if issued_ts is None or close_ts is None or close_ts < issued_ts:
            return
        adjusted_ids: Set[str] = record.setdefault("fill_adjusted_ids", set())
        if executor.id in adjusted_ids or level_id not in intended:
            return
        adjusted_ids.add(executor.id)
        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)
        filled_base, filled_quote, _, _ = self._sample_order_execution(executor, quote_asset, base_asset)
        if filled_base <= Decimal("0"):
            return
        remaining = max(Decimal("0"), intended[level_id] - filled_base)
        intended[level_id] = remaining
        release_trim = filled_quote if side == TradeType.BUY else filled_base
        record["released"] = max(Decimal("0"), record.get("released", Decimal("0")) - release_trim)
        side_name = "buy" if side == TradeType.BUY else "sell"
        self.logger().info(
            f"{self.config.id}: pinned {side_name} intent at {level_id} adjusted down for a "
            f"heal-window fill: filled_base={filled_base}, remaining intended={remaining}."
        )
        self._emit_structured(
            "range_ladder_reconcile_fill_adjustment",
            side=side_name,
            level_id=level_id,
            filled_base=str(filled_base),
            remaining_intended=str(remaining),
            released_after_trim=str(record["released"]),
        )

    async def control_task(self):
        if not self.market_data_provider.ready:  # then there is no cycle, and no wave gets older
            self._note_wave_time(self.market_data_provider.time(), is_interrupted=True)
        await super().control_task()

    def _note_wave_time(self, now: float, is_interrupted: bool):
        """The time in which the connector settles after a lost connection, or is not ready at
        all, does not count towards the TTL of a wave: nothing can be placed in it. This is
        called in every round of the control loop, so that only that time is left out."""
        if is_interrupted and self._wave_time_noted_ts is not None:
            interruption = max(0.0, now - self._wave_time_noted_ts)
            for record in self._refresh_wave.values():
                if record is not None:
                    record["started_ts"] = min(now, record["started_ts"] + interruption)
        self._wave_time_noted_ts = now

    def _reconcile_refresh_waves(self, now: float, allow_repropose: bool):
        """Wave lifecycle + intended-vs-live reconciliation (preflight-retry fix).

        Placement success is tracked PER LEVEL: a level of the intended ladder is satisfied
        once any executor for it materialized after issuance (live, shutting down, or already
        closed again -- a fill is success, never re-placed here). Levels never observed live
        were dropped somewhere (budget preflight against a stale balance snapshot, orchestrator
        deferral, ...) and are re-proposed with backoff up to reconcile_max_attempts per
        refresh generation; levels observed under-sized (below reconcile_satisfied_ratio of
        intended) are stopped and re-proposed at pinned full size. This generalizes the previous
        round's deferred-create re-propose: "1 dust order out of 9" heals exactly like
        "0 orders out of 9".

        Also fires the one-shot post-cancel balance refresh once a wave's cancels finish
        closing. Called with allow_repropose=False from update_processed_data (bookkeeping
        before budgets) and True from determine_executor_actions (may re-mark a side dirty
        and queue dust stops for the same tick's stop/create pass).

        While the connector settles after a reconnect, no order can be placed. A wave then
        neither gets older nor uses up a heal attempt."""
        settling = self._is_balance_settling()
        self._note_wave_time(now, is_interrupted=settling)
        for side_name, side in (("buy", TradeType.BUY), ("sell", TradeType.SELL)):
            record = self._refresh_wave.get(side_name)
            if record is None:
                continue
            if (now - record["started_ts"]) > self.REFRESH_WAVE_TTL_SECONDS:
                self.logger().warning(
                    f"{self.config.id}: refresh wave ({side_name}) expired unresolved after "
                    f"{self.REFRESH_WAVE_TTL_SECONDS:.0f}s (released={record['released']}, "
                    f"attempts={record['attempts']}). Dropping the budget credit."
                )
                self._refresh_wave[side_name] = None
                continue

            cancels_in_flight = self._wave_cancels_in_flight(side_name)
            if not cancels_in_flight:
                # Cancels confirmed/closed: force one connector balance refresh so the budget
                # preflight sees the freed collateral quickly (Kraken's poll lags cancels).
                self._maybe_request_post_cancel_balance_refresh(side_name, record, now)

            if record["issued_ts"] is None:
                continue  # cancels out, rebuild not yet issued -- the dirty flag drives it

            intended: Dict[str, Decimal] = record.get("intended") or {}
            if not intended:
                # Legacy resolution (no per-level intent recorded): any NEW live executor on
                # the side resolves the wave.
                if any(e.id not in record["cancelled_ids"]
                       for e in self._order_executors_active_or_shutting_down()
                       if self._executor_side(e) == side):
                    self._refresh_wave[side_name] = None
                continue

            # ---- classify every intended level against the executors we can observe.
            # Reconcile-spin fix (bug 4): satisfaction uses reconcile_satisfied_ratio (0.90),
            # NOT preflight_min_fill_ratio (0.25). The 0.25 bar let the 2026-07-08 preflight
            # fragments (81%/40%/38% of intent) pass as "satisfied", so the undersized rungs
            # were invisible to healing forever. A live rung below the (high) satisfied bar is
            # a size mismatch -- stopped and re-placed at the pinned full size.
            ratio = max(Decimal("0"), Decimal(self.config.reconcile_satisfied_ratio))
            live_statuses = (RunnableStatus.RUNNING, RunnableStatus.NOT_STARTED)
            missing: List[str] = []
            satisfied: List[str] = []
            for level_id, intended_amount in list(intended.items()):
                live_executor = None
                placed_elsewhere = False
                for executor in self.executors_info:
                    if getattr(executor.config, "level_id", None) != level_id:
                        continue
                    if self._executor_side(executor) != side:
                        continue
                    if executor.id in record["cancelled_ids"]:
                        # Bug-3 clause: a wave-cancelled executor (e.g. a dust-stopped
                        # fragment) that closed with a fill during the heal window trims
                        # this level's pin -- that base was already traded.
                        self._apply_wave_fill_adjustment(record, intended, level_id, executor, side)
                        continue
                    status = getattr(executor, "status", None)
                    if status in live_statuses:
                        live_executor = executor
                        break
                    if status == RunnableStatus.SHUTTING_DOWN:
                        placed_elsewhere = True  # placed; being stopped by another path
                        continue
                    close_ts = getattr(executor, "close_timestamp", None)
                    if close_ts is not None and close_ts >= record["issued_ts"]:
                        placed_elsewhere = True  # placed then closed (fill/cancel) -- success
                # Re-read the pin: a fill adjustment above may have shrunk (or consumed) it.
                intended_amount = intended.get(level_id, intended_amount)
                if intended_amount <= Decimal("0"):
                    satisfied.append(level_id)  # pin fully consumed by fills -- success
                    continue
                if live_executor is not None:
                    live_amount = self._d(getattr(live_executor.config, "amount", "0") or "0")
                    if ratio > Decimal("0") and live_amount < intended_amount * ratio:
                        # Size mismatch (a preflight-resized fragment slipped through): stop it
                        # and keep the level in the intent so it retries at pinned full size.
                        if allow_repropose and live_executor.id not in self._reconcile_stop_ids:
                            self._reconcile_stop_ids.add(live_executor.id)
                            self._record_refresh_wave_cancels(side, [live_executor], now, accumulate=True)
                            self.logger().warning(
                                f"{self.config.id}: stopping under-sized {side_name} order at "
                                f"{level_id}: live amount {live_amount} < "
                                f"{ratio} * intended {intended_amount}. The level retries at "
                                "full size once the cancel settles."
                            )
                            self._emit_structured(
                                "range_ladder_reconcile_dust_stop",
                                side=side_name,
                                level_id=level_id,
                                live_amount=str(live_amount),
                                intended_amount=str(intended_amount),
                                min_fill_ratio=str(ratio),
                                satisfied_ratio=str(ratio),
                            )
                    else:
                        satisfied.append(level_id)
                elif placed_elsewhere:
                    satisfied.append(level_id)
                else:
                    missing.append(level_id)
            for level_id in satisfied:
                intended.pop(level_id, None)
            if not intended:
                # Every intended level materialized (or was consumed) -- wave resolved.
                self._refresh_wave[side_name] = None
                continue

            if not allow_repropose or settling:
                continue
            dirty = self._buy_side_dirty if side_name == "buy" else self._sell_side_dirty
            if dirty:
                continue  # a newer trigger owns this side; it supersedes the pending intent
            if self._wave_cancels_in_flight(side_name):
                continue  # our own dust stops (or the wave's cancels) are still closing
            if now < record["next_retry_ts"]:
                continue  # backoff between heal attempts
            if record["attempts"] >= int(self.config.reconcile_max_attempts):
                if not record["cap_warned"]:
                    record["cap_warned"] = True
                    self.logger().warning(
                        f"{self.config.id}: intended-vs-live reconciliation for the "
                        f"{side_name} side reached the retry cap "
                        f"({self.config.reconcile_max_attempts} attempts) with "
                        f"{len(intended)} level(s) still unplaced {sorted(intended)} "
                        f"(preflight drops seen: {record['preflight_drops']}). MANUAL "
                        "ATTENTION NEEDED -- retries stop until a newer refresh supersedes "
                        f"(or the wave expires after {self.REFRESH_WAVE_TTL_SECONDS:.0f}s)."
                    )
                    self._emit_structured(
                        "range_ladder_reconcile_retry_cap",
                        side=side_name,
                        attempts=record["attempts"],
                        missing_levels=sorted(intended),
                        preflight_drops=record["preflight_drops"],
                    )
                continue
            plan = self._plan_buy_book() if side == TradeType.BUY else self._plan_sell_book()
            if not plan:
                self._refresh_wave[side_name] = None
                continue  # nothing fundable/eligible anymore (regime/budget moved on)

            record["attempts"] += 1
            record["next_retry_ts"] = now + float(self.config.reconcile_retry_seconds)
            # Reconcile-spin fix (bug 2): re-arm the post-cancel balance gate for THIS attempt.
            # The gate + forced _update_balances() were one-shot per wave, so once the first
            # refresh raced ahead of the exchange reflecting the freed funds, every later
            # attempt placed ungated against the same stale snapshot. Re-opening here makes the
            # next tick request a fresh balance snapshot and hold placement until the freed
            # collateral is actually visible (or this attempt's own gate window elapses).
            if record.get("cancelled_ids") and record.get("released", Decimal("0")) > Decimal("0"):
                record["balance_refresh_ts"] = None
                record["balance_gate_done"] = False
                record["balance_confirmed"] = False
                # Fire a FRESH balance refresh now (sets balance_refresh_ts) so this tick's
                # create pass gates on the new snapshot instead of placing against the stale one.
                self._maybe_request_post_cancel_balance_refresh(side_name, record, now)
            age = now - record["issued_ts"]
            self._mark_side_dirty(side_name, "ladder_reconcile")
            self.logger().info(
                f"{self.config.id}: re-proposing {len(missing)} missing {side_name} level(s) "
                f"{sorted(missing)} (deferral age {age:.1f}s, attempt {record['attempts']}/"
                f"{self.config.reconcile_max_attempts}, preflight_drops="
                f"{record['preflight_drops']})."
            )
            self._emit_structured(
                "range_ladder_intended_vs_live_heal",
                side=side_name,
                missing_levels=sorted(missing),
                attempt=record["attempts"],
                deferral_age_s=round(age, 3),
                planned_levels=len(plan),
                preflight_drops=record["preflight_drops"],
            )
            # Backward-compatible event: when the WHOLE issuance vanished (no live level at
            # all on this side), this is exactly the previous round's lost-creates case.
            side_has_any_live = any(
                self._executor_side(e) == side
                for e in self._order_executors_active_or_shutting_down()
            )
            if not side_has_any_live:
                self._emit_structured(
                    "range_ladder_deferred_creates_reproposed",
                    side=side_name,
                    deferred_count=record["issued_count"],
                    deferral_age_s=round(age, 3),
                    attempt=record["attempts"],
                    planned_levels=len(plan),
                )

    def _side_free_budget_funds_a_level(self, side_name: str) -> bool:
        """True when the side's FREE budget alone could fund at least one full level at/above
        min_order_quote (buy: free quote; sell: free base x reference price). Used by the
        under-deployment backstop to tell 'idle collateral stranded' from 'fully deployed'."""
        p = self.processed_data or {}
        min_quote = Decimal(self.config.min_order_quote)
        if side_name == "buy":
            free_quote = self._d(p.get("free_buy_budget_quote", "0"), "0")
            return free_quote >= min_quote
        free_base = self._d(p.get("free_sell_budget_base", "0"), "0")
        ref_price = self._d(p.get("best_bid", "0"), "0")
        if ref_price <= Decimal("0"):
            ref_price = self._d(p.get("best_ask", "0"), "0")
        if ref_price <= Decimal("0"):
            return False
        return free_base * ref_price >= min_quote

    def _side_free_budget_value(self, side_name: str) -> Decimal:
        """The side-relevant FREE budget (buy: quote, sell: base) -- the value whose change
        resets the underdeployed-watchdog noop backoff (fire/skip loop fix rule 2)."""
        p = self.processed_data or {}
        if side_name == "buy":
            return self._d(p.get("free_buy_budget_quote", "0"), "0")
        return self._d(p.get("free_sell_budget_base", "0"), "0")

    def _reset_underdeployed_episode(self, side_name: str):
        """End the side's under-deployment episode: clear the timer, the once-per-episode
        suppression latch and the pending fresh-balance check. The noop backoff streak is
        deliberately NOT cleared here -- it resets on a free-budget change or when a forced
        refresh actually does work (both handled at their own sites)."""
        self._side_underdeployed_since[side_name] = None
        self._underdeployed_suppressed_logged[side_name] = False
        self._underdeployed_fresh_balance_ts[side_name] = None

    def _note_underdeployed_forced_refresh_noop(self, side_name: str):
        """Fire/skip loop fix rule 2 (2026-07-12): the watchdog forced a re-center and the
        planner skipped it as noop_or_dust -> the residual is ACCEPTED dust. Reset the
        under-deployment timer and double the next fire's threshold (2x per consecutive
        noop, capped at 8x) for this unchanged free budget; any budget change resets the
        backoff at evaluation time in _run_empty_side_watchdog."""
        self._underdeployed_noop_streak[side_name] += 1
        self._underdeployed_noop_budget[side_name] = self._side_free_budget_value(side_name)
        self._reset_underdeployed_episode(side_name)

    def _request_underdeployed_balance_refresh(self, side_name: str):
        """Fire/skip loop fix rule 4: on the FIRST fire of an under-deployment episode,
        request a fresh connector balance snapshot before forcing the re-center. Same
        best-effort contract as _maybe_request_post_cancel_balance_refresh: a connector
        without _update_balances (or no running loop) is skipped silently."""
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            updater = getattr(connector, "_update_balances", None)
            if callable(updater):
                result = updater()
                if asyncio.iscoroutine(result):
                    try:
                        asyncio.get_running_loop()
                        asyncio.ensure_future(result)
                    except RuntimeError:
                        result.close()  # no running loop (unit test): don't leak the coroutine
            self._emit_structured(
                "range_ladder_underdeployed_balance_refresh_requested",
                side=side_name,
            )
        except Exception as e:
            self.logger().debug(
                f"{self.config.id}: underdeployed-watchdog balance refresh failed: {e}"
            )

    def _run_empty_side_watchdog(self, now: float):
        """Deadlock / under-deployment watchdog (fix 3 + reconcile-spin fix bug 5).

        EMPTY-SIDE (original): a side with NO live/shutting-down order executors whose effective
        budget can fund a rebuild (plan non-empty) is forced dirty after
        empty_side_watchdog_seconds, so an empty ladder can never sit idle until the 12h global
        timer (the 2026-07-07 deadlock).

        UNDER-DEPLOYED (new terminal backstop): a side that is NOT empty -- it still holds some
        orders, so the empty-side check never fires -- but whose FREE budget could fund at least
        one more full level is forced dirty for a FULL re-center after
        underdeployed_watchdog_seconds. This is the guaranteed recovery path after the
        reconcile retry cap + wave TTL both expire with a few preflight fragments stranding most
        of a side's inventory (2026-07-08: 88% of sell inventory idle 1.5h+).

        Both branches respect an armed per-side cooldown (its lapse re-centers the side anyway;
        cooldowns only arm on fills) and yield while an unresolved refresh wave owns the side
        (so the retry cap stays meaningful -- no order spam after it)."""
        if not self.config.event_refresh_enabled:
            return  # legacy mode re-places from the free budget every cycle by design
        if self._market_data_hard_pause or self._session_expired:
            self._side_empty_since = {"buy": None, "sell": None}
            self._reset_underdeployed_episode("buy")
            self._reset_underdeployed_episode("sell")
            return
        if not self.processed_data or not self.processed_data.get("initialization_ready", True) \
                or not self.processed_data.get("market_data_ready", True):
            return
        if now < self._refresh_quiet_until:
            return  # post-refresh settle window: creates are deliberately paused
        for side_name, side, dirty, cooldown_armed in (
            ("buy", TradeType.BUY, self._buy_side_dirty, self._buy_cooldown_armed),
            ("sell", TradeType.SELL, self._sell_side_dirty, self._sell_cooldown_armed),
        ):
            if not self._side_enabled(side_name):
                # One-sided / wind-down mode: a disabled side is deliberately empty/idle --
                # neither watchdog applies, so skip before any evaluation or WARNING/event
                # emission and reset the side's watchdog state so nothing is stale when the
                # side is re-enabled.
                self._side_empty_since[side_name] = None
                self._reset_underdeployed_episode(side_name)
                continue
            side_executors = [e for e in self._order_executors_active_or_shutting_down()
                              if self._executor_side(e) == side]
            wave_present = self._refresh_wave.get(side_name) is not None

            # -------------------------------------------------- EMPTY-SIDE branch (original)
            if not side_executors and not dirty and not wave_present:
                self._side_underdeployed_since[side_name] = None  # not applicable to empty side
                plan = self._plan_buy_book() if side == TradeType.BUY else self._plan_sell_book()
                if not plan:
                    self._side_empty_since[side_name] = None
                    continue
                if self._side_empty_since[side_name] is None:
                    self._side_empty_since[side_name] = now
                    continue
                empty_for = now - self._side_empty_since[side_name]
                if empty_for < float(self.config.empty_side_watchdog_seconds):
                    continue
                if cooldown_armed:
                    continue  # respected at most once: lapse re-centers this side by itself
                free_buy = self.processed_data.get("free_buy_budget_quote", Decimal("0"))
                free_sell = self.processed_data.get("free_sell_budget_base", Decimal("0"))
                self._mark_side_dirty(side_name, "empty_side_watchdog")
                self._side_empty_since[side_name] = now  # re-arm; no re-fire spam next cycle
                self.logger().warning(
                    f"{self.config.id}: empty-side watchdog fired for {side_name}: the side sat "
                    f"empty for {empty_for:.1f}s with a fundable plan ({len(plan)} level(s)) and "
                    f"no pending trigger. free_buy_budget_quote={free_buy} "
                    f"free_sell_budget_base={free_sell}. Forcing a re-place."
                )
                self._emit_structured(
                    "range_ladder_empty_side_watchdog_fired",
                    side=side_name,
                    empty_for_s=round(empty_for, 3),
                    planned_levels=len(plan),
                    free_buy_budget_quote=str(free_buy),
                    free_sell_budget_base=str(free_sell),
                    watchdog_seconds=self.config.empty_side_watchdog_seconds,
                )
                continue

            # The side is non-empty (or busy): the empty timer never applies here.
            self._side_empty_since[side_name] = None

            # -------------------------------------------- UNDER-DEPLOYED backstop (bug 5)
            if dirty or wave_present or cooldown_armed \
                    or self._wave_cancels_in_flight(side_name) or not side_executors:
                self._reset_underdeployed_episode(side_name)
                continue
            if not self._side_free_budget_funds_a_level(side_name):
                self._reset_underdeployed_episode(side_name)
                continue
            plan = self._plan_buy_book() if side == TradeType.BUY else self._plan_sell_book()
            if not plan:
                self._reset_underdeployed_episode(side_name)
                continue
            # Fire/skip loop fix rule 1+3 (2026-07-12): the watchdog defers to the PLANNER'S
            # OWN noop test. When a forced refresh would reproduce the resting book (same
            # rungs, total within min_order_quote), the side is fully deployed and the
            # residual free budget is accepted dust -- never fire. Production showed 140/140
            # forced re-centers skipped as noop_or_dust because the watchdog's raw
            # free-budget threshold disagreed with this placement test.
            if self._side_refresh_converged(side):
                if not self._underdeployed_suppressed_logged[side_name]:
                    self._underdeployed_suppressed_logged[side_name] = True
                    self.logger().debug(
                        f"{self.config.id}: under-deployment watchdog suppressed for "
                        f"{side_name}: {len(side_executors)} live executor(s) already match "
                        f"the {len(plan)}-level plan (residual free budget is dust)."
                    )
                    self._emit_structured(
                        "range_ladder_watchdog_suppressed_fully_deployed",
                        side=side_name,
                        live_executors=len(side_executors),
                        planned_levels=len(plan),
                        free_buy_budget_quote=str(self.processed_data.get("free_buy_budget_quote", Decimal("0"))),
                        free_sell_budget_base=str(self.processed_data.get("free_sell_budget_base", Decimal("0"))),
                    )
                self._side_underdeployed_since[side_name] = None
                self._underdeployed_fresh_balance_ts[side_name] = None
                continue
            self._underdeployed_suppressed_logged[side_name] = False
            if self._side_underdeployed_since[side_name] is None:
                self._side_underdeployed_since[side_name] = now
                continue
            under_for = now - self._side_underdeployed_since[side_name]
            # Rule 2 backoff: consecutive noop-skipped fires double the threshold (capped at
            # 8x) while the free budget is unchanged; any budget change resets the backoff.
            if self._underdeployed_noop_streak[side_name]:
                snapshot = self._underdeployed_noop_budget[side_name]
                if snapshot is None or self._side_free_budget_value(side_name) != snapshot:
                    self._underdeployed_noop_streak[side_name] = 0
                    self._underdeployed_noop_budget[side_name] = None
            backoff_multiplier = min(2 ** self._underdeployed_noop_streak[side_name], 8)
            if under_for < float(self.config.underdeployed_watchdog_seconds) * backoff_multiplier:
                continue
            # Rule 4: the FIRST fire of an episode first forces a fresh balance snapshot
            # (stale cached budgets were implicated in production -- the loop cleared after
            # a WS reconnect forced a REST refresh) and re-centers only if the condition
            # persists on the refreshed data.
            fresh_ts = self._underdeployed_fresh_balance_ts[side_name]
            if fresh_ts is None:
                self._underdeployed_fresh_balance_ts[side_name] = now
                self._request_underdeployed_balance_refresh(side_name)
                continue
            if (now - fresh_ts) < self._UNDERDEPLOYED_FRESH_BALANCE_GRACE_S:
                continue
            free_buy = self.processed_data.get("free_buy_budget_quote", Decimal("0"))
            free_sell = self.processed_data.get("free_sell_budget_base", Decimal("0"))
            self._mark_side_dirty(side_name, "underdeployed_watchdog")
            self._side_underdeployed_since[side_name] = now  # re-arm; no re-fire spam
            self._underdeployed_fresh_balance_ts[side_name] = None
            self.logger().warning(
                f"{self.config.id}: under-deployment watchdog fired for {side_name}: the side "
                f"held orders but its free budget could fund another full level for "
                f"{under_for:.1f}s with no pending wave/cooldown. "
                f"free_buy_budget_quote={free_buy} free_sell_budget_base={free_sell}. Forcing a "
                "full re-center."
            )
            self._emit_structured(
                "range_ladder_underdeployed_watchdog_fired",
                side=side_name,
                under_for_s=round(under_for, 3),
                live_executors=len(side_executors),
                planned_levels=len(plan),
                free_buy_budget_quote=str(free_buy),
                free_sell_budget_base=str(free_sell),
                watchdog_seconds=self.config.underdeployed_watchdog_seconds,
                backoff_multiplier=backoff_multiplier,
            )

    def _performance_snapshot(self) -> Dict[str, Decimal]:
        realized = Decimal("0")
        unrealized = Decimal("0")
        fees = Decimal("0")
        base_amount = Decimal("0")
        abs_notional_quote = Decimal("0")

        for position in self.positions_held or []:
            try:
                realized += Decimal(position.realized_pnl_quote)
                unrealized += Decimal(position.unrealized_pnl_quote)
                fees += Decimal(position.cum_fees_quote)
                qty = Decimal(position.amount)
                px = Decimal(position.breakeven_price)
                if position.side == TradeType.BUY:
                    base_amount += qty
                else:
                    base_amount -= qty
                abs_notional_quote += qty * px
            except Exception:
                continue

        global_pnl = realized + unrealized - fees
        return {
            "inventory_realized_pnl_quote": realized,
            "inventory_unrealized_pnl_quote": unrealized,
            "inventory_cum_fees_quote": fees,
            "inventory_global_pnl_quote": global_pnl,
            "inventory_net_base_amount": base_amount,
            "inventory_abs_notional_quote": abs_notional_quote,
            # Deprecated alias kept for backward compatibility with any downstream consumers.
            "inventory_gross_base_value_quote": abs_notional_quote,
        }


    def _seed_value_quote(self) -> Decimal:
        """Realized seed value captured at first init (deploy-ceiling floor).

        Falls back to the initial managed-quote + initial-claimed-base value for
        states written before seed_value_quote was persisted.
        """
        if self._state.get("seed_value_quote") is not None:
            return max(Decimal("0"), self._d(self._state.get("seed_value_quote"), "0"))
        initial_managed = self._d(self._state.get("initial_managed_quote"), "0")
        initial_base = self._d(self._state.get("initial_claimed_base_amount"), "0")
        initial_ref = self._d(self._state.get("initial_reference_price"), "0")
        return max(Decimal("0"), initial_managed + initial_base * initial_ref)

    def _compute_deploy_ceiling(self, seed_value_quote: Decimal, managed_fund_value_quote: Decimal) -> Decimal:
        """Ceiling on total deployed fund value.

        Starts at the realized seed value and ratchets up with the fills-only managed
        fund value as the strategy compounds earned profit, hard-capped at
        max_fund_value_quote. It never shrinks deployment below what the fund is
        actually worth (max(seed, managed)) and never exceeds the configured cap.
        """
        floor = max(Decimal("0"), seed_value_quote)
        managed = max(Decimal("0"), managed_fund_value_quote)
        cap = Decimal(self.config.max_fund_value_quote)
        return min(cap, max(floor, managed))

    def _compute_deploy_budgets(
        self,
        *,
        reference_price: Decimal,
        available_quote: Decimal,
        available_base: Decimal,
        active_buy_reserved_quote: Decimal,
        active_sell_reserved_base: Decimal,
        deploy_ceiling: Decimal,
        owned_quote: Optional[Decimal] = None,
        owned_base: Optional[Decimal] = None,
        held_quote: Decimal = Decimal("0"),
        held_base: Decimal = Decimal("0"),
        balance_settling: bool = False,
        record_diagnostics: bool = True,
    ):
        """Size each side's deployable budget, bounded by the deploy ceiling.

        Budget SOURCE (ledger_funded_budgets=True, default): THIS controller's OWN managed-fund
        ledger -- the un-reserved owned quote/base (owned minus its own resting reservations) --
        bounded by the live wallet as a SAFETY FLOOR. This lets many controllers share one
        exchange account with no contention (each spends only what it owns) and lets a controller
        redeploy its own proceeds with no quota change, while never trying to place orders for
        funds not physically free in the wallet. A deposit raises only the floor, never owned, so
        deposit-exclusion is preserved (the budget is capped at owned_*_free).

        Budget SOURCE (ledger_funded_budgets=False, legacy): the raw wallet available balance,
        quota-capped -- byte-for-byte the prior behavior.

        `shared_account_quote_quota`, when set, is an ADDITIONAL hard cap on the buy budget in
        BOTH modes. No fixed base/quote ratio after seed; the COMBINED new deployed value plus
        what is already on the book is throttled (pro-rata) so total deployed never exceeds
        deploy_ceiling.

        Returns (free_buy_budget_quote, free_sell_budget_base, throttle_scale, headroom).
        """
        ref = max(Decimal("0"), reference_price)
        avail_quote = max(Decimal("0"), available_quote)
        avail_base = max(Decimal("0"), available_base)

        # Ledger funding needs the owned figures; without them (legacy or a bare unit-test call)
        # fall back to the wallet-funded path so behavior is unchanged.
        use_ledger = (
            bool(self.config.ledger_funded_budgets)
            and owned_quote is not None
            and owned_base is not None
        )

        if use_ledger:
            owned_quote_free = max(Decimal("0"), Decimal(owned_quote) - max(Decimal("0"), active_buy_reserved_quote))
            owned_base_free = max(Decimal("0"), Decimal(owned_base) - max(Decimal("0"), active_sell_reserved_base))
            # Wallet floor: never size above what is physically free in the wallet.
            buy_budget_quote = min(owned_quote_free, avail_quote)
            sell_budget_base = min(owned_base_free, avail_base)
            # Warn only on a GENUINE shortfall: the ledger owns more than the wallet TOTAL
            # (available + held) can back. Inventory locked in our own resting orders shows up as
            # `held`, not as missing, so it must not trip the warning; and the warning is deferred
            # while balances are settling (a post-fill/post-reconnect race can make the cached wallet
            # transiently stale-low). The budget clamp `min(owned_free, available)` above is unchanged.
            if record_diagnostics:
                self._note_wallet_floor("buy", Decimal(owned_quote), avail_quote, held_quote,
                                        buy_budget_quote, balance_settling)
                self._note_wallet_floor("sell", Decimal(owned_base), avail_base, held_base,
                                        sell_budget_base, balance_settling)
        else:
            # Legacy: raw wallet available (byte-for-byte the prior behavior).
            buy_budget_quote = avail_quote
            sell_budget_base = avail_base

        # shared_account_quote_quota: an additional hard cap on the BUY budget in BOTH modes.
        if self.config.shared_account_quote_quota is not None:
            buy_budget_quote = min(
                buy_budget_quote, max(Decimal("0"), Decimal(self.config.shared_account_quote_quota))
            )

        # Buy-side fee headroom: the exchange holds notional + fee as collateral for a resting
        # buy (NonKYC computes hold_amount = notional + fee), so deploying 100% of the budget
        # makes the cumulative hold exceed available quote by the sum of fees and the last
        # rung(s) reject with insufficient funds. Dividing by (1 + fee_rate) sizes the total
        # buy notional so notional + fee fits the budget exactly. Applies in BOTH funding
        # modes. The sell side is NOT haircut: sell fees are deducted from proceeds, never
        # held as extra collateral.
        fee_rate = max(Decimal("0"), Decimal(self.config.fee_rate))
        buy_fee_headroom_quote = Decimal("0")
        if fee_rate > Decimal("0") and buy_budget_quote > Decimal("0"):
            pre_haircut_budget = buy_budget_quote
            buy_budget_quote = buy_budget_quote / (Decimal("1") + fee_rate)
            buy_fee_headroom_quote = pre_haircut_budget - buy_budget_quote
        if record_diagnostics:
            self._last_buy_fee_headroom_quote = buy_fee_headroom_quote

        active_reserved_value = (
            max(Decimal("0"), active_buy_reserved_quote)
            + max(Decimal("0"), active_sell_reserved_base) * ref
        )
        headroom = max(Decimal("0"), deploy_ceiling - active_reserved_value)
        desired_new_value = buy_budget_quote + sell_budget_base * ref

        throttle_scale = Decimal("1")
        if desired_new_value > headroom and desired_new_value > Decimal("0"):
            throttle_scale = headroom / desired_new_value
            buy_budget_quote = buy_budget_quote * throttle_scale
            sell_budget_base = sell_budget_base * throttle_scale

        return buy_budget_quote, sell_budget_base, throttle_scale, headroom

    def _is_balance_settling(self) -> bool:
        """True while the connector reports a post-fill / post-reconnect REST balance sync in flight.
        Strict identity check (``is True``): a connector without the attribute reports False via the
        default, and an auto-truthy MagicMock attribute (in tests) is NOT mistaken for settling."""
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            return getattr(connector, "is_balance_settling", False) is True
        except Exception:
            return False

    def _connector_ready(self) -> bool:
        """hbpurse P3 (F19): True unless the connector EXPLICITLY reports not-ready. A re-seed
        claims from the live wallet, so a connector still warming up (books/balances not yet
        synced) must not seed the fund from a transient read. Fail-closed: an unreachable
        connector reads NOT ready (defer). A connector that does not expose ``.ready`` (or a test
        MagicMock, whose auto-attribute is never the literal ``False``) reads ready -- the
        plausibility floor (reseed_min_claim_fraction) remains the substantive guard there."""
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
        except Exception:
            return False
        return getattr(connector, "ready", True) is not False

    def _external_order_holds(self) -> Tuple[Decimal, Decimal]:
        """LOG-2' (CSF-V1 Phase 5): (quote_hold, base_hold) locked in untracked (manual /
        external) active exchange orders for this pair, as reported by the connector's
        ``external_order_holds(trading_pair)`` accounting (NonKYC-only for now). Those holds
        sit in the wallet but are legitimately outside the fills-only ledger, so the
        understatement check subtracts them before comparing wallet-held vs ledger-owned.
        Degrades to zeros when the connector does not expose the API (e.g. Kraken) or
        returns anything that is not a finite non-negative Decimal (also keeps MagicMock
        connectors in unit tests from injecting auto-generated values)."""
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            getter = getattr(connector, "external_order_holds", None)
            if not callable(getter):
                return Decimal("0"), Decimal("0")
            holds = getter(self.config.trading_pair)
            if not isinstance(holds, dict):
                return Decimal("0"), Decimal("0")

            def _clean(value) -> Decimal:
                if isinstance(value, Decimal) and value.is_finite() and value >= Decimal("0"):
                    return value
                return Decimal("0")

            return _clean(holds.get("quote")), _clean(holds.get("base"))
        except Exception:
            return Decimal("0"), Decimal("0")

    def _within_fill_settle_grace(self, now: float) -> bool:
        """True within fill_settle_grace_seconds of the last BOOKED fill. Connectors without a
        settling flag (e.g. Kraken, poll-only balances) leave the wallet snapshot one balance
        poll behind a fill; the ledger books instantly, so the gap reads as a false over-claim
        until the wallet re-syncs. Deferring the over-claim checks through this window kills
        that false positive without touching the (conservative) budget clamp."""
        if self._last_fill_booked_ts is None:
            return False
        return (now - self._last_fill_booked_ts) < self.config.fill_settle_grace_seconds

    def _note_wallet_floor(self, side: str, owned: Decimal, available: Decimal, held: Decimal,
                           clamped_budget: Decimal, settling: bool = False):
        """Transition-based diagnostic: warn the FIRST cycle a GENUINE wallet-floor shortfall appears
        on a side, then stay silent until it clears -- no per-cycle spam.

        A shortfall is genuine only when the ledger owns MORE than the wallet TOTAL can back, i.e.
        owned > available + held. Inventory locked in our own resting orders is `held` (not missing),
        so it never trips this; and the check is deferred while balances are settling (a post-fill /
        post-reconnect race can make the cached wallet transiently stale-low). This is purely
        diagnostic -- the budget clamp `min(owned_free, available)` is applied separately and unchanged.
        """
        attr = "_buy_wallet_floor_bound" if side == "buy" else "_sell_wallet_floor_bound"
        total = max(Decimal("0"), available) + max(Decimal("0"), held)
        # Small relative+absolute tolerance so Decimal noise never raises a false alarm.
        tolerance = total * Decimal("0.005") + Decimal("1e-12")
        binds = (not settling) and (owned > total + tolerance)
        was_binding = getattr(self, attr, False)
        if binds and not was_binding:
            self.logger().warning(
                f"{self.config.id}: wallet floor binding on {side} side -- the managed-fund ledger "
                f"owns more ({owned}) than the wallet TOTAL can back (available {available} + held "
                f"{held} = {total}); clamping the {side} budget to {clamped_budget}. Likely an "
                "unsettled deposit, ledger/wallet drift, or an external spend."
            )
            self._emit_structured(
                "range_ladder_wallet_floor_binding",
                side=side,
                owned=str(owned),
                available=str(available),
                held=str(held),
                total=str(total),
                clamped_budget=str(clamped_budget),
                reason="ledger_owned_exceeds_wallet_total",
            )
        # Only update the latch when NOT settling, so a genuine shortfall that first appears during
        # settling still warns on the first post-settle cycle.
        if not settling:
            setattr(self, attr, binds)

    async def update_processed_data(self):
        now = self.market_data_provider.time()
        base_asset, quote_asset = split_hb_trading_pair(self.config.trading_pair)

        try:
            reference_price = self._safe_market_price(PriceType.MidPrice, "reference_price")
            best_bid = self._safe_market_price(PriceType.BestBid, "best_bid")
            best_ask = self._safe_market_price(PriceType.BestAsk, "best_ask")
        except ValueError as e:
            error_message = str(e)
            if self._market_data_unavailable_since is None:
                self._market_data_unavailable_since = now
            self._handle_live_runtime_settings_update()
            unavailable_for = now - self._market_data_unavailable_since
            if self._market_data_hard_pause and unavailable_for < self.config.max_market_data_unavailable_seconds:
                self._market_data_hard_pause = False
                self.logger().warning(
                    f"{self.config.id}: clearing market-data hard pause because the hot-updated threshold "
                    f"({self.config.max_market_data_unavailable_seconds}s) now exceeds the current outage duration "
                    f"({unavailable_for:.1f}s)."
                )
                self._emit_structured(
                    "range_ladder_market_data_hard_pause_cleared",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    reason="threshold_extended",
                    unavailable_for_s=round(unavailable_for, 3),
                    threshold_s=self.config.max_market_data_unavailable_seconds,
                )
            if self._last_market_data_error != error_message:
                self._last_market_data_error = error_message
                self.logger().warning(
                    f"{self.config.id}: market data unavailable or non-finite, pausing order creation: {error_message}"
                )
                self._emit_structured(
                    "range_ladder_market_data_unavailable",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    error=error_message,
                    unavailable_for_s=round(unavailable_for, 3),
                )
            if (
                unavailable_for >= self.config.max_market_data_unavailable_seconds
                and not self._market_data_hard_pause
            ):
                self._market_data_hard_pause = True
                self.logger().warning(
                    f"{self.config.id}: market data has been unavailable for {unavailable_for:.1f}s. "
                    "Entering hard-pause mode and winding down active ladder orders."
                )
                self._emit_structured(
                    "range_ladder_market_data_hard_pause",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    unavailable_for_s=round(unavailable_for, 3),
                    threshold_s=self.config.max_market_data_unavailable_seconds,
                )
            self._set_unavailable_processed_data(
                base_asset=base_asset,
                quote_asset=quote_asset,
                reference_price=Decimal("0"),
                best_bid=Decimal("0"),
                best_ask=Decimal("0"),
                market_data_ready=False,
                market_data_error=error_message,
                initialization_ready=False,
                initialization_blocked_reason="market_data_unavailable",
            )
            self._emit_diagnostic_heartbeat_if_due()
            return

        if self._market_data_unavailable_since is not None:
            recovered_after = now - self._market_data_unavailable_since
            self._emit_structured(
                "range_ladder_market_data_recovered",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                recovered_after_s=round(recovered_after, 3),
                hard_pause_cleared=self._market_data_hard_pause,
            )
            self._market_data_unavailable_since = None
            self._last_market_data_error = None
            if self._market_data_hard_pause:
                self.logger().warning(
                    f"{self.config.id}: market data recovered after hard pause. "
                    "Fresh ladder creation will resume once active orders are clear."
                )
                self._market_data_hard_pause = False

        self._last_market_data_error = None

        initialized = self._ensure_initialized(reference_price)
        self._cleanup_cooldown_bypass()

        if not initialized:
            self._set_unavailable_processed_data(
                base_asset=base_asset,
                quote_asset=quote_asset,
                reference_price=reference_price,
                best_bid=best_bid,
                best_ask=best_ask,
                market_data_ready=True,
                initialization_ready=False,
                initialization_blocked_reason=self._initialization_blocked_reason or "",
            )
            self._emit_diagnostic_heartbeat_if_due()
            return

        # hbpurse P4: purse-journal maintenance runs FIRST among the money steps -- it adopts or
        # bootstraps the journal (one-shot), drains any pending deltas from a degraded window,
        # and retries unsaved content -- so the reseed/booking/re-anchor sites below always see
        # an adopted journal on a healthy cycle. Exception-safe; failures degrade (fail closed).
        self._ensure_purse(reference_price)

        # v13: fill booking moved DOWN to after the balance reads (so the re-seed and the
        # booked owned_* both feed managed_* the same cycle). See the booking call below.

        if self._session_started_ts is None:
            self._session_started_ts = now
            self._emit_structured(
                "range_ladder_session_started",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                max_session_duration_hours=self.config.max_session_duration_hours,
            )

        session_elapsed_s = max(0.0, now - self._session_started_ts)
        self._handle_live_runtime_settings_update()
        session_limit_s = float(self.config.max_session_duration_hours * Decimal("3600"))
        if session_elapsed_s >= session_limit_s:
            if not self._session_expired or self._session_expired_reason != "max_session_duration_reached":
                self._session_expired = True
                self._session_expired_reason = "max_session_duration_reached"
                self._session_expired_logged = False
            if not self._session_expired_logged:
                self._session_expired_logged = True
                self.logger().warning(
                    f"{self.config.id}: maximum session duration reached ({self.config.max_session_duration_hours}h). "
                    "Controller will stop creating new ladder orders and wind down active orders."
                )
                self._emit_structured(
                    "range_ladder_session_expired",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    session_elapsed_s=round(session_elapsed_s, 3),
                    max_session_duration_hours=self.config.max_session_duration_hours,
                )
        elif self._session_expired and self._session_expired_reason == "max_session_duration_reached":
            self._session_expired = False
            self._session_expired_reason = ""
            self._session_expired_logged = False
            self.logger().warning(
                f"{self.config.id}: clearing session-expired state because the hot-updated maximum session duration "
                f"({self.config.max_session_duration_hours}h) now exceeds the current session age "
                f"({session_elapsed_s / 3600:.3f}h)."
            )
            self._emit_structured(
                "range_ladder_session_expiry_cleared",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                session_elapsed_s=round(session_elapsed_s, 3),
                max_session_duration_hours=self.config.max_session_duration_hours,
                reason="threshold_extended",
            )

        current_runtime_signature = self._runtime_config_signature()
        if self._applied_runtime_config_signature is None:
            self._applied_runtime_config_signature = current_runtime_signature
        elif current_runtime_signature != self._applied_runtime_config_signature:
            if self._pending_runtime_config_signature != current_runtime_signature:
                self._pending_runtime_config_signature = current_runtime_signature
                self._config_rebuild_pending = True
                self._config_rebuild_reason = "runtime_config_changed"
                self.logger().warning(
                    f"{self.config.id}: detected hot-updated ladder configuration. "
                    "Active ladder orders will be cancelled and rebuilt immediately."
                )
                self._emit_structured(
                    "range_ladder_runtime_config_changed",
                    connector=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    reason=self._config_rebuild_reason,
                )

        total_quote_balance = self._safe_get_balance(quote_asset)
        total_base_balance = self._safe_get_balance(base_asset)
        available_quote_balance = self._safe_get_available_balance(quote_asset)
        available_base_balance = self._safe_get_available_balance(base_asset)

        # v13 Part C: guarded one-shot managed-fund re-seed from the CURRENT wallet (idempotent
        # per token). Runs before booking so the freshly seeded owned_* feed managed_* this cycle.
        try:
            self._maybe_reseed_fund(reference_price)
        except Exception as e:
            self.logger().exception(f"{self.config.id}: fund re-seed failed")
            self._emit_structured("range_ladder_ledger_update_error", error=str(e))

        # v13 Part A: book fills from our OWN orders' cumulative executed amounts. Runs AFTER the
        # balance reads and BEFORE owned_* is loaded for managed_* below, so the ceiling and the
        # re-anchor see freshly booked values THIS cycle. It mutates and persists owned_*.
        try:
            self._book_fills_from_orders()
        except Exception as e:
            self.logger().exception(f"{self.config.id}: fill booking failed")
            self._emit_structured("range_ladder_ledger_update_error", error=str(e))

        if self.config.event_refresh_enabled:
            # Per-side cooldown + immediate cross-side refresh: a booked fill on one side dirties
            # the OPPOSITE side now and arms its own cooldown; cooldown lapse re-centers the same
            # side once; executor_refresh_time refreshes both. Booking already set the per-cycle
            # fill flags above; this only sets the dirty intents (applied in the action proposals).
            self._evaluate_refresh_triggers(now)
        else:
            # LEGACY (event_refresh_enabled=False): v12/v13 directional recycle windows. A booked
            # fill on one side (a sell fill brought quote in -> deploy to BUYS; a buy fill brought
            # base in -> deploy to SELLS) opens a short cooldown-bypass window on the opposite side.
            # A pure one-sided total change (a deposit/withdrawal) is NOT an order and opens NO
            # window. As a backstop, a TWO-SIDED wallet move with a genuine trade signature may also
            # open a window. Window duration stays recycle_max_latency_seconds.
            base_increase_threshold = (
                self.config.min_order_quote / reference_price if reference_price > Decimal("0") else Decimal("0")
            )
            open_buy_window = self._booked_sell_fill_this_cycle
            open_sell_window = self._booked_buy_fill_this_cycle
            if (
                self._prev_total_quote_balance is not None
                and self._prev_total_base_balance is not None
                and base_increase_threshold > Decimal("0")
            ):
                quote_delta = total_quote_balance - self._prev_total_quote_balance
                base_delta = total_base_balance - self._prev_total_base_balance
                # genuine SELL signature: quote up AND base down -> fund buys
                if quote_delta >= self.config.min_order_quote and base_delta <= -base_increase_threshold:
                    open_buy_window = True
                # genuine BUY signature: base up AND quote down -> fund sells
                if base_delta >= base_increase_threshold and quote_delta <= -self.config.min_order_quote:
                    open_sell_window = True
            if open_buy_window:
                self._recycle_bypass_buy_until = now + self.config.recycle_max_latency_seconds
                self._emit_structured(
                    "range_ladder_recycle_window_opened",
                    side="buy",
                    trigger=("booked_fill" if self._booked_sell_fill_this_cycle else "wallet_two_sided"),
                    window_s=self.config.recycle_max_latency_seconds,
                )
            if open_sell_window:
                self._recycle_bypass_sell_until = now + self.config.recycle_max_latency_seconds
                self._emit_structured(
                    "range_ladder_recycle_window_opened",
                    side="sell",
                    trigger=("booked_fill" if self._booked_buy_fill_this_cycle else "wallet_two_sided"),
                    window_s=self.config.recycle_max_latency_seconds,
                )

        reserve_quote_balance = self._d(self._state.get("reserve_quote_balance"))
        reserve_base_balance = self._d(self._state.get("reserve_base_balance"))

        # Use controller-owned ledger instead of wallet-derived totals (freshly booked above)
        owned_quote = self._d(self._state.get("owned_quote"), "0")
        owned_base = self._d(self._state.get("owned_base"), "0")

        # v14: defer all ledger/wallet over-claim reconciliation (re-anchor + warnings) while the
        # connector's balances are still settling. Right after a fill books or a WS reconnect the
        # cached wallet can be transiently stale-low, which would falsely read as an over-claim.
        # v15: connectors without a settling flag (poll-only balances, e.g. Kraken) get the same
        # protection from a time-based grace window after each booked fill.
        balance_settling = self._is_balance_settling() or self._within_fill_settle_grace(now)

        # v12 Issue 1: self-heal a persistently over-claimed ledger by re-anchoring DOWN to
        # wallet truth. Runs right after owned_* are loaded and BEFORE managed_* are computed
        # so the corrected values flow into the deploy ceiling and all reporting THIS cycle.
        # Only ever correct downward (the over-claimed side); a wallet that exceeds the ledger
        # is legitimate under the self-balance model (idle reserve, deposits, un-booked
        # proceeds) and stays a no-op. The booking loop's downward math is untouched -- this
        # is the safety net for fills that loop misses.
        # hbpurse P1 (F4/CLA-M01): trigger and cut share the SAME baseline -- the TOTAL
        # wallet, per asset. reserve_* is stale by construction (written only at init and
        # reseed; nothing updates it on a deposit/withdrawal) and is arithmetic-inert in
        # every path that mutates owned_*: it stays persisted and reported for diagnostics
        # only. The old cut clamped to total - reserve, so a withdrawn reserve plus a small
        # over-claim collapsed the fund by the entire stale reserve (600->170 instead of
        # 600->570). The warn-only diagnostics below keep their existing formulas.
        reanchor_quote_overclaim = max(Decimal("0"), owned_quote - total_quote_balance)
        reanchor_base_overclaim = max(Decimal("0"), owned_base - total_base_balance)
        reanchor_overclaim_quote = reanchor_quote_overclaim + reanchor_base_overclaim * reference_price
        if balance_settling:
            # Defer the over-claim self-heal while balances are settling -- do not touch the grace
            # timer; it resumes next cycle once the wallet has synced.
            pass
        elif reanchor_overclaim_quote > self.config.ledger_reconcile_threshold_quote:
            if self._overclaim_since is None:
                self._overclaim_since = now
            elif (now - self._overclaim_since) >= self.config.ledger_overclaim_reanchor_seconds:
                # Per-asset cut to wallet truth: each side is clamped only by its OWN total,
                # so a quote-side over-claim can never drag owned_base below its own bound.
                new_owned_quote = max(Decimal("0"), min(owned_quote, total_quote_balance))
                new_owned_base = max(Decimal("0"), min(owned_base, total_base_balance))
                if new_owned_quote < owned_quote or new_owned_base < owned_base:
                    # hbpurse P2 (CDX-M01): persist owned_* AND the re-anchor visibility/offset
                    # metadata in ONE committed candidate. Build the metadata mutation set read-only,
                    # merge owned_*, and commit. Only on a DURABLE save do we adopt the cut (reassign
                    # owned_*, announce it, clear the grace timer). If the save fails, owned_* stay at
                    # their OLD values, NO reanchored event is emitted (nothing durably happened), and
                    # _overclaim_since is left ARMED so the next cycle (grace already elapsed) retries
                    # the cut promptly.
                    mutations = self._build_reanchor_mutations(
                        now=now,
                        old_owned_quote=owned_quote, old_owned_base=owned_base,
                        new_owned_quote=new_owned_quote, new_owned_base=new_owned_base,
                        overclaim_quote=reanchor_overclaim_quote,
                        wallet_quote_total=total_quote_balance,
                        wallet_base_total=total_base_balance,
                    )
                    mutations["owned_quote"] = str(new_owned_quote)
                    mutations["owned_base"] = str(new_owned_base)
                    if self._commit_state(mutations, reason="reanchor"):
                        self.logger().warning(
                            f"{self.config.id}: re-anchoring over-claimed ledger to wallet. "
                            f"owned_quote {owned_quote}->{new_owned_quote} owned_base {owned_base}->{new_owned_base}"
                        )
                        self._emit_structured(
                            "range_ladder_ledger_reanchored",
                            old_owned_quote=str(owned_quote), new_owned_quote=str(new_owned_quote),
                            old_owned_base=str(owned_base), new_owned_base=str(new_owned_base),
                            # Existing keys keep their keys; they now report the cut baseline,
                            # which P1 made the total wallet (no reserve subtraction).
                            wallet_derived_quote=str(total_quote_balance),
                            wallet_derived_base=str(total_base_balance),
                            wallet_quote_total=str(total_quote_balance),
                            wallet_base_total=str(total_base_balance),
                            cut_quote=str(owned_quote - new_owned_quote),
                            cut_base=str(owned_base - new_owned_base),
                            reserve_quote_balance=str(reserve_quote_balance),
                            reserve_base_balance=str(reserve_base_balance),
                            overclaim_quote=str(reanchor_overclaim_quote),
                            grace_seconds=self.config.ledger_overclaim_reanchor_seconds,
                        )
                        # hbpurse P4: journal the re-anchor (state committed first). A cut
                        # larger than dust (min_order_quote, valued at the reference price) is
                        # an "undeclared_outflow" awaiting operator classification; smaller
                        # cuts are "drift". Either way the loss is SURFACED in the permanent
                        # record, never silently absorbed.
                        reanchor_cut_value = (
                            max(Decimal("0"), owned_quote - new_owned_quote)
                            + max(Decimal("0"), owned_base - new_owned_base) * reference_price
                        )
                        reanchor_dust = max(Decimal("0"), self.config.min_order_quote)
                        self._purse_append_record(
                            "reanchor",
                            {
                                "old_owned_quote": str(owned_quote),
                                "old_owned_base": str(owned_base),
                                "new_owned_quote": str(new_owned_quote),
                                "new_owned_base": str(new_owned_base),
                                "overclaim_quote": str(reanchor_overclaim_quote),
                                "classification": (
                                    "undeclared_outflow"
                                    if reanchor_cut_value > reanchor_dust else "drift"
                                ),
                                "wallet_quote_total": str(total_quote_balance),
                                "wallet_base_total": str(total_base_balance),
                            },
                        )
                        owned_quote, owned_base = new_owned_quote, new_owned_base
                        self._overclaim_since = None
                    # else: commit failed -> leave _overclaim_since armed for a prompt retry.
                else:
                    # No actual cut (both sides already at/under wallet) -> clear the grace timer.
                    self._overclaim_since = None
        else:
            self._overclaim_since = None

        managed_quote_total = max(Decimal("0"), owned_quote)
        managed_base_total = max(Decimal("0"), owned_base)
        managed_fund_value_quote = managed_quote_total + managed_base_total * reference_price

        # Reconciliation alert (self-balance model):
        # Under the self-balance model, deployment INTENTIONALLY tracks the live wallet,
        # so the wallet legitimately exceeds the fills-only ledger (idle reserve, later
        # deposits, un-booked fill proceeds). That positive surplus is EXPECTED and must
        # NOT spam warnings. The only genuine accounting fault is the inverse: the ledger
        # believing it owns MORE than the wallet physically holds (an over-claim), which
        # would cause the controller to size orders against money that isn't there.
        # v12 Issue 1: single threshold source -- the same config value gates the re-anchor
        # above and this warning. Once re-anchored, owned_* <= wallet truth so the over-claim
        # below computes to zero and this warning falls silent on its own.
        RECONCILIATION_ALERT_THRESHOLD_QUOTE = self.config.ledger_reconcile_threshold_quote
        wallet_derived_quote = max(Decimal("0"), total_quote_balance - reserve_quote_balance)
        wallet_derived_base = max(Decimal("0"), total_base_balance - reserve_base_balance)
        ledger_quote_drift = wallet_derived_quote - owned_quote
        ledger_base_drift = wallet_derived_base - owned_base
        # Over-claim: ledger value beyond what the TOTAL wallet can back.
        quote_overclaim = max(Decimal("0"), owned_quote - total_quote_balance)
        base_overclaim = max(Decimal("0"), owned_base - total_base_balance)
        ledger_overclaim_quote = quote_overclaim + base_overclaim * reference_price
        overclaim_above_threshold = ledger_overclaim_quote > RECONCILIATION_ALERT_THRESHOLD_QUOTE
        now_ts = self.market_data_provider.time()
        should_warn = False
        # Defer the over-claim warning while balances settle (a post-fill/reconnect race can read as a
        # false over-claim). LOG-8 (Phase 5): additionally, a short persistence grace -- a WS balance
        # delta can land ~1s before the fill event reaches the ledger, producing a one-evaluation
        # over-claim that the ledger self-heals; warn only when the over-claim persists longer than
        # OVERCLAIM_WARNING_GRACE_SECONDS or across two consecutive (non-settling) evaluations.
        # During settling the persistence state is frozen (neither advanced nor reset), so a genuine
        # over-claim first seen while settling resumes counting on the first post-settle cycle.
        if overclaim_above_threshold and not balance_settling:
            if self._overclaim_warn_since is None:
                self._overclaim_warn_since = now_ts
            self._overclaim_warn_streak += 1
            overclaim_persisted = (
                (now_ts - self._overclaim_warn_since) >= self.OVERCLAIM_WARNING_GRACE_SECONDS
                or self._overclaim_warn_streak >= 2
            )
            if overclaim_persisted:
                if not self._last_drift_above_threshold:
                    should_warn = True
                elif (now_ts - self._last_drift_warning_time) >= self._drift_warning_interval:
                    should_warn = True
            self._last_drift_above_threshold = overclaim_persisted
        elif not balance_settling:
            self._overclaim_warn_since = None
            self._overclaim_warn_streak = 0
            self._last_drift_above_threshold = False
        if should_warn:
            self._last_drift_warning_time = now_ts
            self.logger().warning(
                f"{self.config.id}: ledger over-claim detected — the fills-only ledger believes it "
                f"holds more than the wallet physically contains. "
                f"owned_quote={owned_quote} total_quote={total_quote_balance} "
                f"owned_base={owned_base} total_base={total_base_balance} "
                f"overclaim_quote={ledger_overclaim_quote}"
            )
            self._emit_structured(
                "range_ladder_reconciliation_overclaim",
                owned_quote=str(owned_quote),
                total_quote_balance=str(total_quote_balance),
                wallet_derived_quote=str(wallet_derived_quote),
                drift_quote=str(ledger_quote_drift),
                owned_base=str(owned_base),
                total_base_balance=str(total_base_balance),
                wallet_derived_base=str(wallet_derived_base),
                drift_base=str(ledger_base_drift),
                overclaim_quote=str(ledger_overclaim_quote),
            )

        # Ledger-understatement diagnostic (the INVERSE of the over-claim): a missed final
        # SELL fill understates owned_quote, and the v12 re-anchor is deliberately downward-
        # only, so understated proceeds strand outside the fund silently. This surfaces a
        # SUSTAINED wallet-over-ledger surplus for visibility. DIAGNOSTIC ONLY -- the ledger
        # is never auto-corrected upward: a legitimate idle reserve or deposit also produces
        # surplus, so this is a visibility aid, not an error.
        # LOG-2' (Phase 5): wallet balance locked in the operator's MANUAL (untracked) open
        # orders is real and visible to the connector's external-holds accounting, but it is
        # legitimately outside the fills-only ledger -- production showed the identical 20.5
        # USDT of orphan holds reported as a chronic "understatement" by every controller on
        # the account. Subtract those holds from the wallet side before comparing; the
        # warning stays intact for residual drift above the existing threshold. Connectors
        # without the API (e.g. Kraken) degrade to zeros == current behavior.
        external_quote_hold, external_base_hold = self._external_order_holds()
        ledger_surplus_quote = (
            max(Decimal("0"), wallet_derived_quote - external_quote_hold - owned_quote)
            + max(Decimal("0"), wallet_derived_base - external_base_hold - owned_base) * reference_price
        )
        if balance_settling:
            # Defer while balances settle -- the persistence timer is neither advanced nor
            # reset, so a genuine surplus first seen during settling resumes counting on the
            # first post-settle cycle.
            pass
        elif ledger_surplus_quote > RECONCILIATION_ALERT_THRESHOLD_QUOTE:
            if self._understatement_since is None:
                self._understatement_since = now_ts
            elif (now_ts - self._understatement_since) >= self.LEDGER_UNDERSTATEMENT_PERSISTENCE_SECONDS:
                # Growth gate (2026-07-12): a STABLE surplus (reserve/deposit) warns exactly
                # once, when first detected -- production re-warned every 5 minutes on a flat
                # surplus (272+ per pair, 85% of warning volume). Re-warn only when the
                # surplus GROWS past the baseline by more than the growth threshold AND a
                # fill has been booked since the baseline was set (the message's own advice:
                # "investigate only if this grew after fills"). A growth warning moves the
                # baseline to the new value.
                growth_threshold = self.config.understatement_growth_threshold_quote
                if growth_threshold is None:
                    growth_threshold = RECONCILIATION_ALERT_THRESHOLD_QUOTE
                if self._understatement_baseline is None:
                    should_warn = True
                    warn_kind = "baseline"
                else:
                    fill_since_baseline = (
                        self._last_fill_booked_ts is not None
                        and self._last_fill_booked_ts > self._understatement_baseline_ts
                    )
                    grew = ledger_surplus_quote > (self._understatement_baseline + growth_threshold)
                    should_warn = grew and fill_since_baseline
                    warn_kind = "growth_after_fill"
                if should_warn:
                    previous_baseline = self._understatement_baseline
                    self._understatement_baseline = ledger_surplus_quote
                    self._understatement_baseline_ts = now_ts
                    self._last_understatement_warning_time = now_ts
                    self._understatement_last_diag_ts = now_ts
                    grew_note = (
                        "" if previous_baseline is None
                        else f" The surplus GREW from the {previous_baseline} baseline after a fill —"
                             " this is the pattern that indicates a missed fill."
                    )
                    self.logger().warning(
                        f"{self.config.id}: possible ledger understatement — the wallet has held "
                        f"{ledger_surplus_quote} quote more than the fills-only ledger owns for over "
                        f"{self.LEDGER_UNDERSTATEMENT_PERSISTENCE_SECONDS:.0f}s. "
                        f"owned_quote={owned_quote} wallet_derived_quote={wallet_derived_quote} "
                        f"owned_base={owned_base} wallet_derived_base={wallet_derived_base}."
                        f"{grew_note} "
                        "This is expected if you hold reserve/deposits; investigate only if this "
                        "grew after fills (a missed fill leaves proceeds stranded outside the fund). "
                        "This warning will not repeat unless the surplus grows after a fill."
                    )
                    self._emit_structured(
                        "range_ladder_ledger_understatement_suspected",
                        owned_quote=str(owned_quote),
                        owned_base=str(owned_base),
                        wallet_derived_quote=str(wallet_derived_quote),
                        wallet_derived_base=str(wallet_derived_base),
                        surplus_quote=str(ledger_surplus_quote),
                        threshold_quote=str(RECONCILIATION_ALERT_THRESHOLD_QUOTE),
                        persistence_seconds=self.LEDGER_UNDERSTATEMENT_PERSISTENCE_SECONDS,
                        warn_kind=warn_kind,
                        baseline_quote=str(previous_baseline) if previous_baseline is not None else "",
                        external_holds_quote=str(external_quote_hold),
                        external_holds_base=str(external_base_hold),
                    )
                elif (now_ts - self._understatement_last_diag_ts) >= self.LEDGER_UNDERSTATEMENT_DIAG_INTERVAL_SECONDS:
                    # Silent at WARNING level; keep the jsonl trail alive at a reduced
                    # cadence so offline analysis retains visibility of the flat surplus.
                    self._understatement_last_diag_ts = now_ts
                    self._emit_structured(
                        "range_ladder_ledger_understatement_suspected",
                        owned_quote=str(owned_quote),
                        owned_base=str(owned_base),
                        wallet_derived_quote=str(wallet_derived_quote),
                        wallet_derived_base=str(wallet_derived_base),
                        surplus_quote=str(ledger_surplus_quote),
                        threshold_quote=str(RECONCILIATION_ALERT_THRESHOLD_QUOTE),
                        persistence_seconds=self.LEDGER_UNDERSTATEMENT_PERSISTENCE_SECONDS,
                        warn_kind="flat_no_warning",
                        baseline_quote=str(self._understatement_baseline),
                        external_holds_quote=str(external_quote_hold),
                        external_holds_base=str(external_base_hold),
                    )
        else:
            self._understatement_since = None
            self._understatement_baseline = None
            self._understatement_baseline_ts = 0.0

        self._cycles_seen += 1

        # hbpurse P5: declared-flow confirmation (quiet-window gated) then the wallet-observation
        # checkpoint. Runs AFTER booking (so the quiet-window sees this cycle's fill flags) and
        # AFTER the re-anchor/reseed sites (so a same-cycle event arms the checkpoint via the due
        # flag). The flow appends may arm the checkpoint, so confirm the flow FIRST. Both are
        # exception-safe (a purse failure degrades; it never crashes the cycle).
        try:
            self._maybe_confirm_declared_flow(
                reference_price, total_quote_balance, total_base_balance, balance_settling
            )
        except Exception as e:
            self.logger().exception(f"{self.config.id}: declared-flow confirmation failed")
            self._emit_structured("range_ladder_flow_error", error=str(e))
        try:
            self._maybe_append_checkpoint(reference_price, now)
        except Exception as e:
            self.logger().exception(f"{self.config.id}: purse checkpoint append failed")
            self._emit_structured("range_ladder_checkpoint_error", error=str(e))

        # Refresh-wave bookkeeping (TTL + resolution only; re-propose runs in
        # determine_executor_actions where it may re-mark a side dirty in time for the
        # stop/create pass of the same tick).
        self._reconcile_refresh_waves(now, allow_repropose=False)

        active_buy_reserved_quote = self._active_reserved_quote_for_buys()
        active_sell_reserved_base = self._active_reserved_base_for_sells()

        # Self-balance deployment model:
        #   - The fund ledger (owned_quote/owned_base) is fills-only and invariant to deposits
        #     (a transfer is not an order, so v13 booking never touches it). It grows with
        #     realized success and shrinks on withdrawal of fund money (via the v12 re-anchor).
        #   - Deployment each cycle sizes from the LIVE available wallet balance,
        #     bounded by a growth ceiling that starts at the realized seed value and
        #     compounds with the managed fund value, hard-capped at max_fund_value_quote.
        #   - No fixed base/quote ratio after seed: each side deploys what it holds;
        #     the combined deployed value is throttled to the ceiling.
        # This makes idle reserve and fill proceeds usable on the next cycle without ever
        # deleting the state file. (Deposits are deliberately NOT pulled into trading -- to
        # change the managed baseline, re-seed via reseed_fund_from_wallet_once or re-init.)
        #
        # v13 NOTE (realized vs. unrealized): managed_fund_value_quote marks held base at the
        # CURRENT reference_price, so the ceiling moves with UNREALIZED price action on held
        # inventory as well as with realized round-trip profit. This existing market-value
        # behavior is intentionally preserved; switch to realized-only PnL only if explicitly
        # asked. (Surfaced here so the operator can decide later.)
        seed_value_quote = self._seed_value_quote()
        deploy_ceiling = self._compute_deploy_ceiling(seed_value_quote, managed_fund_value_quote)

        # Wallet inventory locked in resting orders ("held") backs the ledger just like available cash,
        # so the wallet-floor warning must compare owned against available + held (not available alone).
        held_quote = max(Decimal("0"), total_quote_balance - available_quote_balance)
        held_base = max(Decimal("0"), total_base_balance - available_base_balance)

        # Refresh-wave budget credits (fix 1). Ledger side: the EXACT reservations of the
        # wave's cancelled executors still live/shutting down (they inflate active_*_reserved
        # until the cancel completes -- subtract them so owned_*_free sees the release
        # immediately). Wallet side: the CACHED available lags the exchange by up to a balance
        # poll after a cancel releases collateral -- credit up to the recorded release against
        # the CACHED hold (min(released, held)); as the cache refreshes, held shrinks and the
        # credit self-cancels, so nothing is ever double-counted in any settle ordering.
        buy_wave = self._refresh_wave.get("buy")
        sell_wave = self._refresh_wave.get("sell")
        wave_ledger_credit_quote = self._wave_still_held("buy")
        wave_ledger_credit_base = self._wave_still_held("sell")
        wave_wallet_credit_quote = (
            min(buy_wave["released"], held_quote) if buy_wave is not None else Decimal("0")
        )
        wave_wallet_credit_base = (
            min(sell_wave["released"], held_base) if sell_wave is not None else Decimal("0")
        )
        self._wave_ledger_credit_quote = wave_ledger_credit_quote
        self._wave_ledger_credit_base = wave_ledger_credit_base

        free_buy_budget_quote, free_sell_budget_base, throttle_scale, deploy_headroom = self._compute_deploy_budgets(
            reference_price=reference_price,
            available_quote=available_quote_balance + wave_wallet_credit_quote,
            available_base=available_base_balance + wave_wallet_credit_base,
            active_buy_reserved_quote=max(Decimal("0"), active_buy_reserved_quote - wave_ledger_credit_quote),
            active_sell_reserved_base=max(Decimal("0"), active_sell_reserved_base - wave_ledger_credit_base),
            deploy_ceiling=deploy_ceiling,
            owned_quote=owned_quote,
            owned_base=owned_base,
            held_quote=held_quote,
            held_base=held_base,
            balance_settling=balance_settling,
        )

        # INFO-log the effective refresh budget per active wave (latched on value change so a
        # short wave logs a handful of lines, not one per tick).
        if buy_wave is not None or sell_wave is not None:
            raw_buy, raw_sell, _, _ = self._compute_deploy_budgets(
                reference_price=reference_price,
                available_quote=available_quote_balance,
                available_base=available_base_balance,
                active_buy_reserved_quote=active_buy_reserved_quote,
                active_sell_reserved_base=active_sell_reserved_base,
                deploy_ceiling=deploy_ceiling,
                owned_quote=owned_quote,
                owned_base=owned_base,
                held_quote=held_quote,
                held_base=held_base,
                balance_settling=balance_settling,
                record_diagnostics=False,
            )
            for side_name, wave, raw_free, effective, released in (
                ("buy", buy_wave, raw_buy, free_buy_budget_quote,
                 buy_wave["released"] if buy_wave is not None else Decimal("0")),
                ("sell", sell_wave, raw_sell, free_sell_budget_base,
                 sell_wave["released"] if sell_wave is not None else Decimal("0")),
            ):
                if wave is None:
                    continue
                log_signature = (str(raw_free), str(released), str(effective))
                if wave["last_log"] != log_signature:
                    wave["last_log"] = log_signature
                    self.logger().info(
                        f"{self.config.id}: refresh budget ({side_name}): free={raw_free} + "
                        f"released_reservations={released} = effective={effective}"
                    )

        # Un-reserved owned figures (the ledger-funded budget source), surfaced for diagnostics so
        # shared-account behavior is observable: owned_*_free vs the wallet available_*.
        owned_quote_free = max(Decimal("0"), owned_quote - active_buy_reserved_quote)
        owned_base_free = max(Decimal("0"), owned_base - active_sell_reserved_base)

        # cap_factor is the throttle scale applied this cycle (1.0 = no throttle).
        cap_factor = throttle_scale
        # deployable_*_total feed the placement loops as the stable per-cycle base.
        deployable_quote_total = free_buy_budget_quote
        deployable_base_total = free_sell_budget_base

        initial_managed_quote = self._d(self._state.get("initial_managed_quote"))
        initial_claimed_base_amount = self._d(self._state.get("initial_claimed_base_amount"))
        initial_reference_price = self._d(self._state.get("initial_reference_price"), "1")
        initial_fund_value_quote = initial_managed_quote + (initial_claimed_base_amount * initial_reference_price)
        fund_growth_quote = managed_fund_value_quote - initial_fund_value_quote

        perf = self._performance_snapshot()
        reconciliation_gap_quote = fund_growth_quote - perf["inventory_global_pnl_quote"]

        if (
            not self.positions_held
            and self._cycles_seen >= 5
            and not self._positions_empty_warning_emitted
        ):
            self._positions_empty_warning_emitted = True
            self.logger().warning(
                f"{self.config.id}: positions_held is still empty after {self._cycles_seen} cycles. "
                "Inventory PnL metrics may remain zero until the connector/orchestrator reports held positions."
            )
            self._emit_structured(
                "range_ladder_positions_tracking_warning",
                cycles_seen=self._cycles_seen,
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
            )

        # LOG-6: regime hysteresis. A raw regime that differs from the confirmed one must
        # HOLD for regime_dwell_seconds before the switch is confirmed (announced, emitted
        # and reported in processed_data). The first-ever observation confirms immediately.
        # Fill booking and all safety paths above never consult the regime, so a fill that
        # lands during the dwell books normally.
        raw_regime = self._current_price_regime(reference_price)
        confirmed_change = False
        if self._last_price_regime is None:
            confirmed_change = True
        elif raw_regime == self._last_price_regime:
            self._pending_price_regime = None
            self._pending_regime_since = None
        else:
            if raw_regime != self._pending_price_regime:
                self._pending_price_regime = raw_regime
                self._pending_regime_since = now
            if (now - self._pending_regime_since) >= float(self.config.regime_dwell_seconds):
                confirmed_change = True
        if confirmed_change:
            self._pending_price_regime = None
            self._pending_regime_since = None
            if raw_regime in {"below_buy_range", "above_sell_range"}:
                self.logger().warning(
                    f"{self.config.id}: price regime changed to {raw_regime} at {reference_price}. "
                    "The market is currently outside the configured ladder range."
                )
            self._emit_structured(
                "range_ladder_price_regime_changed",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                previous_regime=self._last_price_regime or "",
                new_regime=raw_regime,
                reference_price=str(reference_price),
            )
            self._last_price_regime = raw_regime
        price_regime = self._last_price_regime

        # hbpurse P4 (F13/F9/F1): inception purse metrics + epoch markers, computed AFTER the
        # booking/re-anchor sites so this cycle's records are reflected.
        purse_block = self._purse_status_block(reference_price)

        self.processed_data = {
            "purse": purse_block,
            "reference_price": reference_price,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "base_asset": base_asset,
            "quote_asset": quote_asset,
            "total_quote_balance": total_quote_balance,
            "total_base_balance": total_base_balance,
            "available_quote_balance": available_quote_balance,
            "available_base_balance": available_base_balance,
            "reserve_quote_balance": reserve_quote_balance,
            "reserve_base_balance": reserve_base_balance,
            "managed_quote_total": managed_quote_total,
            "managed_base_total": managed_base_total,
            "managed_fund_value_quote": managed_fund_value_quote,
            "cap_factor": cap_factor,
            "seed_value_quote": seed_value_quote,
            "deploy_ceiling_quote": deploy_ceiling,
            "deploy_headroom_quote": deploy_headroom,
            "deployable_quote_total": deployable_quote_total,
            "deployable_base_total": deployable_base_total,
            "active_buy_reserved_quote": active_buy_reserved_quote,
            "active_sell_reserved_base": active_sell_reserved_base,
            "free_buy_budget_quote": free_buy_budget_quote,
            "free_sell_budget_base": free_sell_budget_base,
            "buy_fee_headroom_quote": self._last_buy_fee_headroom_quote,
            "ledger_surplus_quote": ledger_surplus_quote,
            "refresh_wave_release_buy_quote": buy_wave["released"] if buy_wave is not None else Decimal("0"),
            "refresh_wave_release_sell_base": sell_wave["released"] if sell_wave is not None else Decimal("0"),
            "ledger_funded_budgets": bool(self.config.ledger_funded_budgets),
            "owned_quote_free": owned_quote_free,
            "owned_base_free": owned_base_free,
            "blocked_level_ids": self._recently_closed_level_ids(),
            "initial_fund_value_quote": initial_fund_value_quote,
            "fund_growth_quote": fund_growth_quote,
            "reconciliation_gap_quote": reconciliation_gap_quote,
            "price_regime": price_regime,
            "config_rebuild_pending": self._config_rebuild_pending,
            "state_migrated_from_version": self._state_migrated_from_version,
            "market_data_ready": True,
            "market_data_error": "",
            "market_data_unavailable_duration_s": Decimal("0"),
            "market_data_hard_pause": self._market_data_hard_pause,
            "initialization_ready": True,
            "initialization_blocked_reason": "",
            "session_elapsed_s": Decimal(str(session_elapsed_s)),
            "session_expired": self._session_expired,
            "session_expired_reason": self._session_expired_reason,
            "max_session_duration_hours": self.config.max_session_duration_hours,
            "max_market_data_unavailable_seconds": self.config.max_market_data_unavailable_seconds,
            "max_fund_value_quote": Decimal(self.config.max_fund_value_quote),
            "reservation_sources_buy": dict(self._buy_reservation_sources),
            "reservation_sources_sell": dict(self._sell_reservation_sources),
            **self._refresh_status_fields(now),
            **perf,
        }

        if not self._startup_logged:
            self._startup_logged = True
            self.logger().info(
                f"First cycle for {self.config.id}: "
                f"{base_asset} avail={available_base_balance:.8f} total={total_base_balance:.8f} | "
                f"{quote_asset} avail={available_quote_balance:.8f} total={total_quote_balance:.8f}"
            )
            self._emit_structured(
                "range_ladder_live_run_started",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                diagnostic_log_path=self.diagnostic_log_path,
                state_file_abs=str(self.state_path_abs),
                max_session_duration_hours=self.config.max_session_duration_hours,
                max_market_data_unavailable_seconds=self.config.max_market_data_unavailable_seconds,
            )

        self.logger().debug(
            f"Cycle {self.config.id}: mid={reference_price} bid={best_bid} ask={best_ask} "
            f"managed_fund={managed_fund_value_quote} free_buy={free_buy_budget_quote} "
            f"free_sell={free_sell_budget_base} pnl={perf['inventory_global_pnl_quote']} "
            f"recon_gap={reconciliation_gap_quote} regime={price_regime} "
            f"rebuild_pending={self._config_rebuild_pending} session_expired={self._session_expired} "
            f"market_data_hard_pause={self._market_data_hard_pause}"
        )
        self._emit_structured(
            "range_ladder_cycle",
            connector=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            mid_price=str(reference_price),
            best_bid=str(best_bid),
            best_ask=str(best_ask),
            managed_quote_total=str(managed_quote_total),
            managed_base_total=str(managed_base_total),
            managed_fund_value_quote=str(managed_fund_value_quote),
            free_buy_budget_quote=str(free_buy_budget_quote),
            account_available_quote_cap=str(available_quote_balance),
            controller_quota_quote=(
                None if self.config.shared_account_quote_quota is None
                else str(self.config.shared_account_quote_quota)
            ),
            free_sell_budget_base=str(free_sell_budget_base),
            inventory_global_pnl_quote=str(perf["inventory_global_pnl_quote"]),
            reconciliation_gap_quote=str(reconciliation_gap_quote),
            active_executors=len(self._active_order_executors()),
            price_regime=price_regime,
            config_rebuild_pending=str(self._config_rebuild_pending),
            session_expired=str(self._session_expired),
            market_data_hard_pause=str(self._market_data_hard_pause),
        )

        # v12 Part B: store this cycle's TOTAL balances for next-cycle delta comparison.
        # Only reached on a fully-processed cycle (the market-data-unavailable and
        # not-initialized early returns above intentionally do not advance these, so a
        # transient outage never fabricates a spurious delta on recovery).
        self._prev_total_quote_balance = total_quote_balance
        self._prev_total_base_balance = total_base_balance

        # Zero-level deadlock watchdog (fix 3): runs AFTER processed_data is assembled so the
        # plan/budget checks see THIS cycle's effective budgets.
        self._run_empty_side_watchdog(now)

        # hbpurse P4: end-of-cycle backstop for the `purse_initialized` bridge marker (normally
        # it piggybacks on the first money commit; a quiet cycle commits it here).
        self._finalize_purse_marker()

        self._emit_diagnostic_heartbeat_if_due()


    def _find_executor_by_id(self, executor_id: str):
        """Find an executor by its ID from the controller's executors."""
        for executor in self.executors_info:
            if executor.id == executor_id:
                return executor
        return None

    def _executor_side_by_id(self, executor_id: str) -> Optional[TradeType]:
        """Side of the executor with this id, or None when the id does not resolve (a stop
        action can race an executors_info refresh; a missing executor is neither side and
        must not crash the cycle)."""
        executor = self._find_executor_by_id(executor_id)
        if executor is None:
            return None
        return self._executor_side(executor)

    def determine_executor_actions(self) -> List[ExecutorAction]:
        # One-sided / wind-down mode: fire the once-per-transition side disabled/re-enabled
        # info events (the flags are hot-updatable and read live everywhere else).
        self._track_side_enable_transitions()

        # v12 Issue 3: reset the side-specific defer flags every cycle so a cycle with no
        # stops never inherits a stale defer from a previous one.
        self._defer_buy_creates_this_cycle = False
        self._defer_sell_creates_this_cycle = False

        # Fix 4: BEFORE the stop/create pass, resolve refresh waves and re-propose rebuilds
        # whose creates the orchestrator dropped (may re-mark a side dirty for this tick).
        event_mode = bool(self.config.event_refresh_enabled)
        now = self.market_data_provider.time()
        self._reconcile_refresh_waves(now, allow_repropose=event_mode)

        actions: List[ExecutorAction] = []
        stop_actions = self.stop_actions_proposal()
        actions.extend(stop_actions)

        # v12 Issue 3: if we are stopping executors this cycle, defer create decisions only
        # for the SIDE(S) that have stops -- a stop on one side must not block creates on the
        # other. This still prevents sizing against stale reservations from soon-to-be-
        # cancelled orders on the SAME side (the original compression rationale).
        if stop_actions:
            has_buy_stops = any(
                self._executor_side_by_id(a.executor_id) == TradeType.BUY
                for a in stop_actions
                if hasattr(a, 'executor_id')
            )
            has_sell_stops = any(
                self._executor_side_by_id(a.executor_id) == TradeType.SELL
                for a in stop_actions
                if hasattr(a, 'executor_id')
            )
            self._defer_buy_creates_this_cycle = has_buy_stops
            self._defer_sell_creates_this_cycle = has_sell_stops
            if has_buy_stops or has_sell_stops:
                self._emit_structured(
                    "range_ladder_create_deferred_for_stops",
                    buy_stops=has_buy_stops,
                    sell_stops=has_sell_stops,
                    stop_count=len(stop_actions),
                )
        # Do NOT return early: fall through so the unaffected side can still place this cycle.
        actions.extend(self.create_actions_proposal())
        return actions

    @staticmethod
    def _price_level_token(price: Decimal) -> str:
        normalized = format(price.normalize(), "f")
        if "." in normalized:
            normalized = normalized.rstrip("0").rstrip(".")
        return normalized or "0"

    def _buy_level_id(self, idx: int) -> str:
        return f"buy_{self._price_level_token(self.config.buy_prices[idx])}"

    def _sell_level_id(self, idx: int) -> str:
        return f"sell_{self._price_level_token(self.config.sell_prices[idx])}"

    def _buy_oob_level_id(self) -> str:
        # Constant id with the side prefix kept so prefix-based logic (recycle bypass,
        # side detection) treats the exit like any other buy level.
        return "buy_oob"

    def _sell_oob_level_id(self) -> str:
        return "sell_oob"

    def _can_place_buy_level(self, price: Decimal) -> bool:
        if not self.config.passive_order_placement:
            return True
        return price < self.processed_data["best_bid"]

    def _can_place_sell_level(self, price: Decimal) -> bool:
        if not self.config.passive_order_placement:
            return True
        return price > self.processed_data["best_ask"]

    def _emit_compression_event_if_changed(
        self,
        side: str,
        candidate_indexes: List[int],
        kept_indexes: List[int],
        total_budget,
    ):
        if side == "buy":
            level_id_fn = self._buy_level_id
            price_list = self.config.buy_prices
            signature_attr = "_last_buy_compression_signature"
            event_type = "range_ladder_buy_levels_compressed_for_min_notional"
            budget_field = "free_buy_budget_quote"
            budget_asset = self.processed_data.get("quote_asset", "")
        else:
            level_id_fn = self._sell_level_id
            price_list = self.config.sell_prices
            signature_attr = "_last_sell_compression_signature"
            event_type = "range_ladder_sell_levels_compressed_for_min_notional"
            budget_field = "free_sell_budget_base"
            budget_asset = self.processed_data.get("base_asset", "")

        candidate_level_ids = [level_id_fn(idx) for idx in candidate_indexes]
        kept_level_ids = [level_id_fn(idx) for idx in kept_indexes]
        dropped_indexes = [idx for idx in candidate_indexes if idx not in set(kept_indexes)]
        dropped_prices = [str(price_list[idx]) for idx in dropped_indexes]

        if not dropped_indexes:
            setattr(self, signature_attr, None)
            return

        signature = (tuple(candidate_level_ids), tuple(kept_level_ids))
        if getattr(self, signature_attr) == signature:
            return

        setattr(self, signature_attr, signature)
        self.logger().info(
            f"{self.config.id}: compressed {side} ladder for min notional. "
            f"dropped_prices={dropped_prices} kept_levels={kept_level_ids} "
            f"{budget_field}={total_budget} min_order_quote={self.config.min_order_quote}"
        )
        self._emit_structured(
            event_type,
            dropped_prices=dropped_prices,
            dropped_level_ids=[level_id_fn(idx) for idx in dropped_indexes],
            kept_level_ids=kept_level_ids,
            min_order_quote=str(self.config.min_order_quote),
            **{budget_field: str(total_budget), "budget_asset": budget_asset},
        )

    # ---------------------------------------------------------------- exchange-minimum gate
    # v15: the connector's quantize_order_amount only snaps to the size quantum — it does NOT
    # zero amounts below the exchange's min_order_size (that is only enforced connector-side at
    # order creation, where it raises and burns executor retries). The controller must therefore
    # enforce the exchange trading rule itself. One shared feasibility gate is used by the
    # compression, the create path and the planner so the three can never drift.

    def _exchange_trading_rule(self):
        """The connector's TradingRule for our pair, or None when unavailable (e.g. mocked
        provider in tests, or rules not yet fetched)."""
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            rules = getattr(connector, "trading_rules", None)
            if not isinstance(rules, dict):
                return None
            return rules.get(self.config.trading_pair)
        except Exception:
            return None

    @staticmethod
    def _rule_decimal(rule, attr: str) -> Decimal:
        """A TradingRule numeric field as a positive finite Decimal, else 0 (missing, NaN, Inf
        and unparsable values all mean 'no exchange constraint')."""
        try:
            value = Decimal(str(getattr(rule, attr, 0) or 0))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal("0")
        return value if value.is_finite() and value > Decimal("0") else Decimal("0")

    def _exchange_min_order_size(self) -> Decimal:
        """Exchange minimum order amount in BASE units (0 when unknown)."""
        rule = self._exchange_trading_rule()
        if rule is None:
            return Decimal("0")
        return self._rule_decimal(rule, "min_order_size")

    def _exchange_min_notional(self) -> Decimal:
        """Exchange minimum order value in QUOTE units (0 when unknown). Takes the stricter of
        min_notional_size and min_order_value — connectors populate one or the other."""
        rule = self._exchange_trading_rule()
        if rule is None:
            return Decimal("0")
        return max(self._rule_decimal(rule, "min_notional_size"),
                   self._rule_decimal(rule, "min_order_value"))

    def _level_quantization_failure(self, qamount: Decimal, qprice: Decimal) -> Optional[str]:
        """Single feasibility gate for a quantized level. Returns a reason string when the level
        cannot be placed (zero amount, below config min notional, or below the EXCHANGE minimum
        order size / notional), or None when the level is feasible."""
        if qamount <= Decimal("0"):
            return "quantized_amount_zero"
        if qamount < self._exchange_min_order_size():
            return "below_exchange_min_order_size"
        notional = qamount * qprice
        if notional < self.config.min_order_quote:
            return "notional_below_min"
        if notional < self._exchange_min_notional():
            return "below_exchange_min_notional"
        return None

    def _compress_buy_level_indexes_for_min_notional(
        self,
        candidate_indexes: List[int],
        total_quote_budget: Decimal,
    ) -> List[int]:
        """
        Concentrate the available budget into the nearest kept buy levels.

        Drop the farthest (lowest-priced) eligible buy levels until every kept level
        can be seeded above min_order_quote, RE-NORMALIZING the weights over the kept
        subset so the available budget is fully deployed across the levels we keep
        (nearest first). A budget that can fund at least one level always keeps at
        least one level -- it never strands a small balance by spreading it across
        far levels that each fall below min notional.
        """
        kept_indexes = list(candidate_indexes)
        if total_quote_budget < self.config.min_order_quote:
            return []

        while kept_indexes:
            # Concentrate: each kept level's allocation is its weight RE-NORMALIZED
            # over the currently-kept subset, so the whole budget is deployed across
            # the nearest levels. This must match the placement loop in
            # _create_buy_actions.
            kept_weight_total = sum(self.config.normalized_buy_weights[idx] for idx in kept_indexes)
            if kept_weight_total <= Decimal("0"):
                return []

            all_kept_levels_feasible = True
            for idx in kept_indexes:
                level_weight = self.config.normalized_buy_weights[idx] / kept_weight_total
                level_quote = total_quote_budget * level_weight
                # Quantization-aware feasibility: simulate what _build_buy_executor_action does
                price = self.config.buy_prices[idx]
                quantized_price = Decimal(
                    self.market_data_provider.quantize_order_price(
                        self.config.connector_name, self.config.trading_pair, price
                    )
                )
                if quantized_price <= Decimal("0"):
                    all_kept_levels_feasible = False
                    break
                amount = level_quote / quantized_price
                quantized_amount = Decimal(
                    self.market_data_provider.quantize_order_amount(
                        self.config.connector_name, self.config.trading_pair, amount
                    )
                )
                if self._level_quantization_failure(quantized_amount, quantized_price) is not None:
                    all_kept_levels_feasible = False
                    break

            if all_kept_levels_feasible:
                return kept_indexes

            kept_indexes.pop()  # drop lowest / farthest buy level first

        return []

    def _compress_sell_level_indexes_for_min_notional(
        self,
        candidate_indexes: List[int],
        total_base_budget: Decimal,
    ) -> List[int]:
        """
        Concentrate the available base inventory into the nearest kept sell levels.

        Mirrors buy-side compression: drop the farthest (highest-priced) eligible sell
        levels until every kept level clears min_order_quote, RE-NORMALIZING the weights
        over the kept subset so the available base is fully deployed across the nearest
        sell levels (340, 345, ... first). A budget that can fund one level keeps one.
        """
        kept_indexes = list(candidate_indexes)
        if total_base_budget <= Decimal("0"):
            return []

        while kept_indexes:
            # Concentrate: each kept level's allocation is its weight RE-NORMALIZED
            # over the currently-kept subset. This must match the placement loop in
            # _create_sell_actions.
            kept_weight_total = sum(self.config.normalized_sell_weights[idx] for idx in kept_indexes)
            if kept_weight_total <= Decimal("0"):
                return []

            all_kept_levels_feasible = True
            for idx in kept_indexes:
                level_weight = self.config.normalized_sell_weights[idx] / kept_weight_total
                level_base = total_base_budget * level_weight
                # Quantization-aware feasibility: simulate what _build_sell_executor_action does
                price = self.config.sell_prices[idx]
                quantized_price = Decimal(
                    self.market_data_provider.quantize_order_price(
                        self.config.connector_name, self.config.trading_pair, price
                    )
                )
                quantized_amount = Decimal(
                    self.market_data_provider.quantize_order_amount(
                        self.config.connector_name, self.config.trading_pair, level_base
                    )
                )
                if self._level_quantization_failure(quantized_amount, quantized_price) is not None:
                    all_kept_levels_feasible = False
                    break

            if all_kept_levels_feasible:
                return kept_indexes

            kept_indexes.pop()  # drop highest / farthest sell level first

        return []



    def _build_buy_executor_action(
        self,
        *,
        idx: int,
        level_id: str,
        price: Decimal,
        order_quote: Decimal,
        remaining_quote_before: Decimal,
        kept_buy_indexes: List[int],
        passive_execution_strategy: ExecutionStrategy,
        pinned_base: Optional[Decimal] = None,
    ):
        quantized_price = Decimal(
            self.market_data_provider.quantize_order_price(self.config.connector_name, self.config.trading_pair, price)
        )
        # Reconcile-spin fix: a heal re-proposes the PINNED base amount exactly (no re-sizing
        # from a shrunken budget). Otherwise size from the allocated quote as usual.
        amount = pinned_base if pinned_base is not None else order_quote / quantized_price
        quantized_amount = self._quantize_amount_down(amount)
        notional = quantized_amount * quantized_price
        failure_reason = self._level_quantization_failure(quantized_amount, quantized_price)
        if failure_reason is not None:
            self._emit_structured(
                "range_ladder_buy_level_skipped_post_quantization",
                level_id=level_id,
                raw_price=str(price),
                quantized_price=str(quantized_price),
                raw_amount=str(amount),
                quantized_amount=str(quantized_amount),
                notional=str(notional),
                min_order_quote=str(self.config.min_order_quote),
                exchange_min_order_size=str(self._exchange_min_order_size()),
                allocated_quote=str(order_quote),
                reason=failure_reason,
            )
            return None, Decimal("0")
        executor_config = OrderExecutorConfig(
            timestamp=self.market_data_provider.time(),
            level_id=level_id,
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            side=TradeType.BUY,
            amount=quantized_amount,
            price=quantized_price,
            execution_strategy=passive_execution_strategy,
        )
        self._emit_structured(
            "range_ladder_buy_action",
            level_id=level_id,
            price=str(quantized_price),
            amount=str(quantized_amount),
            notional_quote=str(notional),
            remaining_quote_before=str(remaining_quote_before),
            compressed_buy_levels=[self._buy_level_id(i) for i in kept_buy_indexes],
        )
        return CreateExecutorAction(
            controller_id=self.config.id,
            executor_config=executor_config,
            min_fill_ratio=self._action_min_fill_ratio("buy"),
        ), notional

    def _build_sell_executor_action(
        self,
        *,
        idx: int,
        level_id: str,
        price: Decimal,
        order_base: Decimal,
        remaining_base_before: Decimal,
        kept_sell_indexes: List[int],
        passive_execution_strategy: ExecutionStrategy,
        pinned_base: Optional[Decimal] = None,
    ):
        quantized_price = Decimal(
            self.market_data_provider.quantize_order_price(self.config.connector_name, self.config.trading_pair, price)
        )
        # Reconcile-spin fix: a heal re-proposes the PINNED base amount exactly.
        base_to_place = pinned_base if pinned_base is not None else order_base
        quantized_amount = self._quantize_amount_down(base_to_place)
        notional = quantized_amount * quantized_price
        failure_reason = self._level_quantization_failure(quantized_amount, quantized_price)
        if failure_reason is not None:
            self._emit_structured(
                "range_ladder_sell_level_skipped_post_quantization",
                level_id=level_id,
                raw_price=str(price),
                quantized_price=str(quantized_price),
                raw_amount=str(order_base),
                quantized_amount=str(quantized_amount),
                notional=str(notional),
                min_order_quote=str(self.config.min_order_quote),
                exchange_min_order_size=str(self._exchange_min_order_size()),
                allocated_base=str(order_base),
                reason=failure_reason,
            )
            return None, Decimal("0")
        executor_config = OrderExecutorConfig(
            timestamp=self.market_data_provider.time(),
            level_id=level_id,
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            side=TradeType.SELL,
            amount=quantized_amount,
            price=quantized_price,
            execution_strategy=passive_execution_strategy,
        )
        self._emit_structured(
            "range_ladder_sell_action",
            level_id=level_id,
            price=str(quantized_price),
            amount=str(quantized_amount),
            notional_quote=str(notional),
            remaining_base_before=str(remaining_base_before),
            compressed_sell_levels=[self._sell_level_id(i) for i in kept_sell_indexes],
        )
        return CreateExecutorAction(
            controller_id=self.config.id,
            executor_config=executor_config,
            min_fill_ratio=self._action_min_fill_ratio("sell"),
        ), quantized_amount

    def _action_min_fill_ratio(self, side_name: str) -> Optional[Decimal]:
        """min_fill_ratio carried on create actions so the budget preflight DROPS (for
        full-size retry) instead of resizing an order to dust.

        Reconcile-spin fix: while a cancel wave's freed collateral is NOT yet confirmed in the
        connector's cached balance (gate active, or the gate opened only by TIMEOUT against a
        still-stale snapshot), wave creates go ALL-OR-NONE (ratio 1) so a preflight resize
        DROPS instead of leaving a fragment -- resize-to-fragment during that stale window is
        exactly what stranded 88% of inventory on 2026-07-08. Once the freed funds are visible
        (balance_confirmed), normal resize behavior at preflight_min_fill_ratio resumes.
        Returns None only when the dust guard is disabled and no stale window is active."""
        if self._wave_stale_suspected(side_name):
            return Decimal("1")
        ratio = Decimal(self.config.preflight_min_fill_ratio)
        return ratio if ratio > Decimal("0") else None

    def _wave_stale_suspected(self, side_name: str) -> bool:
        """True while this side has a cancel wave whose freed collateral has not yet been
        confirmed visible in the connector's cached available balance. Covers both the gate-
        active window and a gate that opened by timeout with the balance still stale.

        Tied to the post-cancel gate: with the gate disabled (timeout <= 0) the operator has
        opted out of the wait-for-balance protection, so the all-or-none resize suppression is
        off too and the normal preflight_min_fill_ratio applies."""
        if int(self.config.post_cancel_balance_timeout_seconds) <= 0:
            return False
        record = self._refresh_wave.get(side_name)
        return bool(record and record.get("cancelled_ids")
                    and record.get("released", Decimal("0")) > Decimal("0")
                    and not record.get("balance_confirmed"))

    def _check_plan_budget_invariant(self, side_name: str, planned_total: Decimal,
                                     budget: Decimal, context: str):
        """Safety-net invariant (2026-07-08 addendum): a side's planned/issued amounts must
        never exceed its effective budget (quote notional for buys, base for sells). The
        planner sizes FROM the budget, so this is expected to always hold -- a violation
        means an upstream sizing bug. WARNING + structured event only, rate-limited; NEVER
        blocks the refresh (placement stays bounded by the create loop and the budget
        preflight)."""
        epsilon = max(Decimal("1e-9"), budget * Decimal("1e-6"))
        if planned_total <= budget + epsilon:
            return
        now = self.market_data_provider.time()
        if (now - self._plan_invariant_last_warn.get(side_name, 0.0)) < self._drift_warning_interval:
            return
        self._plan_invariant_last_warn[side_name] = now
        self.logger().warning(
            f"{self.config.id}: PLAN/BUDGET INVARIANT VIOLATION ({side_name}, {context}): "
            f"planned={planned_total} exceeds the effective budget={budget} by "
            f"{planned_total - budget}. Placement remains bounded by the create loop and the "
            "budget preflight -- investigate the sizing math."
        )
        self._emit_structured(
            "range_ladder_plan_budget_invariant_violation",
            side=side_name,
            context=context,
            planned_total=str(planned_total),
            budget=str(budget),
            excess=str(planned_total - budget),
        )

    def _heal_scope_levels(self, side_name: str) -> Optional[Set[str]]:
        """When this side's dirty reason is a reconciliation heal, the set of level ids the
        rebuild may place (the still-unsatisfied intent); None for a normal full rebuild."""
        reason = self._buy_dirty_reason if side_name == "buy" else self._sell_dirty_reason
        if reason != "ladder_reconcile":
            return None
        record = self._refresh_wave.get(side_name)
        if not record or not record.get("intended"):
            return None
        return set(record["intended"].keys())

    def _create_pinned_heal_actions(self, side_name: str, heal_scope: Set[str]) -> List[CreateExecutorAction]:
        """Reconcile-spin fix (bug 3): a heal rebuild re-proposes ONLY the still-missing
        intended levels, each at its PINNED base amount -- never re-planned or re-normalized
        from the (shrunken) current budget, which was the 2026-07-08 moving-target bug that
        inflated the far rungs every attempt. Eligibility (blocked / passivity / quantization)
        is still enforced; a level that is temporarily ineligible stays in the intent and is
        retried later. No budget clamp here: an unaffordable pinned order is DROPPED whole by
        the budget preflight (min_fill_ratio=1 during the stale window) and retried at full
        size, so a fragment can never be created."""
        side = TradeType.BUY if side_name == "buy" else TradeType.SELL
        record = self._refresh_wave.get(side_name)
        intended: Dict[str, Decimal] = (record or {}).get("intended") or {}
        blocked_levels: Set[str] = self.processed_data["blocked_level_ids"]
        passive_execution_strategy = self._passive_execution_strategy()
        prices = self.config.buy_prices if side == TradeType.BUY else self.config.sell_prices
        actions: List[CreateExecutorAction] = []
        placed_levels: List[str] = []
        for idx, price in enumerate(prices):
            level_id = self._buy_level_id(idx) if side == TradeType.BUY else self._sell_level_id(idx)
            if level_id not in heal_scope:
                continue
            pinned = intended.get(level_id)
            if pinned is None or pinned <= Decimal("0"):
                continue
            if level_id in blocked_levels:
                continue
            can_place = (self._can_place_buy_level(price) if side == TradeType.BUY
                         else self._can_place_sell_level(price))
            if not can_place:
                continue
            if side == TradeType.BUY:
                action, _ = self._build_buy_executor_action(
                    idx=idx, level_id=level_id, price=price,
                    order_quote=pinned * price, remaining_quote_before=Decimal("0"),
                    kept_buy_indexes=sorted(
                        i for i in range(len(self.config.buy_prices))
                        if self._buy_level_id(i) in heal_scope),
                    passive_execution_strategy=passive_execution_strategy,
                    pinned_base=pinned,
                )
            else:
                action, _ = self._build_sell_executor_action(
                    idx=idx, level_id=level_id, price=price,
                    order_base=pinned, remaining_base_before=Decimal("0"),
                    kept_sell_indexes=sorted(
                        i for i in range(len(self.config.sell_prices))
                        if self._sell_level_id(i) in heal_scope),
                    passive_execution_strategy=passive_execution_strategy,
                    pinned_base=pinned,
                )
            if action is not None:
                actions.append(action)
                placed_levels.append(level_id)
        if actions:
            self._emit_structured(
                "range_ladder_pinned_heal_placement",
                side=side_name,
                levels=placed_levels,
                pinned_amounts={lvl: str(intended[lvl]) for lvl in placed_levels},
            )
        return actions

    # ---------------------------------------------------------------- per-side refresh planner
    # The planner mirrors the create path's eligibility (passive filter) + compression + weight
    # distribution + quantization PURELY (no events, no actions). It answers "what book would a
    # fresh rebuild of this side rest right now?" -- used by the no-op/dust guard (skip churn when
    # the rebuild reproduces the resting book) and the dirty-clear convergence check. A unit test
    # cross-checks the planner against the live create path on a fresh build so they never drift.

    def _side_rebuild_budget_quote(self) -> Decimal:
        """Quote a fresh BUY rebuild would deploy: the side's current free budget PLUS the quote
        that cancelling its own resting buys would return to availability (the ceiling already
        bounds free + reserved). This matches the budget the create path will actually see once
        the side's resting orders are cancelled. `free` is already fee-haircut by
        _compute_deploy_budgets; the reserved add-back gets the same haircut, because once the
        resting notional (and its fee hold) returns to the wallet it is re-haircut before
        redeployment. Reapply the shared-account quota to the combined budget, with the
        same fee headroom as placement: the free-budget cap alone does not constrain
        the reservations added back here."""
        p = self.processed_data or {}
        free = self._d(p.get("free_buy_budget_quote", "0"), "0")
        reserved = self._d(p.get("active_buy_reserved_quote", "0"), "0")
        # A refresh wave's cancelled-but-still-closing reservations were already credited
        # into `free` by the budget computation -- exclude them from the add-back so the
        # rebuild never counts the same reservation twice.
        reserved = max(Decimal("0"), reserved - self._wave_ledger_credit_quote)
        fee_rate = max(Decimal("0"), Decimal(self.config.fee_rate))
        fee_factor = Decimal("1") + fee_rate
        budget = max(Decimal("0"), free + reserved / fee_factor)
        if self.config.shared_account_quote_quota is not None:
            quota = max(Decimal("0"), Decimal(self.config.shared_account_quote_quota))
            budget = min(budget, quota / fee_factor)
        return budget

    def _side_rebuild_budget_base(self) -> Decimal:
        """Base a fresh SELL rebuild would deploy (free + this side's own resting reservation)."""
        p = self.processed_data or {}
        free = self._d(p.get("free_sell_budget_base", "0"), "0")
        reserved = self._d(p.get("active_sell_reserved_base", "0"), "0")
        # Exclude the wave's already-credited reservations (see _side_rebuild_budget_quote).
        reserved = max(Decimal("0"), reserved - self._wave_ledger_credit_base)
        return max(Decimal("0"), free + reserved)

    def _quantize_amount_down(self, amount: Decimal) -> Decimal:
        """Plan/budget invariant fix rule 1 (2026-07-12): exchange amount quantization must
        never round a planned amount UP -- a sum of rounded-up levels can exceed the budget
        (DASH-USDT: +0.008%). Core connectors floor already; this guards a provider that
        rounds-to-nearest by stepping the probe down until the result is <= the target.
        Returns 0 when no on-grid amount <= the target can be found."""
        if amount <= Decimal("0"):
            return Decimal("0")
        q = self._d(self.market_data_provider.quantize_order_amount(
            self.config.connector_name, self.config.trading_pair, amount), "0")
        if q <= amount:
            return q
        step_guess = q - amount
        probe = amount
        for _ in range(8):
            probe = probe - step_guess
            if probe <= Decimal("0"):
                return Decimal("0")
            q = self._d(self.market_data_provider.quantize_order_amount(
                self.config.connector_name, self.config.trading_pair, probe), "0")
            if q <= amount:
                return q
            step_guess *= 2
        return Decimal("0")

    def _quantize_buy_level(self, price: Decimal, order_quote: Decimal):
        """Pure quantization mirror of _build_buy_executor_action; returns (qamount, notional,
        qprice) or None when the level is infeasible (zero amount / sub-min-notional)."""
        qprice = self._d(self.market_data_provider.quantize_order_price(
            self.config.connector_name, self.config.trading_pair, price), "0")
        if qprice <= Decimal("0"):
            return None
        qamount = self._quantize_amount_down(order_quote / qprice)
        notional = qamount * qprice
        if self._level_quantization_failure(qamount, qprice) is not None:
            return None
        return qamount, notional, qprice

    def _quantize_sell_level(self, price: Decimal, order_base: Decimal):
        """Pure quantization mirror of _build_sell_executor_action."""
        qprice = self._d(self.market_data_provider.quantize_order_price(
            self.config.connector_name, self.config.trading_pair, price), "0")
        qamount = self._quantize_amount_down(order_base)
        notional = qamount * qprice
        if self._level_quantization_failure(qamount, qprice) is not None:
            return None
        return qamount, notional, qprice

    def _plan_buy_book(self) -> Dict[str, Decimal]:
        """The BUY book a fresh rebuild would rest, as {level_id: quantized_base_amount}."""
        p = self.processed_data
        if not p or "best_bid" not in p:
            return {}
        budget = self._side_rebuild_budget_quote()
        if budget < self.config.min_order_quote:
            return {}
        eligible = [idx for idx, price in enumerate(self.config.buy_prices)
                    if self._can_place_buy_level(price)]
        kept = self._compress_buy_level_indexes_for_min_notional(eligible, budget)
        if not kept:
            return {}
        kept_weight_total = sum(self.config.normalized_buy_weights[i] for i in kept)
        if kept_weight_total <= Decimal("0"):
            return {}
        book: Dict[str, Decimal] = {}
        # Plan/budget invariant fix (2026-07-12): account every level at the CONSERVATIVE
        # price basis max(config price, quantized price). Accounting at the quantized price
        # while the invariant measures at the config price let the sum land a hair above
        # the budget when price quantization rounded down (DASH-USDT: +0.0141 on 167.79).
        # basis: level_id -> (quantized price for min-notional checks, accounting price).
        basis: Dict[str, tuple] = {}
        remaining = budget
        pending = list(kept)
        while pending and remaining >= self.config.min_order_quote:
            idx = pending.pop(0)
            price = self.config.buy_prices[idx]
            level_weight = self.config.normalized_buy_weights[idx] / kept_weight_total
            if level_weight <= Decimal("0"):
                continue
            target_quote = min(budget * level_weight, remaining)
            quantized = None
            if target_quote >= self.config.min_order_quote:
                quantized = self._quantize_buy_level(price, target_quote)
            if quantized is None and self.config.allow_partial_levels and not pending and remaining >= self.config.min_order_quote:
                quantized = self._quantize_buy_level(price, remaining)
            if quantized is None:
                continue
            qamount, _, qprice = quantized
            level_id = self._buy_level_id(idx)
            book[level_id] = qamount
            basis[level_id] = (qprice, max(price, qprice))
            remaining = max(Decimal("0"), remaining - qamount * basis[level_id][1])
        return self._enforce_plan_budget_postcondition("buy", book, budget, basis)

    def _plan_sell_book(self) -> Dict[str, Decimal]:
        """The SELL book a fresh rebuild would rest, as {level_id: quantized_base_amount}."""
        p = self.processed_data
        if not p or "best_ask" not in p:
            return {}
        budget = self._side_rebuild_budget_base()
        if budget <= Decimal("0"):
            return {}
        eligible = [idx for idx, price in enumerate(self.config.sell_prices)
                    if self._can_place_sell_level(price)]
        kept = self._compress_sell_level_indexes_for_min_notional(eligible, budget)
        if not kept:
            return {}
        kept_weight_total = sum(self.config.normalized_sell_weights[i] for i in kept)
        if kept_weight_total <= Decimal("0"):
            return {}
        book: Dict[str, Decimal] = {}
        basis: Dict[str, tuple] = {}
        remaining = budget
        pending = list(kept)
        while pending and remaining > Decimal("0"):
            idx = pending.pop(0)
            price = self.config.sell_prices[idx]
            level_weight = self.config.normalized_sell_weights[idx] / kept_weight_total
            if level_weight <= Decimal("0"):
                continue
            target_base = min(budget * level_weight, remaining)
            quantized = None
            if target_base * price >= self.config.min_order_quote:
                quantized = self._quantize_sell_level(price, target_base)
            if quantized is None and self.config.allow_partial_levels and not pending and (remaining * price) >= self.config.min_order_quote:
                quantized = self._quantize_sell_level(price, remaining)
            if quantized is None:
                continue
            qamount, _, qprice = quantized
            level_id = self._sell_level_id(idx)
            book[level_id] = qamount
            basis[level_id] = (qprice, price)
            remaining = max(Decimal("0"), remaining - qamount)
        return self._enforce_plan_budget_postcondition("sell", book, budget, basis)

    def _enforce_plan_budget_postcondition(
        self,
        side_name: str,
        book: Dict[str, Decimal],
        budget: Decimal,
        price_basis: Dict[str, tuple],
    ) -> Dict[str, Decimal]:
        """Plan/budget invariant fix (2026-07-12): HARD planner post-condition -- the plan's
        total budget draw (quote notional at the conservative accounting price for buys;
        base amount for sells) must never exceed the effective budget. Per-level
        quantization can round the raw sum a hair above it (DASH-USDT 2026-07-10/11:
        planned 167.8029 vs budget 167.7888, +0.008%); when that happens the SMALLEST
        level is shaved down by the excess (re-quantized down), or dropped entirely when
        the shave lands below min_order_quote. price_basis maps level_id ->
        (quantized price for the min-notional test, accounting price). Returns the
        (possibly shaved) book, guaranteed <= budget."""
        def _acct_price(lid: str) -> Decimal:
            entry = price_basis.get(lid)
            return entry[1] if entry else Decimal("0")

        def _floor_price(lid: str) -> Decimal:
            entry = price_basis.get(lid)
            return entry[0] if entry else Decimal("0")

        def _total(b: Dict[str, Decimal]) -> Decimal:
            if side_name == "buy":
                return sum((amt * _acct_price(lid) for lid, amt in b.items()), Decimal("0"))
            return sum(b.values(), Decimal("0"))

        if not book or _total(book) <= budget:
            return book
        adjusted: List[tuple] = []
        guard = 2 * len(book) + 4
        while book and _total(book) > budget and guard > 0:
            guard -= 1
            excess = _total(book) - budget
            if side_name == "buy":
                level_id = min(book, key=lambda k: book[k] * _acct_price(k))
                unit = _acct_price(level_id)
                if unit <= Decimal("0"):
                    book.pop(level_id)
                    adjusted.append((level_id, "dropped"))
                    continue
                target_amount = book[level_id] - (excess / unit)
            else:
                level_id = min(book, key=lambda k: book[k])
                target_amount = book[level_id] - excess
            shaved = self._quantize_amount_down(target_amount) if target_amount > Decimal("0") else Decimal("0")
            floor_price = _floor_price(level_id)
            below_min_notional = floor_price > Decimal("0") and (shaved * floor_price) < self.config.min_order_quote
            if shaved <= Decimal("0") or shaved >= book[level_id] or below_min_notional:
                book.pop(level_id)
                adjusted.append((level_id, "dropped"))
            else:
                book[level_id] = shaved
                adjusted.append((level_id, "shaved"))
        if adjusted:
            # Rate-limited observability: shaving is expected to be rare (a rounding hair),
            # but the planner runs several times per tick -- don't flood the jsonl.
            now = self.market_data_provider.time()
            if (now - self._plan_shave_last_emit.get(side_name, 0.0)) >= self._drift_warning_interval:
                self._plan_shave_last_emit[side_name] = now
                self._emit_structured(
                    "range_ladder_plan_budget_shaved",
                    side=side_name,
                    budget=str(budget),
                    planned_total=str(_total(book)),
                    adjustments=[f"{lid}:{what}" for lid, what in adjusted],
                )
        return book

    def _resting_side_book(self, side: TradeType) -> Dict[str, Decimal]:
        """{level_id: configured base amount} for this side's currently-resting (active) orders."""
        book: Dict[str, Decimal] = {}
        for executor in self._active_order_executors():
            if self._executor_side(executor) != side:
                continue
            level_id = getattr(executor.config, "level_id", None)
            if not level_id:
                continue
            amount = self._d(getattr(executor.config, "amount", "0") or "0")
            book[level_id] = book.get(level_id, Decimal("0")) + max(Decimal("0"), amount)
        return book

    def _side_refresh_converged(self, side: TradeType) -> bool:
        """True when refreshing `side` would NOT meaningfully change its book -> skip the
        cancel/recreate (no churn). This is BOTH guards in one test:
          - No-op guard: the rebuild rests the SAME rungs and the total deployed value differs by
            less than min_order_quote (one order's worth) -> nothing worth churning for.
          - Dust guard: a sub-min_order_quote freed amount can neither add a rung nor shift the
            total by a whole order, so it falls under the same threshold -> skip.
        A changed rung SET (a rung became eligible/ineligible, or compression added/dropped one --
        e.g. the 305->312 re-center) is always a real change -> refresh.
        """
        if side == TradeType.BUY:
            planned, resting = self._plan_buy_book(), self._resting_side_book(TradeType.BUY)
            prices = {self._buy_level_id(i): self.config.buy_prices[i] for i in range(len(self.config.buy_prices))}
        else:
            planned, resting = self._plan_sell_book(), self._resting_side_book(TradeType.SELL)
            prices = {self._sell_level_id(i): self.config.sell_prices[i] for i in range(len(self.config.sell_prices))}
        if set(planned.keys()) != set(resting.keys()):
            return False
        planned_notional = sum(amt * prices.get(lid, Decimal("0")) for lid, amt in planned.items())
        resting_notional = sum(amt * prices.get(lid, Decimal("0")) for lid, amt in resting.items())
        return abs(planned_notional - resting_notional) < Decimal(self.config.min_order_quote)

    def _nearest_eligible_rung(self, side: TradeType) -> str:
        """Anchor rung for the refresh event: nearest-to-price eligible rung on `side`."""
        if side == TradeType.BUY:
            elig = [p for p in self.config.buy_prices if self._can_place_buy_level(p)]
            return str(max(elig)) if elig else ""
        elig = [p for p in self.config.sell_prices if self._can_place_sell_level(p)]
        return str(min(elig)) if elig else ""

    def _create_buy_actions(self) -> List[CreateExecutorAction]:
        # One-sided / wind-down mode: a disabled side places NOTHING, unconditionally. This
        # guard must come first: in LEGACY mode (event_refresh_enabled=False) creates run
        # every cycle regardless of the dirty flags, so the _mark_side_dirty gate alone
        # would not cover it.
        if not self.config.enable_buys:
            return []
        # v12 Issue 3: a buy stop this cycle defers only buy creates (sell creates proceed).
        if self._defer_buy_creates_this_cycle:
            return []
        # Per-side model: only (re)build the BUY side when it is dirty (a trigger fired). When
        # the side is quiet, empty rungs stay empty -- a filled buy level is not instantly re-
        # bought; it waits for the BUY cooldown to lapse or the global timer (the contract).
        if self.config.event_refresh_enabled and not self._buy_side_dirty:
            return []
        # Refresh-wave gate: while this side's cancelled orders are still closing, their
        # levels are blocked -- placing now would concentrate the whole credited budget into
        # the few unblocked rungs. Wait; the dirty flag keeps the rebuild owed.
        if self._wave_cancels_in_flight("buy"):
            return []
        # Post-cancel balance gate: give the forced balance refresh a moment to surface the
        # freed collateral so the budget preflight doesn't drop the rebuild on a stale
        # snapshot (bounded by post_cancel_balance_timeout_seconds).
        if self._wave_balance_gate_active("buy"):
            return []
        # Heal scope (intended-vs-live reconciliation): a heal rebuild places ONLY the
        # still-unsatisfied intended levels -- a level that filled during the retry window is
        # success, and re-placing it here would bypass the per-side cooldown contract. A heal
        # takes the PINNED-amount path (bug 3): re-propose each missing level at its wave-
        # issuance amount, never re-normalized from the current budget.
        heal_scope = self._heal_scope_levels("buy")
        if heal_scope is not None:
            return self._create_pinned_heal_actions("buy", heal_scope)
        actions: List[CreateExecutorAction] = []
        blocked_levels: Set[str] = self.processed_data["blocked_level_ids"]
        remaining_quote_budget = self.processed_data["free_buy_budget_quote"]

        eligible_buy_indexes: List[int] = []
        previous_filter_reasons = self._buy_level_filter_reasons
        current_filter_reasons: Dict[str, Optional[str]] = {}
        for idx, price in enumerate(self.config.buy_prices):
            level_id = self._buy_level_id(idx)
            if heal_scope is not None and level_id not in heal_scope:
                current_filter_reasons[level_id] = "heal_scope"
                continue
            if level_id in blocked_levels:
                current_filter_reasons[level_id] = "blocked"
                if previous_filter_reasons.get(level_id) != "blocked":
                    self._emit_structured(
                        "range_ladder_buy_level_filtered_blocked",
                        level_id=level_id,
                        price=str(price),
                    )
                continue
            if not self._can_place_buy_level(price):
                current_filter_reasons[level_id] = "not_passive"
                if previous_filter_reasons.get(level_id) != "not_passive":
                    self._emit_structured(
                        "range_ladder_buy_level_filtered_not_passive",
                        level_id=level_id,
                        price=str(price),
                        best_bid=str(self.processed_data["best_bid"]),
                    )
                continue
            current_filter_reasons[level_id] = None
            if previous_filter_reasons.get(level_id) is not None:
                self._emit_structured(
                    "range_ladder_buy_level_eligible_again",
                    level_id=level_id,
                    price=str(price),
                    previous_reason=previous_filter_reasons.get(level_id),
                )
            eligible_buy_indexes.append(idx)
        self._buy_level_filter_reasons = current_filter_reasons

        kept_buy_indexes = self._compress_buy_level_indexes_for_min_notional(
            candidate_indexes=eligible_buy_indexes,
            total_quote_budget=remaining_quote_budget,
        )
        self._emit_compression_event_if_changed(
            side="buy",
            candidate_indexes=eligible_buy_indexes,
            kept_indexes=kept_buy_indexes,
            total_budget=remaining_quote_budget,
        )
        if not kept_buy_indexes:
            return []

        passive_execution_strategy = self._passive_execution_strategy()
        pending_indexes = list(kept_buy_indexes)

        # Concentrate: deploy the full available budget across the KEPT (nearest)
        # levels by re-normalizing each kept level's weight over the kept subset.
        # This matches _compress_buy_level_indexes_for_min_notional so that placement
        # actually deploys the concentrated amounts the compression check assumed --
        # a small balance funds the nearest level(s) fully instead of stranding budget
        # on far levels that fall below min notional.
        deployable_quote_total = self.processed_data.get(
            "deployable_quote_total", remaining_quote_budget
        )
        kept_weight_total = sum(self.config.normalized_buy_weights[i] for i in kept_buy_indexes)

        while pending_indexes and remaining_quote_budget >= self.config.min_order_quote:
            idx = pending_indexes.pop(0)
            price = self.config.buy_prices[idx]
            level_id = self._buy_level_id(idx)
            if kept_weight_total <= Decimal("0"):
                break
            level_weight = self.config.normalized_buy_weights[idx] / kept_weight_total
            if level_weight <= Decimal("0"):
                continue

            target_quote = deployable_quote_total * level_weight

            # Never request more than what's actually free right now.
            target_quote = min(target_quote, remaining_quote_budget)

            if target_quote < self.config.min_order_quote:
                continue

            action, notional = self._build_buy_executor_action(
                idx=idx,
                level_id=level_id,
                price=price,
                order_quote=target_quote,
                remaining_quote_before=remaining_quote_budget,
                kept_buy_indexes=kept_buy_indexes,
                passive_execution_strategy=passive_execution_strategy,
            )

            if action is None and self.config.allow_partial_levels and not pending_indexes and remaining_quote_budget >= self.config.min_order_quote:
                action, notional = self._build_buy_executor_action(
                    idx=idx,
                    level_id=level_id,
                    price=price,
                    order_quote=remaining_quote_budget,
                    remaining_quote_before=remaining_quote_budget,
                    kept_buy_indexes=kept_buy_indexes,
                    passive_execution_strategy=passive_execution_strategy,
                )

            if action is None:
                continue

            actions.append(action)
            remaining_quote_budget = max(Decimal("0"), remaining_quote_budget - notional)

        return actions

    def _create_sell_actions(self) -> List[CreateExecutorAction]:
        # One-sided / wind-down mode: see _create_buy_actions -- this guard must come first.
        if not self.config.enable_sells:
            return []
        # v12 Issue 3: a sell stop this cycle defers only sell creates (buy creates proceed).
        if self._defer_sell_creates_this_cycle:
            return []
        # Per-side model: only (re)build the SELL side when it is dirty (see _create_buy_actions).
        if self.config.event_refresh_enabled and not self._sell_side_dirty:
            return []
        # Refresh-wave gate: see _create_buy_actions -- wait for this side's cancels to close.
        if self._wave_cancels_in_flight("sell"):
            return []
        # Post-cancel balance gate: see _create_buy_actions.
        if self._wave_balance_gate_active("sell"):
            return []
        # Heal scope: see _create_buy_actions -- heal rebuilds fill only the missing rungs at
        # their pinned amounts (bug 3).
        heal_scope = self._heal_scope_levels("sell")
        if heal_scope is not None:
            return self._create_pinned_heal_actions("sell", heal_scope)
        actions: List[CreateExecutorAction] = []
        blocked_levels: Set[str] = self.processed_data["blocked_level_ids"]
        remaining_base_budget = self.processed_data["free_sell_budget_base"]

        eligible_sell_indexes: List[int] = []
        previous_filter_reasons = self._sell_level_filter_reasons
        current_filter_reasons: Dict[str, Optional[str]] = {}
        for idx, price in enumerate(self.config.sell_prices):
            level_id = self._sell_level_id(idx)
            if heal_scope is not None and level_id not in heal_scope:
                current_filter_reasons[level_id] = "heal_scope"
                continue
            if level_id in blocked_levels:
                current_filter_reasons[level_id] = "blocked"
                if previous_filter_reasons.get(level_id) != "blocked":
                    self._emit_structured(
                        "range_ladder_sell_level_filtered_blocked",
                        level_id=level_id,
                        price=str(price),
                    )
                continue
            if not self._can_place_sell_level(price):
                current_filter_reasons[level_id] = "not_passive"
                if previous_filter_reasons.get(level_id) != "not_passive":
                    self._emit_structured(
                        "range_ladder_sell_level_filtered_not_passive",
                        level_id=level_id,
                        price=str(price),
                        best_ask=str(self.processed_data["best_ask"]),
                    )
                continue
            current_filter_reasons[level_id] = None
            if previous_filter_reasons.get(level_id) is not None:
                self._emit_structured(
                    "range_ladder_sell_level_eligible_again",
                    level_id=level_id,
                    price=str(price),
                    previous_reason=previous_filter_reasons.get(level_id),
                )
            eligible_sell_indexes.append(idx)
        self._sell_level_filter_reasons = current_filter_reasons

        kept_sell_indexes = self._compress_sell_level_indexes_for_min_notional(
            candidate_indexes=eligible_sell_indexes,
            total_base_budget=remaining_base_budget,
        )
        self._emit_compression_event_if_changed(
            side="sell",
            candidate_indexes=eligible_sell_indexes,
            kept_indexes=kept_sell_indexes,
            total_budget=remaining_base_budget,
        )
        if not kept_sell_indexes:
            return []

        passive_execution_strategy = self._passive_execution_strategy()
        pending_indexes = list(kept_sell_indexes)

        # Concentrate over the kept subset (see _create_buy_actions for rationale).
        deployable_base_total = self.processed_data.get(
            "deployable_base_total", remaining_base_budget
        )
        kept_weight_total = sum(self.config.normalized_sell_weights[i] for i in kept_sell_indexes)

        while pending_indexes and remaining_base_budget > Decimal("0"):
            idx = pending_indexes.pop(0)
            price = self.config.sell_prices[idx]
            level_id = self._sell_level_id(idx)
            if kept_weight_total <= Decimal("0"):
                break
            level_weight = self.config.normalized_sell_weights[idx] / kept_weight_total
            if level_weight <= Decimal("0"):
                continue

            target_base = deployable_base_total * level_weight
            target_base = min(target_base, remaining_base_budget)

            if target_base * price < self.config.min_order_quote:
                continue

            action, used_base = self._build_sell_executor_action(
                idx=idx,
                level_id=level_id,
                price=price,
                order_base=target_base,
                remaining_base_before=remaining_base_budget,
                kept_sell_indexes=kept_sell_indexes,
                passive_execution_strategy=passive_execution_strategy,
            )

            if action is None and self.config.allow_partial_levels and not pending_indexes and (remaining_base_budget * price) >= self.config.min_order_quote:
                action, used_base = self._build_sell_executor_action(
                    idx=idx,
                    level_id=level_id,
                    price=price,
                    order_base=remaining_base_budget,
                    remaining_base_before=remaining_base_budget,
                    kept_sell_indexes=kept_sell_indexes,
                    passive_execution_strategy=passive_execution_strategy,
                )

            if action is None:
                continue

            actions.append(action)
            remaining_base_budget = max(Decimal("0"), remaining_base_budget - used_base)

        return actions

    def _create_out_of_range_actions(self) -> List[CreateExecutorAction]:
        """Opt-in out-of-range market exit (out_of_range_action='market_exit'): when the
        CONFIRMED price regime sits entirely outside the ladder band, cross the spread with
        ONE LIMIT order for the full available side budget, priced at the nearest edge rung
        (the worst-case slippage bound -- the order fills at the better current book price).
        Returns [] in every non-firing case. Independent of the per-side dirty/refresh state
        machine: it never touches the dirty flags or _note_side_creates_issued."""
        if self.config.out_of_range_action != "market_exit":
            return []
        # With passive placement off the normal ladder already places crossing LIMIT orders
        # itself -- running the exit as well would double-spend the same budget.
        if not self.config.passive_order_placement:
            return []
        # The hysteresis-confirmed regime, NOT the raw per-tick one: a momentary wick out of
        # band must not trigger a full-budget dump.
        regime = self.processed_data.get("price_regime", "")
        if regime not in ("above_sell_range", "below_buy_range"):
            return []
        side_name = "sell" if regime == "above_sell_range" else "buy"
        # One-sided / wind-down mode: a disabled side never fires an out-of-range exit
        # either (enable_sells=False + market_exit = accumulate-only, do nothing on a
        # spike out the top).
        if not self._side_enabled(side_name):
            return []
        level_id = self._sell_oob_level_id() if side_name == "sell" else self._buy_oob_level_id()
        # A live exit order blocks a duplicate; a CLOSED exit level carries no cooldown in
        # event-refresh mode, so a partially-filled exit is free to top up next cycle.
        if level_id in self.processed_data["blocked_level_ids"]:
            return []
        if self._wave_cancels_in_flight(side_name) or self._wave_balance_gate_active(side_name):
            return []
        if side_name == "sell":
            budget = self.processed_data["free_sell_budget_base"]
            if budget <= Decimal("0"):
                return []
            edge_idx = len(self.config.sell_prices) - 1  # highest sell rung = nearest edge
            action, _ = self._build_sell_executor_action(
                idx=edge_idx,
                level_id=level_id,
                price=self.config.sell_prices[edge_idx],
                order_base=budget,
                remaining_base_before=budget,
                kept_sell_indexes=[edge_idx],
                passive_execution_strategy=ExecutionStrategy.LIMIT,
            )
        else:
            budget = self.processed_data["free_buy_budget_quote"]
            if budget <= Decimal("0"):
                return []
            edge_idx = len(self.config.buy_prices) - 1  # lowest buy rung = nearest edge
            action, _ = self._build_buy_executor_action(
                idx=edge_idx,
                level_id=level_id,
                price=self.config.buy_prices[edge_idx],
                order_quote=budget,
                remaining_quote_before=budget,
                kept_buy_indexes=[edge_idx],
                passive_execution_strategy=ExecutionStrategy.LIMIT,
            )
        if action is None:
            # Sub-minimum budget: the builder's quantization/min-notional guard already
            # emitted the skip event -- dust cannot be exited.
            return []
        self._emit_structured(
            "range_ladder_out_of_range_exit",
            side=side_name,
            regime=regime,
            amount=str(action.executor_config.amount),
            limit_price=str(action.executor_config.price),
            reference_price=str(self.processed_data.get("reference_price", "")),
            best_bid=str(self.processed_data.get("best_bid", "")),
            best_ask=str(self.processed_data.get("best_ask", "")),
            budget=str(budget),
        )
        return [action]

    def create_actions_proposal(self) -> List[CreateExecutorAction]:
        if not self.processed_data:
            return []

        if not self.processed_data.get("market_data_ready", True) or not self.processed_data.get("initialization_ready", True):
            return []

        if self._market_data_hard_pause or self._session_expired:
            return []

        # Cross-run ownership invariant: never build a replacement ladder while this
        # connector still tracks same-pair orders that no live executor owns. This check is
        # intentionally independent from wallet-budget arithmetic because an orphan may be
        # far from market yet still fill later and corrupt both exposure and ledger history.
        if self._refresh_unowned_order_guard() is True:
            return []

        # hbpurse P2 (CDX-M01) + P4 (purse contract): fail closed while accounting is degraded
        # -- a STATE commit failed (in-memory ledger unpersisted) OR the PURSE journal failed
        # to load/save (permanent record not current). Propose NO new orders until the next
        # successful save clears it; EXISTING resting orders are left untouched. The event
        # keeps its P2 name and keys; the purse keys are additive.
        if self._accounting_degraded or self._purse_degraded:
            self._emit_structured(
                "range_ladder_create_blocked_accounting_degraded",
                state_io_failures=self._state_io_failures,
                purse_degraded=self._purse_degraded,
                purse_degraded_reason=self._purse_degraded_reason,
            )
            return []

        # hbpurse P4 (CDX-R01): reaching here means the state is initialized
        # (initialization_ready gated above), so the purse journal MUST be adopted before any
        # new order is proposed. A deferred bootstrap (connector warming up, wallet unreadable)
        # is not "degraded", but it is still an un-journaled fund -- fail closed until the
        # one-shot bootstrap or the on-disk load lands. Existing orders stay untouched.
        if self._purse is None or not self._purse.loaded:
            self._emit_structured(
                "range_ladder_create_blocked_purse_pending",
                purse_file=str(self.purse_path),
                connector_ready=self._connector_ready(),
            )
            return []

        # After a lost connection the connector refuses every order until its balances and orders
        # are up to date again, although it can already be ready. Whatever was issued now would be
        # refused, and its executors would use up their retries. The dirty flags and the wave
        # records stay as they are, so what is owed is placed as soon as the connector has settled.
        if self._is_balance_settling() is True:
            self._emit_structured("range_ladder_create_blocked_balance_settling")
            return []

        if self._config_rebuild_pending and self._active_order_executors():
            self._emit_structured(
                "range_ladder_rebuild_waiting_for_cancels",
                active_order_executors=len(self._active_order_executors()),
                rebuild_reason=self._config_rebuild_reason,
            )
            return []

        # Post-refresh settle gate: after a refresh cancel wave, let the exchange
        # release collateral before we try to place new orders. When disabled
        # (post_refresh_settle_seconds=0), _refresh_quiet_until stays at 0 and
        # this check is always a no-op.
        now = self.market_data_provider.time()
        if now < self._refresh_quiet_until:
            self._emit_structured(
                "range_ladder_create_blocked_post_refresh_settle",
                remaining_s=round(self._refresh_quiet_until - now, 3),
            )
            return []

        actions: List[CreateExecutorAction] = []
        buy_actions = self._create_buy_actions()
        sell_actions = self._create_sell_actions()
        actions.extend(buy_actions)
        actions.extend(sell_actions)

        # Out-of-range market exit: kept in its OWN list so the per-side dirty-flag
        # bookkeeping below never sees it (it is independent of the refresh state machine),
        # but folded into the budget invariant checks so the exit stays guarded too.
        oob_actions = self._create_out_of_range_actions()
        actions.extend(oob_actions)
        oob_buys = [a for a in oob_actions if a.executor_config.side == TradeType.BUY]
        oob_sells = [a for a in oob_actions if a.executor_config.side == TradeType.SELL]

        # Safety-net invariant (2026-07-08 addendum): issued creates must fit the budget.
        if buy_actions or oob_buys:
            issued_notional = sum(
                (a.executor_config.amount * a.executor_config.price
                 for a in buy_actions + oob_buys),
                Decimal("0"),
            )
            self._check_plan_budget_invariant(
                "buy", issued_notional,
                self.processed_data.get("free_buy_budget_quote", Decimal("0")), "issued_creates")
        if sell_actions or oob_sells:
            issued_base = sum(
                (a.executor_config.amount for a in sell_actions + oob_sells), Decimal("0"))
            self._check_plan_budget_invariant(
                "sell", issued_base,
                self.processed_data.get("free_sell_budget_base", Decimal("0")), "issued_creates")

        # Per-side model: a side's refresh is complete once its rebuild has been ISSUED -- clear
        # its dirty flag so it is not rebuilt again next cycle (no self-trigger loop). We treat a
        # build as issued when it produced actions OR there is genuinely nothing to place (dust /
        # no eligible rung). If the planner still wants orders but none were placed this cycle
        # (e.g. the just-cancelled levels are still SHUTTING_DOWN and thus blocked), the side stays
        # dirty and retries next cycle. Sides that were deferred this cycle keep their dirty flag.
        # Issued creates are noted on the wave record (fix 4): if the orchestrator drops them on a
        # stop/create conflict, _reconcile_refresh_waves re-proposes them next cycle.
        if self.config.event_refresh_enabled:
            if self._buy_side_dirty and not self._defer_buy_creates_this_cycle:
                if buy_actions:
                    self._note_side_creates_issued("buy", buy_actions, now)
                    self._buy_side_dirty = False
                    self._buy_dirty_reason = ""
                elif not self._plan_buy_book():
                    self._buy_side_dirty = False
                    self._buy_dirty_reason = ""
                    self._refresh_wave["buy"] = None  # nothing to place -> the wave is over
            if self._sell_side_dirty and not self._defer_sell_creates_this_cycle:
                if sell_actions:
                    self._note_side_creates_issued("sell", sell_actions, now)
                    self._sell_side_dirty = False
                    self._sell_dirty_reason = ""
                elif not self._plan_sell_book():
                    self._sell_side_dirty = False
                    self._sell_dirty_reason = ""
                    self._refresh_wave["sell"] = None  # nothing to place -> the wave is over
        else:
            # LEGACY: creates run every cycle; note issuance so the wave record resolves once
            # the re-placed orders are live (its budget credit then retires promptly).
            if buy_actions and self._refresh_wave.get("buy") is not None:
                self._note_side_creates_issued("buy", buy_actions, now)
            if sell_actions and self._refresh_wave.get("sell") is not None:
                self._note_side_creates_issued("sell", sell_actions, now)

        if not actions:
            self._emit_structured(
                "range_ladder_noop_cycle",
                blocked_levels=",".join(sorted(self.processed_data["blocked_level_ids"])),
                free_buy_budget_quote=str(self.processed_data["free_buy_budget_quote"]),
                free_sell_budget_base=str(self.processed_data["free_sell_budget_base"]),
                price_regime=str(self.processed_data.get("price_regime", "")),
                session_expired=str(self._session_expired),
                market_data_hard_pause=str(self._market_data_hard_pause),
            )
        return actions

    def _append_dirty_side_cancels(self, now: float, actions: List[StopExecutorAction],
                                   active_order_executors: List[ExecutorInfo]) -> bool:
        """Per-side refresh APPLY step (event_refresh_enabled=True). For each DIRTY side:
          - No-op / dust guard: if a fresh rebuild would reproduce the resting book (e.g. nothing
            changed, or a sub-min_order_quote freed amount can't fund a new rung), clear the dirty
            flag WITHOUT cancelling -- no churn.
          - Otherwise cancel ALL resting executors on that side, bypass-marking each level so the
            cancel starts no residual cooldown. The create path rebuilds the side from its current
            managed budget next cycle (cancel cycle N -> recreate cycle N+1 via the per-side defer).
        Returns whether any stop was emitted. Skips entirely on a non-ready cycle so a market-data
        blip never cancels the book against stale/empty processed_data.

        While the connector settles after a reconnect, a refresh that has nothing to cancel stays
        owed: its rebuild may only be waiting for that, and the price and the balances by which it
        looks needless now can be others once it can be placed.
        """
        if (not self.processed_data
                or not self.processed_data.get("market_data_ready", True)
                or not self.processed_data.get("initialization_ready", True)):
            return False

        settling = self._is_balance_settling() is True
        stopped = False
        for side, dirty_attr, reason_attr in (
            (TradeType.BUY, "_buy_side_dirty", "_buy_dirty_reason"),
            (TradeType.SELL, "_sell_side_dirty", "_sell_dirty_reason"),
        ):
            if not getattr(self, dirty_attr):
                continue
            reason = getattr(self, reason_attr) or "refresh"
            side_name = "buy" if side == TradeType.BUY else "sell"

            if not self._side_enabled(side_name):
                # One-sided / wind-down mode: the dirty flag was set BEFORE the side was
                # disabled (_mark_side_dirty drops new ones). Disabling aborts the pending
                # refresh: never cancel-and-rebuild a disabled side here -- any cancel is
                # owned by the cancel_disabled_side_orders block in stop_actions_proposal,
                # and with that flag False the resting orders must be left to ride.
                setattr(self, dirty_attr, False)
                setattr(self, reason_attr, "")
                continue

            if reason == "ladder_reconcile":
                # Heal mode (intended-vs-live reconciliation): NEVER cancel the surviving
                # orders. Their levels are blocked, so the create path fills only the
                # missing rungs, sized from the current effective budget.
                continue

            if self._side_refresh_converged(side):
                if settling:
                    continue
                # The resting book already equals what a rebuild would place -> nothing to do.
                setattr(self, dirty_attr, False)
                setattr(self, reason_attr, "")
                self._emit_structured(
                    "range_ladder_side_refresh_skipped",
                    side=side_name, reason=reason, guard="noop_or_dust",
                )
                if reason == "underdeployed_watchdog":
                    # Fire/skip loop fix rule 2: a watchdog-forced refresh that no-ops means
                    # the residual is accepted dust -> reset the timer and back off.
                    self._note_underdeployed_forced_refresh_noop(side_name)
                continue

            resting = [e for e in active_order_executors if self._executor_side(e) == side]
            if not resting:
                # Nothing to cancel; the create path (re)builds this side this cycle and then
                # clears the dirty flag (initial placement / post-cancel follow-through).
                continue

            budget = (self._side_rebuild_budget_quote() if side == TradeType.BUY
                      else self._side_rebuild_budget_base())
            planned = self._plan_buy_book() if side == TradeType.BUY else self._plan_sell_book()

            # Safety-net invariant (2026-07-08 addendum): the plan must fit the budget.
            if side == TradeType.BUY:
                level_prices = {self._buy_level_id(i): p for i, p in enumerate(self.config.buy_prices)}
                planned_total = sum(
                    (amount * level_prices.get(level_id, Decimal("0"))
                     for level_id, amount in planned.items()),
                    Decimal("0"),
                )
            else:
                planned_total = sum(planned.values(), Decimal("0"))
            self._check_plan_budget_invariant(side_name, planned_total, budget, "side_refresh_plan")

            # Compression guard (fix 5): never cancel healthy orders into an EMPTY
            # replacement. An empty candidate set while the effective rebuild budget could
            # fund at least one level means every rung is blocked/filtered or the sizing is
            # off -- keep the resting book and abort this side's refresh instead of
            # deadlocking with zero orders (the 2026-07-07 failure cancelled 8 live sells
            # against kept_levels=[]).
            if not planned:
                reference_price = self._d(self.processed_data.get("reference_price", "0"), "0")
                budget_notional = budget if side == TradeType.BUY else budget * reference_price
                if budget_notional >= Decimal(self.config.min_order_quote):
                    if settling:
                        continue
                    setattr(self, dirty_attr, False)
                    setattr(self, reason_attr, "")
                    p = self.processed_data
                    self.logger().warning(
                        f"{self.config.id}: aborting {side_name} refresh ({reason}): the rebuild "
                        f"kept ZERO levels while {len(resting)} live order(s) rest and the "
                        f"effective budget could fund at least one level -- keeping the existing "
                        f"orders. rebuild_budget={budget} budget_notional={budget_notional} "
                        f"free_buy_budget_quote={p.get('free_buy_budget_quote')} "
                        f"free_sell_budget_base={p.get('free_sell_budget_base')} "
                        f"min_order_quote={self.config.min_order_quote}"
                    )
                    self._emit_structured(
                        "range_ladder_side_refresh_aborted_empty_plan",
                        side=side_name,
                        reason=reason,
                        resting_levels=len(resting),
                        rebuild_budget=str(budget),
                        budget_notional=str(budget_notional),
                        free_buy_budget_quote=str(p.get("free_buy_budget_quote", Decimal("0"))),
                        free_sell_budget_base=str(p.get("free_sell_budget_base", Decimal("0"))),
                        min_order_quote=str(self.config.min_order_quote),
                    )
                    continue

            # Refresh-wave record (fix 1): fix the cancelled reservations BEFORE the stops go
            # out so the rebuild's budget credits them deterministically from the controller's
            # own ledger -- never waiting on exchange balance updates.
            self._record_refresh_wave_cancels(side, resting, now)
            released = self._refresh_wave[side_name]["released"]
            free_now = (self.processed_data.get("free_buy_budget_quote", Decimal("0"))
                        if side == TradeType.BUY
                        else self.processed_data.get("free_sell_budget_base", Decimal("0")))
            self.logger().info(
                f"{self.config.id}: refresh budget ({side_name}): free={free_now} + "
                f"released_reservations={released} = effective={budget}"
            )

            for executor in resting:
                level_id = getattr(executor.config, "level_id", "")
                self._mark_bypass_cooldown_for_level(level_id)
                actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                stopped = True
            if reason == "underdeployed_watchdog":
                # Fire/skip loop fix rule 2: this forced refresh did REAL work (cancels
                # emitted) -> the noop backoff no longer applies.
                self._underdeployed_noop_streak[side_name] = 0
                self._underdeployed_noop_budget[side_name] = None
            # Dirty flag stays set: the rebuild lands next cycle (creates are deferred on a side
            # that has stops this cycle), and create_actions_proposal clears it once issued.
            self._emit_structured(
                "range_ladder_side_refresh",
                side=side_name,
                reason=reason,
                budget=str(budget),
                anchor_rung=self._nearest_eligible_rung(side),
                levels_cancelled=len(resting),
                levels_created=len(planned),
            )
        return stopped

    def stop_actions_proposal(self) -> List[StopExecutorAction]:
        actions: List[StopExecutorAction] = []
        active_order_executors = self._active_order_executors()

        if self._market_data_hard_pause and self.config.cancel_orders_on_market_data_hard_pause:
            if active_order_executors:
                for executor in active_order_executors:
                    level_id = getattr(executor.config, "level_id", "")
                    self._mark_bypass_cooldown_for_level(level_id)
                    actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                    self._emit_structured(
                        "range_ladder_market_data_hard_pause_stop",
                        executor_id=executor.id,
                        level_id=level_id,
                    )
                return actions

        if self._session_expired and self.config.cancel_orders_on_session_end:
            if active_order_executors:
                for executor in active_order_executors:
                    level_id = getattr(executor.config, "level_id", "")
                    self._mark_bypass_cooldown_for_level(level_id)
                    actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                    self._emit_structured(
                        "range_ladder_session_expired_stop",
                        executor_id=executor.id,
                        level_id=level_id,
                        reason=self._session_expired_reason,
                    )
                return actions

        if self._config_rebuild_pending:
            if active_order_executors:
                for executor in active_order_executors:
                    level_id = getattr(executor.config, "level_id", "")
                    self._mark_bypass_cooldown_for_level(level_id)
                    actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                    self._emit_structured(
                        "range_ladder_runtime_config_rebuild_stop",
                        executor_id=executor.id,
                        level_id=level_id,
                        rebuild_reason=self._config_rebuild_reason,
                    )
                return actions

            if self._pending_runtime_config_signature is not None:
                self._applied_runtime_config_signature = self._pending_runtime_config_signature
            self._pending_runtime_config_signature = None
            self._config_rebuild_pending = False
            self._config_rebuild_reason = ""
            self.logger().info(
                f"{self.config.id}: runtime ladder config rebuild is clear to recreate fresh orders."
            )
            self._emit_structured(
                "range_ladder_runtime_config_rebuild_ready",
                connector=self.config.connector_name,
                trading_pair=self.config.trading_pair,
            )

        # One-sided / wind-down mode (cancel_disabled_side_orders=True): stop the resting
        # orders on a DISABLED side, bypass-marking each level so the cancel starts no
        # residual cooldown (identical to the hard-pause / session-end / config-rebuild
        # branches). Unlike those branches this does NOT return: the still-enabled side's
        # normal refresh/reconcile continues below in the same cycle. With the flag False
        # the disabled side's resting orders are left to fill naturally and only NEW
        # placement is frozen (the create-path guards).
        if self.config.cancel_disabled_side_orders and (
                not self.config.enable_buys or not self.config.enable_sells):
            for executor in active_order_executors:
                side = self._executor_side(executor)
                if side == TradeType.BUY and not self.config.enable_buys:
                    side_name = "buy"
                elif side == TradeType.SELL and not self.config.enable_sells:
                    side_name = "sell"
                else:
                    continue
                level_id = getattr(executor.config, "level_id", "")
                self._mark_bypass_cooldown_for_level(level_id)
                actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                self._emit_structured(
                    "range_ladder_side_disabled_stop",
                    executor_id=executor.id,
                    level_id=level_id,
                    side=side_name,
                )

        # Refresh policy: cancel and recreate resting orders to track current prices/budgets.
        now = self.market_data_provider.time()

        # Targeted dust stops queued by the intended-vs-live reconciliation: cancel live
        # orders the budget preflight resized below preflight_min_fill_ratio so their levels
        # can be retried at full size (a dust order burns its level and defeats the
        # under-placement detection).
        if self._reconcile_stop_ids:
            for executor in active_order_executors:
                if executor.id in self._reconcile_stop_ids:
                    level_id = getattr(executor.config, "level_id", "")
                    self._mark_bypass_cooldown_for_level(level_id)
                    actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                    self._emit_structured(
                        "range_ladder_reconcile_dust_stop_issued",
                        executor_id=executor.id,
                        level_id=level_id,
                    )
            self._reconcile_stop_ids.clear()

        # Post-refresh settle gate: if we recently emitted refresh cancels, don't
        # emit more until the configured settle window expires. This gives the
        # exchange time to release collateral and balances to converge before
        # the next create wave.
        if now < self._refresh_quiet_until:
            return actions

        if self.config.event_refresh_enabled:
            # Per-side model: cancel the resting orders on whichever side(s) a trigger marked
            # dirty (fill cross-side, cooldown lapse, or the global timer), skipping the cancel
            # when the rebuild would reproduce the same book (no-op / dust guard).
            refresh_stopped_any = self._append_dirty_side_cancels(now, actions, active_order_executors)
        else:
            # LEGACY (event_refresh_enabled=False): per-executor-age refresh -- cancel any order
            # older than executor_refresh_time.
            refresh_stopped_any = False
            legacy_stopped: Dict[TradeType, List[ExecutorInfo]] = {TradeType.BUY: [], TradeType.SELL: []}
            for executor in active_order_executors:
                legacy_side = self._executor_side(executor)
                if ((legacy_side == TradeType.BUY and not self.config.enable_buys)
                        or (legacy_side == TradeType.SELL and not self.config.enable_sells)):
                    # One-sided / wind-down mode: an age-refresh cancel on a DISABLED side
                    # would either duplicate the cancel_disabled_side_orders stop emitted
                    # above this cycle, or (flag False) kill an order that must be left to
                    # fill naturally -- the disabled side never rebuilds, so a refresh
                    # cancel is a silent liquidation either way.
                    continue
                age = now - executor.timestamp
                if age >= self.config.executor_refresh_time:
                    # v12 Issue 2: a refresh cancel must NEVER start a cooldown -- nothing
                    # filled, the order is merely being re-priced. Bypass-mark the level before
                    # the stop (identical to the hard-pause, session-end, and config-rebuild
                    # stop branches) so _recently_closed_level_ids does not park it on cooldown.
                    self._mark_bypass_cooldown_for_level(getattr(executor.config, "level_id", ""))
                    actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
                    self._emit_structured(
                        "range_ladder_refresh_stop",
                        executor_id=executor.id,
                        level_id=getattr(executor.config, "level_id", ""),
                        age_s=round(age, 3),
                    )
                    refresh_stopped_any = True
                    executor_side = self._executor_side(executor)
                    if executor_side in legacy_stopped:
                        legacy_stopped[executor_side].append(executor)
            # Refresh-wave record (fix 1) for the legacy path: the re-place next cycle sizes
            # from the free budget, which must credit these cancels' reservations too.
            for legacy_side, stopped_executors in legacy_stopped.items():
                if stopped_executors:
                    self._record_refresh_wave_cancels(legacy_side, stopped_executors, now, accumulate=True)

        if refresh_stopped_any and self.config.post_refresh_settle_seconds > 0:
            self._refresh_quiet_until = now + self.config.post_refresh_settle_seconds
            self._emit_structured(
                "range_ladder_refresh_settle_window_opened",
                quiet_until_ts=self._refresh_quiet_until,
                settle_s=self.config.post_refresh_settle_seconds,
                stops_this_cycle=len([a for a in actions if hasattr(a, "executor_id")]),
            )

        return actions

    def to_format_status(self) -> List[str]:
        if not self.processed_data:
            return ["Controller not ready."]
        p = self.processed_data
        blocked = sorted(list(p["blocked_level_ids"]))
        # hbpurse P4: the purse block rides processed_data on healthy cycles; degraded/
        # unavailable paths fall back to a live read so the status never KeyErrors.
        pb = p.get("purse") or self._purse_status_block()
        lines = [
            "Strategy: fixed range inventory ladder",
            f"Pair: {self.config.connector_name} {self.config.trading_pair}",
            f"Mid / Bid / Ask: {p['reference_price']:.6f} / {p['best_bid']:.6f} / {p['best_ask']:.6f}",
            f"Price regime: {p['price_regime']} | Config rebuild pending: {p['config_rebuild_pending']}",
            f"Market data ready: {p.get('market_data_ready', True)} | Hard pause: {p.get('market_data_hard_pause', False)}",
            f"Initialization ready: {p.get('initialization_ready', True)} | Session expired: {p.get('session_expired', False)}",
            f"Wallet avail / total: {p['available_quote_balance']:.6f} / {p['total_quote_balance']:.6f} {p['quote_asset']} | {p['available_base_balance']:.6f} / {p['total_base_balance']:.6f} {p['base_asset']}",
            f"Managed quote / base: {p['managed_quote_total']:.6f} {p['quote_asset']} / {p['managed_base_total']:.6f} {p['base_asset']}",
            f"Managed fund value: {p['managed_fund_value_quote']:.6f} {p['quote_asset']} | Throttle factor: {p['cap_factor']:.6f}",
            f"Seed value / Deploy ceiling: {p.get('seed_value_quote', Decimal('0')):.6f} / {p.get('deploy_ceiling_quote', Decimal('0')):.6f} {p['quote_asset']} (cap {self.config.max_fund_value_quote})",
            f"Refresh model: {'event / per-side' if p.get('event_refresh_enabled', self.config.event_refresh_enabled) else 'legacy / per-executor-age'} | "
            f"global refresh in {p.get('global_refresh_remaining_s', 0.0):.0f}s (every {self.config.executor_refresh_time}s)",
            f"Buy cooldown {p.get('buy_cooldown_time', self.config.effective_buy_cooldown_time)}s "
            f"({'lapses in %.0fs' % p['buy_cooldown_remaining_s'] if p.get('buy_cooldown_armed') and p.get('buy_cooldown_remaining_s') is not None else 'idle'}) | "
            f"dirty={p.get('buy_side_dirty', False)}{(' (%s)' % p.get('buy_dirty_reason')) if p.get('buy_side_dirty') and p.get('buy_dirty_reason') else ''}",
            f"Sell cooldown {p.get('sell_cooldown_time', self.config.effective_sell_cooldown_time)}s "
            f"({'lapses in %.0fs' % p['sell_cooldown_remaining_s'] if p.get('sell_cooldown_armed') and p.get('sell_cooldown_remaining_s') is not None else 'idle'}) | "
            f"dirty={p.get('sell_side_dirty', False)}{(' (%s)' % p.get('sell_dirty_reason')) if p.get('sell_side_dirty') and p.get('sell_dirty_reason') else ''}",
            f"Deployable quote / base: {p['deployable_quote_total']:.6f} {p['quote_asset']} / {p['deployable_base_total']:.6f} {p['base_asset']}",
            f"Funding mode: {'ledger (own owned_*_free, wallet-floored)' if p.get('ledger_funded_budgets', self.config.ledger_funded_budgets) else 'legacy (raw wallet)'} | "
            f"owned_free q/b: {p.get('owned_quote_free', Decimal('0')):.6f} / {p.get('owned_base_free', Decimal('0')):.6f} | "
            f"wallet avail q/b: {p.get('available_quote_balance', Decimal('0')):.6f} / {p.get('available_base_balance', Decimal('0')):.6f}",
            f"Free buy budget: {p['free_buy_budget_quote']:.6f} {p['quote_asset']}",
            f"Shared-account quote quota: "
            f"{('none' if self.config.shared_account_quote_quota is None else f'{self.config.shared_account_quote_quota:.6f}')} "
            f"{p['quote_asset']}",
            f"Free sell inventory: {p['free_sell_budget_base']:.6f} {p['base_asset']}",
            (
                f"Post-refresh settle: active for {round(self._refresh_quiet_until - self.market_data_provider.time(), 1)}s more"
                if self._refresh_quiet_until > self.market_data_provider.time()
                else (
                    f"Post-refresh settle: idle (configured={self.config.post_refresh_settle_seconds}s)"
                    if self.config.post_refresh_settle_seconds > 0
                    else "Post-refresh settle: disabled"
                )
            ),
            f"Inventory PnL (real/unreal/global): {p['inventory_realized_pnl_quote']:.6f} / "
            f"{p['inventory_unrealized_pnl_quote']:.6f} / {p['inventory_global_pnl_quote']:.6f} {p['quote_asset']}",
            f"Inventory fees: {p['inventory_cum_fees_quote']:.6f} {p['quote_asset']} | "
            f"Net base held: {p['inventory_net_base_amount']:.6f} {p['base_asset']}",
            # hbpurse P4 (F9): the old "since init" label implied inception; this figure is
            # epoch-relative and mark-to-market (rebaselined by reseed/re-init). Inception
            # accounting lives in the purse lines below.
            f"Fund growth since epoch (MTM): {p['fund_growth_quote']:.6f} {p['quote_asset']} | "
            f"Reconciliation gap: {p['reconciliation_gap_quote']:.6f} {p['quote_asset']}",
            f"Purse (inception): contributed {pb['contributed']:.6f} / withdrawn {pb['withdrawn']:.6f} "
            f"{p['quote_asset']} | earned {pb['earned_total']:.6f} "
            f"({pb.get('earned_total_pct', Decimal('0')):+.2f}%) "
            f"(realized {pb['earned_realized']:.6f} / unrealized {pb['unrealized']:.6f}) | "
            f"drift {pb['drift']:.6f}",
            f"Purse epoch: {pb['epoch_id'] or 'n/a'} ({pb['opening_basis_quality'] or 'n/a'}) | "
            f"reanchors: {pb['reanchor_count']} | degraded: {pb['accounting_degraded']} | "
            f"journal: {pb['purse_path']}",
            # hbpurse P5: declared-flow + checkpoint + carried-prune drift markers.
            f"Purse flows: last {pb.get('last_flow_token') or 'none'} | "
            f"armed {pb.get('armed_flow_token') or 'none'} | "
            f"checkpoint age {('n/a' if pb.get('checkpoint_age_s') is None else '%.0fs' % pb['checkpoint_age_s'])} | "
            f"carried-prune drift {pb.get('carried_prune_drift_quote', Decimal('0')):.6f} {p['quote_asset']}",
            f"Reserved wallet balances: {p['reserve_quote_balance']:.6f} {p['quote_asset']} / {p['reserve_base_balance']:.6f} {p['base_asset']}",
            f"State file: {self.state_path} | Schema: {self.STATE_SCHEMA_VERSION}",
            f"Diagnostic log: {self.diagnostic_log_path if self.config.diagnostic_log_enabled else 'disabled'}",
            f"Session elapsed: {p.get('session_elapsed_s', Decimal('0')):.3f}s | Max session hours: {self.config.max_session_duration_hours}",
        ]
        # One-sided / wind-down mode banner, inserted right under the pair header so a
        # disabled side is impossible to miss.
        disabled_banners = []
        resting_mode = ("resting orders are cancelled"
                        if self.config.cancel_disabled_side_orders
                        else "resting orders left to fill naturally")
        if not self.config.enable_buys:
            disabled_banners.append(f"*** BUY SIDE DISABLED (winding down / off) -- {resting_mode} ***")
        if not self.config.enable_sells:
            disabled_banners.append(f"*** SELL SIDE DISABLED (winding down / off) -- {resting_mode} ***")
        lines[2:2] = disabled_banners
        if not p.get("market_data_ready", True):
            lines.append(f"Market data error: {p.get('market_data_error', '')}")
        if p.get("market_data_hard_pause", False):
            lines.append(
                f"Market data unavailable for: {p.get('market_data_unavailable_duration_s', Decimal('0')):.3f}s "
                f"(threshold {self.config.max_market_data_unavailable_seconds}s)"
            )
        if not p.get("initialization_ready", True):
            lines.append(f"Initialization blocked: {p.get('initialization_blocked_reason', '')}")
        if p.get("session_expired", False):
            lines.append(f"Session expired reason: {p.get('session_expired_reason', '')}")
        if self._state_migrated_from_version is not None:
            lines.append(f"State migrated from schema version: {self._state_migrated_from_version}")
        lines.append(
            f"Tracked held positions: {len(self.positions_held or [])} | Active executors: {len(self._active_order_executors())}"
        )
        ownership = self._unowned_order_summary
        lines.append(
            f"Order ownership: {'DEGRADED / creates blocked' if ownership.get('count', 0) else 'healthy'} | "
            f"unowned={ownership.get('count', 0)} | buy quote={ownership.get('buy_quote', Decimal('0'))} | "
            f"sell base={ownership.get('sell_base', Decimal('0'))}"
        )
        lines.append(f"Reservation sources buy: {self._buy_reservation_sources} | sell: {self._sell_reservation_sources}")
        if blocked:
            lines.append(f"Blocked/cooldown levels: {', '.join(blocked)}")
        else:
            lines.append("Blocked/cooldown levels: none")
        # Show eligible price levels based on current bid/ask.
        # v12 Issue 4: take the level index directly via enumerate -- never look it up by
        # value (buy_prices.index(price)), which is O(n^2) and silently wrong with dup prices.
        eligible_buys = [
            str(price) for idx, price in enumerate(self.config.buy_prices)
            if self._can_place_buy_level(price)
            and self._buy_level_id(idx) not in p["blocked_level_ids"]
        ]
        eligible_sells = [
            str(price) for idx, price in enumerate(self.config.sell_prices)
            if self._can_place_sell_level(price)
            and self._sell_level_id(idx) not in p["blocked_level_ids"]
        ]
        lines.append(f"Eligible buy prices: {', '.join(eligible_buys) if eligible_buys else 'none'}")
        lines.append(f"Eligible sell prices: {', '.join(eligible_sells) if eligible_sells else 'none'}")
        if (self.config.out_of_range_action == "market_exit"
                and p.get("price_regime") in ("above_sell_range", "below_buy_range")):
            if p["price_regime"] == "above_sell_range":
                oob_id = self._sell_oob_level_id()
                sizing = (f"sell {p['free_sell_budget_base']:.6f} {p['base_asset']} "
                          f"@ limit {self.config.sell_prices[-1]} (crossing)")
            else:
                oob_id = self._buy_oob_level_id()
                sizing = (f"buy {p['free_buy_budget_quote']:.6f} {p['quote_asset']} "
                          f"@ limit {self.config.buy_prices[-1]} (crossing)")
            state = "placed (live)" if oob_id in p["blocked_level_ids"] else "armed"
            lines.append(f"Out-of-range exit: {state} | {sizing}")
        return lines

    def get_custom_info(self) -> dict:
        if not self.processed_data:
            return {}
        p = self.processed_data
        return {
            "strategy": "range_inventory_ladder",
            "connector": self.config.connector_name,
            "trading_pair": self.config.trading_pair,
            "reference_price": str(p["reference_price"]),
            "managed_quote_total": str(p["managed_quote_total"]),
            "managed_base_total": str(p["managed_base_total"]),
            "managed_fund_value_quote": str(p["managed_fund_value_quote"]),
            "cap_factor": str(p["cap_factor"]),
            "seed_value_quote": str(p.get("seed_value_quote", Decimal("0"))),
            "deploy_ceiling_quote": str(p.get("deploy_ceiling_quote", Decimal("0"))),
            "deploy_headroom_quote": str(p.get("deploy_headroom_quote", Decimal("0"))),
            "max_fund_value_quote": str(self.config.max_fund_value_quote),
            "event_refresh_enabled": str(p.get("event_refresh_enabled", self.config.event_refresh_enabled)),
            "buy_cooldown_time": str(p.get("buy_cooldown_time", self.config.effective_buy_cooldown_time)),
            "sell_cooldown_time": str(p.get("sell_cooldown_time", self.config.effective_sell_cooldown_time)),
            "buy_cooldown_armed": str(p.get("buy_cooldown_armed", False)),
            "sell_cooldown_armed": str(p.get("sell_cooldown_armed", False)),
            "buy_cooldown_remaining_s": str(p.get("buy_cooldown_remaining_s")),
            "sell_cooldown_remaining_s": str(p.get("sell_cooldown_remaining_s")),
            "buy_side_dirty": str(p.get("buy_side_dirty", False)),
            "sell_side_dirty": str(p.get("sell_side_dirty", False)),
            "buy_dirty_reason": str(p.get("buy_dirty_reason", "")),
            "sell_dirty_reason": str(p.get("sell_dirty_reason", "")),
            "last_global_refresh_ts": str(p.get("last_global_refresh_ts", 0.0)),
            "global_refresh_remaining_s": str(p.get("global_refresh_remaining_s", 0.0)),
            "deployable_quote_total": str(p["deployable_quote_total"]),
            "deployable_base_total": str(p["deployable_base_total"]),
            "free_buy_budget_quote": str(p["free_buy_budget_quote"]),
            "free_sell_budget_base": str(p["free_sell_budget_base"]),
            "buy_fee_headroom_quote": str(p.get("buy_fee_headroom_quote", Decimal("0"))),
            "ledger_surplus_quote": str(p.get("ledger_surplus_quote", Decimal("0"))),
            "refresh_wave_release_buy_quote": str(p.get("refresh_wave_release_buy_quote", Decimal("0"))),
            "refresh_wave_release_sell_base": str(p.get("refresh_wave_release_sell_base", Decimal("0"))),
            "ledger_funded_budgets": str(p.get("ledger_funded_budgets", self.config.ledger_funded_budgets)),
            "owned_quote_free": str(p.get("owned_quote_free", Decimal("0"))),
            "owned_base_free": str(p.get("owned_base_free", Decimal("0"))),
            "available_quote_balance": str(p.get("available_quote_balance", "0")),
            "available_base_balance": str(p.get("available_base_balance", "0")),
            "total_quote_balance": str(p.get("total_quote_balance", "0")),
            "total_base_balance": str(p.get("total_base_balance", "0")),
            "reserve_quote_balance": str(p["reserve_quote_balance"]),
            "reserve_base_balance": str(p["reserve_base_balance"]),
            "inventory_realized_pnl_quote": str(p["inventory_realized_pnl_quote"]),
            "inventory_unrealized_pnl_quote": str(p["inventory_unrealized_pnl_quote"]),
            "inventory_cum_fees_quote": str(p["inventory_cum_fees_quote"]),
            "inventory_global_pnl_quote": str(p["inventory_global_pnl_quote"]),
            "inventory_net_base_amount": str(p["inventory_net_base_amount"]),
            "inventory_abs_notional_quote": str(p["inventory_abs_notional_quote"]),
            "initial_fund_value_quote": str(p["initial_fund_value_quote"]),
            "fund_growth_quote": str(p["fund_growth_quote"]),
            # hbpurse P4 (F9): clarified alias for fund_growth_quote -- the figure is EPOCH-
            # relative and mark-to-market, not inception realized earned (that lives in the
            # purse block). The old key keeps its key and value byte-identically.
            "fund_growth_since_epoch_mtm": str(p["fund_growth_quote"]),
            "reconciliation_gap_quote": str(p["reconciliation_gap_quote"]),
            "state_file": str(self.state_path),
            "state_schema_version": str(self.STATE_SCHEMA_VERSION),
            "state_recovery_reason": self._state_recovery_reason or "",
            "state_migrated_from_version": str(self._state_migrated_from_version) if self._state_migrated_from_version is not None else "",
            # hbpurse P2 (CDX-M01) + P4: fail-closed accounting health. True means a state
            # commit failed OR the purse journal is degraded; NEW orders are suppressed until
            # the next durable save (the create gate blocks on exactly this disjunction).
            "accounting_degraded": str(self._accounting_degraded or self._purse_degraded),
            "state_io_failures": self._state_io_failures,
            "order_ownership_degraded": str(self._unowned_order_summary.get("count", 0) > 0),
            "unowned_connector_orders": self._json_safe(self._unowned_order_summary),
            # hbpurse P4 (F13/F1): the inception purse block -- contributed / withdrawn /
            # earned / drift per the contract formulas, plus the epoch markers that make
            # controller_performance_snapshots retroactively segmentable.
            "purse": self._json_safe(p.get("purse") or self._purse_status_block()),
            "price_regime": str(p.get("price_regime", "")),
            "out_of_range_action": str(self.config.out_of_range_action),
            "enable_buys": str(self.config.enable_buys),
            "enable_sells": str(self.config.enable_sells),
            "cancel_disabled_side_orders": str(self.config.cancel_disabled_side_orders),
            "config_rebuild_pending": str(self._config_rebuild_pending),
            "market_data_ready": str(p.get("market_data_ready", True)),
            "market_data_error": p.get("market_data_error", ""),
            "market_data_unavailable_duration_s": str(p.get("market_data_unavailable_duration_s", Decimal("0"))),
            "market_data_hard_pause": str(p.get("market_data_hard_pause", False)),
            "initialization_ready": str(p.get("initialization_ready", True)),
            "initialization_blocked_reason": p.get("initialization_blocked_reason", ""),
            "session_elapsed_s": str(p.get("session_elapsed_s", Decimal("0"))),
            "session_expired": str(p.get("session_expired", False)),
            "session_expired_reason": p.get("session_expired_reason", ""),
            "diagnostic_log_enabled": str(self.config.diagnostic_log_enabled),
            "diagnostic_log_path": str(self.diagnostic_log_path),
            "diagnostic_heartbeat_interval_seconds": str(self.config.diagnostic_heartbeat_interval_seconds),
            "buy_prices": [str(price) for price in self.config.buy_prices],
            "sell_prices": [str(price) for price in self.config.sell_prices],
            "blocked_level_ids": sorted(list(p["blocked_level_ids"])),
            "active_order_executors": len(self._active_order_executors()),
            "tracked_positions": len(self.positions_held or []),
            "reservation_sources_buy": self._buy_reservation_sources,
            "reservation_sources_sell": self._sell_reservation_sources,
            "timestamp_ms": int(self.market_data_provider.time() * 1e3),
        }
