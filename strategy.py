import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from almanak.framework.data import BalanceUnavailableError, MarketSnapshotError, PriceUnavailableError
from almanak.framework.intents import Intent
from almanak.framework.market import GasUnavailableError, MarketSnapshot
from almanak.framework.strategies import IntentStrategy, almanak_strategy

logger = logging.getLogger(__name__)

_DATA_UNAVAILABLE_ERRORS = (
    PriceUnavailableError,
    BalanceUnavailableError,
    GasUnavailableError,
    MarketSnapshotError,
    KeyError,
    ValueError,
    ArithmeticError,
)


def _cfg(config: Any, key: str, default: Any = None) -> Any:
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return default


@almanak_strategy(
    name="l_p_concentrated_b_n_b_u_s_d_t",
    description="Single-position concentrated LP on PancakeSwap V3 BNB/USDT",
    version="1.0.0",
    author="Generated",
    tags=["dynamic_lp", "pancakeswap_v3", "bsc"],
    supported_chains=["bsc"],
    supported_protocols=["pancakeswap_v3"],
    intent_types=["LP_OPEN", "LP_CLOSE", "SWAP", "HOLD"],
    default_chain="bsc",
    quote_asset="USD",
)
class LPConcentratedBNBUSDTStrategy(IntentStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.config_chain = str(_cfg(self.config, "chain", self.chain or "bsc"))
        self.protocol = str(_cfg(self.config, "protocol", "pancakeswap_v3"))
        self.pool = str(_cfg(self.config, "pool", "WBNB/USDT/500"))
        self.base_token = str(_cfg(self.config, "base_token", "WBNB"))
        self.quote_token = str(_cfg(self.config, "quote_token", "USDT"))

        self.range_half_width_pct = _to_decimal(_cfg(self.config, "range_half_width_pct", "0.5"))
        self.deploy_fraction = _to_decimal(_cfg(self.config, "deploy_fraction", "0.995"))
        self.ratio_target_base_pct = _to_decimal(_cfg(self.config, "ratio_target_base_pct", "50"))
        self.ratio_tolerance_pct = _to_decimal(_cfg(self.config, "ratio_tolerance_pct", "1.0"))
        self.bootstrap_swap_enabled = bool(_cfg(self.config, "bootstrap_swap_enabled", True))
        self.bootstrap_swap_min_only = bool(_cfg(self.config, "bootstrap_swap_min_only", True))
        self.swap_max_slippage_pct = _to_decimal(_cfg(self.config, "swap_max_slippage_pct", "0.5"))
        self.gas_fee_guard_enabled = bool(_cfg(self.config, "gas_fee_guard_enabled", True))
        self.rebalance_tx_cost_multiplier = _to_decimal(_cfg(self.config, "rebalance_tx_cost_multiplier", "3"))

        self.force_action = str(_cfg(self.config, "force_action", "") or "").strip().lower()
        self.force_position_id = _cfg(self.config, "force_position_id", None)
        self.force_swap_from_token = str(_cfg(self.config, "force_swap_from_token", self.base_token))
        self.force_swap_amount_usd = _to_decimal(_cfg(self.config, "force_swap_amount_usd", "25"))

        self._position_id: str | None = None
        self._lower_bound: Decimal | None = None
        self._upper_bound: Decimal | None = None

        self.rebalance_count = int(_cfg(self.config, "rebalance_count", 0))
        self.fees_earned_total_usd = _to_decimal(_cfg(self.config, "fees_earned_total_usd", "0"))
        self.fees_since_last_rebalance_usd = _to_decimal(
            _cfg(self.config, "fees_since_last_rebalance_usd", "0")
        )
        self.swap_costs_total_usd = _to_decimal(_cfg(self.config, "swap_costs_total_usd", "0"))
        self.lp_entry_price: Decimal | None = None
        self.last_lp_value_usd = _to_decimal(_cfg(self.config, "last_lp_value_usd", "0"))
        self.realized_pnl_per_rebalance = list(_cfg(self.config, "realized_pnl_per_rebalance", []))

    def decide(self, market: MarketSnapshot) -> Intent | None:
        if self.force_action:
            return self._forced_intent(market)

        try:
            current_price = self._current_price(market)
        except _DATA_UNAVAILABLE_ERRORS as err:
            return Intent.hold(reason=f"price unavailable: {err}")

        if self._position_id:
            if self._lower_bound is None or self._upper_bound is None:
                return Intent.hold(reason="position exists but range bounds missing")

            if self._lower_bound <= current_price <= self._upper_bound:
                return Intent.hold(reason="position remains in active range")

            if self._should_skip_rebalance(market):
                return Intent.hold(reason="rebalance skipped: estimated tx cost exceeds fees")

            return Intent.lp_close(
                position_id=self._position_id,
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
            )

        try:
            base_balance = market.balance(self.base_token)
            quote_balance = market.balance(self.quote_token)
        except _DATA_UNAVAILABLE_ERRORS as err:
            return Intent.hold(reason=f"balance unavailable: {err}")

        base_units = _to_decimal(getattr(base_balance, "balance", "0"))
        quote_units = _to_decimal(getattr(quote_balance, "balance", "0"))
        base_usd = _to_decimal(getattr(base_balance, "balance_usd", "0"))
        quote_usd = _to_decimal(getattr(quote_balance, "balance_usd", "0"))
        total_usd = base_usd + quote_usd
        self.last_lp_value_usd = total_usd

        if total_usd <= Decimal("0"):
            return Intent.hold(reason="no deployable inventory")

        swap_plan = self._rebalance_swap_plan(base_usd, quote_usd, total_usd)
        if swap_plan is not None:
            if not self.bootstrap_swap_enabled:
                return Intent.hold(reason="inventory imbalanced and bootstrap swap disabled")
            from_token, to_token, amount_usd = swap_plan
            return Intent.swap(
                from_token=from_token,
                to_token=to_token,
                amount_usd=amount_usd,
                max_slippage=self.swap_max_slippage_pct / Decimal("100"),
                protocol=self.protocol,
            )

        half_width_fraction = self.range_half_width_pct / Decimal("100")
        lower = current_price * (Decimal("1") - half_width_fraction)
        upper = current_price * (Decimal("1") + half_width_fraction)
        open_base = base_units * self.deploy_fraction
        open_quote = quote_units * self.deploy_fraction

        return Intent.lp_open(
            pool=self.pool,
            amount0=open_base,
            amount1=open_quote,
            range_lower=lower,
            range_upper=upper,
            protocol=self.protocol,
        )

    def _current_price(self, market: MarketSnapshot) -> Decimal:
        base_price = _to_decimal(market.price(self.base_token))
        quote_price = _to_decimal(market.price(self.quote_token))
        if base_price <= 0 or quote_price <= 0:
            raise ValueError("non-positive token price")
        return base_price / quote_price

    def _rebalance_swap_plan(
        self,
        base_usd: Decimal,
        quote_usd: Decimal,
        total_usd: Decimal,
    ) -> tuple[str, str, Decimal] | None:
        target_base = total_usd * (self.ratio_target_base_pct / Decimal("100"))
        tolerance = total_usd * (self.ratio_tolerance_pct / Decimal("100"))
        lower_target = target_base - tolerance
        upper_target = target_base + tolerance

        if base_usd > upper_target:
            amount = base_usd - upper_target if self.bootstrap_swap_min_only else base_usd - target_base
            if amount > 0:
                return (self.base_token, self.quote_token, amount)
        if base_usd < lower_target:
            amount = lower_target - base_usd if self.bootstrap_swap_min_only else target_base - base_usd
            if amount > 0:
                return (self.quote_token, self.base_token, amount)
        return None

    def _should_skip_rebalance(self, market: MarketSnapshot) -> bool:
        if not self.gas_fee_guard_enabled:
            return False
        try:
            est_swap_cost = _to_decimal(market.estimate_swap_gas_cost_usd(chain=self.config_chain))
        except _DATA_UNAVAILABLE_ERRORS:
            return False

        estimated_rebalance_cost = est_swap_cost * self.rebalance_tx_cost_multiplier
        return estimated_rebalance_cost > self.fees_since_last_rebalance_usd

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "open":
            current_price = self._current_price(market)
            base_balance = market.balance(self.base_token)
            quote_balance = market.balance(self.quote_token)
            open_base = _to_decimal(getattr(base_balance, "balance", "0")) * self.deploy_fraction
            open_quote = _to_decimal(getattr(quote_balance, "balance", "0")) * self.deploy_fraction
            half_width_fraction = self.range_half_width_pct / Decimal("100")
            return Intent.lp_open(
                pool=self.pool,
                amount0=open_base,
                amount1=open_quote,
                range_lower=current_price * (Decimal("1") - half_width_fraction),
                range_upper=current_price * (Decimal("1") + half_width_fraction),
                protocol=self.protocol,
            )

        if self.force_action == "swap":
            from_token = self.force_swap_from_token
            to_token = self.quote_token if from_token == self.base_token else self.base_token
            return Intent.swap(
                from_token=from_token,
                to_token=to_token,
                amount_usd=self.force_swap_amount_usd,
                max_slippage=self.swap_max_slippage_pct / Decimal("100"),
                protocol=self.protocol,
            )

        if self.force_action == "close":
            position_id = self.force_position_id or self._position_id or "0"
            return Intent.lp_close(
                position_id=str(position_id),
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
            )

        raise ValueError(f"Unknown force_action: {self.force_action}")

    def on_intent_executed(self, intent: Intent, success: bool, result: Any) -> None:
        if not success:
            return

        intent_type = getattr(intent.intent_type, "value", "")
        if intent_type == "LP_OPEN":
            position_id = getattr(result, "position_id", None)
            self._position_id = str(position_id) if position_id is not None else None
            self._lower_bound = _to_decimal(getattr(intent, "range_lower", None), default=None)
            self._upper_bound = _to_decimal(getattr(intent, "range_upper", None), default=None)
            if self._lower_bound is not None and self._upper_bound is not None:
                self.lp_entry_price = (self._lower_bound + self._upper_bound) / Decimal("2")
            self.fees_since_last_rebalance_usd = Decimal("0")
            return

        if intent_type == "LP_CLOSE":
            self._position_id = None
            self._lower_bound = None
            self._upper_bound = None
            self.rebalance_count += 1

            close_fees = self._extract_result_decimal(
                result,
                keys=("fees_earned_usd", "fees_usd", "collected_fees_usd"),
            )
            self.fees_earned_total_usd += close_fees
            self.fees_since_last_rebalance_usd += close_fees

            realized_pnl = self._extract_result_decimal(
                result,
                keys=("realized_pnl_usd", "pnl_usd"),
            )
            self.realized_pnl_per_rebalance.append(str(realized_pnl))
            return

        if intent_type == "SWAP":
            swap_cost = self._extract_result_decimal(
                result,
                keys=("tx_cost_usd", "gas_cost_usd", "swap_cost_usd"),
            )
            self.swap_costs_total_usd += swap_cost

    def _extract_result_decimal(self, result: Any, keys: tuple[str, ...]) -> Decimal:
        if result is None:
            return Decimal("0")
        for key in keys:
            if hasattr(result, key):
                value = getattr(result, key)
                return _to_decimal(value)
            extracted_data = getattr(result, "extracted_data", None)
            if isinstance(extracted_data, dict) and key in extracted_data:
                return _to_decimal(extracted_data.get(key))
        return Decimal("0")

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": "l_p_concentrated_b_n_b_u_s_d_t",
            "chain": self.config_chain,
            "protocol": self.protocol,
            "pool": self.pool,
            "position_id": self._position_id,
            "lower_bound": str(self._lower_bound) if self._lower_bound is not None else None,
            "upper_bound": str(self._upper_bound) if self._upper_bound is not None else None,
            "lp_entry_price": str(self.lp_entry_price) if self.lp_entry_price is not None else None,
            "rebalance_count": self.rebalance_count,
            "fees_earned_total_usd": str(self.fees_earned_total_usd),
            "fees_since_last_rebalance_usd": str(self.fees_since_last_rebalance_usd),
            "swap_costs_total_usd": str(self.swap_costs_total_usd),
            "last_lp_value_usd": str(self.last_lp_value_usd),
            "realized_pnl_per_rebalance": self.realized_pnl_per_rebalance,
        }

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "position_id": self._position_id,
            "lower_bound": str(self._lower_bound) if self._lower_bound is not None else None,
            "upper_bound": str(self._upper_bound) if self._upper_bound is not None else None,
            "lp_entry_price": str(self.lp_entry_price) if self.lp_entry_price is not None else None,
            "rebalance_count": self.rebalance_count,
            "fees_earned_total_usd": str(self.fees_earned_total_usd),
            "fees_since_last_rebalance_usd": str(self.fees_since_last_rebalance_usd),
            "swap_costs_total_usd": str(self.swap_costs_total_usd),
            "last_lp_value_usd": str(self.last_lp_value_usd),
            "realized_pnl_per_rebalance": self.realized_pnl_per_rebalance,
        }

    def load_persistent_state(self, state: dict[str, Any]) -> None:
        if not state:
            return
        position_id = state.get("position_id")
        self._position_id = str(position_id) if position_id is not None else None
        self._lower_bound = _to_decimal(state.get("lower_bound"), default=None)
        self._upper_bound = _to_decimal(state.get("upper_bound"), default=None)
        self.lp_entry_price = _to_decimal(state.get("lp_entry_price"), default=None)
        self.rebalance_count = int(state.get("rebalance_count", self.rebalance_count))
        self.fees_earned_total_usd = _to_decimal(
            state.get("fees_earned_total_usd"), self.fees_earned_total_usd
        )
        self.fees_since_last_rebalance_usd = _to_decimal(
            state.get("fees_since_last_rebalance_usd"), self.fees_since_last_rebalance_usd
        )
        self.swap_costs_total_usd = _to_decimal(state.get("swap_costs_total_usd"), self.swap_costs_total_usd)
        self.last_lp_value_usd = _to_decimal(state.get("last_lp_value_usd"), self.last_lp_value_usd)
        self.realized_pnl_per_rebalance = list(
            state.get("realized_pnl_per_rebalance", self.realized_pnl_per_rebalance)
        )

    def get_open_positions(self):
        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions: list[PositionInfo] = []
        if self._position_id:
            positions.append(
                PositionInfo(
                    position_type=PositionType.LP,
                    position_id=str(self._position_id),
                    chain=self.config_chain,
                    protocol=self.protocol,
                    value_usd=self.last_lp_value_usd,
                    details={"pool": self.pool},
                )
            )

        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "l_p_concentrated_b_n_b_u_s_d_t"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode=None, market=None) -> list[Intent]:
        if not self._position_id:
            return []
        return [
            Intent.lp_close(
                position_id=str(self._position_id),
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
            )
        ]
