"""Tests for the balance read of the funding check, with real CCXT clients and mocked replies."""

import json
from unittest.mock import MagicMock, patch

import ccxt
import pytest
import requests

from crypto_dca.cli import main
from crypto_dca.core.execution import ValidatedConfig, check_balances_and_confirm, execute_trades

MARKET = {
    "id": "BTC-EUR", "symbol": "BTC/EUR", "base": "BTC", "quote": "EUR", "baseId": "BTC",
    "quoteId": "EUR", "type": "spot", "spot": True, "active": True,
    "precision": {"amount": 1e-8, "price": 0.01}, "limits": {}, "info": {},
}
HTML = "<html>private-page</html>"


def _account(value: object, account_type: str = "ACCOUNT_TYPE_FIAT") -> dict[str, object]:
    return {
        "uuid": "private-id", "type": account_type, "currency": "EUR",
        "available_balance": {"value": value, "currency": "EUR"},
        "hold": {"value": "1", "currency": "EUR"},
    }


def _page(*accounts: dict[str, object], cursor: str = "", has_next: bool | None = None) -> str:
    """Return a page of Coinbase accounts. Only pages with a cursor are followed by another one."""
    return json.dumps({
        "accounts": accounts, "cursor": cursor,
        "has_next": bool(cursor) if has_next is None else has_next,
    })


@pytest.fixture
def funding(monkeypatch, tmp_path):
    """Return a strategy with one trade, whose exchange sends the replies, and the sent URLs."""

    def _funding(exchange_id: str, replies: list[str | Exception], status: int = 200):
        client = getattr(ccxt, exchange_id)(
            {"apiKey": "key", "secret": "c2VjcmV0", "enableRateLimit": False}
        )
        client.set_markets([MARKET])
        remaining = iter(replies)
        urls: list[str] = []

        def request(_method, url, **_kwargs):
            urls.append(url)
            reply = next(remaining)
            if isinstance(reply, Exception):
                raise reply
            response = requests.Response()
            response.status_code = status
            response.reason = "Reason"
            response._content = reply.encode()
            is_json = reply.startswith("{")
            response.headers["Content-Type"] = "application/json" if is_json else "text/html"
            return response

        # Every request goes through this mock, so nothing reaches the network.
        monkeypatch.setattr(client, "session", MagicMock(request=request))
        monkeypatch.setattr(client, "fetch_trading_fee", lambda _symbol: {"taker": 0.0})
        monkeypatch.setattr(
            "crypto_dca.core.execution.initialize_exchange", lambda *_a, **_k: (client, [])
        )
        strategy = tmp_path / "plan.yaml"
        strategy.write_text(
            "config:\n  use_sandbox: false\ntrades:\n"
            + f"  - {{exchange: {exchange_id}, symbol: BTC/EUR, type: limit, side: buy,"
            + " amount: 1, price: 4}\n"
        )
        return str(strategy), urls

    return _funding


@pytest.mark.parametrize(
    ("exchange_id", "replies", "result"),
    [
        pytest.param(
            "coinbase",
            [
                _page(cursor="page-2"),
                _page(_account("3"), cursor="page-3"),
                # Money in a vault cannot be spent on an order.
                _page(_account("2.5"), _account("100", "ACCOUNT_TYPE_VAULT")),
            ],
            "Available: 5.5000 | ✅  OK",
            id="coinbase-later-pages",
        ),
        pytest.param(
            "coinbase",
            [_page(cursor=f"page-{number}") for number in range(2, 11)] + [_page(_account("5"))],
            "Available: 5.0000 | ✅  OK",
            id="coinbase-10-pages",
        ),
        pytest.param(
            "coinbase", [_page()], "Available: 0.0000 | ❌ INSUFFICIENT", id="coinbase-no-account"
        ),
        pytest.param(
            "kraken",
            ['{"error":[],"result":{"EUR":{"balance":"7","hold_trade":"2"}}}'],
            "Available: 5.0000 | ✅  OK",
            id="kraken",
        ),
        pytest.param(
            "binance",
            ['{"balances":[{"asset":"EUR","free":"5","locked":"2"}]}'],
            "Available: 5.0000 | ✅  OK",
            id="binance",
        ),
    ],
)
def test_free_balance_is_read_completely(funding, caplog, exchange_id, replies, result):
    strategy, urls = funding(exchange_id, replies)

    with caplog.at_level("INFO"):
        config = check_balances_and_confirm(strategy, interactive=False)

    assert f"EUR: Needed ~4.0000 | {result}" in caplog.text
    assert isinstance(config, ValidatedConfig)
    assert len(config.trades) == 1
    assert len(urls) == len(replies)


BLANK = "The balance reply is blank (HTTP 200)."
NOT_JSON = "The balance reply is not a JSON object or list (HTTP 200)."
INCOMPLETE = "The balance is incomplete, because the exchange has more pages."
FIRST = _page(_account("5"), cursor="page-2")


@pytest.mark.parametrize("path", ["main", "api"])
@pytest.mark.parametrize(
    ("exchange_id", "replies", "error"),
    [
        *(
            pytest.param(exchange_id, [body], error, id=f"{exchange_id}-{name}")
            for exchange_id in ("coinbase", "kraken", "binance")
            for name, body, error in (
                ("blank", "", BLANK),
                ("html", HTML, NOT_JSON),
                ("cut-off", '{"accounts": [', NOT_JSON),
            )
        ),
        pytest.param("coinbase", [FIRST, ""], BLANK, id="later-page-blank"),
        pytest.param("coinbase", [FIRST, HTML], NOT_JSON, id="later-page-html"),
        pytest.param(
            "coinbase", [FIRST, requests.exceptions.ConnectionError()], "NetworkError: ",
            id="later-page-failed",
        ),
        pytest.param("coinbase", [FIRST, FIRST], INCOMPLETE, id="repeated-cursor"),
        pytest.param("coinbase", [_page(_account("5"), has_next=True)], INCOMPLETE, id="no-cursor"),
        pytest.param(
            # The 11th reply is received, but refused.
            "coinbase", [_page(cursor=f"page-{number % 2}") for number in range(11)],
            "The balance has more than 10 pages.", id="endless",
        ),
        pytest.param(
            "coinbase", [_page(_account(None))], "The free EUR balance is not a valid number.",
            id="no-value",
        ),
        pytest.param(
            "kraken", ['{"error":[],"result":{"EUR":{"balance":"1e999","hold_trade":"0"}}}'],
            "The free EUR balance is not a valid number.", id="infinite",
        ),
    ],
)
def test_unclear_balance_skips_the_trades(
    funding, tmp_path, monkeypatch, caplog, path, exchange_id, replies, error
):
    """The balance is not reported as missing funds, and the warning is visible with --quiet."""
    strategy, urls = funding(exchange_id, replies)

    with caplog.at_level("INFO"):
        if path == "main":
            monkeypatch.setattr(
                "sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)]
            )
            with patch("builtins.input", return_value="1"):
                main()
        else:
            config = check_balances_and_confirm(strategy, interactive=False)
            assert isinstance(config, ValidatedConfig)
            assert config.trades == []
            execute_trades(validated_config=config)

    name = exchange_id.capitalize()
    [warning] = [
        r.getMessage() for r in caplog.records
        if r.levelname == "WARNING" and "Failed to fetch balance" in r.getMessage()
    ]
    assert f"SKIPPED: All trades on {name}. Failed to fetch balance for {name}: {error}" in warning
    assert "INSUFFICIENT" not in caplog.text
    assert "private-" not in caplog.text
    # No request follows the balance read, so no order was sent.
    assert len(urls) == len(replies)


def test_error_page_keeps_the_error_of_ccxt_and_is_shortened(funding, caplog):
    strategy, _ = funding("coinbase", [HTML * 100], status=503)

    config = check_balances_and_confirm(strategy, interactive=False)

    assert isinstance(config, ValidatedConfig)
    assert config.trades == []
    [warning] = [message for message in caplog.messages if "Failed to fetch balance" in message]
    assert "Failed to fetch balance for Coinbase: ExchangeNotAvailable: " in warning
    assert len(warning) < 400


def test_other_requests_are_not_limited_after_the_balance_read(funding):
    """The client is reused, so the checks must not stay active."""
    strategy, urls = funding("coinbase", [_page(_account("5"))] * 11)

    for _ in range(11):
        config = check_balances_and_confirm(strategy, interactive=False)
        assert isinstance(config, ValidatedConfig)
        assert len(config.trades) == 1

    assert len(urls) == 11
