"""Tests that unclear replies never repeat an order, and that invalid values never place one."""

import json
from unittest.mock import MagicMock, patch

import ccxt
import pytest
import requests

from crypto_dca.cli import main
from crypto_dca.core.execution import ValidatedConfig, check_balances_and_confirm, execute_trades
from crypto_dca.core.pricing_engine import ORDERBOOK_CACHE

HTML = "<!DOCTYPE HTML><html><title>error page</title></html>"
KRAKEN_POST_ONLY = (200, '{"error":["EOrder:Post only order"]}')
KRAKEN_PLACED = (
    200,
    '{"error":[],"result":{"descr":{"order":"buy 0.01000000 BTCUSDC @ limit 49990.0"},'
    + '"txid":["ORDER-1"]}}',
)
BINANCE_POST_ONLY = (400, '{"code":-2010,"msg":"Order would immediately match and take."}')
BINANCE_PLACED = (200, '{"symbol":"BTCUSDC","orderId":1,"status":"NEW"}')
BYBIT_POST_ONLY = (
    200, '{"retCode":170218,"retMsg":"The LIMIT-MAKER order is rejected due to invalid price."}'
)
BYBIT_PLACED = (200, '{"retCode":0,"retMsg":"OK","result":{"orderId":"ORDER-1"}}')
COINBASE_PLACED = (200, '{"success":true,"success_response":{"order_id":"ORDER-1"}}')


def _coinbase_rejection(reason: str) -> tuple[int, str]:
    """Coinbase repeats the order in its reply, including the post_only key."""
    return 200, json.dumps({
        "success": False,
        "error_response": {"error": reason, "message": "", "preview_failure_reason": reason},
        "order_configuration": {"limit_limit_gtc": {"limit_price": "50000", "post_only": True}},
    })


COINBASE_POST_ONLY = _coinbase_rejection("INVALID_LIMIT_PRICE_POST_ONLY")
POST_ONLY = {
    "kraken": KRAKEN_POST_ONLY,
    "binance": BINANCE_POST_ONLY,
    "bybit": BYBIT_POST_ONLY,
    "coinbase": COINBASE_POST_ONLY,
}
UNCERTAIN = "may or may not have been placed. Check the exchange before running again."


MARKET = {
    "id": "BTCUSDC", "symbol": "BTC/USDC", "base": "BTC", "quote": "USDC",
    "baseId": "BTC", "quoteId": "USDC", "type": "spot", "spot": True, "margin": False,
    "swap": False, "future": False, "option": False, "contract": False, "active": True,
    "darkpool": False,
    "precision": {"amount": 1e-8, "price": 0.1},
    "limits": {"amount": {}, "price": {}, "cost": {}},
    "info": {"orderTypes": ["LIMIT", "LIMIT_MAKER", "MARKET"]},
}


def _reply(status: int, body: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.reason = "Reason"
    response._content = body.encode()
    is_json = body.startswith("{")
    response.headers["Content-Type"] = "application/json" if is_json else "text/html"
    return response


@pytest.fixture
def send(monkeypatch):
    """Run one post-only trade through a real CCXT client, and return the number of orders sent."""

    def _send(
        exchange_id: str, replies: list[tuple[int, str] | Exception], price: object, **params: object
    ) -> int:
        client = getattr(ccxt, exchange_id)(
            {"apiKey": "key", "secret": "c2VjcmV0", "enableRateLimit": False}
        )
        # Bybit otherwise looks up the account type first.
        client.options.update(enableUnifiedMargin=False, enableUnifiedAccount=True)
        # Older CCXT versions count decimal places for Binance.
        client.precisionMode = ccxt.TICK_SIZE
        client.set_markets([MARKET])
        remaining = iter(replies)
        orders = 0

        def request(method, url, **_kwargs):
            nonlocal orders
            if method == "GET" or "/public/" in url:
                bids, asks = [["49990", "1", 1]], [["50010", "1", 1]]
                book = {"bids": bids, "asks": asks}
                kraken_book = {"error": [], "result": {"BTCUSDC": book}}
                bybit_book = {"retCode": 0, "result": {"b": bids, "a": asks, "ts": 1, "u": 1}}
                coinbase_book = {"pricebook": {
                    "bids": [{"price": "49990", "size": "1"}],
                    "asks": [{"price": "50010", "size": "1"}],
                    "time": "2026-01-01T00:00:00Z",
                }}
                books = {
                    "kraken": kraken_book, "binance": book, "bybit": bybit_book,
                    "coinbase": coinbase_book, "mexc": book,
                }
                return _reply(200, json.dumps(books[exchange_id]))
            assert url.split("?")[0].endswith(
                ("/private/AddOrder", "/api/v3/order", "/v5/order/create", "/brokerage/orders")
            )
            orders += 1
            reply = next(remaining)
            if isinstance(reply, Exception):
                raise reply
            return _reply(*reply)

        # Every request goes through this mock, so nothing reaches the network.
        monkeypatch.setattr(client, "session", MagicMock(request=request))
        trade = {
            "exchange": exchange_id, "symbol": "BTC/USDC", "type": "limit", "side": "buy",
            "amount": 0.01, "price": price, "params": {"postOnly": True, **params},
        }
        with (
            patch("crypto_dca.core.execution.initialize_exchange", return_value=(client, [])),
        ):
            execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))
        return orders

    return _send


@pytest.fixture
def market_client(monkeypatch):
    """Return a real CCXT client with a fixed ticker, and the orders that it tries to send."""

    def _client(exchange_id: str, ticker: dict[str, object]):
        client = getattr(ccxt, exchange_id)(
            {"apiKey": "key", "secret": "c2VjcmV0", "enableRateLimit": False}
        )
        client.options.update(enableUnifiedMargin=False, enableUnifiedAccount=False)
        client.precisionMode = ccxt.TICK_SIZE
        client.set_markets([MARKET])
        sent: list[str] = []

        def request(_method, url, data=None, **_kwargs):
            sent.append(f"{url} {data.decode() if isinstance(data, bytes) else data}")
            raise requests.exceptions.ConnectionError("stopped by the test")

        monkeypatch.setattr(client, "session", MagicMock(request=request))
        monkeypatch.setattr(client, "fetch_ticker", lambda _symbol: ticker)
        return client, sent

    return _client


UNCLEAR_REPLIES = [
    pytest.param("kraken", (524, HTML), id="kraken-524"),
    pytest.param("kraken", (200, '{"error":["EGeneral:Internal error:5"]}'), id="kraken-internal"),
    pytest.param(
        "kraken", requests.exceptions.ContentDecodingError("gzip"), id="kraken-undecodable"
    ),
    pytest.param("bybit", (200, '{"retCode":10000,"retMsg":"Server Timeout"}'), id="bybit-timeout"),
]


@pytest.mark.parametrize("price", ["mid_price", 50000])
@pytest.mark.parametrize(
    ("exchange_id", "reply"),
    [
        *UNCLEAR_REPLIES,
        # The error contains the request URL with type=LIMIT_MAKER.
        pytest.param("mexc", (524, HTML), id="mexc-524"),
        pytest.param("mexc", (422, HTML), id="mexc-422"),
        # These replies mention post-only, but do not refuse the order for it.
        pytest.param(
            "kraken", (200, '{"error":["EService:Market in post_only mode"]}'), id="kraken-mode"
        ),
        pytest.param(
            "coinbase", _coinbase_rejection("INVALID_PRICE_PRECISION"), id="coinbase-precision"
        ),
        pytest.param(
            "bybit",
            (200, '{"retCode":10000,"retMsg":"Server Timeout",'
                  + '"result":{"type":"LIMIT_MAKER","timeInForce":"PostOnly"}}'),
            id="bybit-repeated-order",
        ),
        pytest.param(
            "kraken", (200, '{"error":["EOrder:Order minimum not met"]}'), id="kraken-minimum"
        ),
    ],
)
def test_only_post_only_rejections_are_retried(send, caplog, exchange_id, reply, price):
    with caplog.at_level("WARNING"):
        assert send(exchange_id, [reply], price) == 1

    assert UNCERTAIN in caplog.text
    assert "Details: " in caplog.text
    assert "SKIPPED" not in caplog.text
    assert "rejected. Initiating" not in caplog.text


@pytest.mark.parametrize(("exchange_id", "reply"), UNCLEAR_REPLIES)
def test_unclear_reply_to_the_retry_is_uncertain(send, caplog, exchange_id, reply):
    with caplog.at_level("WARNING"):
        assert send(exchange_id, [POST_ONLY[exchange_id], reply], "mid_price") == 2

    assert UNCERTAIN in caplog.text


@pytest.mark.parametrize(
    ("exchange_id", "placed", "order_id"),
    [
        ("kraken", KRAKEN_PLACED, "ORDER-1"),
        ("binance", BINANCE_PLACED, "1"),
        ("bybit", BYBIT_PLACED, "ORDER-1"),
        ("coinbase", COINBASE_PLACED, "ORDER-1"),
    ],
)
def test_clear_post_only_rejection_is_retried_once(send, caplog, exchange_id, placed, order_id):
    rejection = POST_ONLY[exchange_id]
    with caplog.at_level("INFO"):
        assert send(exchange_id, [rejection, placed], "mid_price") == 2
        assert f"[+] Success on fallback! Order ID: {order_id}" in caplog.messages
        warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert "[-] Mid-price order rejected. Initiating fallback..." in warnings
        assert UNCERTAIN not in caplog.text
        caplog.clear()
        assert send(exchange_id, [rejection, rejection], "mid_price") == 2

    assert UNCERTAIN in caplog.text
    assert "Success" not in caplog.text


@pytest.mark.parametrize(("price", "post_only"), [(50000, True), ("mid_price", False)])
def test_only_post_only_mid_price_orders_are_retried(send, price, post_only):
    """A fixed price is never replaced by a price that the user did not choose."""
    assert send("kraken", [KRAKEN_POST_ONLY], price, postOnly=post_only) == 1


@pytest.mark.parametrize("body", ["", HTML, "{}"], ids=["blank", "html", "empty-json"])
def test_reply_without_an_order_id_is_not_a_success(send, caplog, body):
    """The warning is visible with --quiet."""
    with caplog.at_level("INFO"):
        assert send("kraken", [(200, body)], "mid_price") == 1

    warnings = [r.message for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
    assert any(UNCERTAIN in message for message in warnings)
    assert "Success" not in caplog.text
    assert "SKIPPED" not in caplog.text


@pytest.mark.parametrize("param", ["maxRetriesOnFailure", "defaultMaxRetriesOnFailure"])
@pytest.mark.parametrize("exchange_id", ["kraken", "binance", "bybit", "coinbase"])
def test_ccxt_retries_are_refused(send, caplog, exchange_id, param):
    """With this param, CCXT itself would send the order again after a timeout."""
    timeouts = [requests.exceptions.ReadTimeout("no reply")] * 3

    with caplog.at_level("WARNING"):
        assert send(exchange_id, timeouts, 50000, **{param: 2}) == 0

    assert "SKIPPED: BTC/USDC" in caplog.text
    assert param in caplog.text


@pytest.mark.parametrize(
    ("path", "failing"),
    [
        ("cli", "fetch_ticker"),  # execution does not need the ticker for this trade
        *(
            (path, failing)
            for path in ("cli", "execute_trades")
            for failing in ("load_markets", "create_order", "retry")
        ),
    ],
)
def test_signed_urls_are_not_logged(
    mock_exchange, tmp_path, monkeypatch, caplog, path, failing
):
    """CCXT errors can contain the request signature and the API key ID."""
    error = ccxt.ExchangeError("mexc POST https://api.test/order?apiKey=ID&signature=SIG 401")
    if failing == "retry":
        mock_exchange.create_order.side_effect = [ccxt.InvalidOrder("post only"), error]
    else:
        getattr(mock_exchange, failing).side_effect = error
    (tmp_path / "plan.yaml").write_text(
        "trades:\n  - {exchange: binance, symbol: BTC/USDC, type: limit, side: buy, "
        + "amount: 0.01, price: mid_price, params: {postOnly: true}}\n"
    )
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("INFO"),
    ):
        if path == "cli":
            main()
        else:
            execute_trades(config_file=str(tmp_path / "plan.yaml"))

    assert "signature" not in caplog.text
    assert "apiKey" not in caplog.text
    assert "https://api.test/order" in caplog.text


def test_long_reply_is_shortened(send, caplog):
    with caplog.at_level("WARNING"):
        send("kraken", [(422, HTML + "x" * 5000)], 50000)

    details = [r.message for r in caplog.records if "Details:" in r.message]
    assert len(details) == 1
    assert "422" in details[0]
    assert len(details[0]) < 400


def test_failed_retry_price_is_not_an_unknown_order(mock_exchange, caplog):
    """The first order was rejected and no second one was sent, so nothing is uncertain."""
    mock_exchange.create_order.side_effect = ccxt.OrderImmediatelyFillable(
        "Order would match and take immediately"  # Gate, recognized only by its type
    )
    trade = {
        "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": 0.01, "price": "mid_price", "params": {"postOnly": True},
    }
    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch(
            "crypto_dca.core.execution.calculate_dynamic_price",
            side_effect=[50000.0, ccxt.RequestTimeout("order book")],
        ),
        caplog.at_level("WARNING"),
    ):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    mock_exchange.create_order.assert_called_once()
    assert "Details: OrderImmediatelyFillable: Order would match and take" in caplog.text
    assert "SKIPPED: Could not get the best_bid price to retry BTC/USDC" in caplog.text
    assert "Check the exchange" not in caplog.text


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("is_available", [True, False])
def test_retry_uses_a_new_order_book(mock_exchange, caplog, side, is_available):
    """The rejected price came from the cached order book, so the retry must not use it again."""
    old = {"bids": [[49990.0, 1]], "asks": [[50010.0, 1]]}
    new = {"bids": [[48990.0, 1]], "asks": [[51010.0, 1]]}
    mock_exchange.fetch_order_book.side_effect = [
        old, new if is_available else ccxt.RequestTimeout("order book")
    ]
    mock_exchange.create_order.side_effect = [ccxt.InvalidOrder("post only"), {"id": "ORDER-1"}]
    trade = {
        "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": side,
        "amount": 0.01, "price": "mid_price", "params": {"postOnly": True},
    }
    trade_sent = {key: value for key, value in trade.items() if key != "exchange"}
    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        caplog.at_level("WARNING"),
    ):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    retry_price = 48990.0 if side == "buy" else 51010.0
    # Only the price of the retry is different.
    assert [call.kwargs for call in mock_exchange.create_order.call_args_list] == [
        {**trade_sent, "price": price}
        for price in ([50000.0, retry_price] if is_available else [50000.0])
    ]
    assert mock_exchange.fetch_order_book.call_count == 2
    assert ("SKIPPED: Could not get the" in caplog.text) is not is_available
    # Later trades do not use the old order book either.
    assert list(ORDERBOOK_CACHE.values()) == ([new] if is_available else [])


KRAKEN_CHECK_PASSED = '{"error":[],"result":{"descr":{"order":"buy 0.01 BTCUSDC @ limit 50000.0"}}}'


@pytest.mark.parametrize(
    ("body", "passed"),
    [
        pytest.param(KRAKEN_CHECK_PASSED, True, id="passed"),
        pytest.param("", False, id="blank"),
        pytest.param("{}", False, id="empty-json"),
        pytest.param(HTML, False, id="html"),
        pytest.param('{"error":[],"result":{"descr":null}}', False, id="no-description"),
        pytest.param(
            '{"error":[],"result":{"descr":{"order":" "}}}', False, id="blank-description"
        ),
    ],
)
def test_order_check_passes_only_if_kraken_describes_the_order(send, caplog, body, passed):
    """The warning is visible with --quiet, and the check is not repeated."""
    with caplog.at_level("INFO"):
        assert send("kraken", [(200, body)], "mid_price", validate=True) == 1

    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    unconfirmed = "Kraken did not confirm the order check for BUY BTC/USDC. No order was placed."
    assert any(unconfirmed in message for message in warnings) is not passed
    assert ("Order check passed. No order was placed." in caplog.text) is passed
    assert UNCERTAIN not in caplog.text


MISSING = "missing"
INVALID_VALUES = [
    *(
        ("amount", value)
        for value in (
            "yes", "0", "-1", ".nan", ".inf", "'nan'", "'-1 USDC'", "'inf USDC'", "[1]", "",
            "1" + "0" * 400,
        )
    ),
    *(
        ("price", value)
        for value in (
            "yes", "0", "-1", ".nan", ".inf", "[1]", "1" + "0" * 400,
            "mid_prise", "", "' '", "'0'", "'nan'", "50000 USDC", MISSING,
        )
    ),
    *(("max_price_deviation", value) for value in ("", "yes", "-0.01", ".nan", ".inf", "3%")),
    *(("params", value) for value in ("[]", "false", "postOnly")),
    # Misspelled safety settings, which would otherwise be off.
    ("max_price_deviaton", "0.03"),
    ("parms", "{postOnly: true}"),
]


@pytest.mark.parametrize("path", ["cli", "funding_check", "execute_trades"])
@pytest.mark.parametrize(
    ("field", "value"), INVALID_VALUES, ids=[f"{f}={v[:12]}" for f, v in INVALID_VALUES]
)
def test_invalid_value_skips_only_that_trade(
    mock_exchange, tmp_path, monkeypatch, caplog, path, field, value
):
    """The warning names the field and is visible with --quiet."""
    valid = {
        "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": "0.01", "price": "50000",
    }

    def entry(trade: dict[str, str]) -> str:
        lines = [f"{key}: {item}" for key, item in trade.items() if item != MISSING]
        return "  - " + "\n    ".join(lines) + "\n"

    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        "trades:\n" + entry({**valid, "symbol": "ETH/USDC", field: value}) + entry(valid)
    )
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch(
            "crypto_dca.core.pricing_engine.HTTP_SESSION.get",
            side_effect=AssertionError("Unexpected CoinGecko request"),
        ) as http_get,
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("WARNING"),
    ):
        if path == "cli":
            main()
        elif path == "execute_trades":
            execute_trades(config_file=str(strategy))
        else:
            validated = check_balances_and_confirm(str(strategy), interactive=False)
            assert validated is not None
            assert [trade["symbol"] for trade in validated.trades] == ["BTC/USDC"]

    sent = [call.kwargs["symbol"] for call in mock_exchange.create_order.call_args_list]
    assert sent == ([] if path == "funding_check" else ["BTC/USDC"])
    skipped = [r.message for r in caplog.records if "SKIPPED: ETH/USDC on Binance" in r.message]
    assert len(skipped) == 1
    assert f"'{field}'" in skipped[0]
    http_get.assert_not_called()


@pytest.mark.parametrize("path", ["cli", "funding_check", "execute_trades"])
@pytest.mark.parametrize("price", ["50000", "'50000'", "mid_price", "mid_prise"])
def test_market_order_with_a_price_is_skipped(
    mock_exchange, tmp_path, monkeypatch, caplog, path, price
):
    """Some exchanges use the price to calculate the size of the order."""
    trade = "  - {exchange: binance, symbol: %s, type: market, side: buy, amount: 0.01%s}\n"
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        "trades:\n" + trade % ("ETH/USDC", f", price: {price}") + trade % ("BTC/USDC", "")
    )
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("WARNING"),
    ):
        if path == "cli":
            main()
        elif path == "execute_trades":
            execute_trades(config_file=str(strategy))
        else:
            validated = check_balances_and_confirm(str(strategy), interactive=False)
            assert validated is not None
            assert [trade["symbol"] for trade in validated.trades] == ["BTC/USDC"]

    sent = [call.kwargs["symbol"] for call in mock_exchange.create_order.call_args_list]
    assert sent == ([] if path == "funding_check" else ["BTC/USDC"])
    assert caplog.text.count("SKIPPED: ETH/USDC on Binance. 'price' is not allowed for market") == 1


@pytest.mark.parametrize(
    ("exchange_id", "side", "size"),
    [
        ("binance", "buy", "quantity=1000"),
        ("binance", "sell", "quantity=1000"),
        ("kraken", "buy", "volume=1000"),
        # These exchanges need the amount to spend, which CCXT calculates with a price.
        ("coinbase", "buy", '"quote_size":"100"'),
        ("coinbase", "sell", '"base_size":"1000"'),
        ("poloniex", "buy", '"amount":"100"'),
        ("poloniex", "sell", '"quantity":"1000"'),
        ("bigone", "buy", '"amount":"100"'),
        # A classic Bybit account always takes the amount to spend.
        ("bybit", "buy", '"qty":"100"'),
        ("bybit", "sell", '"qty":"1000"'),
    ],
)
def test_market_order_spends_the_configured_amount(
    market_client, caplog, exchange_id, side, size
):
    """The size that CCXT sends for 100 USDC at a last price of 0.1."""
    caplog.set_level("INFO")
    client, sent = market_client(exchange_id, {"last": 0.1})
    trade = {
        "exchange": exchange_id, "symbol": "BTC/USDC", "type": "market", "side": side,
        "amount": "100 USDC",
    }
    with patch("crypto_dca.core.execution.initialize_exchange", return_value=(client, [])):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    assert len(sent) == 1
    assert size in sent[0].replace('": "', '":"')
    # The amount to spend is shown if CCXT sends it instead of the coin amount.
    assert ("Spending about 100 USDC" in caplog.text) is ("100" in size and "1000" not in size)


@pytest.mark.parametrize("path", ["funding_check", "execute_trades"])
@pytest.mark.parametrize(
    ("exchange_id", "params"),
    [
        ("bybit", "{cost: }"),
        ("coinbase", "{cost: 5000}"),
        ("coinbaseexchange", "{funds: 5000}"),
        ("bybit", "{marketUnit: baseCoin}"),
        ("binance", "{quoteOrderQty: 5000}"),
        ("okx", "{tgtCcy: quote_ccy}"),
        ("upbit", "{price: 50000}"),
        ("coinbase", "{createMarketBuyOrderRequiresPrice: false}"),
        ("coinbase", "{defaultCreateMarketBuyOrderRequiresPrice: false}"),
    ],
)
def test_params_cannot_change_the_size_of_a_market_order(
    market_client, tmp_path, caplog, path, exchange_id, params
):
    """Each of these can make CCXT send a wrong size, or 100 coins instead of 100 USDC."""
    client, sent = market_client(exchange_id, {"last": 0.1})
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        f"trades:\n  - exchange: {exchange_id}\n    symbol: BTC/USDC\n    type: market\n"
        + f"    side: buy\n    amount: 100 USDC\n    params: {params}\n"
    )
    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(client, [])),
        caplog.at_level("WARNING"),
    ):
        if path == "funding_check":
            validated = check_balances_and_confirm(str(strategy), interactive=False)
            assert validated is not None and validated.trades == []
        else:
            execute_trades(config_file=str(strategy))

    assert sent == []
    name = params.strip("{}").split(":")[0]
    assert f"'params' must not contain {name} for market orders" in caplog.text


@pytest.mark.parametrize("path", ["funding_check", "execute_trades"])
@pytest.mark.parametrize("amount", ["0.01", "100 USDC"])
def test_symbol_that_the_exchange_does_not_have_is_skipped(
    market_client, tmp_path, caplog, path, amount
):
    """CCXT decides which symbols exist."""
    client, sent = market_client("binance", {"last": 0.1})
    strategy = tmp_path / "plan.yaml"
    trade = "  - {exchange: binance, symbol: %s, type: limit, side: buy, amount: %s, price: 1}\n"
    strategy.write_text("trades:\n" + trade % ("ETH/USDC", amount) + trade % ("BTC/USDC", 1))
    with patch("crypto_dca.core.execution.initialize_exchange", return_value=(client, [])):
        if path == "funding_check":
            client.fetch_balance = lambda: {"free": {}}
            validated = check_balances_and_confirm(str(strategy), interactive=False)
            assert validated is not None
            assert [trade["symbol"] for trade in validated.trades] == ["BTC/USDC"]
        else:
            execute_trades(config_file=str(strategy))
            assert len(sent) == 1
            assert "symbol=BTCUSDC" in sent[0]

    reason = "BadSymbol: binance does not have market symbol ETH/USDC"
    assert f"[-] SKIPPED: ETH/USDC on Binance. {reason}" in caplog.messages


def test_limit_order_is_skipped_without_an_order_book(mock_exchange, caplog):
    mock_exchange.fetch_order_book.side_effect = ccxt.RequestTimeout("order book")
    trade = {
        "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": 0.01, "price": "best_bid",
    }
    with patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    mock_exchange.create_order.assert_not_called()
    assert "[-] SKIPPED: BTC/USDC on Binance. RequestTimeout: order book" in caplog.messages
    assert UNCERTAIN not in caplog.text


@pytest.mark.parametrize("last", [None, 0, float("nan"), float("inf"), True])
def test_market_buy_is_skipped_without_a_usable_price(market_client, caplog, last):
    client, sent = market_client("coinbase", {"last": last})
    trade = {
        "exchange": "coinbase", "symbol": "BTC/USDC", "type": "market", "side": "buy",
        "amount": 0.002,
    }
    with patch("crypto_dca.core.execution.initialize_exchange", return_value=(client, [])):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    assert sent == []
    assert "SKIPPED: Could not get the price of BTC/USDC on Coinbase" in caplog.text
    assert UNCERTAIN not in caplog.text


@pytest.mark.parametrize("path", ["funding_check", "execute_trades"])
@pytest.mark.parametrize(
    ("order_type", "price", "sent"),
    [
        ("limit", "'40000.5'", 40000.5),
        ("limit", "40000", 40000),
        ("market", MISSING, None),
        ("market", "", None),
    ],
)
def test_quoted_price_is_a_fixed_price_and_market_orders_need_none(
    mock_exchange, tmp_path, caplog, path, order_type, price, sent
):
    """A fixed price also replaces the ticker price of 50000 in the funding check."""
    price_line = "" if price == MISSING else f"    price: {price}\n"
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        "trades:\n  - exchange: binance\n    symbol: BTC/USDC\n    side: buy\n"
        + f"    amount: 0.01\n    type: {order_type}\n{price_line}"
    )
    mock_exchange.markets = {"BTC/USDC": {"feeSide": "get"}}  # no fee is added

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        caplog.at_level("INFO"),
    ):
        if path == "funding_check":
            validated = check_balances_and_confirm(str(strategy), interactive=False)
            assert validated is not None
            needed = 501.0 if sent is None else 0.01 * sent
            assert f"USDC: Needed ~{needed:.4f}" in caplog.text
            execute_trades(validated_config=validated)
        else:
            execute_trades(config_file=str(strategy))

    mock_exchange.create_order.assert_called_once()
    sent_price = mock_exchange.create_order.call_args.kwargs["price"]
    assert sent_price == sent
    assert not isinstance(sent_price, str)


@pytest.mark.parametrize("path", ["cli", "execute_trades"])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    ("source", "price"),
    [
        *(("coingecko", price) for price in (float("nan"), float("inf"), -1, 0, True, None)),
        *(("ticker", price) for price in (float("nan"), None)),
    ],
)
def test_invalid_price_does_not_pass_price_protection(
    mock_exchange, tmp_path, monkeypatch, caplog, path, side, source, price
):
    """Only the trade with the invalid price is skipped."""
    monkeypatch.setenv("COINGECKO_API_KEY", "test")  # no pause after requests
    prices = {"bitcoin": {"usd": 50000.0}, "ethereum": {"usd": 50000.0}}
    tickers = {"BTC/USDC": {"last": 50000.0}, "ETH/USDC": {"last": 50000.0}}
    if source == "coingecko":
        prices["bitcoin"]["usd"] = price
        reason = f"CoinGecko returned an invalid price: {price!r}"
    else:
        tickers["BTC/USDC"]["last"] = price
        reason = "Binance returned no valid last price for BTC/USDC"
    mock_exchange.fetch_ticker.side_effect = lambda symbol: tickers[symbol]
    trade = (
        "  - {exchange: binance, symbol: %s, type: limit, side: %s, amount: 0.01, "
        "price: 50000, max_price_deviation: 0.03}\n"
    )
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + trade % ("BTC/USDC", side) + trade % ("ETH/USDC", side))
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get") as get,
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("WARNING"),
    ):
        get.return_value.json.return_value = prices
        if path == "cli":
            main()
        else:
            execute_trades(config_file=str(strategy))

    sent = [call.kwargs["symbol"] for call in mock_exchange.create_order.call_args_list]
    assert sent == ["ETH/USDC"]
    assert "BTC/USDC" in caplog.text
    assert reason in caplog.text


@pytest.mark.parametrize("path", ["cli", "execute_trades"])
@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        pytest.param(
            requests.exceptions.ReadTimeout("no reply"),
            "Network timeout fetching BTC/USDC price from CoinGecko", id="timeout",
        ),
        pytest.param((429, '{"bitcoin": {"usd": 50000}}'), "429 Client Error", id="http-error"),
        pytest.param(
            (200, '{"bitcoin": {}}'), "CoinGecko did not return a 'usd' price for bitcoin",
            id="no-price",
        ),
    ],
)
def test_protected_trade_is_skipped_without_a_coingecko_price(
    mock_exchange, tmp_path, monkeypatch, caplog, path, reply, reason
):
    """Without a price to compare with, only the trade without price protection is sent."""
    monkeypatch.setenv("COINGECKO_API_KEY", "test")  # no pause after requests
    trade = "  - {exchange: binance, symbol: %s, type: limit, side: buy, amount: 0.01, price: 50000%s}\n"
    (tmp_path / "plan.yaml").write_text(
        "trades:\n" + trade % ("BTC/USDC", ", max_price_deviation: 0.03") + trade % ("ETH/USDC", "")
    )
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("crypto_dca.core.pricing_engine.HTTP_SESSION.get") as get,
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("WARNING"),
    ):
        if isinstance(reply, Exception):
            get.side_effect = reply
        else:
            get.return_value = _reply(*reply)
        if path == "cli":
            main()
        else:
            execute_trades(config_file=str(tmp_path / "plan.yaml"))

    sent = [call.kwargs["symbol"] for call in mock_exchange.create_order.call_args_list]
    assert sent == ["ETH/USDC"]
    skipped = [message for message in caplog.messages if "SKIPPED: BTC/USDC on Binance" in message]
    assert len(skipped) == 1
    assert reason in skipped[0]


@pytest.mark.parametrize("amount", ["100 USDC", "100 EUR"])
def test_invalid_last_price_is_not_used_for_the_amount(mock_exchange, caplog, amount):
    mock_exchange.markets = {"BTC/USDC": {}, "BTC/EUR": {}}
    mock_exchange.fetch_ticker.return_value = {"last": float("nan")}
    trade = {
        "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": amount, "price": 50000,
    }
    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("crypto_dca.core.execution.prefetch_coingecko_prices", return_value=[]),
    ):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    mock_exchange.create_order.assert_not_called()
    pair = "BTC/" + amount.split()[1]
    assert f"Binance returned no valid last price for {pair}" in caplog.text


@pytest.mark.parametrize(
    ("price", "effects"),
    [
        pytest.param(50000, [KeyboardInterrupt], id="order"),
        pytest.param("mid_price", [ccxt.InvalidOrder("post only"), KeyboardInterrupt], id="retry"),
    ],
)
def test_interrupted_order_is_reported_as_uncertain(
    mock_exchange, tmp_path, monkeypatch, caplog, price, effects
):
    """The order may have been placed, so the user must check before running again."""
    mock_exchange.create_order.side_effect = effects
    mock_exchange.fetch_balance.return_value = {"free": {"USDC": 5000.0}}
    trade = (
        "  - {exchange: binance, symbol: BTC/USDC, type: limit, side: buy, amount: 0.01, "
        f"price: {price}, params: {{postOnly: true}}}}\n"
    )
    (tmp_path / "plan.yaml").write_text("trades:\n" + trade * 2)
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("WARNING"),
        pytest.raises(SystemExit) as stop,
    ):
        main()

    assert stop.value.code == 130
    assert mock_exchange.create_order.call_count == len(effects)
    assert caplog.text.count(f"The BUY BTC/USDC order on Binance {UNCERTAIN}") == 1
    assert "were not executed. Check the exchange for orders already placed" in caplog.text


def test_interrupted_order_check_says_that_nothing_was_placed(mock_exchange, caplog):
    mock_exchange.create_order.side_effect = KeyboardInterrupt
    trade = {
        "exchange": "kraken", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": 0.01, "price": 50000, "params": {"validate": True},
    }
    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        pytest.raises(KeyboardInterrupt),
    ):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    assert "Kraken did not confirm the order check for BUY BTC/USDC. No order was placed." in caplog.text
    assert UNCERTAIN not in caplog.text


def test_interrupt_before_an_order_is_not_reported_as_uncertain(mock_exchange, caplog):
    mock_exchange.fetch_order_book.side_effect = KeyboardInterrupt
    trade = {
        "exchange": "binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": 0.01, "price": "mid_price",
    }
    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        pytest.raises(KeyboardInterrupt),
    ):
        execute_trades(validated_config=ValidatedConfig(trades=[trade], use_sandbox=False))

    mock_exchange.create_order.assert_not_called()
    assert UNCERTAIN not in caplog.text
