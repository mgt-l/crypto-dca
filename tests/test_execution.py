"""Tests for core/execution.py — strategy parsing and trade execution."""

import pytest
from unittest.mock import patch, MagicMock, call
import ccxt
from crypto_dca.cli import main
from crypto_dca.config import COINGECKO_IDS
from crypto_dca.core.execution import (
    parse_strategy_file,
    execute_trades,
    collect_coingecko_requests,
    check_balances_and_confirm,
    ValidatedConfig
)


def _write_eur_buy_strategy(tmp_path, exchange_id="coinbase", price_config=1):
    strategy = tmp_path / "balance-check.yaml"
    strategy.write_text(
        f"""config:
  use_sandbox: true
trades:
  - exchange: {exchange_id}
    symbol: BTC/EUR
    type: limit
    side: buy
    amount: 1
    price: {price_config}
"""
    )
    return str(strategy)


class TestParseStrategyFile:
    """Tests for the parse_strategy_file() function."""

    def test_reads_the_sandbox_flag_and_trades(self, sample_yaml_new_format):
        use_sandbox, trades, _, _ = parse_strategy_file(sample_yaml_new_format)

        assert use_sandbox is True
        assert [trade["symbol"] for trade in trades] == ["BTC/USDC", "ETH/USDC"]
        assert trades[0] == {
            "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
            "amount": "100 EUR", "price": "mid_price", "max_price_deviation": 0.03,
            "params": {"postOnly": True},
        }

    def test_current_format_defaults_to_sandbox_without_config(self, tmp_path):
        """A current-format file without config should default to sandbox mode."""
        yaml_file = tmp_path / "default-sandbox.yaml"
        yaml_file.write_text("trades: []\n")

        use_sandbox, trades, _, _ = parse_strategy_file(str(yaml_file))

        assert use_sandbox is True
        assert trades == []

    def test_current_format_uses_explicit_production_mode(self, tmp_path):
        """An explicit use_sandbox=false setting should be preserved."""
        yaml_file = tmp_path / "production.yaml"
        yaml_file.write_text("config:\n  use_sandbox: false\ntrades: []\n")

        use_sandbox, _, _, _ = parse_strategy_file(str(yaml_file))

        assert use_sandbox is False

    @pytest.mark.parametrize(
        "yaml_content, error_message",
        [
            ("", "Expected current format"),
            ("{}\n", "Expected current format"),
            ("- legacy-trade\n", "Expected current format"),
            ("42\n", "Expected current format"),
            ("config: {}\n", "Expected current format"),
            ("config: []\ntrades: []\n", "'config' must be a mapping"),
            ("trades: {}\n", "'trades' must be a list"),
            ("trades:\n  - not-a-mapping\n", "each entry in 'trades' must be a mapping"),
        ],
    )
    def test_rejects_invalid_strategy_structure(self, tmp_path, yaml_content, error_message):
        """Invalid roots and malformed current-format structures should fail clearly."""
        yaml_file = tmp_path / "invalid-strategy.yaml"
        yaml_file.write_text(yaml_content)

        with pytest.raises(ValueError, match=error_message):
            parse_strategy_file(str(yaml_file))


class TestExecuteTrades:
    """Tests for the execute_trades() function."""

    def test_blank_params_parse_and_execute_as_empty_exchange_params(
        self, tmp_path, mock_exchange
    ):
        """Blank YAML params parse safely and reach the exchange as an empty mapping."""
        yaml_file = tmp_path / "blank-params.yaml"
        yaml_file.write_text(
            """config:
  use_sandbox: true
trades:
  - exchange: binance
    symbol: BTC/EUR
    type: limit
    side: buy
    amount: 0.001
    price: 50000
    params:
  - exchange: binance
    symbol: ETH/EUR
    type: limit
    side: buy
    amount: 0.1
    price: 2000
    params:
      postOnly: true
"""
        )

        _, trades, _, _ = parse_strategy_file(str(yaml_file))
        assert len(trades) == 2

        with (
            patch(
                "crypto_dca.core.execution.initialize_exchange",
                return_value=(mock_exchange, []),
            ),
            patch(
                "crypto_dca.core.execution.calculate_dynamic_amount",
                return_value=0.001,
            ),
            patch(
                "crypto_dca.core.execution.prefetch_coingecko_prices"
            ) as mock_prefetch_coingecko,
        ):
            execute_trades(str(yaml_file))

        assert [
            call.kwargs["params"]
            for call in mock_exchange.create_order.call_args_list
        ] == [{}, {"postOnly": True}]
        mock_prefetch_coingecko.assert_not_called()

    def test_requires_a_file_or_a_config(self):
        with pytest.raises(ValueError, match="Either config_file or validated_config"):
            execute_trades()

    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_execute_trades_with_filtered_list(
        self, mock_price, mock_amount, mock_init_exchange, mock_exchange, sample_yaml_new_format
    ):
        """Should execute only the provided trades when wrapped in ValidatedConfig."""
        mock_init_exchange.return_value = (mock_exchange, [])
        mock_amount.return_value = 0.001
        mock_price.return_value = 50000.0

        filtered_trades = [{
            "exchange": "binance",
            "symbol": "BTC/USDC",
            "type": "limit",
            "side": "buy",
            "amount": 0.001,
            "price": 50000
        }]
        validated_config = ValidatedConfig(trades=filtered_trades, use_sandbox=True)

        execute_trades(sample_yaml_new_format, validated_config=validated_config)

        # Should only be called once for the filtered trade
        assert mock_exchange.create_order.call_count == 1

        # Check the first call's arguments
        first_call = mock_exchange.create_order.call_args_list[0]
        assert first_call.kwargs["symbol"] == "BTC/USDC"
        assert first_call.kwargs["type"] == "limit"
        assert first_call.kwargs["side"] == "buy"
        assert first_call.kwargs["amount"] == pytest.approx(0.001)

    @pytest.mark.parametrize(
        ("error_type", "error_message", "expected_skipped_messages"),
        [
            pytest.param(
                ccxt.InsufficientFunds,
                "Not enough USDC",
                [
                    "[-] SKIPPED: Insufficient funds for BUY BTC/USDC on Binance.",
                    "[-] SKIPPED: Insufficient funds for BUY ETH/USDC on Binance.",
                ],
                id="insufficient-funds",
            ),
            pytest.param(
                ccxt.NetworkError,
                "Timeout",
                [
                    "[-] The BUY BTC/USDC order on Binance may or may not have been placed. "
                    "Check the exchange before running again.",
                    "[-] The BUY ETH/USDC order on Binance may or may not have been placed. "
                    "Check the exchange before running again.",
                ],
                id="network-error",
            ),
        ],
    )
    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_handles_order_error_and_continues(
        self,
        mock_price,
        mock_amount,
        mock_init_exchange,
        mock_prefetch_coingecko,
        mock_http_get,
        mock_exchange,
        sample_yaml_new_format,
        caplog,
        error_type,
        error_message,
        expected_skipped_messages,
    ):
        """Skip each failed order and continue through the configured trades."""
        mock_init_exchange.return_value = (mock_exchange, [])
        mock_prefetch_coingecko.return_value = []
        mock_http_get.side_effect = AssertionError("Unexpected CoinGecko HTTP request")
        mock_amount.return_value = 0.001
        mock_price.return_value = 50000.0
        mock_exchange.create_order.side_effect = error_type(error_message)

        with caplog.at_level("INFO"):
            execute_trades(sample_yaml_new_format)

        mock_prefetch_coingecko.assert_called_once()
        mock_http_get.assert_not_called()
        assert mock_exchange.create_order.call_args_list == [
            call(
                symbol="BTC/USDC",
                type="limit",
                side="buy",
                amount=0.001,
                price=50000.0,
                params={"postOnly": True},
            ),
            call(
                symbol="ETH/USDC",
                type="limit",
                side="buy",
                amount=0.001,
                price=50000.0,
                params={"postOnly": True},
            ),
        ]
        assert mock_amount.call_args_list == [
            call(mock_exchange, "BTC/USDC", "100 EUR", "buy", 0.03, COINGECKO_IDS),
            call(mock_exchange, "ETH/USDC", 1.5, "buy", 0.05, COINGECKO_IDS),
        ]
        assert mock_price.call_args_list == [
            call(mock_exchange, "BTC/USDC", "mid_price"),
            call(mock_exchange, "ETH/USDC", "best_bid"),
        ]
        skipped_messages = [
            record.message
            for record in caplog.records
            if "SKIPPED:" in record.message or "may or may not" in record.message
        ]
        assert skipped_messages == expected_skipped_messages
        assert "Mid-price order rejected" not in caplog.text
        assert "Success! Order ID:" not in caplog.text
        assert "Success on fallback! Order ID:" not in caplog.text


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"amount": 0.001}, []),
        ({"amount": "0.001 BTC"}, []),
        ({"amount": "100 USDC"}, []),
        ({"amount": "100 eur"}, [("BTC", "EUR")]),
        ({"amount": 0.001, "max_price_deviation": 0.03}, [("BTC", "USDC")]),
        ({"amount": "100 EUR", "max_price_deviation": 0}, [("BTC", "EUR"), ("BTC", "USDC")]),
    ],
)
def test_collects_the_prices_needed_from_coingecko(fields, expected):
    trade = {"exchange": "binance", "symbol": "BTC/USDC", "side": "buy", **fields}
    assert collect_coingecko_requests([trade, trade]) == expected


class TestInitializationMessages:
    """Setup messages of an exchange are logged once, although it has several trades."""

    @patch("crypto_dca.core.execution.fetch_free_balances")
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_funding_logs_failed_initialization_once_for_repeated_trades(
        self, mock_init, mock_fetch_balances, tmp_path, caplog
    ):
        strategy = tmp_path / "failed-init.yaml"
        strategy.write_text(
            """config:
  use_sandbox: true
trades:
  - exchange: binance
    symbol: BTC/EUR
    type: limit
    side: buy
    amount: 1
    price: 1
  - exchange: binance
    symbol: ETH/EUR
    type: limit
    side: buy
    amount: 1
    price: 1
"""
        )
        mock_init.return_value = (None, ["exchange initialization failed"])

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(str(strategy), interactive=False)

        assert isinstance(result, ValidatedConfig)
        assert result.trades == []
        mock_init.assert_called_once_with("binance", True, None, validate_only=False)
        mock_fetch_balances.assert_not_called()
        assert caplog.messages.count("exchange initialization failed") == 1

    @patch("crypto_dca.core.execution.fetch_free_balances", return_value={"EUR": 10})
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached", return_value={"last": 1})
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_funding_logs_initialization(
        self, mock_init, mock_fetch_ticker, mock_fetch_balances, tmp_path, caplog
    ):
        exchange = MagicMock()
        mock_init.return_value = (exchange, ["exchange initialized"])

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(
                _write_eur_buy_strategy(tmp_path, price_config="mid_price"),
                interactive=False,
            )

        assert isinstance(result, ValidatedConfig)
        assert caplog.messages.count("exchange initialized") == 1
        mock_fetch_ticker.assert_called_once_with(exchange, "BTC/EUR")
        mock_fetch_balances.assert_called_once_with(exchange)

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_execute_trades_logs_failed_initialization_once_for_repeated_trades(
        self, mock_init, caplog
    ):
        mock_init.return_value = (None, ["exchange initialization failed"])
        trade = {
            "exchange": "binance",
            "symbol": "BTC/EUR",
            "type": "limit",
            "side": "buy",
            "amount": 1,
            "price": 1,
        }
        config = ValidatedConfig(
            trades=[trade, trade.copy()],
            use_sandbox=True,
        )

        with caplog.at_level("INFO"):
            execute_trades(validated_config=config)

        mock_init.assert_called_once_with("binance", True, None, validate_only=False)
        # Another warning would mean that a trade was attempted without a client.
        warnings = [r.message for r in caplog.records if r.levelname != "INFO"]
        assert warnings == ["exchange initialization failed"]


class TestFundingCheckOutput:
    """Tests for what the funding check shows."""

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached")
    def test_check_balances_calls_prefetch_and_logs(
        self, mock_ticker, mock_amount, mock_init,
        mock_cg_prefetch, mock_exchange, sample_yaml_new_format, caplog
    ):
        """check_balances_and_confirm() should call prefetch and log."""
        mock_init.return_value = (mock_exchange, [])
        mock_amount.return_value = 0.001
        mock_ticker.return_value = {"last": 50000.0}
        mock_cg_prefetch.return_value = ["BTC/USD"]

        with caplog.at_level("INFO"):
            with patch("builtins.input", return_value="n"):
                result = check_balances_and_confirm(sample_yaml_new_format)

        assert result is None
        mock_cg_prefetch.assert_called_once()
        assert "Successfully cached 1 CoinGecko price(s)" in caplog.text

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices", return_value=[])
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_skipped_trade_is_shown_before_the_balances(
        self, mock_init, mock_amount, mock_prefetch, mock_exchange, sample_yaml_new_format, caplog
    ):
        """A blocked trade does not stop the check of the next one."""
        mock_init.return_value = (mock_exchange, [])
        mock_amount.side_effect = [Exception("Price Protection Triggered!"), 1.5]

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(sample_yaml_new_format, interactive=False)

        assert isinstance(result, ValidatedConfig)
        assert [trade["symbol"] for trade in result.trades] == ["ETH/USDC"]
        parts = ["PRE-TRADE FUNDING CHECK", "Price Protection Triggered!", "[Binance]", "USDC: Needed"]
        positions = [caplog.text.index(part) for part in parts]
        assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("ticker", "reason"),
    [
        ([ccxt.RequestTimeout("binance GET /ticker")], "RequestTimeout: binance GET /ticker"),
        ([{"last": None}], "Binance returned no valid last price for BTC/USDC"),
        ([{"last": 0.0}], "Binance returned no valid last price for BTC/USDC"),
    ],
)
def test_unavailable_price_skips_only_that_trade(tmp_path, monkeypatch, caplog, ticker, reason):
    """The quiet CLI warns about a buy without a price, and still places the other orders."""
    clients = {}
    for name in ("binance", "kraken"):
        client = MagicMock(id=name, markets={})
        client.amount_to_precision.side_effect = lambda symbol, amount: str(amount)
        client.fetch_balance.return_value = {"free": {"USDC": 1000.0}}
        client.create_order.return_value = {"id": "order-1"}
        clients[name] = client
    clients["binance"].fetch_ticker.side_effect = ticker
    (tmp_path / "plan.yaml").write_text(
        """config:
  use_sandbox: false
trades:
  - {exchange: binance, symbol: BTC/USDC, type: limit, side: buy, amount: 0.001, price: mid_price}
  - {exchange: kraken, symbol: BTC/USDC, type: limit, side: buy, amount: 0.001, price: 50000}
"""
    )
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch(
            "crypto_dca.core.execution.initialize_exchange",
            side_effect=lambda exchange_id, *args, **kwargs: (clients[exchange_id], []),
        ),
        patch("builtins.input", side_effect=["1", "y"]) as mock_input,
        caplog.at_level("WARNING"),
    ):
        main()

    assert "Proceed with 1 trade (REAL ORDERS)?" in mock_input.call_args.args[0]
    clients["binance"].create_order.assert_not_called()
    clients["kraken"].create_order.assert_called_once()
    assert f"SKIPPED: Could not get the price of BTC/USDC on Binance: {reason}" in caplog.text


def test_merge_keys_and_repeated_keys_in_different_trades_are_accepted(tmp_path):
    """Overriding a merged field is not a duplicate key."""
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        "trades:\n"
        + "  - &base {exchange: binance, symbol: BTC/USDC, amount: 1}\n"
        + "  - &other {<<: *base, amount: 2}\n"
        + "  - {<<: *other, amount: 3}\n"
    )

    _, trades, _, _ = parse_strategy_file(str(strategy))

    assert [trade["amount"] for trade in trades] == [1, 2, 3]
    assert {trade["symbol"] for trade in trades} == {"BTC/USDC"}
