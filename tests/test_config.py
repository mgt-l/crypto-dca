"""Tests for config.py — CoinGecko ID mappings and .env discovery."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import crypto_dca
from crypto_dca.config import COINGECKO_IDS
import pytest


class TestCoinGeckoIDs:
    """Tests for the COINGECKO_IDS mapping dictionary."""

    def test_all_keys_are_uppercase_tickers(self):
        """All keys should be uppercase ticker symbols."""
        for key in COINGECKO_IDS:
            assert key == key.upper(), f"Key '{key}' should be uppercase"
            assert key.isalpha(), f"Key '{key}' should only contain letters"

    def test_all_values_are_lowercase_slugs(self):
        """All values should be lowercase CoinGecko slug strings."""
        for key, value in COINGECKO_IDS.items():
            assert value == value.lower(), f"Value '{value}' for '{key}' should be lowercase"
            assert isinstance(value, str), f"Value for '{key}' should be a string"

    @pytest.mark.parametrize(
        "ticker,expected_slug",
        [
            ("BTC", "bitcoin"),
            ("ETH", "ethereum"),
            ("SOL", "solana"),
        ],
    )
    def test_essential_coin_expected_mapping(self, ticker, expected_slug):
        """Essential coins map to their expected CoinGecko slugs."""
        assert COINGECKO_IDS.get(ticker) == expected_slug


@pytest.mark.parametrize(
    ("working_dir_has_env", "expected_ttl"), [(True, "7"), (False, "60")]
)
def test_env_file_is_read_only_from_the_working_directory(
    tmp_path, working_dir_has_env, expected_ttl
):
    """Settings come from the user's .env, never from one beside the installed package.

    The package is copied so that no search can reach a real .env file.
    """
    installed = tmp_path / "installed"
    shutil.copytree(
        Path(crypto_dca.__file__).parent,
        installed / "crypto_dca",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (installed / ".env").write_text("TICKER_CACHE_TTL=99\n")
    work = tmp_path / "work"
    work.mkdir()
    if working_dir_has_env:
        (work / ".env").write_text("TICKER_CACHE_TTL=7\n")
    script = tmp_path / "print_ttl.py"
    script.write_text(
        "import crypto_dca.core.pricing_engine as p\n"
        + f"assert p.__file__.startswith({str(installed)!r})\n"
        + "print(int(p.TICKER_CACHE.ttl))\n"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHON_DOTENV_DISABLED", "TICKER_CACHE_TTL")
    }
    env["PYTHONPATH"] = str(installed)

    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=work, env=env, capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected_ttl
