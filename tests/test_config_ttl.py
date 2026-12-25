"""Tests for the cache lifetimes that config.py reads from the environment."""

from importlib import reload

import pytest

from crypto_dca import config


@pytest.fixture(autouse=True)
def restore_config():
    """Read the settings again after monkeypatch has restored the environment."""
    yield
    reload(config)


def test_each_lifetime_has_its_own_variable(monkeypatch):
    monkeypatch.setenv("TICKER_CACHE_TTL", "120")
    monkeypatch.setenv("ORDERBOOK_CACHE_TTL", "30")
    monkeypatch.setenv("EXCHANGE_INSTANCE_TTL", "7200")

    reload(config)

    assert config.TICKER_CACHE_TTL == 120
    assert config.ORDERBOOK_CACHE_TTL == 30
    assert config.EXCHANGE_INSTANCE_TTL == 7200


@pytest.mark.parametrize(
    ("value", "price_ttl", "instance_ttl"),
    [
        (None, 60, 3600),
        ("", 60, 3600),
        ("abc", 60, 3600),
        ("0", 0, 0),
        ("-10", 0, 0),
    ],
)
def test_unusable_lifetimes_fall_back(monkeypatch, value, price_ttl, instance_ttl):
    """Missing and invalid values use the default, and negative values disable the cache."""
    for name in ("TICKER_CACHE_TTL", "ORDERBOOK_CACHE_TTL", "EXCHANGE_INSTANCE_TTL"):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    reload(config)

    assert config.TICKER_CACHE_TTL == price_ttl
    assert config.ORDERBOOK_CACHE_TTL == price_ttl
    assert config.EXCHANGE_INSTANCE_TTL == instance_ttl
