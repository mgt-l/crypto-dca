import pytest
from importlib import reload
from crypto_dca import config

def test_ttl_defaults(monkeypatch):
    """Should use defaults when environment variables are missing."""
    monkeypatch.delenv("TICKER_CACHE_TTL", raising=False)
    monkeypatch.delenv("ORDERBOOK_CACHE_TTL", raising=False)
    monkeypatch.delenv("EXCHANGE_INSTANCE_TTL", raising=False)
    
    reload(config)
    
    assert config.TICKER_CACHE_TTL == 60
    assert config.ORDERBOOK_CACHE_TTL == 60
    assert config.EXCHANGE_INSTANCE_TTL == 3600

def test_ttl_from_env(monkeypatch):
    """Should use values from environment variables when valid."""
    monkeypatch.setenv("TICKER_CACHE_TTL", "120")
    monkeypatch.setenv("ORDERBOOK_CACHE_TTL", "30")
    monkeypatch.setenv("EXCHANGE_INSTANCE_TTL", "7200")
    
    reload(config)
    
    assert config.TICKER_CACHE_TTL == 120
    assert config.ORDERBOOK_CACHE_TTL == 30
    assert config.EXCHANGE_INSTANCE_TTL == 7200

def test_ttl_invalid_values(monkeypatch):
    """Should fallback to defaults when environment variables are invalid."""
    # Empty string
    monkeypatch.setenv("TICKER_CACHE_TTL", "")
    # Non-numeric
    monkeypatch.setenv("ORDERBOOK_CACHE_TTL", "abc")
    # Missing (will use default)
    monkeypatch.delenv("EXCHANGE_INSTANCE_TTL", raising=False)
    
    reload(config)
    
    assert config.TICKER_CACHE_TTL == 60
    assert config.ORDERBOOK_CACHE_TTL == 60
    assert config.EXCHANGE_INSTANCE_TTL == 3600

def test_ttl_non_positive_values(monkeypatch):
    """Should handle non-positive values gracefully (clamp to 0 or fallback)."""
    # Negative value should be clamped to 0 by get_env_int
    monkeypatch.setenv("TICKER_CACHE_TTL", "-10")
    # Zero value should be accepted as 0
    monkeypatch.setenv("ORDERBOOK_CACHE_TTL", "0")
    
    reload(config)
    
    assert config.TICKER_CACHE_TTL == 0
    assert config.ORDERBOOK_CACHE_TTL == 0
