"""Shared pytest fixtures for crypto-dca tests."""

import os

# Set before crypto_dca is imported, so that tests never read a real .env file.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

import pytest
import tempfile
from unittest.mock import MagicMock, patch
from crypto_dca.core.exchange_setup import EXCHANGE_INSTANCES
from crypto_dca.core.pricing_engine import TICKER_CACHE, ORDERBOOK_CACHE, PRICE_CACHE

# More workers were slower, because each one has to import CCXT.
LOCAL_WORKERS = 4


@pytest.hookimpl(tryfirst=True)  # before pytest-xdist reads the option
def pytest_cmdline_main(config):
    """Run the whole suite in parallel, unless on CI or without pytest-xdist.

    Files or tests given as arguments run serially, because starting the workers would take longer.
    """
    if (
        config.pluginmanager.hasplugin("xdist")
        and not hasattr(config, "workerinput")
        and not os.environ.get("CI")
        and config.args_source is pytest.Config.ArgsSource.TESTPATHS
        and config.option.numprocesses is None
        and not config.option.usepdb
        and not config.option.trace
    ):
        config.option.numprocesses = LOCAL_WORKERS


@pytest.fixture
def mock_exchange():
    """Creates a fully mocked ccxt exchange object with all methods the package uses."""
    exchange = MagicMock()
    exchange.id = "binance"

    # Default ticker response
    exchange.fetch_ticker.return_value = {
        "last": 50000.0,
        "bid": 49990.0,
        "ask": 50010.0,
    }

    # Default order book response
    exchange.fetch_order_book.return_value = {
        "bids": [[49990.0, 1.0], [49980.0, 2.0]],
        "asks": [[50010.0, 1.0], [50020.0, 2.0]],
    }

    # Default balance response
    exchange.fetch_balance.return_value = {
        "free": {"USDC": 10000.0, "BTC": 1.0, "ETH": 10.0},
        "used": {"USDC": 0.0, "BTC": 0.0, "ETH": 0.0},
        "total": {"USDC": 10000.0, "BTC": 1.0, "ETH": 10.0},
    }

    # Precision formatting — just return the number as-is (stringified)
    exchange.amount_to_precision.side_effect = lambda symbol, amount: str(amount)
    exchange.price_to_precision.side_effect = lambda symbol, price: str(price)

    # Markets dict for alternate pair lookups
    exchange.markets = {
        "BTC/USDC": {"symbol": "BTC/USDC"},
        "ETH/USDC": {"symbol": "ETH/USDC"},
        "BTC/EUR": {"symbol": "BTC/EUR"},
    }

    # Default order response
    exchange.create_order.return_value = {"id": "test-order-123"}

    return exchange


@pytest.fixture
def sample_yaml_new_format(tmp_path):
    """Creates a temporary YAML file in the new dict format with config + trades."""
    yaml_content = """config:
  use_sandbox: true

trades:
  - exchange: binance
    symbol: BTC/USDC
    type: limit
    side: buy
    amount: "100 EUR"
    price: mid_price
    max_price_deviation: 0.03
    params:
      postOnly: true

  - exchange: binance
    symbol: ETH/USDC
    type: limit
    side: buy
    amount: 1.5
    price: best_bid
    max_price_deviation: 0.05
    params:
      postOnly: true
"""
    yaml_file = tmp_path / "test-trades.yaml"
    yaml_file.write_text(yaml_content)
    return str(yaml_file)


@pytest.fixture
def mock_env_vars():
    """Patches environment variables with fake API credentials."""
    env = {
        "BINANCE_API_KEY": "fake-api-key",
        "BINANCE_SECRET": "fake-secret",
        "BINANCE_TESTNET_API_KEY": "fake-testnet-api-key",
        "BINANCE_TESTNET_SECRET": "fake-testnet-secret",
        "COINGECKO_API_KEY": "fake-cg-key",
    }
    with patch.dict(os.environ, env, clear=False):
        yield env

@pytest.fixture(autouse=True)
def clear_caches():
    """Clears all cache instances before each test to prevent test pollution."""
    EXCHANGE_INSTANCES.clear()
    TICKER_CACHE.clear()
    ORDERBOOK_CACHE.clear()
    PRICE_CACHE.clear()
