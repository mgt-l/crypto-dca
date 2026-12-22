"""Tests for trading fees in the pre-trade funding check."""

from unittest.mock import patch

import ccxt
import pytest

from crypto_dca.core.execution import check_balances_and_confirm

FEES = {"maker": 0.001, "taker": 0.004}


@pytest.fixture
def check(mock_exchange, tmp_path, caplog):
    """Run the funding check for one buy order worth 100 USDC and return its log."""
    mock_exchange.fetch_trading_fee.return_value = FEES

    def _check(*, type="limit", price="mid_price", params="{}", free=10000.0) -> str:
        mock_exchange.fetch_balance.return_value = {"free": {"USDC": free}}
        strategy = tmp_path / "plan.yaml"
        strategy.write_text(
            f"""trades:
  - exchange: binance
    symbol: BTC/USDC
    type: {type}
    side: buy
    amount: 0.002
    price: {price}
    params: {params}
"""
        )
        with (
            patch(
                "crypto_dca.core.execution.initialize_exchange",
                return_value=(mock_exchange, []),
            ),
            caplog.at_level("INFO"),
        ):
            result = check_balances_and_confirm(str(strategy), interactive=False)
        assert result is not None and len(result.trades) == 1
        return caplog.text

    return _check


@pytest.mark.parametrize(
    ("trade", "needed"),
    [
        ({"params": "{postOnly: true}"}, "100.3000"),  # maker fee and price buffer
        ({}, "100.6000"),  # a limit order without postOnly may pay the taker fee
        ({"type": "market", "price": "null", "params": "{postOnly: true}"}, "100.6000"),
        ({"price": "50000"}, "100.4000"),  # a fixed price needs no price buffer
    ],
)
def test_buy_requirement_uses_the_account_fee(check, mock_exchange, trade, needed):
    assert f"USDC: Needed ~{needed} " in check(**trade)
    mock_exchange.fetch_trading_fee.assert_called_once_with("BTC/USDC")


@pytest.mark.parametrize(
    ("fee_side", "needed"), [("get", "100.2000"), ("base", "100.2000"), ("quote", "100.6000")]
)
def test_fee_is_added_only_if_taken_from_the_quote_currency(
    check, mock_exchange, fee_side, needed
):
    mock_exchange.markets["BTC/USDC"]["feeSide"] = fee_side

    assert f"USDC: Needed ~{needed} " in check()


@pytest.mark.parametrize("price", ["mid_price", "50000"])
@pytest.mark.parametrize(
    "response",
    [
        ccxt.NotSupported("no fee endpoint"),
        ccxt.PermissionDenied("key may not read fees"),
        [None],
        [{"maker": 0.001, "taker": None}],
        [{"taker": float("nan")}],
        [{"taker": 0.4}],  # a percentage instead of a fraction
    ],
)
def test_unknown_fee_falls_back_to_one_percent(check, mock_exchange, response, price):
    mock_exchange.fetch_trading_fee.side_effect = response

    assert "USDC: Needed ~101.0000 " in check(price=price)


def test_rebate_does_not_lower_the_requirement(check, mock_exchange):
    mock_exchange.fetch_trading_fee.return_value = {"maker": -0.001}

    assert "USDC: Needed ~100.2000 " in check(params="{postOnly: true}")


def test_fee_above_the_old_buffer_is_reported_as_insufficient(check, mock_exchange):
    mock_exchange.fetch_trading_fee.return_value = {"taker": 0.012}

    log = check(free=101.2)

    assert "USDC: Needed ~101.4000 | Available: 101.2000 | ❌ INSUFFICIENT" in log
