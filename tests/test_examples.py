"""Tests that the shipped example strategies work."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from crypto_dca.core.execution import check_balances_and_confirm
from crypto_dca.core.pricing_engine import HTTP_SESSION

EXAMPLES = sorted((Path(__file__).parents[1] / "examples").glob("*.yaml"))


def test_examples_exist():
    assert EXAMPLES


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda path: path.name)
def test_example_is_a_valid_sandbox_strategy(
    path, mock_exchange, mock_env_vars, monkeypatch
):
    """Every trade in an example passes the public pre-trade check in sandbox mode."""
    mock_exchange.has = {}
    mock_exchange.fetch_balance.return_value["free"]["USDT"] = 10000.0

    def get(_url, *, params, **_kwargs):
        response = MagicMock()
        response.json.return_value = {
            slug: {currency: 50000.0 for currency in params["vs_currencies"].split(",")}
            for slug in params["ids"].split(",")
        }
        return response

    monkeypatch.setattr(HTTP_SESSION, "get", get)
    with patch(
        "crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])
    ):
        validated = check_balances_and_confirm(str(path), interactive=False)

    assert validated is not None
    assert validated.use_sandbox is True
    assert validated.trades == yaml.safe_load(path.read_text())["trades"]
    mock_exchange.create_order.assert_not_called()
