"""Tests for core/pricing_engine.py — dynamic pricing and amount calculation."""

import pytest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from crypto_dca.core import pricing_engine
from crypto_dca.core.pricing_engine import (
    calculate_dynamic_price,
    calculate_dynamic_amount,
    get_coingecko_price,
    prefetch_coingecko_prices,
    normalize_cg_currency,
    is_valid_symbol,
    PRICE_CACHE,
)


class TestCalculateDynamicPrice:
    """Tests for the calculate_dynamic_price() function."""

    def test_returns_numeric_price_unchanged(self, mock_exchange):
        """A hardcoded numeric price should be returned as-is."""
        result = calculate_dynamic_price(mock_exchange, "BTC/USDC", 45000.0)
        assert result == 45000.0

    def test_returns_integer_price_unchanged(self, mock_exchange):
        """An integer price should also be returned as-is."""
        result = calculate_dynamic_price(mock_exchange, "BTC/USDC", 45000)
        assert result == 45000

    @pytest.mark.parametrize(
        "instruction,expected",
        [
            ("best_bid", 49990.0),
            ("best_ask", 50010.0),
            ("mid_price", 50000.0),
        ],
    )
    def test_dynamic_pricing_methods(self, mock_exchange, instruction, expected):
        """Supported dynamic pricing instructions should return the correct value."""
        mock_exchange.fetch_order_book.return_value = {
            "bids": [[49990.0, 1.0]],
            "asks": [[50010.0, 1.0]],
        }
        result = calculate_dynamic_price(mock_exchange, "BTC/USDC", instruction)
        assert result == expected

    def test_order_book_is_cached(self, mock_exchange):
        """fetch_order_book should only be called once for identical consecutive requests."""
        mock_exchange.fetch_order_book.return_value = {
            "bids": [[49990.0, 1.0]],
            "asks": [[50010.0, 1.0]],
        }
        
        # Call calculate_dynamic_price twice
        calculate_dynamic_price(mock_exchange, "BTC/USDC", "mid_price")
        calculate_dynamic_price(mock_exchange, "BTC/USDC", "mid_price")
        
        # The underlying exchange fetch should only happen once because of ORDERBOOK_CACHE
        mock_exchange.fetch_order_book.assert_called_once()

    def test_unknown_instruction_raises(self, mock_exchange):
        """An unknown price instruction should raise a ValueError."""
        with pytest.raises(ValueError, match="best_ask or mid_price, got 'worst_price'"):
            calculate_dynamic_price(mock_exchange, "BTC/USDC", "worst_price")

    @pytest.mark.parametrize("empty_side", ["bids", "asks"])
    def test_order_book_with_an_empty_side_raises(self, mock_exchange, empty_side):
        book = {"bids": [[49990.0, 1.0]], "asks": [[50010.0, 1.0]]}
        mock_exchange.fetch_order_book.return_value = {**book, empty_side: []}
        with pytest.raises(ValueError, match=f"order book of BTC/USDC has no {empty_side}"):
            calculate_dynamic_price(mock_exchange, "BTC/USDC", "mid_price")

    @pytest.mark.parametrize("price", [None, "", True, -1, 0, float("nan")])
    def test_invalid_fixed_price_raises(self, mock_exchange, price):
        """Direct callers get the same check as strategy files."""
        with pytest.raises(ValueError, match="'price' must be a finite number above zero"):
            calculate_dynamic_price(mock_exchange, "BTC/USDC", price)


class TestCalculateDynamicAmount:
    """Tests for the calculate_dynamic_amount() function."""

    def test_fixed_numeric_amount(self, mock_exchange):
        """A plain number (e.g. 0.5) should be treated as a fixed base amount."""
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", 0.5, "buy", None
        )
        assert result == 0.5

    def test_fixed_float_amount(self, mock_exchange):
        """A float amount like 1.5 should pass through correctly."""
        result = calculate_dynamic_amount(
            mock_exchange, "ETH/USDC", 1.5, "buy", None
        )
        assert result == 1.5

    def test_dynamic_amount_with_quote_currency(self, mock_exchange):
        """'100 USDC' on BTC/USDC should calculate amount via ticker price."""
        mock_exchange.fetch_ticker.return_value = {"last": 50000.0}
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", "100 USDC", "buy", None
        )
        assert result == pytest.approx(0.002, rel=1e-6)

    def test_dynamic_amount_with_alternate_pair(self, mock_exchange):
        """'100 EUR' on BTC/USDC should use BTC/EUR if available on exchange."""
        mock_exchange.fetch_ticker.return_value = {"last": 46000.0}
        mock_exchange.markets = {
            "BTC/USDC": {},
            "BTC/EUR": {},
        }
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", "100 EUR", "buy", None
        )
        expected = 100.0 / 46000.0
        assert result == pytest.approx(expected, rel=1e-6)

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_dynamic_amount_with_coingecko_fallback(self, mock_cg, mock_exchange):
        """If no native pair exists, should fall back to CoinGecko pricing."""
        mock_cg.return_value = 45000.0
        mock_exchange.markets = {"BTC/USDC": {}}  # No BTC/CHF pair

        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", "100 CHF", "buy", None
        )
        expected = 100.0 / 45000.0
        assert result == pytest.approx(expected, rel=1e-6)

    @pytest.mark.parametrize("use_cache", [True, False])
    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    @patch("crypto_dca.core.pricing_engine.time.sleep")
    def test_coingecko_fallback_message_is_same_for_cache_and_api(
        self, mock_sleep, mock_get, mock_exchange, caplog, use_cache
    ):
        """CoinGecko cache hits and API misses should log the same pair-aware message."""
        expected_price = 45000.0
        mock_response = MagicMock()
        mock_response.json.return_value = {"bitcoin": {"chf": expected_price}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response
        mock_exchange.markets = {"BTC/USDC": {}}

        if use_cache:
            PRICE_CACHE["bitcoin_chf"] = expected_price

        with caplog.at_level("INFO"):
            result = calculate_dynamic_amount(
                mock_exchange, "BTC/USDC", "100 CHF", "buy", None
            )

        assert result == pytest.approx(100.0 / expected_price)
        calculation_messages = [
            record.message
            for record in caplog.records
            if "Calculating amount for" in record.message
        ]
        assert calculation_messages == [
            "[*] Calculating amount for 100.0 CHF via CoinGecko price (BTC/CHF)..."
        ]
        if use_cache:
            mock_get.assert_not_called()
        else:
            mock_get.assert_called_once()

    def test_dynamic_amount_with_base_currency_string(self, mock_exchange):
        """'1 BTC' on BTC/USDC should be treated as a fixed base amount."""
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", "1 BTC", "buy", None
        )
        assert result == 1.0

    def test_missing_amount_config_raises(self, mock_exchange):
        """None amount should raise ValueError."""
        with pytest.raises(ValueError, match="Missing 'amount' configuration"):
            calculate_dynamic_amount(
                mock_exchange, "BTC/USDC", None, "buy", None
            )

    def test_string_float_amount_config(self, mock_exchange):
        """A string that is a float like '0.05' should pass through as fixed amount."""
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", "0.05", "buy", None
        )
        assert result == 0.05

    def test_invalid_amount_format_raises(self, mock_exchange):
        """An unparseable amount string should raise ValueError."""
        with pytest.raises(ValueError, match="Invalid dynamic amount format"):
            calculate_dynamic_amount(
                mock_exchange, "BTC/USDC", "lots", "buy", None
            )

    def test_invalid_symbol_format_raises(self, mock_exchange):
        """A symbol without a slash should raise ValueError."""
        with pytest.raises(ValueError, match="Invalid symbol format"):
            calculate_dynamic_amount(
                mock_exchange, "BTCUSDC", "100 EUR", "buy", None
            )

    def test_symbol_with_multiple_slashes_raises(self, mock_exchange):
        """A symbol with multiple slashes should raise ValueError."""
        with pytest.raises(ValueError, match="Invalid symbol format"):
            calculate_dynamic_amount(
                mock_exchange, "BTC/USDC/USD", "100 EUR", "buy", None
            )

    def test_dynamic_amount_with_extra_parts_raises(self, mock_exchange):
        """An amount string with more than two parts should raise ValueError."""
        with pytest.raises(ValueError, match="Format must be 'VALUE CURRENCY'"):
            calculate_dynamic_amount(
                mock_exchange, "BTC/USDC", "100 EUR EXTRA", "buy", None
            )

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_sanity_check_blocks_bad_buy_deviation(self, mock_cg, mock_exchange):
        """Should raise when exchange price is unfairly high for a buy."""
        # Exchange price much higher than CoinGecko
        mock_exchange.fetch_ticker.return_value = {"last": 55000.0}
        mock_cg.return_value = 50000.0

        with pytest.raises(Exception, match="Price Protection Triggered"):
            calculate_dynamic_amount(
                mock_exchange, "BTC/USDC", 0.1, "buy", 0.03
            )

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_sanity_check_blocks_bad_sell_deviation(self, mock_cg, mock_exchange):
        """Should raise when exchange price is unfairly low for a sell."""
        # Exchange price much lower than CoinGecko
        mock_exchange.fetch_ticker.return_value = {"last": 45000.0}
        mock_cg.return_value = 50000.0

        with pytest.raises(Exception, match="Price Protection Triggered"):
            calculate_dynamic_amount(
                mock_exchange, "BTC/USDC", 0.1, "sell", 0.03
            )

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_sanity_check_allows_favorable_deviation(self, mock_cg, mock_exchange):
        """Should NOT block when deviation is in trader's favor (cheap buy)."""
        # Exchange price lower than CoinGecko — good for buyer
        mock_exchange.fetch_ticker.return_value = {"last": 45000.0}
        mock_cg.return_value = 50000.0

        # Should not raise for a buy — price being lower is favorable
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", 0.1, "buy", 0.03
        )
        assert result == 0.1

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_sanity_check_uses_mid_price(self, mock_cg, mock_exchange):
        """Should use mid_price (average of bid/ask) for deviation check when available."""
        # Bid/Ask average is 50000, which matches CG exactly (0% deviation)
        # Ticker 'last' is 55000, which would trigger protection if used
        mock_exchange.fetch_ticker.return_value = {
            "last": 55000.0,
            "bid": 49000.0,
            "ask": 51000.0
        }
        mock_cg.return_value = 50000.0

        # Should NOT raise because mid_price (50000) matches CG (50000)
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", 0.1, "buy", 0.03
        )
        assert result == 0.1

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_sanity_check_fallback_when_bid_or_ask_zero(self, mock_cg, mock_exchange):
        """Should fallback to 'last' price when bid or ask is zero."""
        # Bid is zero - should fallback to 'last' price
        mock_exchange.fetch_ticker.return_value = {
            "last": 50000.0,
            "bid": 0.0,
            "ask": 51000.0
        }
        mock_cg.return_value = 50000.0

        # Should NOT raise - uses 'last' (50000) which matches CG
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", 0.1, "buy", 0.03
        )
        assert result == 0.1

    @patch("crypto_dca.core.pricing_engine.get_coingecko_price")
    def test_sanity_check_favorable_deviation_log(self, mock_cg, mock_exchange, caplog):
        """Verify the updated 'Deviation in favor' log message."""
        mock_exchange.fetch_ticker.return_value = {"last": 45000.0}
        mock_cg.return_value = 50000.0

        with caplog.at_level("INFO"):
            calculate_dynamic_amount(mock_exchange, "BTC/USDC", 0.1, "buy", 0.03)

        assert "Deviation in favor" in caplog.text


class TestGetCoinGeckoPrice:
    """Tests for the get_coingecko_price() function."""

    @pytest.fixture(autouse=True)
    def clear_cache(self, monkeypatch):
        """Clear cached prices and capture CoinGecko cooldown requests."""
        PRICE_CACHE.clear()
        sleep_calls = []
        monkeypatch.setattr(
            pricing_engine,
            "time",
            SimpleNamespace(sleep=sleep_calls.append),
        )
        return sleep_calls

    @pytest.mark.parametrize(
        ("api_key", "expected_cooldowns"),
        [(None, [10.0]), ("fake-cg-key", [])],
    )
    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_fetches_price_from_api(
        self, mock_get, monkeypatch, clear_cache, api_key, expected_cooldowns
    ):
        """Should fetch and return the correct price from CoinGecko."""
        if api_key is None:
            monkeypatch.delenv("COINGECKO_API_KEY", raising=False)
        else:
            monkeypatch.setenv("COINGECKO_API_KEY", api_key)

        mock_response = MagicMock()
        mock_response.json.return_value = {"bitcoin": {"usd": 51234.56}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        price = get_coingecko_price("BTC", "USD")

        assert price == 51234.56
        assert clear_cache == expected_cooldowns

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_uses_cache_on_second_call(self, mock_get):
        """Second call for the same coin should return cached price."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"bitcoin": {"usd": 51234.56}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        # First call — hits API
        price1 = get_coingecko_price("BTC", "USD")
        # Second call — should use cache
        price2 = get_coingecko_price("BTC", "USD")

        assert price1 == price2
        # API should only have been called once
        assert mock_get.call_count == 1

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_converts_stablecoin_to_usd(self, mock_get):
        """USDC and USDT targets should be converted to 'usd' for API calls."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"bitcoin": {"usd": 51234.56}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        price = get_coingecko_price("BTC", "USDC")

        # Check the params used 'usd' not 'usdc'
        call_params = mock_get.call_args[1].get('params')
        assert call_params['vs_currencies'] == 'usd'

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_requests_params_usage(self, mock_get):
        """Verify that get_coingecko_price uses the 'params' keyword in requests.get."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"bitcoin": {"eur": 50000.0}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        get_coingecko_price("BTC", "EUR")

        # Ensure params were passed correctly
        assert 'params' in mock_get.call_args[1]
        params = mock_get.call_args[1]['params']
        assert params['ids'] == 'bitcoin'
        assert params['vs_currencies'] == 'eur'

    def test_raises_on_missing_coin_id(self):
        """Should raise ValueError for a coin not in COINGECKO_IDS."""
        with pytest.raises(ValueError, match="not found in CoinGecko mapping"):
            get_coingecko_price("FAKECOIN", "USD")

    @pytest.mark.parametrize("value", [True, False])
    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_rejects_boolean_price_without_caching(self, mock_get, value):
        mock_get.return_value.json.return_value = {"bitcoin": {"eur": value}}
        with pytest.raises(Exception, match="CoinGecko returned an invalid price"):
            get_coingecko_price("BTC", "EUR")
        assert not PRICE_CACHE


class TestNormalizeCgCurrency:
    """Tests for the normalize_cg_currency() helper."""

    def test_converts_usdc_to_usd(self):
        """USDC should be normalized to 'usd' since CoinGecko doesn't support stablecoin tickers."""
        assert normalize_cg_currency("USDC") == "usd"

    def test_converts_usdt_to_usd(self):
        """USDT should also be normalized to 'usd'."""
        assert normalize_cg_currency("USDT") == "usd"

    def test_lowercases_regular_currency(self):
        """Non-stablecoin currencies like EUR should just be lowercased."""
        assert normalize_cg_currency("EUR") == "eur"

    def test_case_insensitive(self):
        """Should handle mixed case input correctly."""
        assert normalize_cg_currency("usdc") == "usd"
        assert normalize_cg_currency("Usdt") == "usd"
        assert normalize_cg_currency("chf") == "chf"


class TestPrefetchCoinGeckoPrices:
    """Tests for the prefetch_coingecko_prices() function."""

    @pytest.fixture(autouse=True)
    def clear_cache(self, monkeypatch):
        """Clear cached prices and capture CoinGecko cooldown requests."""
        PRICE_CACHE.clear()
        sleep_calls = []
        monkeypatch.setattr(
            pricing_engine,
            "time",
            SimpleNamespace(sleep=sleep_calls.append),
        )
        return sleep_calls

    def test_empty_input_returns_immediately(self):
        """An empty list should return an empty list without making any API calls."""
        result = prefetch_coingecko_prices([])
        assert result == []

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_happy_path_batches_multiple_tokens(self, mock_get):
        """Should batch multiple tokens into a single API call and cache all results."""
        # Simulate CoinGecko returning prices for bitcoin and ethereum in one response
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "bitcoin": {"usd": 50000.0},
            "ethereum": {"usd": 3000.0}
        }
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        # Prefetch prices for BTC and ETH against USDC (normalized to usd)
        result = prefetch_coingecko_prices([("BTC", "USDC"), ("ETH", "USDC")])

        # Should have made exactly one API call (the whole point of batching)
        assert mock_get.call_count == 1

        # Both prices should now be in the cache
        assert PRICE_CACHE["bitcoin_usd"] == 50000.0
        assert PRICE_CACHE["ethereum_usd"] == 3000.0

        # Return value should list all successfully cached keys in formatted ticker syntax
        assert "BTC/USDC" in result
        assert "ETH/USDC" in result

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_skips_already_cached_tokens(self, mock_get):
        """Tokens already in PRICE_CACHE should not trigger an API call."""
        # Pre-populate the cache so there's nothing new to fetch
        PRICE_CACHE["bitcoin_usd"] = 50000.0

        result = prefetch_coingecko_prices([("BTC", "USDC")])

        # No API call should have been made — everything was cached
        mock_get.assert_not_called()
        assert result == []

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_partial_failure_caches_available_data(self, mock_get):
        """If the API returns data for some coins but not others,
        the available data should still be cached."""
        # CoinGecko returns bitcoin but not ethereum (partial response)
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "bitcoin": {"usd": 50000.0}
            # ethereum is missing from the response
        }
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        result = prefetch_coingecko_prices([("BTC", "USDC"), ("ETH", "USDC")])

        # Bitcoin should be cached, ethereum should not
        assert PRICE_CACHE.get("bitcoin_usd") == 50000.0
        assert "ethereum_usd" not in PRICE_CACHE

        # Return value should only include the successfully cached key (formatted)
        assert "BTC/USDC" in result
        assert "ETH/USDC" not in result

    def test_unknown_coins_skipped_gracefully(self):
        """Coins not in COINGECKO_IDS should be silently skipped without errors."""
        # FAKECOIN is not in COINGECKO_IDS, so it should be ignored
        result = prefetch_coingecko_prices([("FAKECOIN", "USD")])

        # No crash, and nothing was fetched
        assert result == []
        assert len(PRICE_CACHE) == 0

    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_api_failure_returns_empty_and_prints_warning(self, mock_get, caplog):
        """If the API call fails entirely, should print a warning and return
        whatever was cached (nothing in this case)."""
        mock_get.side_effect = Exception("Connection timeout")

        with caplog.at_level("WARNING"):
            result = prefetch_coingecko_prices([("BTC", "USD")])

        # Should not crash — returns empty list since nothing was cached
        assert result == []
        assert len(PRICE_CACHE) == 0

        # Should log a warning
        assert "CoinGecko prefetch failed" in caplog.text


class TestTickerCacheTTL:
    """Tests for TICKER_CACHE TTL expiration behavior."""

    def test_cached_ticker_expires_after_ttl(self, monkeypatch):
        """A ticker in TICKER_CACHE should expire after TTL and
        trigger a fresh fetch_ticker call on subsequent access."""
        current_time = [0.0]
        ticker_cache = pricing_engine.TICKER_CACHE
        # TTLCache wraps its timer; patch only the wrapped clock so the
        # production cache and decorated public fetch function stay intact.
        monkeypatch.setattr(
            ticker_cache.timer,
            "_Timer__timer",
            lambda: current_time[0],
        )

        exchange = MagicMock()
        exchange.id = "binance"
        exchange.fetch_ticker.return_value = {"last": 99999.0}

        ticker_cache["binance:BTC/USDT"] = {"last": 50000.0}
        current_time[0] = ticker_cache.ttl - 0.001

        result = pricing_engine.fetch_ticker_cached(exchange, "BTC/USDT")
        assert result["last"] == 50000.0
        exchange.fetch_ticker.assert_not_called()

        current_time[0] = ticker_cache.ttl

        result = pricing_engine.fetch_ticker_cached(exchange, "BTC/USDT")
        assert result["last"] == 99999.0
        exchange.fetch_ticker.assert_called_once_with("BTC/USDT")

        result = pricing_engine.fetch_ticker_cached(exchange, "BTC/USDT")
        assert result["last"] == 99999.0
        exchange.fetch_ticker.assert_called_once_with("BTC/USDT")
