"""Tests for cli.py — strategy file selection and the CLI entry point."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import crypto_dca
from crypto_dca.cli import main, select_strategy_file


class TestSelectStrategyFile:
    """Tests for the select_strategy_file() function."""

    @pytest.mark.parametrize("extension", ["yaml", "yml"])
    @patch("builtins.input", return_value="1")
    def test_returns_path_of_selected_file(self, mock_input, tmp_path, extension):
        """A valid number returns the path of that file."""
        strategy = tmp_path / f"test.{extension}"
        strategy.write_text("trades: []")

        assert select_strategy_file(str(tmp_path)) == str(strategy)

    @patch("builtins.input", side_effect=["0", "3", "-1", "x", "", "2"])
    def test_invalid_input_prompts_again(self, mock_input, tmp_path):
        """Out-of-range and non-numeric input re-prompts until a listed number is given."""
        (tmp_path / "a.yaml").write_text("trades: []")
        (tmp_path / "b.yaml").write_text("trades: []")

        assert select_strategy_file(str(tmp_path)) == str(tmp_path / "b.yaml")
        assert mock_input.call_count == 6


def _run_module(cwd: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONPATH": str(Path(crypto_dca.__file__).parents[1]),
    }
    return subprocess.run(
        [sys.executable, "-m", "crypto_dca", *args],
        cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=60,
    )


class TestModuleEntryPoint:
    """Tests that run `python -m crypto_dca` as a user would."""

    def test_quiet_lists_sorted_default_directory_and_quits(self, tmp_path):
        """--quiet still shows the sorted ./strategies files, and 'q' exits successfully."""
        strategies = tmp_path / "strategies"
        strategies.mkdir()
        for name in ("c.yaml", "a.yml", "b.yaml", "notes.txt"):
            (strategies / name).write_text("trades: []")
        (strategies / "folder.yaml").mkdir()

        result = _run_module(tmp_path, "--quiet", stdin="q\n")

        assert result.returncode == 0, result.stderr
        listed = [
            line.strip() for line in result.stdout.splitlines() if line.startswith("  [")
        ]
        assert listed == ["[1] a.yml", "[2] b.yaml", "[3] c.yaml"]

    @pytest.mark.parametrize("exists", [False, True], ids=["missing", "empty"])
    def test_missing_or_empty_directory_exits_with_error(self, tmp_path, exists):
        """A directory without strategies fails with a message naming it, even with --quiet."""
        if exists:
            (tmp_path / "plans").mkdir()

        result = _run_module(tmp_path, "--quiet", "--strategies-dir", "plans")

        assert result.returncode == 1
        assert "'plans'" in result.stderr
        assert "Traceback" not in result.stderr


class TestMain:
    """Tests for the CLI entry point."""

    @pytest.mark.parametrize(
        "yaml_content, expected_error",
        [
            ("- exchange: binance\n", "Expected current format"),
            ("trades: {}\n", "'trades' must be a list"),
            ("trades:\n  - exchange: binance\n   symbol: x\n", "YAML syntax error: expected <block end>"),
            ("trades:\n  - exchange: binance\n   symbol: x\n", ", in line 3"),
            # The parser only notices an unclosed quote at the end of the file.
            ("a: 1\nb: 'x\nc: 1\nd: 1\n", "(while scanning a quoted scalar that starts in line 2)"),
            *(
                (text, f"the key '{key}' appears more than once, in line {line}")
                for text, key, line in [
                    ("config:\n  use_sandbox: true\n  use_sandbox: false\ntrades: []\n", "use_sandbox", 3),
                    ("config:\n  use_sandbox: true\n  'use_sandbox': false\ntrades: []\n", "use_sandbox", 3),
                    ("trades:\n  - price: 1\n    amount: 1\n    price: 2\n", "price", 4),
                    ("trades: []\ntrades: []\n", "trades", 2),
                    ("config:\n  use_sandbox: true\n  !!value use_sandbox: false\ntrades: []\n", "use_sandbox", 3),
                    # PyYAML would use only the last one.
                    ("a: &a {b: 1}\nc: &c {d: 1}\ntrades:\n  - <<: *a\n    <<: *c\n", "<<", 5),
                    ("trades:\n  - params: {validate: true, validate: false}\n", "validate", 2),
                ]
            ),
            ("a: 2026-13-01\n", "Invalid strategy file: a value could not be read: month must be"),
            ("trades: []\na: \x07\n", "character #x0007 is not allowed, in line 2"),
            *(
                (
                    f"config:\n  use_sandbox: {value}\ntrades:\n"
                    + "  - {exchange: binance, symbol: BTC/USDC, type: limit, side: buy, "
                    + "amount: 1, price: 1}\n",
                    "'config.use_sandbox' must be true or false",
                )
                for value in ("", "0", '"false"')
            ),
            *(
                (f"config:\n  coingecko_ids: {ids}\ntrades: []\n", error)
                for ids, error in [
                    ("[bitcoin]", "'config.coingecko_ids' must be a mapping"),
                    ("", "'config.coingecko_ids' must be a mapping"),
                    ("{1: bitcoin}", "Try putting the ticker in quotes"),
                    ("{' ': bitcoin}", "Try putting the ticker in quotes"),
                    ("{BTC: 1}", "entry 'BTC' must be a CoinGecko ID"),
                    ("{BTC: ''}", "entry 'BTC' must be a CoinGecko ID"),
                    ("{BTC: Bitcoin}", "entry 'BTC' must be a CoinGecko ID"),
                    ("{BTC: 'bitcoin,ethereum'}", "entry 'BTC' must be a CoinGecko ID"),
                    ('{BTC: "bitcoin\\n"}', "entry 'BTC' must be a CoinGecko ID"),
                    ("{btc: bitcoin, BTC: other}", "lists 'BTC' more than once"),
                ]
            ),
        ],
    )
    @patch("crypto_dca.core.execution.initialize_exchange")
    @patch("crypto_dca.cli.execute_trades")
    @patch("builtins.input", return_value="1")
    def test_invalid_strategy_exits_cleanly_before_exchange_use(
        self,
        mock_input,
        mock_execute_trades,
        mock_initialize_exchange,
        yaml_content,
        expected_error,
        tmp_path,
        monkeypatch,
        caplog,
        capsys,
    ):
        """Invalid YAML should show an actionable error and exit without recovery or exchange calls."""
        (tmp_path / "invalid-strategy.yaml").write_text(yaml_content)
        monkeypatch.setattr("sys.argv", ["crypto-dca", "--strategies-dir", str(tmp_path)])

        with caplog.at_level("ERROR"):
            with pytest.raises(SystemExit) as exit_info:
                main()

        assert exit_info.value.code == 1
        assert "Invalid strategy configuration" in caplog.text
        assert expected_error in caplog.text
        assert "Traceback" not in capsys.readouterr().err
        mock_input.assert_called_once()
        mock_initialize_exchange.assert_not_called()
        mock_execute_trades.assert_not_called()

    @pytest.mark.parametrize("answer", ["", "yes"])
    def test_enter_and_yes_place_the_orders(
        self, mock_exchange, tmp_path, monkeypatch, caplog, answer
    ):
        """The prompt offers Enter; the other tests answer with y."""
        (tmp_path / "plan.yaml").write_text(
            "trades:\n  - {exchange: binance, symbol: BTC/USDC, type: limit, amount: 0.001, "
            + "price: 50000, side: buy}\n"
        )
        monkeypatch.setattr("sys.argv", ["crypto-dca", "--strategies-dir", str(tmp_path)])

        with (
            patch(
                "crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])
            ),
            patch("builtins.input", side_effect=["1", answer]),
            caplog.at_level("INFO"),
        ):
            main()

        mock_exchange.create_order.assert_called_once()
        assert "[+] Success! Order ID: test-order-123" in caplog.messages

    @pytest.mark.parametrize(
        ("side", "answer", "message"),
        [
            ("buy", "n", "Trade execution aborted by user."),
            ("buy", "x", "Trade execution aborted by user."),
            ("hold", "y", "No valid trades to execute"),
        ],
    )
    def test_ends_normally_without_orders(
        self, mock_exchange, tmp_path, monkeypatch, caplog, side, answer, message
    ):
        """Any answer other than Enter, y or yes places no orders."""
        (tmp_path / "plan.yaml").write_text(
            "trades:\n  - {exchange: binance, symbol: BTC/USDC, type: limit, amount: 0.001, "
            + f"price: 50000, side: {side}}}\n"
        )
        monkeypatch.setattr("sys.argv", ["crypto-dca", "--strategies-dir", str(tmp_path)])

        with (
            patch(
                "crypto_dca.core.execution.initialize_exchange", return_value=(mock_exchange, [])
            ),
            patch("builtins.input", side_effect=["1", answer]),
            caplog.at_level("INFO"),
        ):
            main()

        assert message in caplog.text
        assert "Starting trade execution" not in caplog.text
        mock_exchange.create_order.assert_not_called()
