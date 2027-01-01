"""Tests that a strategy uses exactly the API keys that it names."""

from unittest.mock import MagicMock, patch

import pytest

from crypto_dca.cli import main
from crypto_dca.core.exchange_setup import initialize_exchange
from crypto_dca.core.execution import (
    ValidatedConfig,
    check_balances_and_confirm,
    execute_trades,
)

TRADE = (
    "  - {exchange: %s, symbol: BTC/USDC, type: limit, side: buy, amount: 0.001, price: 50000, "
    "params: %s}\n"
)
PASTED_KEY = "vmPUZE6mv9SD5VNHk4HlWFsOr6aKE2zvsw0MuIgwCIPy6utIco14y7Ju91duEh8A"


@pytest.fixture
def requests(monkeypatch):
    """Mock CCXT, set fake keys, and record the API key of every balance check and order."""
    for name in (
        "BINANCE", "BINANCE_TESTNET", "BINANCE_DCA", "BINANCE_DCA_TESTNET",
        "KRAKEN", "KRAKEN_DCA", "BYBIT",
    ):
        monkeypatch.setenv(f"{name}_API_KEY", f"{name}-key")
        monkeypatch.setenv(f"{name}_SECRET", f"{name}-secret")
    sent: list[tuple[str, str, str]] = []

    def exchange_class(exchange_id):
        def create(config):
            assert config["secret"] == config["apiKey"].replace("-key", "-secret")
            client = MagicMock(id=exchange_id, markets={}, options={})
            client.amount_to_precision.side_effect = lambda _symbol, amount: str(amount)

            def fetch_balance():
                sent.append(("balance", exchange_id, config["apiKey"]))
                return {"free": {"USDC": 1000.0}}

            def create_order(**order):
                action = "check" if order["params"].get("validate") else "order"
                sent.append((action, exchange_id, config["apiKey"]))
                return {"id": "order-1", "info": {"descr": {"order": "buy"}}}

            client.fetch_balance.side_effect = fetch_balance
            client.create_order.side_effect = create_order
            return client

        return create

    with patch("crypto_dca.core.exchange_setup.ccxt") as ccxt:
        for exchange_id in ("binance", "kraken", "bybit"):
            setattr(ccxt, exchange_id, exchange_class(exchange_id))
        yield sent


@pytest.fixture(params=["cli", "execute_trades"])
def run(request, tmp_path, monkeypatch, caplog):
    """Run a strategy through the quiet CLI, or directly without the funding check."""

    def _run(config: str, *trades: str) -> bool:
        strategy = tmp_path / "plan.yaml"
        strategy.write_text(f"config: {config}\ntrades:\n" + "".join(trades))
        if request.param == "execute_trades":
            execute_trades(config_file=str(strategy))
            return False
        monkeypatch.setattr(
            "sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)]
        )
        with patch("builtins.input", side_effect=["1", "y"]):
            main()
        return True

    with caplog.at_level("WARNING"):
        yield _run


def test_override_applies_only_to_the_named_exchange(requests, run):
    """The funding check and the order use the same key."""
    has_check = run(
        "{use_sandbox: false, credentials: {Binance: binance_dca}}",
        TRADE % ("binance", "{}"), TRADE % ("bybit", "{}"),
    )

    used = [("binance", "BINANCE_DCA-key"), ("bybit", "BYBIT-key")]
    assert [request[1:] for request in requests if request[0] == "order"] == used
    balances = sorted(request[1:] for request in requests if request[0] == "balance")
    assert balances == (used if has_check else [])


def test_sandbox_reads_only_testnet_keys_except_for_kraken_checks(requests, run):
    run(
        "{use_sandbox: true, credentials: {binance: binance_dca, kraken: kraken_dca}}",
        TRADE % ("binance", "{}"), TRADE % ("kraken", "{validate: true}"),
        TRADE % ("kraken", "{}"),
    )

    assert [request for request in requests if request[0] != "balance"] == [
        ("order", "binance", "BINANCE_DCA_TESTNET-key"),
        ("check", "kraken", "KRAKEN_DCA-key"),
    ]
    assert {key for _, _, key in requests} == {"BINANCE_DCA_TESTNET-key", "KRAKEN_DCA-key"}


@pytest.mark.parametrize(
    ("use_sandbox", "variables"),
    [
        ("false", "<NAME>_API_KEY and <NAME>_SECRET"),
        ("true", "<NAME>_TESTNET_API_KEY and <NAME>_TESTNET_SECRET"),
    ],
)
def test_missing_credentials_skip_the_exchange(
    requests, run, caplog, monkeypatch, use_sandbox, variables
):
    """The default keys are never used instead, and a key entered by mistake is not shown."""
    if use_sandbox == "true":
        monkeypatch.setenv(f"{PASTED_KEY.upper()}_API_KEY", "production-key")
        monkeypatch.setenv(f"{PASTED_KEY.upper()}_SECRET", "production-secret")

    run(
        f"{{use_sandbox: {use_sandbox}, credentials: {{binance: {PASTED_KEY}}}}}",
        TRADE % ("binance", "{}"),
        TRADE % ("kraken", "{validate: true}"),
    )

    assert {exchange_id for _, exchange_id, _ in requests} == {"kraken"}
    assert "credentials for Binance in .env file" in caplog.text
    assert f"Set {variables}" in caplog.text
    assert PASTED_KEY.lower() not in caplog.text.lower()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("config: {credentials: }", "expected a mapping"),
        ("config: {credentials: binance_dca}", "expected a mapping"),
        ("config: {credentials: {binanse: x}}", "unsupported exchange ID 'binanse'"),
        ("config: {credentials: {1: x}}", "unsupported exchange ID 1"),
        ("config: {credentials: {binance: a, Binance: b}}", "'binance' is listed more than once"),
        # The trades would use the default keys.
        ("config: {credentials: {binanceus: x}}", "no trade uses the exchange 'binanceus'"),
        ("config: {credentials: {binance: }}", "the entry for 'binance' must be a name"),
        ("config: {credentials: {binance: ''}}", "the entry for 'binance' must be a name"),
        ("config: {credentials: {binance: 1}}", "Put a name such as 123 or on in quotes."),
        (f"config: {{credentials: {{binance: {PASTED_KEY}/+=}}}}", "must be a name of letters"),
        ("config: {credential: {binance: x}}", "unknown field 'credential' under 'config'"),
        ("credentials: {binance: x}", "'credentials' belongs under 'config'"),
    ],
)
def test_invalid_setting_stops_the_file(requests, tmp_path, monkeypatch, caplog, text, message):
    (tmp_path / "plan.yaml").write_text(f"{text}\ntrades:\n" + TRADE % ("binance", "{}"))
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with patch("builtins.input", side_effect=["1"]), pytest.raises(SystemExit) as stop:
        main()

    assert stop.value.code == 1
    assert message in caplog.text
    assert PASTED_KEY not in caplog.text
    assert requests == []


def test_misspelled_exchange_field_stops_the_file(requests, tmp_path, monkeypatch, caplog):
    """If the user removed the credentials and then fixed the trade, it would use the default keys."""
    misspelled = (TRADE % ("kraken", "{}")).replace("exchange:", "exchnge:")
    (tmp_path / "plan.yaml").write_text(
        "config: {use_sandbox: false, credentials: {kraken: kraken_dca}}\ntrades:\n"
        + misspelled + TRADE % ("binance", "{}")
    )
    monkeypatch.setattr("sys.argv", ["crypto-dca", "--quiet", "--strategies-dir", str(tmp_path)])

    with patch("builtins.input", side_effect=["1"]), pytest.raises(SystemExit) as stop:
        main()

    assert stop.value.code == 1
    assert "no trade uses the exchange 'kraken'" in caplog.text
    assert "the 'exchange' field in the trades" in caplog.text
    assert "only if no trade should use these keys" in caplog.text
    assert requests == []


@pytest.mark.parametrize(
    "trade", [(TRADE % ("binance", "{}")).replace("}\n", ", credentials: x}\n"),
              TRADE % ("binance", "{credentials: x}")], ids=["trade", "params"],
)
def test_credentials_inside_a_trade_stop_the_file(requests, tmp_path, trade):
    strategy = tmp_path / "plan.yaml"
    strategy.write_text("trades:\n" + trade)

    with pytest.raises(ValueError, match="'credentials' belongs under 'config'"):
        execute_trades(config_file=str(strategy))

    assert requests == []


def test_reload_uses_the_changed_credentials(requests, tmp_path):
    strategy = tmp_path / "plan.yaml"
    text = "config: {use_sandbox: false%s}\ntrades:\n" + TRADE % ("binance", "{}")
    strategy.write_text(text % "")
    answers = iter(["r", "y"])

    def answer(_prompt):
        strategy.write_text(text % ", credentials: {binance: binance_dca}")
        return next(answers)

    with patch("builtins.input", answer):
        validated = check_balances_and_confirm(str(strategy))
    execute_trades(validated_config=validated)

    assert requests == [
        ("balance", "binance", "BINANCE-key"),
        ("balance", "binance", "BINANCE_DCA-key"),
        ("order", "binance", "BINANCE_DCA-key"),
    ]


@pytest.mark.parametrize(
    ("credentials", "used"),
    [
        ({"Binance": "binance_dca"}, [("order", "binance", "BINANCE_DCA-key")]),
        # The funding check may have dropped all trades of an exchange.
        ({"kraken": "kraken_dca"}, [("order", "binance", "BINANCE-key")]),
        ({"binance": None}, None),
        ({"binanse": "binance_dca"}, None),
        ({"binance": "a", "Binance": "b"}, None),
    ],
)
def test_config_created_in_python_is_checked_too(requests, credentials, used):
    trade = {
        "exchange": "Binance", "symbol": "BTC/USDC", "type": "limit", "side": "buy",
        "amount": 0.001, "price": 50000,
    }
    config = ValidatedConfig([trade], use_sandbox=False, credentials=credentials)

    if used is None:
        with pytest.raises(ValueError, match="Invalid 'credentials'"):
            execute_trades(validated_config=config)
    else:
        execute_trades(validated_config=config)

    assert requests == (used or [])


def test_every_check_shows_that_other_keys_are_used(requests, tmp_path, caplog):
    """Also if the client already exists, for example after a reload."""
    strategy = tmp_path / "plan.yaml"
    strategy.write_text(
        "config: {credentials: {binance: binance_dca}}\ntrades:\n"
        + TRADE % ("binance", "{}") + TRADE % ("kraken", "{validate: true}")
    )

    with caplog.at_level("INFO"):
        for _ in range(2):
            check_balances_and_confirm(str(strategy), interactive=False)

    shown = [message for message in caplog.messages if "chosen with 'credentials'" in message]
    assert shown == ["[*] Binance uses the API key chosen with 'credentials'."] * 2


def test_empty_name_does_not_select_the_default_keys(requests):
    """For users of the Python API."""
    assert initialize_exchange("binance", use_sandbox=False, credentials="")[0] is None
