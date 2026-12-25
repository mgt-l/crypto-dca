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
    PRICE_CACHE,
    TICKER_CACHE,
)


class TestCalculateDynamicPrice:
    """Tests for the calculate_dynamic_price() function."""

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

    @pytest.mark.parametrize(("amount", "expected"), [(0.5, 0.5), ("0.05", 0.05), ("1 BTC", 1.0)])
    def test_fixed_amount_needs_no_price(self, mock_exchange, amount, expected):
        assert calculate_dynamic_amount(mock_exchange, "BTC/USDC", amount, "buy") == expected
        mock_exchange.fetch_ticker.assert_not_called()

    def test_dynamic_amount_with_quote_currency(self, mock_exchange):
        """'100 USDC' on BTC/USDC should calculate amount via ticker price."""
        mock_exchange.fetch_ticker.return_value = {"last": 50000.0}
        result = calculate_dynamic_amount(
            mock_exchange, "BTC/USDC", "100 USDC", "buy", None
        )
        assert result == pytest.approx(0.002, rel=1e-6)

    def test_dynamic_amount_with_alternate_pair(self, mock_exchange):
        """'100 EUR' on BTC/USDC should use the price of BTC/EUR if the exchange has it."""
        prices = {"BTC/USDC": {"last": 50000.0}, "BTC/EUR": {"last": 40000.0}}
        mock_exchange.fetch_ticker.side_effect = lambda symbol: prices[symbol]

        result = calculate_dynamic_amount(mock_exchange, "BTC/USDC", "100 EUR", "buy")

        assert result == pytest.approx(0.0025)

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

    @pytest.mark.parametrize(
        ("symbol", "amount", "message"),
        [
            ("BTC/USDC", None, "Missing 'amount' configuration"),
            ("BTC/USDC", "lots", "Invalid dynamic amount format"),
            ("BTC/USDC", "100 EUR EXTRA", "Format must be 'VALUE CURRENCY'"),
            ("BTCUSDC", "100 EUR", "Invalid symbol format"),
            ("BTC/USDC/USD", "100 EUR", "Invalid symbol format"),
        ],
    )
    def test_invalid_amount_or_symbol_raises(self, mock_exchange, symbol, amount, message):
        """Direct callers get the same checks as strategy files."""
        with pytest.raises(ValueError, match=message):
            calculate_dynamic_amount(mock_exchange, symbol, amount, "buy")

    @pytest.mark.parametrize(
        ("side", "ticker", "outcome"),
        [
            ("buy", {"last": 55000.0}, "blocked"),
            ("sell", {"last": 45000.0}, "blocked"),
            ("buy", {"last": 45000.0}, "in favor"),
            ("sell", {"last": 55000.0}, "in favor"),
            ("buy", {"last": 51000.0}, "within the limit"),
            ("sell", {"last": 49000.0}, "within the limit"),
            # Exactly 3%.
            ("buy", {"last": 51500.0}, "within the limit"),
            ("sell", {"last": 48500.0}, "within the limit"),
            # The average of bid and ask counts, not the last price.
            ("buy", {"last": 55000.0, "bid": 49000.0, "ask": 51000.0}, "within the limit"),
            ("buy", {"last": 50000.0, "bid": 54000.0, "ask": 56000.0}, "blocked"),
            # The last price is used if one of them is unusable.
            ("buy", {"last": 55000.0, "bid": 0.0, "ask": 50000.0}, "blocked"),
            ("buy", {"last": 55000.0, "bid": 50000.0, "ask": 0.0}, "blocked"),
            ("buy", {"last": 55000.0, "bid": None, "ask": 50000.0}, "blocked"),
            ("buy", {"last": 55000.0, "bid": 50000.0, "ask": None}, "blocked"),
        ],
    )
    def test_price_protection_blocks_only_unfavorable_deviations(
        self, mock_exchange, caplog, side, ticker, outcome
    ):
        """The limit is 3% from the CoinGecko price of 50000."""
        PRICE_CACHE["bitcoin_usd"] = 50000.0
        mock_exchange.fetch_ticker.return_value = ticker

        with caplog.at_level("INFO"):
            if outcome == "blocked":
                with pytest.raises(Exception, match="Price Protection Triggered"):
                    calculate_dynamic_amount(mock_exchange, "BTC/USDC", 0.1, side, 0.03)
            else:
                assert calculate_dynamic_amount(mock_exchange, "BTC/USDC", 0.1, side, 0.03) == 0.1

        assert ("Deviation in favor" in caplog.text) is (outcome == "in favor")

    def test_limit_of_zero_does_not_switch_off_price_protection(self, mock_exchange):
        PRICE_CACHE["bitcoin_usd"] = 50000.0
        assert calculate_dynamic_amount(mock_exchange, "BTC/USDC", 0.1, "buy", 0) == 0.1

        TICKER_CACHE.clear()
        mock_exchange.fetch_ticker.return_value = {"last": 50001.0}
        with pytest.raises(Exception, match="Price Protection Triggered"):
            calculate_dynamic_amount(mock_exchange, "BTC/USDC", 0.1, "buy", 0)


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

    @pytest.mark.parametrize(
        ("currency", "requested"),
        [("USDC", "usd"), ("USDT", "usd"), ("Usdt", "usd"), ("EUR", "eur"), ("chf", "chf")],
    )
    @patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get")
    def test_requests_the_currency_that_coingecko_knows(self, mock_get, currency, requested):
        """CoinGecko has no prices in stablecoins, so US dollars are used instead."""
        mock_get.return_value.json.return_value = {"bitcoin": {requested: 51234.56}}

        assert get_coingecko_price("BTC", currency) == 51234.56

        assert mock_get.call_args.kwargs["params"] == {
            "ids": "bitcoin", "vs_currencies": requested
        }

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
