"""Tests for core/exchange_setup.py — exchange initialization logic."""

from unittest.mock import MagicMock, call, patch

import pytest

from crypto_dca.core.exchange_setup import EXCHANGE_INSTANCES, initialize_exchange


class TestInitializeExchange:
    """Tests for the initialize_exchange() function."""

    @pytest.mark.parametrize("missing", ["API_KEY", "SECRET"])
    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_incomplete_credentials_return_no_exchange(
        self, mock_ccxt, mock_env_vars, monkeypatch, missing
    ):
        """Both the API key and the secret are required."""
        monkeypatch.delenv(f"BINANCE_{missing}")

        exchange, messages = initialize_exchange("binance", use_sandbox=False)

        assert exchange is None
        assert "Missing Production credentials for Binance" in messages[0]
        mock_ccxt.binance.assert_not_called()

    @pytest.mark.parametrize(
        ("use_sandbox", "api_key", "secret", "message"),
        [
            (
                True, "fake-testnet-api-key", "fake-testnet-secret",
                "[*] Binance initialized in Testnet mode.",
            ),
            (
                False, "fake-api-key", "fake-secret",
                "[!] Binance initialized in Production mode.",
            ),
        ],
    )
    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_mode_selects_the_credentials(
        self, mock_ccxt, mock_env_vars, use_sandbox, api_key, secret, message
    ):
        """Each mode uses its own keys, and only sandbox plans enable sandbox mode."""
        exchange, messages = initialize_exchange("binance", use_sandbox=use_sandbox)

        assert exchange is mock_ccxt.binance.return_value
        mock_ccxt.binance.assert_called_once_with(
            {"apiKey": api_key, "secret": secret, "enableRateLimit": True}
        )
        assert exchange.set_sandbox_mode.call_args_list == ([call(True)] if use_sandbox else [])
        assert messages == [message]

    def test_unsupported_exchange_is_refused_despite_credentials(self, monkeypatch):
        monkeypatch.setenv("BINANSE_API_KEY", "fake-key")
        monkeypatch.setenv("BINANSE_SECRET", "fake-secret")

        assert initialize_exchange("binanse", use_sandbox=False) == (
            None, ["[-] Error: 'Binanse' is not a supported exchange in CCXT."]
        )

    @patch("crypto_dca.core.exchange_setup.ccxt")
    @patch("crypto_dca.core.exchange_setup.os.getenv")
    def test_cache_stores_distinct_instances_for_different_keys(self, mock_getenv, mock_ccxt):
        """Should cache different instances if the API keys are different."""
        mock_ccxt.exchanges = ["binance"]
        # Create two distinct mock instances so we can tell them apart.
        # MagicMock() normally returns the same .return_value for every call,
        # so we use side_effect to return a fresh object each time.
        instance_a = MagicMock(name="exchange-A")
        instance_b = MagicMock(name="exchange-B")
        mock_exchange_class = MagicMock(side_effect=[instance_a, instance_b])
        mock_ccxt.binance = mock_exchange_class

        # First call: Key A — should create instance_a
        mock_getenv.side_effect = lambda k: "key-A" if "API_KEY" in k else "sec-A"
        result1 = initialize_exchange("binance", use_sandbox=False)

        # Second call: Key B — different key, should create instance_b
        mock_getenv.side_effect = lambda k: "key-B" if "API_KEY" in k else "sec-B"
        result2 = initialize_exchange("binance", use_sandbox=False)

        # Both should have caused instantiation because the keys differed
        assert mock_exchange_class.call_count == 2
        assert result1[0] is not result2[0]

        # Third call: Key A again — should hit the cache and return instance_a
        mock_getenv.side_effect = lambda k: "key-A" if "API_KEY" in k else "sec-A"
        result3 = initialize_exchange("binance", use_sandbox=False)

        # Still 2 constructor calls because result3 was served from cache
        assert mock_exchange_class.call_count == 2
        assert result1[0] is result3[0]

    @patch("crypto_dca.core.exchange_setup.ccxt")
    @patch("crypto_dca.core.exchange_setup.os.getenv")
    def test_sandbox_never_uses_production_credentials(self, mock_getenv, mock_ccxt):
        """Missing testnet credentials return no exchange, even when production ones exist."""
        mock_getenv.side_effect = {
            "KRAKEN_API_KEY": "prod-key",
            "KRAKEN_SECRET": "prod-secret",
        }.get

        exchange, messages = initialize_exchange("kraken", use_sandbox=True)

        assert exchange is None
        assert any("Missing Testnet credentials for Kraken" in msg for msg in messages)
        mock_ccxt.kraken.assert_not_called()

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_sandbox_and_production_clients_are_cached_separately(self, mock_ccxt, monkeypatch):
        """The same key in both modes never returns a live client for a sandbox plan."""
        for key in ("API_KEY", "SECRET"):
            monkeypatch.setenv(f"BINANCE_{key}", "same")
            monkeypatch.setenv(f"BINANCE_TESTNET_{key}", "same")
        live, testnet = MagicMock(), MagicMock()
        mock_ccxt.binance.side_effect = [live, testnet]

        assert initialize_exchange("binance", use_sandbox=False)[0] is live
        assert initialize_exchange("binance", use_sandbox=True)[0] is testnet

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_sandbox_failure_returns_and_caches_nothing(self, mock_ccxt, mock_env_vars):
        """An exchange that cannot enter sandbox mode is never returned, not even on a retry."""
        mock_ccxt.binance.return_value.set_sandbox_mode.side_effect = RuntimeError("no testnet")

        for _ in range(2):
            exchange, messages = initialize_exchange("binance", use_sandbox=True)

            assert exchange is None
            assert any("Error" in msg and "no testnet" in msg for msg in messages)
            assert not EXCHANGE_INSTANCES
