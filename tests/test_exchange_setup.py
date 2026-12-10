"""Tests for core/exchange_setup.py — exchange initialization logic."""

from unittest.mock import patch, MagicMock
from crypto_dca.core.exchange_setup import EXCHANGE_INSTANCES, initialize_exchange


class TestInitializeExchange:
    """Tests for the initialize_exchange() function."""

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_returns_exchange_with_valid_credentials(self, mock_ccxt, mock_env_vars):
        """Should return a configured exchange object when credentials are present."""
        mock_ccxt.exchanges = ["binance"]
        mock_exchange_class = MagicMock()
        mock_exchange_instance = MagicMock()
        mock_exchange_class.return_value = mock_exchange_instance
        mock_ccxt.binance = mock_exchange_class

        result = initialize_exchange("binance", use_sandbox=False)

        assert result[0] is mock_exchange_instance
        mock_exchange_class.assert_called_once()

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_returns_none_when_credentials_missing(self, mock_ccxt):
        """Should return None when API key or secret is not set."""
        mock_ccxt.exchanges = ["fakeexchange"]
        mock_exchange_class = MagicMock()
        mock_ccxt.fakeexchange = mock_exchange_class

        # No env vars set for 'fakeexchange'
        with patch.dict("os.environ", {}, clear=True):
            result = initialize_exchange("fakeexchange", use_sandbox=False)

        assert result[0] is None

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_sandbox_mode_enabled(self, mock_ccxt, mock_env_vars):
        """Should call set_sandbox_mode(True) when use_sandbox=True."""
        mock_ccxt.exchanges = ["binance"]
        mock_exchange_class = MagicMock()
        mock_exchange_instance = MagicMock()
        mock_exchange_class.return_value = mock_exchange_instance
        mock_ccxt.binance = mock_exchange_class

        result = initialize_exchange("binance", use_sandbox=True)

        mock_exchange_instance.set_sandbox_mode.assert_called_once_with(True)

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_sandbox_mode_not_enabled_in_production(self, mock_ccxt, mock_env_vars):
        """Should NOT call set_sandbox_mode when use_sandbox=False."""
        mock_ccxt.exchanges = ["binance"]
        mock_exchange_class = MagicMock()
        mock_exchange_instance = MagicMock()
        mock_exchange_class.return_value = mock_exchange_instance
        mock_ccxt.binance = mock_exchange_class

        result = initialize_exchange("binance", use_sandbox=False)

        mock_exchange_instance.set_sandbox_mode.assert_not_called()

    @patch("crypto_dca.core.exchange_setup.ccxt")
    @patch("crypto_dca.core.exchange_setup.os.getenv")
    def test_uses_testnet_prefix_in_sandbox_mode(self, mock_getenv, mock_ccxt):
        """Should look for BINANCE_TESTNET_API_KEY when use_sandbox=True."""
        mock_ccxt.exchanges = ["binance"]
        mock_exchange_class = MagicMock()
        mock_exchange_instance = MagicMock()
        mock_exchange_class.return_value = mock_exchange_instance
        mock_ccxt.binance = mock_exchange_class

        # Return credentials for the testnet prefix
        def getenv_side_effect(key, default=None):
            env = {
                "BINANCE_TESTNET_API_KEY": "test-key",
                "BINANCE_TESTNET_SECRET": "test-secret",
                "BINANCE_API_KEY": "prod-key",
                "BINANCE_SECRET": "prod-secret",
            }
            return env.get(key, default)

        mock_getenv.side_effect = getenv_side_effect

        result = initialize_exchange("binance", use_sandbox=True)

        assert result[0] is mock_exchange_instance
        mock_exchange_class.assert_called_once_with(
            {
                "apiKey": "test-key",
                "secret": "test-secret",
                "enableRateLimit": True,
            }
        )
        mock_exchange_instance.set_sandbox_mode.assert_called_once_with(True)
        # Verify it asked for TESTNET keys
        mock_getenv.assert_any_call("BINANCE_TESTNET_API_KEY")
        mock_getenv.assert_any_call("BINANCE_TESTNET_SECRET")

    @patch("crypto_dca.core.exchange_setup.ccxt")
    @patch("crypto_dca.core.exchange_setup.os.getenv")
    def test_uses_production_prefix_without_sandbox(self, mock_getenv, mock_ccxt):
        """Should look for BINANCE_API_KEY when use_sandbox=False."""
        mock_ccxt.exchanges = ["binance"]
        mock_exchange_class = MagicMock()
        mock_exchange_instance = MagicMock()
        mock_exchange_class.return_value = mock_exchange_instance
        mock_ccxt.binance = mock_exchange_class

        def getenv_side_effect(key, default=None):
            env = {
                "BINANCE_API_KEY": "prod-key",
                "BINANCE_SECRET": "prod-secret",
                "BINANCE_TESTNET_API_KEY": "test-key",
                "BINANCE_TESTNET_SECRET": "test-secret",
            }
            return env.get(key, default)

        mock_getenv.side_effect = getenv_side_effect

        result = initialize_exchange("binance", use_sandbox=False)

        assert result[0] is mock_exchange_instance
        mock_exchange_class.assert_called_once_with(
            {
                "apiKey": "prod-key",
                "secret": "prod-secret",
                "enableRateLimit": True,
            }
        )
        mock_exchange_instance.set_sandbox_mode.assert_not_called()
        mock_getenv.assert_any_call("BINANCE_API_KEY")
        mock_getenv.assert_any_call("BINANCE_SECRET")

    @patch("crypto_dca.core.exchange_setup.ccxt")
    def test_returns_none_for_invalid_exchange_id(self, mock_ccxt):
        """Should return None if the exchange ID is not in ccxt.exchanges."""
        # ccxt.exchanges is a list of supported exchange IDs
        mock_ccxt.exchanges = ["binance", "kraken"]

        result = initialize_exchange("invalid_exchange", use_sandbox=False)

        assert result[0] is None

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
