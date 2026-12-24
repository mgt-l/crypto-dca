"""Tests for core/execution.py — strategy parsing and trade execution."""

import pytest
from unittest.mock import patch, MagicMock, call
import ccxt
from crypto_dca.cli import main
from crypto_dca.config import COINGECKO_IDS
from crypto_dca.core.execution import (
    parse_strategy_file,
    execute_trades,
    collect_prefetch_requirements,
    check_balances_and_confirm,
    get_exchange,
    ValidatedConfig
)
from crypto_dca.core.balances import fetch_free_balances
from crypto_dca.core.pricing_engine import prefetch_tickers, TICKER_CACHE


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


def _coinbase_page(accounts: object, *, has_next: object = False, cursor: object = ""):
    return {
        "free": {"EUR": 0.0},
        "info": {"accounts": accounts, "has_next": has_next, "cursor": cursor},
    }


def _coinbase_account(account_id, currency, amount, account_type="ACCOUNT_TYPE_FIAT"):
    return {
        "uuid": account_id,
        "currency": currency,
        "type": account_type,
        "available_balance": {"currency": currency, "value": str(amount)},
    }


class TestParseStrategyFile:
    """Tests for the parse_strategy_file() function."""

    def test_new_format_extracts_sandbox_flag(self, sample_yaml_new_format):
        """Should extract use_sandbox=True from the new dict-based YAML."""
        use_sandbox, trades, _ = parse_strategy_file(sample_yaml_new_format)
        assert use_sandbox is True

    def test_new_format_extracts_trades_list(self, sample_yaml_new_format):
        """Should extract the correct number of trades from new format YAML."""
        use_sandbox, trades, _ = parse_strategy_file(sample_yaml_new_format)
        assert len(trades) == 2

    def test_new_format_trade_structure(self, sample_yaml_new_format):
        """Each trade should have the expected keys."""
        _, trades, _ = parse_strategy_file(sample_yaml_new_format)
        first_trade = trades[0]
        assert first_trade["exchange"] == "binance"
        assert first_trade["symbol"] == "BTC/USDC"
        assert first_trade["type"] == "limit"
        assert first_trade["side"] == "buy"

    def test_current_format_defaults_to_sandbox_without_config(self, tmp_path):
        """A current-format file without config should default to sandbox mode."""
        yaml_file = tmp_path / "default-sandbox.yaml"
        yaml_file.write_text("trades: []\n")

        use_sandbox, trades, _ = parse_strategy_file(str(yaml_file))

        assert use_sandbox is True
        assert trades == []

    def test_current_format_uses_explicit_production_mode(self, tmp_path):
        """An explicit use_sandbox=false setting should be preserved."""
        yaml_file = tmp_path / "production.yaml"
        yaml_file.write_text("config:\n  use_sandbox: false\ntrades: []\n")

        use_sandbox, _, _ = parse_strategy_file(str(yaml_file))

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

        _, trades, _ = parse_strategy_file(str(yaml_file))
        assert len(trades) == 2

        with (
            patch(
                "crypto_dca.core.execution.initialize_exchange",
                return_value=mock_exchange,
            ),
            patch(
                "crypto_dca.core.execution.calculate_dynamic_amount",
                return_value=0.001,
            ),
            patch(
                "crypto_dca.core.execution.prefetch_coingecko_prices"
            ) as mock_prefetch_coingecko,
            patch(
                "crypto_dca.core.execution.prefetch_tickers"
            ) as mock_prefetch_tickers,
        ):
            execute_trades(str(yaml_file))

        assert [
            call.kwargs["params"]
            for call in mock_exchange.create_order.call_args_list
        ] == [{}, {"postOnly": True}]
        mock_prefetch_coingecko.assert_not_called()
        mock_prefetch_tickers.assert_called_once_with(mock_exchange, [])

    def test_execute_trades_propagates_strategy_format_error(self, tmp_path):
        """Direct execution should reject a legacy list-only strategy file."""
        yaml_file = tmp_path / "legacy-strategy.yaml"
        yaml_file.write_text("- exchange: binance\n")

        with pytest.raises(ValueError, match="Expected current format"):
            execute_trades(str(yaml_file))

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_creates_order_with_correct_args(
        self,
        mock_price,
        mock_amount,
        mock_init_exchange,
        mock_prefetch_coingecko,
        mock_http_get,
        mock_exchange,
        sample_yaml_new_format,
    ):
        """Should call create_order with the correct parameters."""
        mock_init_exchange.return_value = mock_exchange
        mock_prefetch_coingecko.return_value = []
        mock_http_get.side_effect = AssertionError("Unexpected CoinGecko HTTP request")
        mock_amount.return_value = 0.001
        mock_price.return_value = 50000.0

        execute_trades(sample_yaml_new_format)

        mock_prefetch_coingecko.assert_called_once()
        mock_http_get.assert_not_called()
        # Should have been called for each trade
        assert mock_exchange.create_order.call_count == 2

        # Check the first call's arguments
        first_call = mock_exchange.create_order.call_args_list[0]
        assert first_call.kwargs["symbol"] == "BTC/USDC"
        assert first_call.kwargs["type"] == "limit"
        assert first_call.kwargs["side"] == "buy"
        assert first_call.kwargs["amount"] == pytest.approx(0.001)

    @patch("crypto_dca.core.execution.parse_strategy_file")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_execute_trades_avoids_reparsing_when_config_provided(
        self, mock_price, mock_amount, mock_init_exchange, mock_parse, mock_exchange
    ):
        """Should NOT call parse_strategy_file when validated_config is provided."""
        mock_init_exchange.return_value = mock_exchange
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

        execute_trades(validated_config=validated_config)

        mock_parse.assert_not_called()
        assert mock_exchange.create_order.call_count == 1

    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_execute_trades_with_filtered_list(
        self, mock_price, mock_amount, mock_init_exchange, mock_exchange, sample_yaml_new_format
    ):
        """Should execute only the provided trades when wrapped in ValidatedConfig."""
        mock_init_exchange.return_value = mock_exchange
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

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_skips_trade_when_coin_missing_from_coingecko(
        self, mock_init_exchange, mock_exchange, tmp_path
    ):
        """Should skip a trade if the base coin is not in COINGECKO_IDS."""
        mock_init_exchange.return_value = mock_exchange

        yaml_content = """config:
  use_sandbox: true

trades:
  - exchange: binance
    symbol: FAKECOIN/USDC
    type: limit
    side: buy
    amount: 100
    price: 1.0
    params: {}
"""
        yaml_file = tmp_path / "fake-trades.yaml"
        yaml_file.write_text(yaml_content)

        # Should not raise, just skip
        execute_trades(str(yaml_file))
        mock_exchange.create_order.assert_not_called()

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
        "side,fallback_instruction", [("buy", "best_bid"), ("sell", "best_ask")]
    )
    @pytest.mark.parametrize("fallback_succeeds", [True, False])
    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_midprice_fallback_on_exchange_error(
        self,
        mock_price,
        mock_amount,
        mock_init_exchange,
        mock_prefetch_coingecko,
        mock_http_get,
        mock_exchange,
        tmp_path,
        caplog,
        side,
        fallback_instruction,
        fallback_succeeds,
    ):
        """On post-only mid-price rejection, retry once at the maker-friendly side price."""
        mock_init_exchange.return_value = (mock_exchange, [])
        mock_prefetch_coingecko.return_value = []
        mock_http_get.side_effect = AssertionError("Unexpected CoinGecko HTTP request")
        mock_amount.return_value = 0.001

        # First call resolves mid_price; the retry uses the side-specific book price.
        mock_price.side_effect = [50000.0, 49990.0]

        fallback_result = (
            {"id": "fallback-order-456"}
            if fallback_succeeds
            else ccxt.ExchangeError("fallback unavailable")
        )
        mock_exchange.create_order.side_effect = [
            ccxt.ExchangeError("Post only order would be executed immediately"),
            fallback_result,
        ]

        yaml_content = f"""config:
  use_sandbox: true

trades:
  - exchange: binance
    symbol: BTC/USDC
    type: limit
    side: {side}
    amount: 0.001
    price: mid_price
    max_price_deviation: 0.03
    params:
      postOnly: true
"""
        yaml_file = tmp_path / "midprice-trades.yaml"
        yaml_file.write_text(yaml_content)

        with caplog.at_level("INFO"):
            execute_trades(str(yaml_file))

        mock_prefetch_coingecko.assert_called_once_with([("BTC", "USDC")], COINGECKO_IDS)
        mock_http_get.assert_not_called()
        assert mock_price.call_args_list == [
            call(mock_exchange, "BTC/USDC", "mid_price"),
            call(mock_exchange, "BTC/USDC", fallback_instruction, refresh=True),
        ]
        assert mock_exchange.create_order.call_args_list == [
            call(
                symbol="BTC/USDC",
                type="limit",
                side=side,
                amount=0.001,
                price=50000.0,
                params={"postOnly": True},
            ),
            call(
                symbol="BTC/USDC",
                type="limit",
                side=side,
                amount=0.001,
                price=49990.0,
                params={"postOnly": True},
            ),
        ]
        assert mock_exchange.create_order.call_count == 2
        assert "[-] Mid-price order rejected. Initiating fallback..." in caplog.text
        if fallback_succeeds:
            assert "[+] Success on fallback! Order ID: fallback-order-456" in caplog.text
            assert "may or may not have been placed" not in caplog.text
        else:
            assert "may or may not have been placed" in caplog.text
            assert "Details: ExchangeError: fallback unavailable" in caplog.text
            assert "Success on fallback! Order ID:" not in caplog.text

    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_skips_trade_when_exchange_init_fails(
        self, mock_price, mock_amount, mock_init_exchange, tmp_path
    ):
        """Should skip the trade if exchange initialization returns None."""
        mock_init_exchange.return_value = (None, [])

        yaml_content = """config:
  use_sandbox: true

trades:
  - exchange: binance
    symbol: BTC/USDC
    type: limit
    side: buy
    amount: 0.001
    price: 50000
    params: {}
"""
        yaml_file = tmp_path / "no-exchange.yaml"
        yaml_file.write_text(yaml_content)

        # Should not raise
        execute_trades(str(yaml_file))

        mock_init_exchange.assert_called_once_with("binance", True)
        mock_amount.assert_not_called()
        mock_price.assert_not_called()

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_skips_trade_with_missing_side(self, mock_init_exchange, mock_exchange, tmp_path):
        """Should skip a trade if the 'side' key is missing."""
        mock_init_exchange.return_value = mock_exchange
        yaml_content = """config:
  use_sandbox: true
trades:
  - exchange: binance
    symbol: BTC/USDC
    type: limit
    amount: 0.001
    price: 50000
"""
        yaml_file = tmp_path / "missing-side.yaml"
        yaml_file.write_text(yaml_content)
        execute_trades(str(yaml_file))
        mock_exchange.create_order.assert_not_called()

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_skips_trade_with_invalid_side(self, mock_init_exchange, mock_exchange, tmp_path):
        """Should skip a trade if the 'side' is not buy or sell."""
        mock_init_exchange.return_value = mock_exchange
        yaml_content = """config:
  use_sandbox: true
trades:
  - exchange: binance
    symbol: BTC/USDC
    side: hold
    type: limit
    amount: 0.001
    price: 50000
"""
        yaml_file = tmp_path / "invalid-side.yaml"
        yaml_file.write_text(yaml_content)
        execute_trades(str(yaml_file))
        mock_exchange.create_order.assert_not_called()

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_skips_trade_with_invalid_type(self, mock_init_exchange, mock_exchange, tmp_path):
        """Should skip a trade if the 'type' is not limit or market."""
        mock_init_exchange.return_value = mock_exchange
        yaml_content = """config:
  use_sandbox: true
trades:
  - exchange: binance
    symbol: BTC/USDC
    side: buy
    type: stop_loss
    amount: 0.001
    price: 50000
"""
        yaml_file = tmp_path / "invalid-type.yaml"
        yaml_file.write_text(yaml_content)
        execute_trades(str(yaml_file))
        mock_exchange.create_order.assert_not_called()


class TestCollectPrefetchRequirements:
    """Tests for the collect_prefetch_requirements() helper function.
    
    This function scans a trade list and predicts both CoinGecko lookups
    and exchange ticker fetches so they can be batched.
    """

    def test_collects_sanity_check_requirements(self):
        """When max_price_deviation is set, should collect both CG and ticker requests."""
        trades = [{
            "exchange": "binance",
            "symbol": "BTC/USDC",
            "side": "buy",
            "amount": 0.001,
            "max_price_deviation": 0.03
        }]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert ("BTC", "USDC") in cg_res
        assert "BTC/USDC" in ticker_res["binance"]

    def test_collects_dynamic_amount_requirements(self):
        """When amount is '100 EUR', should collect CG and potential Alt Native ticker."""
        trades = [{
            "exchange": "binance",
            "symbol": "BTC/USDC",
            "side": "buy",
            "amount": "100 EUR",
            "max_price_deviation": None
        }]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert ("BTC", "EUR") in cg_res
        assert "BTC/EUR" in ticker_res["binance"]

    def test_collects_quote_currency_amount_requirements(self):
        """When amount is '100 USDC' (quote), should collect native ticker only."""
        trades = [{
            "exchange": "binance",
            "symbol": "BTC/USDC",
            "side": "buy",
            "amount": "100 USDC",
            "max_price_deviation": None
        }]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert cg_res == []
        assert "BTC/USDC" in ticker_res["binance"]

    def test_collects_buy_order_ticker_requirement(self):
        """Buy orders with dynamic prices need tickers for cost estimation in pre-check."""
        trades = [{
            "exchange": "binance",
            "symbol": "BTC/USDC",
            "side": "buy",
            "type": "limit",
            "amount": 0.1,
            "price": "mid_price"
        }]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert "BTC/USDC" in ticker_res["binance"]

    def test_skips_fixed_buy_order_ticker_requirement(self):
        """Buy orders with FIXED prices do NOT need tickers for cost estimation."""
        trades = [{
            "exchange": "binance",
            "symbol": "BTC/USDC",
            "side": "buy",
            "type": "limit",
            "amount": 0.1,
            "price": 50000
        }]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert ticker_res.get("binance") == set()

    def test_skips_malformed_trade_without_symbol(self):
        """Trades missing a 'symbol' key or with invalid format should be skipped."""
        trades = [
            {"exchange": "binance", "side": "buy", "amount": 0.1},
            {"exchange": "binance", "symbol": "INVALID", "side": "buy", "amount": 0.1},
        ]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert cg_res == []
        assert ticker_res == {}

    def test_skips_invalid_side(self):
        """Trades with invalid side (not 'buy' or 'sell') should be skipped."""
        trades = [
            {"exchange": "binance", "symbol": "BTC/USDC", "side": "hold", "amount": 0.1},
        ]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert cg_res == []
        assert "binance" not in ticker_res

    def test_skips_missing_side(self):
        """Trades missing the 'side' key should be skipped."""
        trades = [
            {"exchange": "binance", "symbol": "BTC/USDC", "amount": 0.1},
        ]
        cg_res, ticker_res = collect_prefetch_requirements(trades)
        assert cg_res == []
        assert "binance" not in ticker_res


class TestPrefetchIntegration:
    """Integration tests verifying that prefetch helpers are called."""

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
        mock_init.assert_called_once_with("binance", True)
        mock_fetch_balances.assert_not_called()
        assert caplog.messages.count("exchange initialization failed") == 1

    @pytest.mark.parametrize("prefetch_result", [None, RuntimeError("prefetch failed")])
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.fetch_free_balances", return_value={"EUR": 10})
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached", return_value={"last": 1})
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_funding_logs_initialization_when_prefetch_is_falsy_or_raises(
        self,
        mock_init,
        mock_fetch_ticker,
        mock_fetch_balances,
        mock_prefetch,
        tmp_path,
        caplog,
        prefetch_result,
    ):
        exchange = MagicMock()
        mock_init.return_value = (exchange, ["exchange initialized"])
        if isinstance(prefetch_result, Exception):
            mock_prefetch.side_effect = prefetch_result
        else:
            mock_prefetch.return_value = prefetch_result

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(
                _write_eur_buy_strategy(tmp_path, price_config="mid_price"),
                interactive=False,
            )

        assert isinstance(result, ValidatedConfig)
        assert caplog.messages.count("exchange initialized") == 1
        mock_prefetch.assert_called_once_with(exchange, ["BTC/EUR"])
        mock_fetch_ticker.assert_called_once_with(exchange, "BTC/EUR")
        mock_fetch_balances.assert_called_once_with(exchange)
        if isinstance(prefetch_result, Exception):
            assert "Prefetch task failed: prefetch failed" in caplog.text

    @patch(
        "crypto_dca.core.execution.prefetch_tickers",
        return_value=(["BTC/EUR"], "one ticker was unavailable"),
    )
    @patch("crypto_dca.core.execution.fetch_free_balances", return_value={"EUR": 10})
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached", return_value={"last": 1})
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_funding_logs_initialization_prefetch_warning_and_success_in_order(
        self,
        mock_init,
        mock_fetch_ticker,
        mock_fetch_balances,
        mock_prefetch,
        tmp_path,
        caplog,
    ):
        exchange = MagicMock()
        mock_init.return_value = (exchange, ["exchange initialized"])

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(
                _write_eur_buy_strategy(tmp_path, price_config="mid_price"),
                interactive=False,
            )

        assert isinstance(result, ValidatedConfig)
        mock_prefetch.assert_called_once_with(exchange, ["BTC/EUR"])
        mock_fetch_ticker.assert_called_once_with(exchange, "BTC/EUR")
        messages = caplog.messages
        init_index = messages.index("exchange initialized")
        prefetch_index = next(
            index for index, message in enumerate(messages)
            if message == "[*] Prefetching 1 price(s) on Coinbase..."
        )
        warning_index = next(
            index for index, message in enumerate(messages)
            if "Ticker prefetch failed for Coinbase" in message
        )
        success_index = next(
            index for index, message in enumerate(messages)
            if "Successfully cached 1 price(s) on Coinbase: BTC/EUR" in message
        )
        assert init_index < prefetch_index < warning_index < success_index
        assert messages.count("exchange initialized") == 1

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_execute_trades_logs_diagnostics_for_lazy_exchange_init(
        self, mock_init, mock_exchange, caplog
    ):
        mock_init.return_value = (mock_exchange, ["lazy exchange initialized"])
        config = ValidatedConfig(
            trades=[{
                "exchange": "binance",
                "symbol": "INVALID",
                "type": "limit",
                "side": "buy",
                "amount": 1,
                "price": 1,
            }],
            use_sandbox=True,
        )

        with caplog.at_level("INFO"):
            execute_trades(validated_config=config)

        mock_init.assert_called_once_with("binance", True)
        assert caplog.messages.count("lazy exchange initialized") == 1
        assert "Invalid symbol format 'INVALID'" in caplog.text
        mock_exchange.create_order.assert_not_called()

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

        mock_init.assert_called_once_with("binance", True)
        assert caplog.messages.count("exchange initialization failed") == 1

    @pytest.mark.parametrize("prefetch_result", [None, RuntimeError("prefetch failed")])
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.calculate_dynamic_price", return_value=1)
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_execute_trades_logs_initialization_diagnostics(
        self,
        mock_init,
        mock_dynamic_price,
        mock_prefetch,
        mock_exchange,
        caplog,
        prefetch_result,
    ):
        mock_init.return_value = (mock_exchange, ["direct execution initialized"])
        if isinstance(prefetch_result, Exception):
            mock_prefetch.side_effect = prefetch_result
        else:
            mock_prefetch.return_value = prefetch_result
        config = ValidatedConfig(
            trades=[{
                "exchange": "binance",
                "symbol": "BTC/EUR",
                "type": "limit",
                "side": "buy",
                "amount": 1,
                "price": "mid_price",
            }],
            use_sandbox=True,
        )

        with caplog.at_level("INFO"):
            execute_trades(validated_config=config)

        assert caplog.messages.count("direct execution initialized") == 1
        mock_prefetch.assert_called_once_with(mock_exchange, ["BTC/EUR"])
        mock_dynamic_price.assert_called_once_with(
            mock_exchange, "BTC/EUR", "mid_price"
        )
        mock_exchange.create_order.assert_called_once()

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_coinbase_funding_uses_all_v3_pages_and_sums_distinct_accounts_once(
        self, mock_init, tmp_path, caplog
    ):
        """Funding uses raw v3 account pages instead of an incomplete normalized first page."""
        exchange = MagicMock()
        exchange.id = "coinbase"
        exchange.fetch_balance.side_effect = [
            _coinbase_page([], has_next=True, cursor="page-2"),
            _coinbase_page(
                [
                    _coinbase_account("eur-1", "EUR", "3.0"),
                    _coinbase_account("eur-2", "EUR", "2.43546389664"),
                    _coinbase_account("eur-1", "EUR", "3.0"),
                ]
            ),
        ]
        exchange.fetch_trading_fee.return_value = {"taker": 0.0}
        mock_init.return_value = exchange

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(
                _write_eur_buy_strategy(tmp_path), interactive=False
            )

        assert isinstance(result, ValidatedConfig)
        assert len(result.trades) == 1
        assert exchange.fetch_balance.call_args_list == [
            call({"v3": True}),
            call({"v3": True, "cursor": "page-2"}),
        ]
        assert "EUR: Needed ~1.0000 | Available: 5.4355 | ✅  OK" in caplog.text

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_funding_keeps_default_balance_call_for_other_exchanges(
        self, mock_init, tmp_path, caplog
    ):
        exchange = MagicMock()
        exchange.id = "bitstamp"
        exchange.fetch_balance.return_value = {"free": {"EUR": 3.0}}
        exchange.fetch_trading_fee.return_value = {"taker": 0.0}
        mock_init.return_value = exchange

        with caplog.at_level("INFO"):
            result = check_balances_and_confirm(
                _write_eur_buy_strategy(tmp_path, "bitstamp"), interactive=False
            )

        assert isinstance(result, ValidatedConfig)
        exchange.fetch_balance.assert_called_once_with()
        assert "EUR: Needed ~1.0000 | Available: 3.0000 | ✅  OK" in caplog.text

    @pytest.mark.parametrize("user_input", ["n", "y"])
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_incomplete_coinbase_funding_pages_respect_abort_and_filter_confirmed_trade(
        self, mock_init, tmp_path, caplog, user_input
    ):
        exchange = MagicMock()
        exchange.id = "coinbase"
        exchange.fetch_balance.side_effect = [
            _coinbase_page([], has_next=True, cursor="page-2"),
            RuntimeError("page 2 unavailable"),
        ]
        mock_init.return_value = exchange

        with caplog.at_level("INFO"):
            with patch("builtins.input", return_value=user_input):
                result = check_balances_and_confirm(_write_eur_buy_strategy(tmp_path))

        if user_input == "n":
            assert result is None
        else:
            assert isinstance(result, ValidatedConfig)
            assert result.trades == []
        assert "Failed to fetch balance for Coinbase: page 2 unavailable" in caplog.text

    @pytest.mark.parametrize("user_input", ["n", "y"])
    @pytest.mark.parametrize(
        ("failure_case", "expected_error", "expected_calls", "private_value"),
        [
            ("invalid_has_next", "invalid has_next", 1, "private-cursor"),
            ("malformed_accounts", "accounts list", 1, ""),
            ("empty_cursor", "no valid next cursor", 1, ""),
            ("invalid_amount", "finite non-negative", 1, "private-account-id"),
            ("repeated_cursor", "cursor did not advance", 2, "private-cursor"),
            ("conflicting_account", "account data changed", 2, "private-account-id"),
            ("page_cap", "exceeded 10 pages", 10, "private-cursor"),
        ],
    )
    def test_rejected_coinbase_pages_fail_closed_through_public_funding_check(
        self,
        tmp_path,
        caplog,
        user_input,
        failure_case,
        expected_error,
        expected_calls,
        private_value,
    ):
        exchange = MagicMock()
        exchange.id = "coinbase"
        if failure_case == "invalid_has_next":
            exchange.fetch_balance.return_value = _coinbase_page(
                [], has_next="false", cursor=private_value
            )
        elif failure_case == "malformed_accounts":
            exchange.fetch_balance.return_value = _coinbase_page(
                None, has_next=False
            )
        elif failure_case == "empty_cursor":
            exchange.fetch_balance.return_value = _coinbase_page(
                [], has_next=True, cursor=""
            )
        elif failure_case == "invalid_amount":
            exchange.fetch_balance.return_value = _coinbase_page(
                [_coinbase_account(private_value, "EUR", "nan")]
            )
        elif failure_case == "repeated_cursor":
            exchange.fetch_balance.side_effect = [
                _coinbase_page([], has_next=True, cursor=private_value),
                _coinbase_page([], has_next=True, cursor=private_value),
            ]
        elif failure_case == "conflicting_account":
            exchange.fetch_balance.side_effect = [
                _coinbase_page(
                    [_coinbase_account(private_value, "EUR", "1")],
                    has_next=True,
                    cursor="private-cursor",
                ),
                _coinbase_page([_coinbase_account(private_value, "EUR", "2")]),
            ]
        else:
            exchange.fetch_balance.side_effect = lambda _params: _coinbase_page(
                [],
                has_next=True,
                cursor=f"{private_value}-{exchange.fetch_balance.call_count}",
            )

        with patch("crypto_dca.core.execution.initialize_exchange", return_value=exchange):
            with caplog.at_level("INFO"):
                with patch("builtins.input", return_value=user_input):
                    result = check_balances_and_confirm(_write_eur_buy_strategy(tmp_path))

        if user_input == "n":
            assert result is None
        else:
            assert isinstance(result, ValidatedConfig)
            assert result.trades == []
            execute_trades(validated_config=result)

        assert "Failed to fetch balance for Coinbase:" in caplog.text
        assert expected_error in caplog.text
        assert "Configuration or API errors detected" in caplog.text
        assert exchange.fetch_balance.call_count == expected_calls
        assert all(
            call_args and call_args[0].get("v3") is True
            for call_args, _ in exchange.fetch_balance.call_args_list
        )
        if private_value:
            assert private_value not in caplog.text
        assert "private-cursor" not in caplog.text
        assert "private-account-id" not in caplog.text
        exchange.create_order.assert_not_called()


class TestCoinbaseBalanceReader:
    """Malformed Coinbase pagination must fail rather than appear as zero funds."""

    @pytest.mark.parametrize(
        ("response", "error"),
        [
            ({"info": {"accounts": [], "has_next": "false", "cursor": ""}}, "has_next"),
            ({"info": {"accounts": None, "has_next": False, "cursor": ""}}, "accounts list"),
            ({"info": {"accounts": [], "has_next": True, "cursor": ""}}, "next cursor"),
            (
                {
                    "info": {
                        "accounts": [_coinbase_account("bad", "EUR", "nan")],
                        "has_next": False,
                        "cursor": "",
                    }
                },
                "finite non-negative",
            ),
        ],
    )
    def test_rejects_malformed_coinbase_balance_pages(self, response, error):
        exchange = MagicMock()
        exchange.id = "coinbase"
        exchange.fetch_balance.return_value = response

        with pytest.raises(ValueError, match=error):
            fetch_free_balances(exchange)

    def test_rejects_non_advancing_cursor(self):
        exchange = MagicMock()
        exchange.id = "coinbase"
        exchange.fetch_balance.side_effect = [
            _coinbase_page([], has_next=True, cursor="repeat"),
            _coinbase_page([], has_next=True, cursor="repeat"),
        ]

        with pytest.raises(ValueError, match="cursor did not advance") as error:
            fetch_free_balances(exchange)

        assert "repeat" not in str(error.value)

    def test_duplicate_account_conflict_does_not_expose_account_id(self):
        exchange = MagicMock()
        exchange.id = "coinbase"
        exchange.fetch_balance.side_effect = [
            _coinbase_page(
                [_coinbase_account("private-account-id", "EUR", "1")],
                has_next=True,
                cursor="page-2",
            ),
            _coinbase_page([_coinbase_account("private-account-id", "EUR", "2")]),
        ]

        with pytest.raises(ValueError, match="account data changed") as error:
            fetch_free_balances(exchange)

        assert "private-account-id" not in str(error.value)

    def test_stops_at_ten_pages(self):
        exchange = MagicMock()
        exchange.id = "coinbase"
        exchange.fetch_balance.side_effect = lambda _params: _coinbase_page(
            [], has_next=True, cursor=f"page-{exchange.fetch_balance.call_count + 1}"
        )

        with pytest.raises(ValueError, match="exceeded 10 pages"):
            fetch_free_balances(exchange)

        assert exchange.fetch_balance.call_count == 10

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_check_balances_rejects_legacy_strategy_before_exchange_setup(
        self, mock_init, tmp_path
    ):
        """The initial funding check should propagate invalid strategy format errors."""
        yaml_file = tmp_path / "legacy-strategy.yaml"
        yaml_file.write_text("- exchange: binance\n")

        with pytest.raises(ValueError, match="Expected current format"):
            check_balances_and_confirm(str(yaml_file), interactive=False)

        mock_init.assert_not_called()

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.execution.calculate_dynamic_price")
    def test_execute_trades_calls_prefetch(self, mock_price, mock_amount, mock_init, mock_ticker_prefetch,
                                           mock_cg_prefetch, mock_exchange, sample_yaml_new_format):
        """execute_trades() should call prefetch helpers."""
        mock_init.return_value = mock_exchange
        mock_amount.return_value = 0.001
        mock_price.return_value = 50000.0

        execute_trades(sample_yaml_new_format)

        mock_cg_prefetch.assert_called_once()
        mock_ticker_prefetch.assert_called()

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached")
    def test_check_balances_calls_prefetch_and_logs(
        self, mock_ticker, mock_amount, mock_init, mock_ticker_prefetch,
        mock_cg_prefetch, mock_exchange, sample_yaml_new_format, caplog
    ):
        """check_balances_and_confirm() should call prefetch and log."""
        mock_init.return_value = mock_exchange
        mock_amount.return_value = 0.001
        mock_ticker.return_value = {"last": 50000.0}
        mock_cg_prefetch.return_value = ["BTC/USD"]
        mock_ticker_prefetch.return_value = (["BTC/USDC", "ETH/USDC"], None)

        with caplog.at_level("INFO"):
            with patch("builtins.input", return_value="n"):
                result = check_balances_and_confirm(sample_yaml_new_format)

        assert result is None
        mock_cg_prefetch.assert_called_once()
        mock_ticker_prefetch.assert_called()
        assert "Successfully cached 1 CoinGecko price(s)" in caplog.text

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached")
    def test_check_balances_returns_valid_trades_without_input_in_non_interactive_mode(
        self, mock_ticker, mock_amount, mock_init, mock_ticker_prefetch,
        mock_cg_prefetch, mock_exchange, sample_yaml_new_format
    ):
        """check_balances_and_confirm() should skip input and return ValidatedConfig when interactive=False."""
        mock_init.return_value = mock_exchange
        mock_amount.return_value = 0.001
        mock_ticker.return_value = {"last": 50000.0}
        mock_cg_prefetch.return_value = ["BTC/USD"]
        mock_ticker_prefetch.return_value = (["BTC/USDC", "ETH/USDC"], None)

        # No patch for builtins.input needed, as it shouldn't be called
        result = check_balances_and_confirm(sample_yaml_new_format, interactive=False)

        assert isinstance(result, ValidatedConfig)
        assert len(result.trades) == 2

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached")
    def test_check_balances_returns_valid_trades_on_confirm(
        self, mock_ticker, mock_amount, mock_init, mock_ticker_prefetch,
        mock_cg_prefetch, mock_exchange, sample_yaml_new_format
    ):
        """check_balances_and_confirm() should return a ValidatedConfig on 'y'."""
        mock_init.return_value = mock_exchange
        mock_amount.return_value = 0.001
        mock_ticker.return_value = {"last": 50000.0}
        mock_cg_prefetch.return_value = ["BTC/USD"]
        mock_ticker_prefetch.return_value = (["BTC/USDC", "ETH/USDC"], None)

        with patch("builtins.input", return_value="y"):
            result = check_balances_and_confirm(sample_yaml_new_format)

        assert isinstance(result, ValidatedConfig)
        assert len(result.trades) == 2
        assert result.use_sandbox is True

    @patch("crypto_dca.core.execution.prefetch_coingecko_prices")
    @patch("crypto_dca.core.execution.prefetch_tickers")
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.core.execution.calculate_dynamic_amount")
    @patch("crypto_dca.core.pricing_engine.fetch_ticker_cached")
    def test_check_balances_separator_sequence_on_failure(
        self, mock_ticker, mock_amount, mock_init, mock_ticker_prefetch,
        mock_cg_prefetch, mock_exchange, sample_yaml_new_format, caplog
    ):
        """check_balances_and_confirm() should log separator ONLY after all trades and before balances."""
        mock_init.return_value = mock_exchange
        
        # Ensure prefetch mocks return correct tuple format
        mock_cg_prefetch.return_value = ["BTC/USD"]
        mock_ticker_prefetch.return_value = (["BTC/USDC", "ETH/USDC"], None)

        # Mock side effect to log for the second call
        def amount_side_effect(exch, sym, amt, side, dev, coingecko_ids):
            if sym == "BTC/USDC":
                raise Exception("Price Protection Triggered!")
            # Manually log since we've patched calculate_dynamic_amount
            import logging
            logging.getLogger("crypto_dca.core.execution").info(f"[*] Processing fixed amount for {amt} ETH ({sym})...")
            return 1.5

        mock_amount.side_effect = amount_side_effect
        mock_ticker.return_value = {"last": 50000.0}
        mock_exchange.fetch_balance.return_value = {"free": {"USDC": 1000.0}}

        with caplog.at_level("INFO"):
            with patch("builtins.input", return_value="n"):
                check_balances_and_confirm(sample_yaml_new_format)

        messages = [r.message.strip() for r in caplog.records if r.message.strip()]
        
        # Header separators (first two)
        assert messages[0] == "="*45
        assert messages[1] == "📊 PRE-TRADE FUNDING CHECK"
        assert messages[2] == "="*45
        
        # Error for BTC/USDC should appear
        error_idx = -1
        for i, msg in enumerate(messages):
            if "Price Protection Triggered!" in msg:
                error_idx = i
                break
        assert error_idx != -1
        
        # The second trade (ETH/USDC) check should also appear
        # It's a fixed amount in sample_yaml_new_format: 1.5
        trade_found = False
        for msg in messages:
            if "ETH/USDC" in msg and "Processing fixed amount" in msg:
                trade_found = True
                break
        assert trade_found, f"The second trade check (ETH/USDC) should be logged. Messages: {messages}"

        # Find the next separator after the header
        # The code prints a separator if requirements or config_errors exist
        separator_idx = -1
        # Start looking after the header (index 3+)
        for i in range(3, len(messages)):
            if messages[i] == "="*45:
                separator_idx = i
                break
        
        assert separator_idx != -1
        
        # Balance checks should appear after the separator
        balance_found = False
        for i in range(separator_idx + 1, len(messages)):
            if "[Binance]" in messages[i]:
                balance_found = True
                break
        assert balance_found, "Balance checks should appear after the separator"

    @patch("crypto_dca.core.execution.parse_strategy_file")
    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_check_balances_no_separator_on_empty_trades(
        self, mock_init, mock_parse, caplog
    ):
        """check_balances_and_confirm() should NOT log an extra separator if no trades exist."""
        # Mock empty trades
        mock_parse.return_value = (True, [], {})
        
        with caplog.at_level("INFO"):
            with patch("builtins.input", return_value="n"):
                check_balances_and_confirm("empty.yaml")

        # Count separators in logs
        separators = [r.message.strip() for r in caplog.records if r.message.strip() == "="*45]
        
        # Should only have the 2 header separators and the 1 final separator (before warning/prompt)
        assert len(separators) == 3, f"Expected 3 separators (2 header, 1 final), got {len(separators)}. Logs: {caplog.text}"


class TestGetExchange:
    """Tests for the get_exchange() helper function."""

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_returns_cached_exchange(self, mock_init):
        """Should return an already-initialized exchange from the cache."""
        exchanges = {"binance": MagicMock()}
        result = get_exchange("binance", True, exchanges, {})
        assert result is exchanges["binance"]
        mock_init.assert_not_called()

    @patch("crypto_dca.core.execution.initialize_exchange")
    def test_initializes_new_exchange(self, mock_init):
        """Should initialize and cache a new exchange when not present."""
        mock_ex = MagicMock()
        mock_init.return_value = (mock_ex, [])
        exchanges = {}
        result = get_exchange("kraken", False, exchanges, {})
        assert result is mock_ex
        assert exchanges["kraken"] is mock_ex
        mock_init.assert_called_once_with("kraken", False)


class TestPrefetchTickers:
    """Tests for the prefetch_tickers() function in pricing_engine.py."""

    def test_returns_empty_for_unsupported_exchange(self, capsys):
        """Should return [] and warn when exchange doesn't support fetchTickers."""
        exchange = MagicMock()
        exchange.id = "bitmex"
        exchange.has = {"fetchTickers": False}
        result = prefetch_tickers(exchange, ["BTC/USDT"])
        symbols, warning = result
        assert symbols == []
        assert warning is not None
        assert "does not support fetchTickers" in warning

    def test_returns_empty_for_no_symbols(self, capsys):
        """Should return [] silently when no symbols are provided."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        result = prefetch_tickers(exchange, [])
        symbols, warning = result
        assert symbols == []
        assert warning is None

    def test_filters_already_cached_symbols(self):
        """Should skip symbols already present in TICKER_CACHE."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}, "ETH/USDT": {}}

        TICKER_CACHE["binance:BTC/USDT"] = {"last": 50000.0}

        exchange.fetch_tickers.return_value = {
            "ETH/USDT": {"last": 3000.0},
        }

        result = prefetch_tickers(exchange, ["BTC/USDT", "ETH/USDT"])
        symbols, warning = result
        assert symbols == ["ETH/USDT"]
        exchange.fetch_tickers.assert_called_once_with(["ETH/USDT"])

    def test_populates_ticker_cache(self):
        """Should populate TICKER_CACHE with prefetched ticker data."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}, "ETH/USDT": {}}

        exchange.fetch_tickers.return_value = {
            "BTC/USDT": {"last": 50000.0, "bid": 49990.0},
            "ETH/USDT": {"last": 3000.0, "bid": 2990.0},
        }

        result = prefetch_tickers(exchange, ["BTC/USDT", "ETH/USDT"])
        symbols, warning = result
        assert set(symbols) == {"BTC/USDT", "ETH/USDT"}
        assert TICKER_CACHE["binance:BTC/USDT"] == {"last": 50000.0, "bid": 49990.0}
        assert TICKER_CACHE["binance:ETH/USDT"] == {"last": 3000.0, "bid": 2990.0}

    def test_filters_unrequested_symbols(self):
        """Should only cache symbols that were explicitly requested."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}, "ETH/USDT": {}, "SOL/USDT": {}}

        exchange.fetch_tickers.return_value = {
            "BTC/USDT": {"last": 50000.0},
            "ETH/USDT": {"last": 3000.0},
            "SOL/USDT": {"last": 100.0},
        }

        result = prefetch_tickers(exchange, ["BTC/USDT"])
        symbols, warning = result
        assert symbols == ["BTC/USDT"]
        assert warning is None  # Extra symbols from exchange are not "unavailable"

    def test_returns_empty_on_api_error(self, capsys):
        """Should return [] and print warning when API call fails."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}}
        exchange.fetch_tickers.side_effect = Exception("Network timeout")

        result = prefetch_tickers(exchange, ["BTC/USDT"])
        symbols, warning = result
        assert symbols == []
        assert warning is not None
        assert "Network timeout" in warning

    def test_filters_out_invalid_symbols(self):
        """Should filter out symbols not traded on the exchange and warn."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}, "ETH/USDT": {}}

        exchange.fetch_tickers.return_value = {
            "BTC/USDT": {"last": 50000.0},
        }

        result = prefetch_tickers(exchange, ["BTC/USDT", "DOGE/EUR"])
        symbols, warning = result
        assert symbols == ["BTC/USDT"]
        assert "DOGE/EUR" not in TICKER_CACHE
        assert warning is not None
        assert "DOGE/EUR" in warning

    def test_returns_warning_when_all_symbols_filtered(self):
        """Should return warning when all requested symbols are filtered out."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}, "ETH/USDT": {}}

        result = prefetch_tickers(exchange, ["DOGE/EUR", "INVALID/XXX"])
        symbols, warning = result
        assert symbols == []
        assert warning is not None
        assert "DOGE/EUR" in warning
        assert "INVALID/XXX" in warning

    def test_skips_market_filtering_if_markets_not_loaded(self):
        """Should proceed without filtering if exchange.markets is empty."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {}  # Empty markets dict

        exchange.fetch_tickers.return_value = {
            "BTC/USDT": {"last": 50000.0},
        }

        result = prefetch_tickers(exchange, ["BTC/USDT"])
        symbols, warning = result
        assert symbols == ["BTC/USDT"]

    def test_deduplicates_symbols(self):
        """Should deduplicate symbols before fetching."""
        exchange = MagicMock()
        exchange.id = "binance"
        exchange.has = {"fetchTickers": True}
        exchange.markets = {"BTC/USDT": {}}

        exchange.fetch_tickers.return_value = {
            "BTC/USDT": {"last": 50000.0},
        }

        result = prefetch_tickers(exchange, ["BTC/USDT", "BTC/USDT", "BTC/USDT"])
        symbols, warning = result
        assert symbols == ["BTC/USDT"]
        assert "binance:BTC/USDT" in TICKER_CACHE
        # No warning: deduped to 1 symbol which was fetched successfully
        assert warning is None
        exchange.fetch_tickers.assert_called_once_with(["BTC/USDT"])


@pytest.mark.parametrize(
    ("ticker", "reason"),
    [
        ([ccxt.RequestTimeout("binance GET /ticker")], "RequestTimeout: binance GET /ticker"),
        ([{"last": None}], "the exchange returned no valid last price"),
        ([{"last": 0.0}], "the exchange returned no valid last price"),
    ],
)
def test_unavailable_price_skips_only_that_trade(tmp_path, monkeypatch, caplog, ticker, reason):
    """The quiet CLI warns about a buy without a price, and still places the other orders."""
    clients = {}
    for name in ("binance", "kraken"):
        client = MagicMock(id=name, has={}, markets={})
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

    _, trades, _ = parse_strategy_file(str(strategy))

    assert [trade["amount"] for trade in trades] == [1, 2, 3]
    assert {trade["symbol"] for trade in trades} == {"BTC/USDC"}
