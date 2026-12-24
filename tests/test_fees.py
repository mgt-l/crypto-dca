"""Tests for trading fees in the pre-trade funding check."""

from unittest.mock import MagicMock, patch

import ccxt
import pytest

from crypto_dca.core.execution import check_balances_and_confirm
from crypto_dca.core.fees import TradingFees, estimate_buy_buffer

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


def test_verbose_names_the_reason_for_an_unknown_fee(mock_exchange, caplog):
    fees = TradingFees()
    mock_exchange.fetch_trading_fee.side_effect = [{"taker": 0.4}, {}, ccxt.RequestTimeout("fees")]

    with caplog.at_level("DEBUG"):
        for pair in ("BTC/USD", "ETH/USD", "SOL/USD", "ADA/USD"):
            estimate_buy_buffer(fees, mock_exchange, pair, "limit", None, is_fixed_price=True)

    reasons = [message for message in caplog.messages if "unknown" in message]
    assert [message.split("(")[1].split(")")[0] for message in reasons] == [
        "the rate is too high to be a fraction",
        "the exchange returned no valid rate",
        "RequestTimeout",
        "not requested after an earlier error",
    ]


@pytest.mark.parametrize(
    ("error", "requested"),
    [
        # Each of these requests could wait for the full timeout.
        (ccxt.RequestTimeout("fees"), ["BTC/USDC"]),
        (ccxt.ExchangeNotAvailable("fees"), ["BTC/USDC"]),
        # A problem with one pair does not affect the others.
        (ccxt.BadSymbol("BTC/USDC"), ["BTC/USDC", "ETH/USDC", "SOL/USDC"]),
    ],
)
def test_fees_are_not_requested_again_after_a_network_error(
    mock_exchange, tmp_path, caplog, error, requested
):
    """Only this check and this exchange are affected, and reloading requests the fees again."""
    kraken = MagicMock(id="kraken", markets={})
    kraken.amount_to_precision.side_effect = lambda _symbol, amount: str(amount)
    for client in (mock_exchange, kraken):
        client.fetch_trading_fee.return_value = FEES
        client.fetch_balance.return_value = {"free": {"USDC": 10000.0}}

    def fetch_trading_fee(symbol):
        if symbol == "BTC/USDC":
            raise error
        return FEES

    mock_exchange.fetch_trading_fee.side_effect = fetch_trading_fee
    trade = "  - {exchange: %s, symbol: %s, type: limit, side: buy, amount: 0.002, price: 50000}\n"
    pairs = [("binance", f"{coin}/USDC") for coin in ("BTC", "ETH", "SOL")]
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        "config:\n  use_sandbox: false\ntrades:\n"
        + "".join(trade % pair for pair in [*pairs, ("kraken", "ETH/USDC")])
    )

    with (
        patch(
            "crypto_dca.core.execution.initialize_exchange",
            side_effect=lambda name, *_, **__: ({"binance": mock_exchange, "kraken": kraken}[name], []),
        ),
        patch("builtins.input", side_effect=["r", "y"]),
        caplog.at_level("INFO"),
    ):
        validated = check_balances_and_confirm(str(strategy))

    assert validated is not None and len(validated.trades) == 4
    calls = [call.args[0] for call in mock_exchange.fetch_trading_fee.call_args_list]
    assert calls == requested * 2
    assert kraken.fetch_trading_fee.call_count == 2
    needed = "303.0000" if len(requested) == 1 else "301.8000"
    assert caplog.text.count(f"USDC: Needed ~{needed} ") == 2
    assert "fee" not in caplog.text.lower()


@pytest.mark.parametrize("reply", [FEES, ccxt.PermissionDenied("key may not read fees")])
def test_fee_of_a_repeated_pair_is_requested_once(mock_exchange, tmp_path, reply):
    mock_exchange.fetch_trading_fee.side_effect = [reply]
    trade = (
        "  - {exchange: binance, symbol: BTC/USDC, type: limit, side: buy, amount: 0.002, "
        "price: 50000}\n"
    )
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + trade * 2)

    with patch(
        "crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])
    ):
        check_balances_and_confirm(str(strategy), interactive=False)

    mock_exchange.fetch_trading_fee.assert_called_once_with("BTC/USDC")
