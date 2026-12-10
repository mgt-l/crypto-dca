"""Tests for the optional config.coingecko_ids strategy mapping."""

from unittest.mock import MagicMock, patch

import pytest

from crypto_dca.config import COINGECKO_IDS
from crypto_dca.core.execution import check_balances_and_confirm, execute_trades
from crypto_dca.core.pricing_engine import HTTP_SESSION, PRICE_CACHE


def _strategy(coingecko_ids: str, coin: str = "AVAX") -> str:
    """Return a strategy that needs CoinGecko for both sizing and price protection."""
    return f"""config:
  use_sandbox: true
{coingecko_ids}
trades:
  - exchange: binance
    symbol: {coin}/USDC
    type: limit
    side: buy
    amount: "100 CHF"
    price: 50000
    max_price_deviation: 0.05
"""


AVAX_IDS = "  coingecko_ids:\n    avax: avalanche-2\n"


@pytest.fixture
def coingecko(mock_exchange, mock_env_vars, monkeypatch):
    """Mock the exchange and CoinGecko, returning the requested CoinGecko parameters."""
    mock_exchange.has = {}
    requests: list[tuple[str, set[str]]] = []

    def get(_url, *, params, **_kwargs):
        currencies = params["vs_currencies"].split(",")
        requests.append((params["ids"], set(currencies)))
        response = MagicMock()
        response.json.return_value = {
            slug: {currency: 50000.0 for currency in currencies}
            for slug in params["ids"].split(",")
        }
        return response

    monkeypatch.setattr(HTTP_SESSION, "get", get)
    with patch(
        "crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])
    ):
        yield requests


@pytest.mark.parametrize("from_file", [False, True])
def test_yaml_only_coin_reaches_order(coingecko, mock_exchange, tmp_path, from_file):
    """A coin known only from the YAML passes the pre-check, prefetch and execution."""
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(_strategy(AVAX_IDS))
    # One request per stage shows that the batched prefetch used the mapping too.
    one_batch = [("avalanche-2", {"usd", "chf"})]

    validated = check_balances_and_confirm(str(strategy), interactive=False)

    assert validated is not None
    assert [trade["symbol"] for trade in validated.trades] == ["AVAX/USDC"]
    assert coingecko == one_batch

    coingecko.clear()
    PRICE_CACHE.clear()
    if from_file:
        execute_trades(config_file=str(strategy))
    else:
        execute_trades(validated_config=validated)

    assert coingecko == one_batch
    mock_exchange.create_order.assert_called_once()
    assert mock_exchange.create_order.call_args.kwargs["amount"] == pytest.approx(0.002)


def test_yaml_entry_overrides_default_for_that_strategy_only(coingecko, tmp_path):
    """An override replaces the default slug without changing later strategies."""
    override = tmp_path / "override.yaml"
    override.write_text(_strategy("  coingecko_ids:\n    BTC: other-bitcoin\n", "BTC"))
    plain = tmp_path / "plain.yaml"
    plain.write_text(_strategy("", "BTC"))

    check_balances_and_confirm(str(override), interactive=False)
    check_balances_and_confirm(str(plain), interactive=False)

    assert [slug for slug, _ in coingecko] == ["other-bitcoin", "bitcoin"]
    assert COINGECKO_IDS["BTC"] == "bitcoin"


def test_reload_drops_removed_entries(coingecko, mock_exchange, tmp_path, caplog):
    """Reloading a strategy forgets CoinGecko IDs that were removed from the file."""
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(_strategy(AVAX_IDS))
    answers = iter(["r", "y"])

    def answer(_prompt):
        choice = next(answers)
        if choice == "r":
            assert "not found in CoinGecko mapping" not in caplog.text
            strategy.write_text(_strategy(""))
        return choice

    with patch("builtins.input", answer):
        validated = check_balances_and_confirm(str(strategy))

    assert validated is not None
    assert validated.trades == []
    assert "AVAX" not in validated.coingecko_ids
    assert "config.coingecko_ids" in caplog.text
