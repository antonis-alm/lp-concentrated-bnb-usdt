import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from strategy import LPConcentratedBNBUSDTStrategy


def _load_config() -> dict:
    with (Path(__file__).parent.parent / "config.json").open() as f:
        return json.load(f)


def _balance(amount: str, usd: str) -> MagicMock:
    b = MagicMock()
    b.balance = Decimal(amount)
    b.balance_usd = Decimal(usd)
    return b


def _market(
    *,
    wbnb_price: str = "600",
    usdt_price: str = "1",
    wbnb_balance: str = "1.0",
    wbnb_usd: str = "600",
    usdt_balance: str = "600",
    usdt_usd: str = "600",
    est_swap_gas_usd: str = "1",
) -> MagicMock:
    market = MagicMock()
    market.price.side_effect = lambda token: {
        "WBNB": Decimal(wbnb_price),
        "USDT": Decimal(usdt_price),
    }[token]
    balances = {
        "WBNB": _balance(wbnb_balance, wbnb_usd),
        "USDT": _balance(usdt_balance, usdt_usd),
    }
    market.balance.side_effect = lambda token: balances[token]
    market.estimate_swap_gas_cost_usd.return_value = Decimal(est_swap_gas_usd)
    return market


@pytest.fixture
def config() -> dict:
    return _load_config()


@pytest.fixture
def strategy(config: dict) -> LPConcentratedBNBUSDTStrategy:
    return LPConcentratedBNBUSDTStrategy(
        config=config,
        chain="bsc",
        wallet_address="0x" + "1" * 40,
    )


def test_config_protocol_and_pool(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    assert strategy.protocol == "pancakeswap_v3"
    assert strategy.pool == "WBNB/USDT/500"
    assert strategy.chain == "bsc"


def test_open_lp_when_no_position_and_balanced(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    market = _market()
    intent = strategy.decide(market)
    assert intent.intent_type.value == "LP_OPEN"
    assert intent.protocol == "pancakeswap_v3"
    assert intent.pool == "WBNB/USDT/500"
    assert intent.amount0 == Decimal("1.0") * Decimal("0.995")
    assert intent.amount1 == Decimal("600") * Decimal("0.995")
    assert intent.range_lower == Decimal("600") * Decimal("0.995")
    assert intent.range_upper == Decimal("600") * Decimal("1.005")


def test_hold_when_position_in_range(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    strategy._position_id = "101"
    strategy._lower_bound = Decimal("597")
    strategy._upper_bound = Decimal("603")
    intent = strategy.decide(_market(wbnb_price="600"))
    assert intent.intent_type.value == "HOLD"


def test_close_when_out_of_range_and_cost_ok(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    strategy._position_id = "101"
    strategy._lower_bound = Decimal("597")
    strategy._upper_bound = Decimal("603")
    strategy.fees_since_last_rebalance_usd = Decimal("5")
    intent = strategy.decide(_market(wbnb_price="620", est_swap_gas_usd="1"))
    assert intent.intent_type.value == "LP_CLOSE"
    assert intent.position_id == "101"
    assert intent.collect_fees is True


def test_skip_rebalance_when_cost_exceeds_fees(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    strategy._position_id = "101"
    strategy._lower_bound = Decimal("597")
    strategy._upper_bound = Decimal("603")
    strategy.fees_since_last_rebalance_usd = Decimal("1")
    intent = strategy.decide(_market(wbnb_price="620", est_swap_gas_usd="1"))
    assert intent.intent_type.value == "HOLD"
    assert "exceeds fees" in intent.reason


def test_minimal_swap_when_single_sided(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    market = _market(wbnb_balance="2", wbnb_usd="1200", usdt_balance="0", usdt_usd="0")
    intent = strategy.decide(market)
    assert intent.intent_type.value == "SWAP"
    assert intent.protocol == "pancakeswap_v3"
    assert intent.from_token == "WBNB"
    assert intent.to_token == "USDT"
    assert intent.max_slippage == Decimal("0.005")
    assert intent.amount_usd == Decimal("588")


def test_hold_if_bootstrap_swap_disabled(config: dict) -> None:
    config["bootstrap_swap_enabled"] = False
    strategy = LPConcentratedBNBUSDTStrategy(config=config, chain="bsc", wallet_address="0x" + "2" * 40)
    market = _market(wbnb_balance="2", wbnb_usd="1200", usdt_balance="0", usdt_usd="0")
    intent = strategy.decide(market)
    assert intent.intent_type.value == "HOLD"
    assert "bootstrap swap disabled" in intent.reason


def test_force_actions_open_swap_close(config: dict) -> None:
    config["force_action"] = "open"
    strategy_open = LPConcentratedBNBUSDTStrategy(config=config, chain="bsc", wallet_address="0x" + "3" * 40)
    assert strategy_open.decide(_market()).intent_type.value == "LP_OPEN"

    config["force_action"] = "swap"
    strategy_swap = LPConcentratedBNBUSDTStrategy(config=config, chain="bsc", wallet_address="0x" + "3" * 40)
    swap_intent = strategy_swap.decide(_market())
    assert swap_intent.intent_type.value == "SWAP"
    assert swap_intent.amount_usd == Decimal("25")

    config["force_action"] = "close"
    config["force_position_id"] = "555"
    strategy_close = LPConcentratedBNBUSDTStrategy(config=config, chain="bsc", wallet_address="0x" + "3" * 40)
    close_intent = strategy_close.decide(_market())
    assert close_intent.intent_type.value == "LP_CLOSE"
    assert close_intent.position_id == "555"


def test_price_unavailable_returns_hold(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    market = _market()
    market.price.side_effect = ValueError("price unavailable")
    intent = strategy.decide(market)
    assert intent.intent_type.value == "HOLD"


def test_on_intent_executed_open_and_close_accounting(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    open_intent = MagicMock()
    open_intent.intent_type.value = "LP_OPEN"
    open_intent.range_lower = Decimal("597")
    open_intent.range_upper = Decimal("603")
    open_result = MagicMock()
    open_result.position_id = 777

    strategy.on_intent_executed(open_intent, success=True, result=open_result)
    assert strategy._position_id == "777"
    assert strategy.lp_entry_price == Decimal("600")

    close_intent = MagicMock()
    close_intent.intent_type.value = "LP_CLOSE"
    close_result = MagicMock()
    close_result.fees_earned_usd = Decimal("2.5")
    close_result.realized_pnl_usd = Decimal("1.2")

    strategy.on_intent_executed(close_intent, success=True, result=close_result)
    assert strategy._position_id is None
    assert strategy.rebalance_count == 1
    assert strategy.fees_earned_total_usd == Decimal("2.5")
    assert strategy.realized_pnl_per_rebalance[-1] == "1.2"


def test_teardown_generates_only_close_intent(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    strategy._position_id = "444"
    intents = strategy.generate_teardown_intents(mode=None, market=None)
    assert len(intents) == 1
    assert intents[0].intent_type.value == "LP_CLOSE"
    assert intents[0].position_id == "444"


def test_teardown_empty_when_no_position(strategy: LPConcentratedBNBUSDTStrategy) -> None:
    assert strategy.generate_teardown_intents(mode=None, market=None) == []


def test_persistent_state_roundtrip(strategy: LPConcentratedBNBUSDTStrategy, config: dict) -> None:
    strategy._position_id = "999"
    strategy._lower_bound = Decimal("500")
    strategy._upper_bound = Decimal("700")
    strategy.fees_earned_total_usd = Decimal("11")
    state = strategy.get_persistent_state()

    fresh = LPConcentratedBNBUSDTStrategy(config=config, chain="bsc", wallet_address="0x" + "4" * 40)
    fresh.load_persistent_state(state)

    assert fresh._position_id == "999"
    assert fresh._lower_bound == Decimal("500")
    assert fresh._upper_bound == Decimal("700")
    assert fresh.fees_earned_total_usd == Decimal("11")
