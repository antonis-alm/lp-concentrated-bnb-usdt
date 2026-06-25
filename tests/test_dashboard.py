import importlib
import sys
import types
from unittest.mock import MagicMock


def _load_dashboard_module(monkeypatch):
    fake_streamlit = types.SimpleNamespace(title=MagicMock())

    fake_templates = types.ModuleType("almanak.framework.dashboard.templates")
    fake_templates.get_pancakeswap_v3_config = MagicMock(return_value={"protocol": "pancakeswap_v3"})
    fake_templates.prepare_lp_session_state = MagicMock(return_value={"prepared": True})
    fake_templates.render_lp_dashboard = MagicMock()

    monkeypatch.setitem(sys.modules, "streamlit", fake_streamlit)
    monkeypatch.setitem(sys.modules, "almanak.framework.dashboard.templates", fake_templates)
    monkeypatch.delitem(sys.modules, "dashboard.ui", raising=False)

    module = importlib.import_module("dashboard.ui")
    return module, fake_streamlit, fake_templates


def test_render_custom_dashboard_uses_lp_template(monkeypatch):
    module, fake_streamlit, fake_templates = _load_dashboard_module(monkeypatch)

    strategy_config = {
        "pool": "WBNB/USDT/500",
        "chain": "bsc",
    }
    session_state = {"position_id": "123"}
    api_client = object()

    module.render_custom_dashboard("dep-1", strategy_config, api_client, session_state)

    fake_streamlit.title.assert_called_once_with("LP Concentrated BNB/USDT")
    fake_templates.get_pancakeswap_v3_config.assert_called_once_with(
        token0="WBNB",
        token1="USDT",
        fee_tier="0.05%",
        chain="bsc",
    )
    fake_templates.prepare_lp_session_state.assert_called_once_with(
        api_client,
        session_state=session_state,
        config={"protocol": "pancakeswap_v3"},
        deployment_id="dep-1",
    )
    fake_templates.render_lp_dashboard.assert_called_once_with(
        "dep-1",
        strategy_config,
        {"prepared": True},
        {"protocol": "pancakeswap_v3"},
        api_client=api_client,
    )


def test_pool_and_fee_helpers(monkeypatch):
    module, _, _ = _load_dashboard_module(monkeypatch)

    assert module._format_fee_tier(2500) == "0.25%"
    assert module._format_fee_tier("500") == "0.05%"
    assert module._format_fee_tier("0.30%") == "0.30%"

    assert module._parse_pool("WBNB/USDT/500", "0.25%") == ("WBNB", "USDT", "0.05%")
    assert module._parse_pool("WBNB/USDT", "0.25%") == ("WBNB", "USDT", "0.25%")
    assert module._parse_pool("", "0.25%") == ("WBNB", "USDT", "0.25%")
