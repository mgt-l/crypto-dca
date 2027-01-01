"""Tests that sandbox strategies never place an order on a live exchange."""

import re
from unittest.mock import MagicMock, patch

import ccxt
import pytest

from crypto_dca.cli import main
from crypto_dca.core import execution
from crypto_dca.core.errors import error_text
from crypto_dca.core.exchange_setup import EXCHANGE_INSTANCES, initialize_exchange
from crypto_dca.core.execution import (
    ValidatedConfig,
    check_balances_and_confirm,
    execute_trades,
)
from crypto_dca.core.pricing_engine import PRICE_CACHE, TICKER_CACHE


KRAKEN_CHECKED = {"id": None, "info": {"descr": {"order": "buy 0.001 BTCUSDC @ limit 50000"}}}


def _trade(exchange: str, params: str = "{}", price: str = "50000") -> str:
    return f"""  - exchange: {exchange}
    symbol: BTC/USDC
    type: limit
    side: buy
    amount: 0.001
    price: {price}
    params: {params}
"""


@pytest.fixture
def clients(monkeypatch):
    """Mock CCXT with separate exchange clients, and set fake credentials.

    Binance has testnet and production keys, Kraken and Bitstamp production keys only.
    """
    made: dict[str, MagicMock] = {}
    for name in ("binance", "kraken", "bitstamp"):
        client = MagicMock(id=name, markets={})
        client.fetch_balance.return_value = {"free": {"USDC": 10000.0}}
        client.amount_to_precision.side_effect = lambda symbol, amount: str(amount)
        client.price_to_precision.side_effect = lambda symbol, price: str(price)
        client.fetch_order_book.return_value = {"bids": [[49990.0, 1]], "asks": [[50010.0, 1]]}
        client.fetch_ticker.return_value = {"last": 50000.0}
        client.create_order.return_value = KRAKEN_CHECKED if name == "kraken" else {"id": "order-1"}
        made[name] = client
        for key in ("API_KEY", "SECRET"):
            monkeypatch.setenv(f"{name.upper()}_{key}", f"prod-{key}")
            monkeypatch.delenv(f"{name.upper()}_TESTNET_{key}", raising=False)
    for key in ("API_KEY", "SECRET"):
        monkeypatch.setenv(f"BINANCE_TESTNET_{key}", f"test-{key}")
    made["kraken"].set_sandbox_mode.side_effect = ccxt.NotSupported("no sandbox URL")
    made["bitstamp"].set_sandbox_mode.side_effect = ccxt.NotSupported("no sandbox URL")

    with patch("crypto_dca.core.exchange_setup.ccxt") as mock_ccxt:
        for name, client in made.items():
            getattr(mock_ccxt, name).return_value = client
        made["ccxt"] = mock_ccxt
        yield made


@pytest.fixture(params=["cli", "execute_trades"])
def run(request, tmp_path, monkeypatch, caplog):
    """Run a strategy through the quiet CLI, or directly without the funding check."""

    def _run(*trades: str, use_sandbox: bool = True) -> None:
        strategy = tmp_path / "plan.yaml"
        strategy.write_text(
            f"config:\n  use_sandbox: {str(use_sandbox).lower()}\ntrades:\n" + "".join(trades)
        )
        if request.param == "execute_trades":
            execute_trades(config_file=str(strategy))
            return
        monkeypatch.setattr(
            "sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)]
        )
        with patch("builtins.input", side_effect=["1", "y"]):
            main()

    # Only warnings and errors are shown with --quiet.
    with caplog.at_level("WARNING"):
        yield _run


def _sent_params(client: MagicMock) -> list[object]:
    return [call.kwargs["params"] for call in client.create_order.call_args_list]


@pytest.mark.parametrize(
    ("has_testnet_keys", "reason"),
    [
        (False, "Missing Testnet credentials for Bitstamp"),
        (True, "Bitstamp does not support sandbox mode or failed to enable it: NotSupported: no sandbox"),
    ],
)
def test_unavailable_sandbox_skips_only_that_exchange(
    clients, run, monkeypatch, caplog, has_testnet_keys, reason
):
    """An exchange without a sandbox is skipped, even with validate and production keys."""
    if has_testnet_keys:
        monkeypatch.setenv("BITSTAMP_TESTNET_API_KEY", "test")
        monkeypatch.setenv("BITSTAMP_TESTNET_SECRET", "test")

    run(_trade("bitstamp", "{validate: true}"), _trade("binance"))

    clients["bitstamp"].create_order.assert_not_called()
    clients["binance"].create_order.assert_called_once()
    assert reason in caplog.text


def test_mixed_file_trades_on_testnet_and_checks_on_kraken(clients, run):
    """Binance gets a testnet order, and Kraken a validate request with production keys."""
    run(
        _trade("binance", "{postOnly: true}"),
        _trade("kraken", "{validate: true, postOnly: true}"),
    )

    assert clients["ccxt"].binance.call_args.args[0]["apiKey"] == "test-API_KEY"
    clients["binance"].set_sandbox_mode.assert_called_once_with(True)
    assert _sent_params(clients["binance"]) == [{"postOnly": True}]
    assert clients["ccxt"].kraken.call_args.args[0]["apiKey"] == "prod-API_KEY"
    assert _sent_params(clients["kraken"]) == [{"validate": "true", "postOnly": True}]


@pytest.mark.parametrize("params", ["", "{validate: false}", "{validate: 'true'}"])
def test_unvalidated_kraken_trade_is_skipped(clients, run, caplog, params):
    """Only a boolean true sends a Kraken trade; other trades in the file proceed."""
    run(
        _trade("kraken", params),
        _trade("KRAKEN", "{validate: true}"),
        _trade("binance"),
    )

    assert _sent_params(clients["kraken"]) == [{"validate": "true"}]
    clients["binance"].create_order.assert_called_once()
    assert "SKIPPED: BTC/USDC on Kraken" in caplog.text
    assert "'validate: true'" in caplog.text


@pytest.mark.parametrize("use_sandbox", [True, False])
def test_kraken_trade_with_misspelled_params_is_skipped(clients, run, caplog, use_sandbox):
    """Ignoring the field would place a real order instead of only checking it."""
    misspelled = _trade("kraken", "{validate: true}").replace("params:", "parms:")

    run(misspelled, _trade("kraken", "{validate: true}"), use_sandbox=use_sandbox)

    assert _sent_params(clients["kraken"]) == [{"validate": "true"}]
    warnings = [r.message for r in caplog.records if "SKIPPED" in r.message]
    assert len(warnings) == 1
    assert "Unknown field 'parms'" in warnings[0]


def test_trade_with_merged_fields_is_placed(clients, run):
    """The merge key itself does not count as an unknown field."""
    base = _trade("binance").replace("- exchange", "- &base\n    exchange")

    run(base, "  - {<<: *base, amount: 0.002}\n")

    sent = [call.kwargs["amount"] for call in clients["binance"].create_order.call_args_list]
    assert sent == [0.001, 0.002]


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("symbol", "BTC/USDC/X", "Invalid symbol format 'BTC/USDC/X'"),
        ("symbol", "123", "Invalid symbol format '123'"),
        ("symbol", "", "Invalid symbol format 'None'"),
        ("symbol", "/USDC", "Invalid symbol format '/USDC'"),
        ("symbol", "BTC/", "Invalid symbol format 'BTC/'"),
        ("symbol", "FAKECOIN/USDC", "'FAKECOIN' not found in CoinGecko mapping"),
        ("exchange", "", "Invalid or unsupported exchange ID ''"),
        ("exchange", "123", "Invalid or unsupported exchange ID '123'"),
        ("exchange", "binanse", "Invalid or unsupported exchange ID 'binanse'"),
        ("side", "", "Invalid or missing side 'None'"),
        ("side", "hold", "Invalid or missing side 'hold'"),
        ("type", "", "Type must be 'limit' or 'market', got 'None'"),
        ("type", "stop", "Type must be 'limit' or 'market', got 'stop'"),
    ],
)
def test_malformed_trade_is_skipped_with_a_warning(clients, run, caplog, field, value, reason):
    """A typo in one trade does not stop the other trades in the file."""
    malformed, count = re.subn(rf"\b{field}: [\w/]+", f"{field}: {value}", _trade("binance"))
    assert count == 1

    run(malformed, _trade("binance"))

    clients["binance"].create_order.assert_called_once()
    warnings = [r.message for r in caplog.records if "SKIPPED" in r.message]
    assert len(warnings) == 1
    assert reason in warnings[0]


def test_unexpected_setup_error_stops_the_run_before_the_first_order(clients, run):
    """Otherwise it would be unclear which orders were sent."""
    clients["ccxt"].kraken.side_effect = RuntimeError("setup failed")

    with pytest.raises(RuntimeError, match="setup failed"):
        run(_trade("binance"), _trade("kraken", "{validate: true}"))

    clients["binance"].create_order.assert_not_called()


def _in_other_case(trade: str) -> str:
    return trade.replace("exchange: binance", "exchange: Binance").replace("side: buy", "side: BUY")


def test_price_protection_ignores_the_case_of_the_side(clients, run, caplog):
    """An unrecognized side would switch off the price protection."""
    PRICE_CACHE["bitcoin_usd"] = 25000.0  # half of the price on the exchange

    run(_in_other_case(_trade("binance")) + "    max_price_deviation: 0.03\n")

    clients["binance"].create_order.assert_not_called()
    assert "Price Protection Triggered!" in caplog.text


def test_funding_check_ignores_the_case_of_exchange_and_side(clients, tmp_path, caplog):
    """The needs of both trades are added up, so that a low balance is noticed."""
    clients["binance"].fetch_balance.return_value = {"free": {"USDC": 75.0}}
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + _in_other_case(_trade("binance")) + _trade("binance"))

    with caplog.at_level("INFO"):
        validated = check_balances_and_confirm(str(strategy), interactive=False)

    assert validated is not None and len(validated.trades) == 2
    needs = [message for message in caplog.messages if "USDC: Needed" in message]
    assert len(needs) == 1
    assert "INSUFFICIENT" in needs[0]


def test_fallback_retry_keeps_validate(clients, run):
    """The retry of a rejected mid-price order is also only a check."""
    clients["kraken"].create_order.side_effect = [ccxt.ExchangeError("post only"), KRAKEN_CHECKED]

    run(_trade("kraken", "{validate: true, postOnly: true}", price="mid_price"))

    assert [
        (call.kwargs["price"], call.kwargs["params"]["validate"])
        for call in clients["kraken"].create_order.call_args_list
    ] == [(50000.0, "true"), (49990.0, "true")]


@pytest.mark.parametrize(
    ("price", "errors"),
    [
        ("mid_price", [ccxt.ExchangeError("post only"), ccxt.NetworkError("timeout")]),
        ("mid_price", [ccxt.ExchangeError("post only"), RuntimeError("bad response")]),
        ("mid_price", [ccxt.BadResponse("unreadable reply")]),
        ("50000", [RuntimeError("bad response")]),
    ],
    ids=["network-error-on-retry", "unexpected-error-on-retry", "unreadable-reply", "unexpected-error"],
)
def test_uncertain_order_outcome_is_not_reported_as_skipped(
    clients, run, caplog, price, errors
):
    """An order that may have been placed is reported as such and not sent again."""
    clients["binance"].create_order.side_effect = errors

    run(_trade("binance", "{postOnly: true}", price=price))

    assert clients["binance"].create_order.call_count == len(errors)
    assert "may or may not have been placed. Check the exchange" in caplog.text
    assert f"Details: {error_text(errors[-1])}" in caplog.text
    assert "SKIPPED" not in caplog.text


@pytest.mark.parametrize("use_sandbox", [True, False])
@pytest.mark.parametrize(
    "error", [ccxt.InvalidOrder("Order minimum not met"), ccxt.RequestTimeout("timeout")]
)
def test_failed_kraken_check_says_that_nothing_was_placed(
    clients, run, caplog, use_sandbox, error
):
    """There is no order to look for on the exchange."""
    clients["kraken"].create_order.side_effect = error

    run(_trade("kraken", "{validate: true}"), use_sandbox=use_sandbox)

    assert "Kraken did not confirm the order check for BUY BTC/USDC. No order was placed." in caplog.text
    assert f"Details: {error_text(error)}" in caplog.text
    assert "Check the exchange" not in caplog.text


def test_insufficient_funds_on_the_retry_is_skipped(clients, run, caplog):
    clients["binance"].create_order.side_effect = [
        ccxt.InvalidOrder("post only"), ccxt.InsufficientFunds("balance too low")
    ]

    run(_trade("binance", "{postOnly: true}", price="mid_price"))

    assert "SKIPPED: Insufficient funds for BUY BTC/USDC on Binance" in caplog.text
    assert "Details: InsufficientFunds: balance too low" in caplog.text
    assert "Check the exchange" not in caplog.text


def test_kraken_without_production_keys_is_skipped(clients, run, monkeypatch, caplog):
    """Kraken testnet variables are not used in place of production keys."""
    for key in ("API_KEY", "SECRET"):
        monkeypatch.delenv(f"KRAKEN_{key}")
        monkeypatch.setenv(f"KRAKEN_TESTNET_{key}", "test")

    run(_trade("kraken", "{validate: true}"), _trade("binance"))

    clients["ccxt"].kraken.assert_not_called()
    clients["binance"].create_order.assert_called_once()
    assert "Missing Production credentials for Kraken" in caplog.text


def test_order_boundary_refuses_unvalidated_kraken_orders(clients, monkeypatch):
    """The last check before an order holds even if the earlier trade filter fails."""
    monkeypatch.setattr(execution, "_drop_unvalidated_trades", lambda trades, _: trades)
    trade = {
        "exchange": "kraken",
        "symbol": "BTC/USDC",
        "type": "limit",
        "side": "buy",
        "amount": 0.001,
        "price": 50000,
    }

    execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=True))

    clients["ccxt"].kraken.assert_called_once()
    clients["kraken"].create_order.assert_not_called()


def test_check_is_not_reported_as_an_order_and_leaves_the_trade_unchanged(
    clients, tmp_path, caplog
):
    """A passed check says that nothing was placed, and can be run again."""
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + _trade("kraken", "{validate: true}"))
    validated = check_balances_and_confirm(str(strategy), interactive=False)
    assert validated is not None

    with caplog.at_level("INFO"):
        execute_trades(validated_config=validated)

    assert validated.trades[0]["params"] == {"validate": True}
    assert "No order was placed" in caplog.text
    assert "Order ID" not in caplog.text


def test_kraken_production_client_needs_explicit_validate_only(clients):
    """A plain sandbox request never returns the validate-only production client."""
    client, messages = initialize_exchange("kraken", use_sandbox=True, validate_only=True)
    assert client is clients["kraken"]
    assert messages == [
        "[*] Kraken has no testnet. Using production keys to check orders without placing them."
    ]

    assert initialize_exchange("kraken", use_sandbox=True)[0] is None
    with pytest.raises(ValueError, match="validate_only"):
        initialize_exchange("binance", use_sandbox=True, validate_only=True)
    assert len(EXCHANGE_INSTANCES) == 1


@pytest.mark.parametrize(
    ("exchange", "params", "sent"),
    [
        ("kraken", "{validate: true}", {"validate": "true"}),
        ("kraken", "{price: '5%'}", {"price": "5%"}),
        ("bitstamp", "{validate: true, other: 1}", {"validate": True, "other": 1}),
    ],
)
def test_production_changes_only_the_kraken_validate_flag(
    clients, run, caplog, exchange, params, sent
):
    """A production plan uses production keys and encodes validate as Kraken expects."""
    run(_trade(exchange, params), use_sandbox=False)

    assert getattr(clients["ccxt"], exchange).call_args.args[0]["apiKey"] == "prod-API_KEY"
    clients[exchange].set_sandbox_mode.assert_not_called()
    assert _sent_params(clients[exchange]) == [sent]
    # Kraken returns no order ID for a check, but should return one for a real order.
    is_real_kraken_order = exchange == "kraken" and "validate" not in sent
    assert ("may or may not have been placed" in caplog.text) is is_real_kraken_order
    assert "did not confirm the order check" not in caplog.text


@pytest.mark.parametrize("use_sandbox", [True, False])
@pytest.mark.parametrize("extra", ["price: '5%'", "trailingPercent: 5"])
def test_kraken_check_refuses_params_that_change_the_request_format(
    clients, run, caplog, use_sandbox, extra
):
    """Params that make CCXT send JSON would turn the validate flag into a string."""
    run(
        _trade("kraken", f"{{validate: true, {extra}}}"),
        _trade("binance"),
        use_sandbox=use_sandbox,
    )

    clients["kraken"].create_order.assert_not_called()
    clients["binance"].create_order.assert_called_once()
    assert "SKIPPED" in caplog.text
    assert f"Remove: {extra.split(':')[0]}" in caplog.text


def test_funding_check_drops_unvalidated_kraken_trades(clients, tmp_path, caplog):
    """The funding check itself warns about and removes a trade that cannot be checked."""
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + _trade("kraken") + _trade("binance"))

    validated = check_balances_and_confirm(str(strategy), interactive=False)

    assert validated is not None
    assert [trade["exchange"] for trade in validated.trades] == ["binance"]
    assert any(
        record.levelname == "WARNING" and "SKIPPED: BTC/USDC on Kraken" in record.message
        for record in caplog.records
    )


def test_unreadable_balance_is_reported_with_quiet(clients, tmp_path, caplog):
    """A dropped exchange is reported as a warning, and other exchanges proceed."""
    clients["kraken"].fetch_balance.side_effect = ccxt.RequestTimeout(
        "kraken GET https://example.com/balance?AccessKeyId=fake-key&signature=fake-signature"
    )
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + _trade("kraken", "{validate: true}") + _trade("binance"))

    with caplog.at_level("WARNING"):
        validated = check_balances_and_confirm(str(strategy), interactive=False)

    assert validated is not None
    assert [trade["exchange"] for trade in validated.trades] == ["binance"]
    assert "SKIPPED: All trades on Kraken" in caplog.text
    assert "for Kraken: RequestTimeout: kraken GET https://example.com/balance" in caplog.text
    assert "fake-" not in caplog.text


@pytest.mark.parametrize(
    ("use_sandbox", "expected"),
    [("true", "Proceed with 2 trades (sandbox)?"), ("false", "Proceed with 2 trades (REAL ORDERS)?")],
)
def test_confirmation_says_whether_orders_are_real(clients, tmp_path, use_sandbox, expected):
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        f"config:\n  use_sandbox: {use_sandbox}\ntrades:\n" + _trade("binance") * 2
    )

    with patch("builtins.input", return_value="n") as mock_input:
        assert check_balances_and_confirm(str(strategy)) is None

    assert expected in mock_input.call_args.args[0]


@pytest.mark.parametrize("path", ["cli_reload", "config_file", "validated_config"])
@pytest.mark.parametrize("ccxt_sets_flag", [True, False], ids=["binance-like", "bitget-like"])
def test_production_orders_use_no_testnet_prices(
    clients, tmp_path, monkeypatch, path, ccxt_sets_flag
):
    """A production order is sized and priced from the live market after a sandbox run."""
    live = clients["binance"]
    live.isSandboxModeEnabled = False
    testnet = MagicMock(id="binance", markets={}, isSandboxModeEnabled=False)
    if ccxt_sets_flag:
        testnet.set_sandbox_mode.side_effect = lambda enabled: setattr(
            testnet, "isSandboxModeEnabled", enabled
        )
    testnet.fetch_ticker.return_value = {"last": 10000.0}
    testnet.fetch_order_book.return_value = {"bids": [[9990.0, 1]], "asks": [[10010.0, 1]]}
    testnet.fetch_balance.return_value = {"free": {"USDC": 10000.0}}
    testnet.amount_to_precision.side_effect = lambda symbol, amount: str(amount)
    testnet.price_to_precision.side_effect = lambda symbol, price: str(price)
    testnet.create_order.return_value = {"id": "testnet-order"}
    clients["ccxt"].binance.side_effect = lambda config: (
        testnet if config["apiKey"].startswith("test-") else live
    )
    strategy = tmp_path / "plan.yaml"

    def write(use_sandbox: str) -> None:
        strategy.write_text(
            f"config:\n  use_sandbox: {use_sandbox}\ntrades:\n"
            + _trade("binance", price="mid_price").replace("0.001", '"100 USDC"')
        )

    write("true")
    if path == "cli_reload":
        answers = iter(["1", "r", "y"])

        def answer(_prompt: str) -> str:
            choice = next(answers)
            if choice == "r":
                write("false")
            return choice

        monkeypatch.setattr("sys.argv", ["crypto-dca", "--strategies-dir", str(tmp_path)])
        with patch("builtins.input", answer):
            main()
    elif path == "config_file":
        execute_trades(config_file=str(strategy))
        write("false")
        execute_trades(config_file=str(strategy))
    else:
        write("false")
        production = check_balances_and_confirm(str(strategy), interactive=False)
        # The production price expires before the sandbox plan is checked.
        TICKER_CACHE.clear()
        write("true")
        check_balances_and_confirm(str(strategy), interactive=False)
        execute_trades(validated_config=production)

    testnet.fetch_ticker.assert_called()
    live.create_order.assert_called_once()
    assert live.create_order.call_args.kwargs["amount"] == pytest.approx(0.002)
    assert live.create_order.call_args.kwargs["price"] == 50000.0


def test_execution_reuses_the_price_from_the_funding_check(clients, tmp_path):
    """Orders are sized from the price that the user confirmed, without another request."""
    binance = clients["binance"]
    binance.fetch_ticker.side_effect = [{"last": 50000.0}, {"last": 10000.0}]
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + _trade("binance").replace("0.001", '"100 USDC"'))

    validated = check_balances_and_confirm(str(strategy), interactive=False)
    execute_trades(validated_config=validated)

    binance.fetch_ticker.assert_called_once()
    assert binance.create_order.call_args.kwargs["amount"] == pytest.approx(0.002)
