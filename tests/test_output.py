"""Tests that the CLI output contains no credentials and describes low funds correctly."""

import logging
import os
import threading
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

import ccxt
import pytest
import requests

from crypto_dca import __version__
from crypto_dca.cli import main
from crypto_dca.core.debug import log_request
from crypto_dca.core.execution import check_balances_and_confirm
from crypto_dca.core.pricing_engine import (
    calculate_dynamic_amount,
    get_coingecko_price,
    prefetch_coingecko_prices,
)

TRADE = (
    "  - {exchange: binance, symbol: BTC/USDC, type: limit, side: buy, amount: 0.002, price: 50000}\n"
)
INVALID_TRADE = TRADE.replace("side: buy", "side: hold")
STILL_SENT = "their orders will still be sent. The exchange may reject some or all of them."
SKIPPED = "the affected trades will be skipped."


@contextmanager
def _cli_logging():
    """Let main() configure logging itself, which pytest's own handlers would prevent."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    loggers = [root, logging.getLogger("crypto_dca"), logging.getLogger("urllib3")]
    levels = [logger.level for logger in loggers]
    root.handlers.clear()
    try:
        yield
    finally:
        root.handlers[:] = handlers
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


@pytest.fixture
def binance():
    """Return a real CCXT client that sends its requests to a local server, and those requests."""
    received: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers.get("X-MBX-APIKEY")))
            body = b'{"balances": [], "listenKey": "FAKE-TOKEN"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.flush_headers()
            # urllib3 warns about such a header, and shows the request URL.
            self.wfile.write(b"header without a colon\r\n\r\n")
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    client = ccxt.binance({"apiKey": "FAKE-KEY", "secret": "FAKE-SECRET", "enableRateLimit": False})
    client.set_markets([{
        "id": "BTCUSDC", "symbol": "BTC/USDC", "base": "BTC", "quote": "USDC",
        "baseId": "BTC", "quoteId": "USDC", "type": "spot", "spot": True, "margin": False,
        "swap": False, "future": False, "option": False, "contract": False, "active": True,
        "precision": {"amount": 1e-8, "price": 0.1},
        "limits": {"amount": {}, "price": {}, "cost": {}}, "info": {},
    }])
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        client.urls["api"] = dict.fromkeys(
            client.urls["api"], f"http://127.0.0.1:{server.server_port}"
        )
        # The default interval would delay the shutdown by half a second.
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield client, received
        server.shutdown()
        thread.join()


@pytest.mark.parametrize("option", ["--verbose", "--quiet", "--strategies-dir=unused"])
def test_output_contains_no_credentials(binance, tmp_path, monkeypatch, capsys, option):
    """CCXT and urllib3 log signed requests, at DEBUG and sometimes as warnings."""
    client, received = binance
    (tmp_path / "plan.yaml").write_text("config:\n  use_sandbox: false\ntrades:\n" + TRADE)
    monkeypatch.setattr("sys.argv", ["crypto-dca", option, "--strategies-dir", str(tmp_path)])
    answers = iter(["1", "n"])

    def answer(_prompt: str) -> str:
        return next(answers)

    with (
        _cli_logging(),
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(client, [])),
        patch("builtins.input", answer),
    ):
        main()

    assert any("signature=" in path and key == "FAKE-KEY" for path, key in received)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert ("PRE-TRADE FUNDING CHECK" in output) == (option != "--quiet")
    assert ("[debug]" in output) == (option == "--verbose")
    if option == "--verbose":
        assert f"[debug] crypto-dca {__version__}, CCXT {ccxt.__version__}\n" in output
        assert "[debug] Binance fetch_balance: reply after " in output
    assert "FAKE-" not in output
    assert "signature" not in output


def test_verbose_shows_failed_and_cached_requests(mock_exchange, tmp_path, monkeypatch, capsys):
    """Only the type of an error is shown, because its text can contain a key."""
    secret = ccxt.ExchangeError("https://api.test/fee?signature=FAKE-SIG apiKey FAKE-KEY")
    mock_exchange.fetch_trading_fee.side_effect = secret
    mock_exchange.fetch_ticker.return_value = {"last": 50000.0}
    mock_exchange.fetch_balance.return_value = {"free": {"USDC": 1000.0}}
    trade = TRADE.replace("price: 50000", "price: mid_price")
    (tmp_path / "plan.yaml").write_text("trades:\n" + trade * 2)
    monkeypatch.setattr("sys.argv", ["crypto-dca", "-v", "--strategies-dir", str(tmp_path)])

    with (
        _cli_logging(),
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("builtins.input", side_effect=["1", "y"]),
    ):
        main()

    captured = capsys.readouterr()
    output = captured.out + captured.err
    for text in (
        "Binance fetch_ticker BTC/USDC: reply after ",
        "Binance fetch_ticker BTC/USDC: from the cache",
        "Binance fetch_trading_fee BTC/USDC: ExchangeError after ",
        "Binance fee of BTC/USDC unknown (ExchangeError), adding 1% instead",
        "Binance fetch_order_book BTC/USDC: from the cache",
        "Binance create_order BTC/USDC: reply after ",
    ):
        assert f"[debug] {text}" in output
    assert "FAKE-" not in output


def test_interrupted_request_is_not_logged_as_a_reply(caplog):
    with caplog.at_level("DEBUG"), pytest.raises(KeyboardInterrupt):
        with log_request("Binance", "create_order BTC/USDC"):
            raise KeyboardInterrupt

    assert "[debug] Binance create_order BTC/USDC: KeyboardInterrupt after " in caplog.text


@pytest.mark.parametrize("markets", [{}, {"BTC/USDC": {}}])
def test_loading_markets_is_logged_only_for_the_first_request(mock_exchange, caplog, markets):
    mock_exchange.markets = markets

    with caplog.at_level("DEBUG"):
        calculate_dynamic_amount(mock_exchange, "BTC/USDC", 1, "buy")

    mock_exchange.load_markets.assert_called_once()
    assert ("Binance load_markets: reply after " in caplog.text) is not bool(markets)


@pytest.mark.parametrize(
    ("trades", "free", "sent", "shown", "hidden"),
    [
        # Each order is affordable on its own, but not both together.
        pytest.param(TRADE * 2, {"USDC": 101.0}, 2, [STILL_SENT], [SKIPPED], id="low-funds"),
        pytest.param(
            TRADE + INVALID_TRADE, {"USDC": 1000.0}, 1, [SKIPPED], [STILL_SENT], id="skipped"
        ),
        pytest.param(
            TRADE * 2 + INVALID_TRADE, {"USDC": 101.0}, 2, [STILL_SENT, SKIPPED], [], id="both"
        ),
        # The unreadable BTC balance drops the exchange, so its low USDC balance is irrelevant.
        pytest.param(
            TRADE + TRADE.replace("buy", "sell"), {"USDC": 1.0, "BTC": None}, 0,
            [SKIPPED], [STILL_SENT], id="low-funds-on-a-skipped-exchange",
        ),
        # Enough BTC for the second order does not hide that USDC is missing for the first.
        pytest.param(
            TRADE + TRADE.replace("buy", "sell"), {"USDC": 1.0, "BTC": 1.0}, 2,
            [STILL_SENT], [SKIPPED], id="low-funds-of-the-first-coin",
        ),
        pytest.param(TRADE, {"USDC": 1000.0}, 1, [], [STILL_SENT, SKIPPED], id="no-issues"),
    ],
)
def test_warning_says_which_orders_are_still_sent(
    mock_exchange, tmp_path, monkeypatch, caplog, trades, free, sent, shown, hidden
):
    mock_exchange.fetch_balance.return_value = {"free": free}
    mock_exchange.fetch_trading_fee.return_value = {"taker": 0.001}
    (tmp_path / "plan.yaml").write_text("trades:\n" + trades)
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with (
        patch("crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])),
        patch("builtins.input", side_effect=["1", "y"]),
        caplog.at_level("WARNING"),
    ):
        main()

    assert mock_exchange.create_order.call_count == sent
    assert all(text in caplog.text for text in shown)
    assert not any(text in caplog.text for text in hidden)
    # The reasons are visible with --quiet too.
    assert ("WARNING: Pre-trade checks found issues:" in caplog.text) is bool(shown)
    assert ("Insufficient funds detected" in caplog.text) is (STILL_SENT in shown)
    assert ("Configuration or API errors detected" in caplog.text) is (SKIPPED in shown)


def test_low_funds_on_one_exchange_are_reported_although_the_next_has_enough(tmp_path, caplog):
    clients = {}
    for name, free in (("binance", 1.0), ("bybit", 1000.0)):
        client = MagicMock(id=name, markets={})
        client.amount_to_precision.side_effect = lambda _symbol, amount: str(amount)
        client.fetch_balance.return_value = {"free": {"USDC": free}}
        clients[name] = client
    (tmp_path / "plan.yaml").write_text("trades:\n" + TRADE + TRADE.replace("binance", "bybit"))

    with (
        patch(
            "crypto_dca.core.execution.initialize_exchange",
            side_effect=lambda name, *_, **__: (clients[name], []),
        ),
        # Otherwise the order of the replies would be random.
        patch("crypto_dca.core.execution.as_completed", list),
    ):
        validated = check_balances_and_confirm(str(tmp_path / "plan.yaml"), interactive=False)

    assert validated is not None and len(validated.trades) == 2
    assert STILL_SENT in caplog.text


def test_unavailable_exchange_counts_as_skipped(tmp_path, caplog):
    (tmp_path / "plan.yaml").write_text("trades:\n" + TRADE)

    with patch(
        "crypto_dca.core.execution.initialize_exchange", return_value=(None, ["no credentials"])
    ):
        validated = check_balances_and_confirm(str(tmp_path / "plan.yaml"), interactive=False)

    assert validated is not None and validated.trades == []
    assert SKIPPED in caplog.text


@pytest.fixture
def coingecko():
    """Mock only the network, so that the HTTP client still checks the headers."""
    reply = requests.Response()
    reply.status_code = 200
    reply._content = b'{"bitcoin": {"usd": 50000}}'
    with (
        patch("requests.Session.send", return_value=reply) as send,
        patch("crypto_dca.core.pricing_engine.time.sleep") as sleep,
    ):
        yield send, sleep


both_requests = pytest.mark.parametrize(
    "fetch",
    [
        pytest.param(lambda: get_coingecko_price("BTC", "USDC"), id="single"),
        pytest.param(lambda: prefetch_coingecko_prices([("BTC", "USDC")]), id="prefetch"),
    ],
)


@both_requests
class TestCoinGeckoKey:
    @pytest.mark.parametrize("key", [" FAKE-KEY", "FAKE-KEY\n"])
    def test_surrounding_whitespace_is_removed(self, coingecko, monkeypatch, fetch, key):
        send, sleep = coingecko
        monkeypatch.setenv("COINGECKO_API_KEY", key)

        assert fetch() in (50000.0, ["BTC/USDC"])

        assert send.call_args.args[0].headers["x-cg-demo-api-key"] == "FAKE-KEY"
        sleep.assert_not_called()

    def test_blank_key_counts_as_no_key(self, coingecko, monkeypatch, fetch):
        send, sleep = coingecko
        monkeypatch.setenv("COINGECKO_API_KEY", " ")

        assert fetch() in (50000.0, ["BTC/USDC"])

        assert "x-cg-demo-api-key" not in send.call_args.args[0].headers
        sleep.assert_called_once_with(10.0)

    @pytest.mark.parametrize("key", ["FAKE-1\nFAKE-2", "FAKE-1\u2013FAKE-2"])
    def test_invalid_key_is_refused_without_showing_it(
        self, coingecko, monkeypatch, caplog, fetch, key
    ):
        send, _sleep = coingecko
        monkeypatch.setenv("COINGECKO_API_KEY", key)

        # The prefetch logs its error, and the single request raises it.
        try:
            fetch()
        except Exception as error:
            output = str(error)
        else:
            output = caplog.text

        assert "COINGECKO_API_KEY contains invalid characters" in output
        assert "FAKE-" not in output + caplog.text
        send.assert_not_called()


@pytest.fixture
def set_proxy(monkeypatch):
    """Set only the given proxy, and stop the real HTTP client before it reaches the network."""
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)

    def refuse(*_args, **_kwargs):
        raise OSError("connection refused by the test")

    monkeypatch.setattr("urllib3.util.connection.create_connection", refuse)
    return lambda url: monkeypatch.setenv("HTTPS_PROXY", url)


@both_requests
class TestProxyPassword:
    @pytest.mark.parametrize(
        ("credentials", "host"),
        [
            # Without an @ or without text after it, the host is unknown.
            ("fakeuser:FAKE%40proxy.invalid:80", None),
            ("fakeuser:FAKEproxy.invalid:80", None),
            ("fakeuser:FAKE@", None),
            ("fakeuser:FAKE", "proxy.invalid:99999"),
            ("fakeuser:FAKE", "proxy.invalid:port"),
            ("fakeuser:FA@KE", "proxy.invalid:99999"),
            ("fakeuser:FA KE", "proxy.invalid:99999"),
            # The HTTP client takes the part before these characters for the host.
            ("fakeuser:FA/KE", "proxy.invalid:8080"),
            ("fakeuser:FA?KE", "proxy.invalid:8080"),
            ("fakeuser:FA#KE", "proxy.invalid:8080"),
            ("fakeuser:FA\\KE", "proxy.invalid:8080"),
            ("fakeuser:FA[KE]", "proxy.invalid:8080"),
            ("fakeuser:12/KE", "proxy.invalid:8080"),
            ("fakeuser:FAKE\u20ac", "proxy.invalid:8080"),
        ],
    )
    def test_invalid_proxy_is_refused_without_showing_credentials(
        self, set_proxy, caplog, fetch, credentials, host
    ):
        set_proxy(f"http://{credentials}" + (f"@{host}" if host else ""))

        try:
            fetch()
        except Exception as error:
            output = "".join(traceback.format_exception(error))
        else:
            output = caplog.text

        name = f" for '{host}'" if host else ""
        assert f"The proxy URL{name} is invalid" in output
        for secret in ("fakeuser", "FA", "KE", "u20ac"):
            assert secret not in output

    @pytest.mark.parametrize("password", ["FAKE", "FA@KE", "FA%2FKE", "FA KE"])
    def test_valid_proxy_is_used(self, set_proxy, caplog, fetch, password):
        """The connection fails here, and its error keeps the reason but shows no password."""
        set_proxy(f"http://fakeuser:{password}@proxy.invalid:8080")

        try:
            fetch()
        except Exception as error:
            output = str(error)
        else:
            output = caplog.text

        assert "Unable to connect to proxy" in output
        assert "connection refused by the test" in output
        assert "fakeuser" not in output
        assert "KE" not in output
