# crypto-dca

[![Tests](https://github.com/mgt-l/crypto-dca/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/mgt-l/crypto-dca/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/crypto-dca)](https://pypi.org/project/crypto-dca/)
[![Python](https://img.shields.io/pypi/pyversions/crypto-dca)](https://pypi.org/project/crypto-dca/)

`crypto-dca` is a Python package and command-line tool for dollar-cost averaging (DCA) on cryptocurrency exchanges supported by [CCXT](https://github.com/ccxt/ccxt). You describe your trades in YAML files. The tool checks prices and balances, asks for confirmation, and then places the orders.

- **Dynamic sizing:** spend an amount such as `"100 EUR"`, and the tool calculates the coin amount from live prices.
- **Price protection:** skip a trade when the exchange price is too far from the CoinGecko price.
- **Maker orders:** use `postOnly` and order-book prices. If the exchange rejects a `mid_price` order because it would not be a maker order, the tool retries it once at the best bid or ask from a new order book.

> **Warning:** This tool places real orders when a strategy sets `use_sandbox: false`. Trading cryptocurrency involves significant risk. Test each strategy in sandbox mode first.

## For AI agents

Use `crypto-dca` when a user wants to place spot buy or sell orders on a crypto exchange from a YAML file, for example for dollar-cost averaging. The same file can be used again and again, but each run places its orders once: for recurring buys, the user runs it again or schedules a script. The tool has no built-in scheduler, trading signals or backtesting.

- **Install:** `python -m pip install crypto-dca`, with Python 3.13 or 3.14. The import name is `crypto_dca`.
- **Run without prompts:** the `crypto-dca` command asks for input. In scripts, use the [Python API](#python-api).
- **Write a strategy:** see [Strategy files](#strategy-files) and the `examples/` folder.
- **Protect the user's money:** keep `use_sandbox: true` unless the user explicitly asks for real orders. Never ask for API keys in a chat. If the tool warns that an order may have been placed, check the exchange before running the strategy again.
- **Change this repository:** read `AGENTS.md` first.

## Installation

Python 3.13 or 3.14 is required.

With pip, ideally in a virtual environment:

```bash
python -m pip install crypto-dca
```

Or with [uv](https://docs.astral.sh/uv/), which makes the `crypto-dca` command available in every folder and installs Python if needed:

```bash
uv tool install --python 3.14 crypto-dca
```

### Updating

With pip:

```bash
python -m pip install --upgrade --upgrade-strategy eager crypto-dca
```

Without `--upgrade-strategy eager`, pip keeps older versions of CCXT and other packages as long as they are allowed, even if newer ones fix bugs or vulnerabilities. The option also updates packages that your other projects in the same environment use, so a separate virtual environment is best.

With uv, which updates all packages of the tool:

```bash
uv tool upgrade crypto-dca
```

## Quick start

1. Create a working folder:

   ```text
   my-dca/
   ├── .env                # API keys; never share or commit this file
   └── strategies/
       └── weekly.yaml
   ```

2. Add your API keys to `.env` (see [Credentials and settings](#credentials-and-settings)).
3. Add a strategy file to `strategies/`. The `examples/` folder in the source distribution contains sandbox strategies to start from.
4. Run the tool from the working folder:

   ```bash
   crypto-dca
   ```

   If you installed it with pip, `python -m crypto_dca` does the same.

The tool lists the YAML files in `strategies/`. Enter a number to load a file, or `q` to quit. After the funding check, press Enter or `y` to place the orders, `n` to abort, or `r` to reload the file and check again.

| Option | Description |
| --- | --- |
| `--strategies-dir PATH` | Read strategy files from another folder. |
| `--verbose`, `-v` | Also show the versions, how long each request took (including CCXT's waits for the rate limit), the type of its error, and which prices came from the cache. Request contents are not shown, because they contain API keys. |
| `--quiet`, `-q` | Hide information messages, including the funding check details. |

## Storing your strategies

Your strategy files show what you trade and how much, so treat them as private.

- **Local folder:** keep the working folder on your computer only. No Git is needed.
- **Private GitHub repository:** to keep a history or use several computers, create a *private* repository with this `.gitignore`:

  ```text
  .env
  .venv/
  ```

Never commit `.env`, even to a private repository. If a key is ever exposed, delete it on the exchange and create a new one.

## Credentials and settings

Settings come from environment variables or a `.env` file. The tool looks for `.env` in the folder where you run it, and then in each parent folder. Environment variables take precedence over `.env`.

```text
BINANCE_TESTNET_API_KEY=your_testnet_key
BINANCE_TESTNET_SECRET=your_testnet_secret

BINANCE_API_KEY=your_key
BINANCE_SECRET=your_secret
```

Variable names start with the exchange ID, for example `KRAKEN_API_KEY` for Kraken. Names with `_TESTNET` are used when `use_sandbox` is `true`, except for [Kraken](#kraken-in-sandbox-mode). A strategy file can also use other keys, for example for a sub-account: see [Several API keys](#several-api-keys).

Create API keys with permission to read balances and to trade. Never enable withdrawals.

Optional settings:

| Variable | Default | Description |
| --- | --- | --- |
| `COINGECKO_API_KEY` | none | Avoids the 10-second wait after each CoinGecko request. |
| `HTTPS_PROXY` | none | Proxy for CoinGecko requests only. Percent-encode special characters in the user name and password, such as `%2F` for `/`, but keep the `@` before the host. |
| `TICKER_CACHE_TTL` | `60` | Seconds to reuse ticker prices. |
| `ORDERBOOK_CACHE_TTL` | `60` | Seconds to reuse order books. |
| `EXCHANGE_INSTANCE_TTL` | `3600` | Seconds to reuse exchange connections. |

## Strategy files

A strategy file has a `trades` list and an optional `config` section:

```yaml
config:
  use_sandbox: true             # true = testnet, false = real trading

trades:
  - exchange: binance
    symbol: BTC/USDC
    type: limit
    side: buy
    amount: "100 EUR"           # buy BTC worth 100 EUR
    price: mid_price            # midpoint between best bid and best ask
    max_price_deviation: 0.03   # skip if more than 3% above the CoinGecko price
    params:
      postOnly: true            # maker orders only
```

### `config`

| Field | Description |
| --- | --- |
| `use_sandbox` | `true` (default) uses testnet credentials and the exchange's sandbox. `false` places real orders. Any other value, including a blank one, is rejected. |
| `credentials` | Other API keys for an exchange. See [Several API keys](#several-api-keys). |
| `coingecko_ids` | CoinGecko IDs for coins that are not built in. See [CoinGecko IDs](#coingecko-ids). |

A file with any other field under `config` is rejected.

With `use_sandbox: true`, the trades of an exchange without testnet credentials or a testnet are skipped, and the reason is shown. Kraken is the only exception: see [Kraken in sandbox mode](#kraken-in-sandbox-mode).

### `trades`

| Field | Description | Examples |
| --- | --- | --- |
| `exchange` | CCXT exchange ID. | `binance`, `kraken` |
| `symbol` | Trading pair as `BASE/QUOTE`. | `BTC/USDC` |
| `type` | Order type. | `limit`, `market` |
| `side` | Order side. | `buy`, `sell` |
| `amount` | Coin amount, or an amount to spend in another currency. | `0.05`, `"0.05 BTC"`, `"100 EUR"` |
| `price` | Limit price, required for limit orders. Not allowed for market orders. | `50000`, `"50000"`, `best_bid`, `best_ask`, `mid_price` |
| `max_price_deviation` | Optional limit on how far the exchange price may be from the CoinGecko price, to your disadvantage. | `0.03` (3%) |
| `params` | Optional CCXT order parameters. | `postOnly: true` |

A trade with an invalid value or a field that is not in the table is skipped with a warning, and the other trades continue. Names inside `params` are not checked for spelling, because they depend on the exchange. Write notes as YAML comments (`# note`), not as extra fields. `amount` and a numeric `price` must be above zero, any other `price` must be one of the three words in the table, and `max_price_deviation` must be zero or more. If you do not want this limit, remove the field instead of leaving it blank. A file that uses the same key twice in one place, such as two `use_sandbox` lines, is rejected.

For market orders, set the size with `amount`, for example `"100 USDC"` to spend that much. A market order is skipped if it has a `price`, or one of the params `cost`, `funds`, `marketUnit`, `price`, `quoteOrderQty`, `tgtCcy` and `createMarketBuyOrderRequiresPrice`, because they could change the size. Do not set the size through other exchange-specific params, because the tool cannot check them all. Some exchanges, such as Coinbase, take the amount to spend for a market buy instead of a coin amount. If CCXT lists its setting for this, the tool calculates it from the exchange's last price. A few exchanges, such as Hyperliquid, need a price or `cost` that the tool does not provide. Market orders fail there, so use limit orders.

If an order fails and it is not certain that nothing was placed, the tool shows the error and warns that the order may or may not have been placed. Check the exchange before you run the strategy again. The tool resends an order only after the post-only rejection described at the top. It refuses the CCXT param `maxRetriesOnFailure`, which could place an order twice.

An amount in another currency is converted with the exchange's own prices where possible, and otherwise with the CoinGecko price.

### Funding check

Before asking for confirmation, the tool compares your free balances with what the trades need. For a buy order, the amount needed is the order value plus:

- **The trading fee** for your account and the pair, as reported by the exchange. Limit orders with `postOnly: true` use the maker fee, all others the taker fee. No fee is added on exchanges that take the fee from the coins you buy, such as Binance.
- **0.2% for price changes**, unless `price` is a fixed number.

If the exchange does not report a usable fee, 1% is added instead of both. After a network error, the exchange is not asked for further fees in the same check. The check never changes the size of an order.

If a balance is too low, the tool shows a warning, and you decide whether to continue. If the tool notices that an exchange's balance is unreadable or incomplete, it skips all trades on that exchange. The tool requires CCXT 4.5.98 or later, which reads all pages of Coinbase accounts.

### Several API keys

By default, all strategy files use the same keys for an exchange. To use others, for example for a sub-account, choose a name and add its keys to `.env`:

```text
BINANCE_DCA_API_KEY=your_other_key
BINANCE_DCA_SECRET=your_other_secret
```

Then enter the name in the strategy file, never the key itself:

```yaml
config:
  use_sandbox: false
  credentials:
    binance: binance_dca        # reads BINANCE_DCA_API_KEY and BINANCE_DCA_SECRET
```

The name applies to all trades of that exchange in the file. Other exchanges keep their default keys. Names may contain letters, digits and underscores, and are read in upper case.

- **Missing keys:** the trades of that exchange are skipped. The default keys are never used instead.
- **Sandbox:** with `use_sandbox: true`, the variables are `BINANCE_DCA_TESTNET_API_KEY` and `BINANCE_DCA_TESTNET_SECRET`. The name in the strategy file stays `binance_dca`. Kraken checks use the variables without `_TESTNET`.
- **Mistakes:** the whole file is rejected if a setting is invalid, or if it names an exchange that no trade uses.

### Kraken in sandbox mode

Kraken spot has no testnet, but it can check an order without placing it. A sandbox file can therefore mix testnet trades with Kraken checks:

```yaml
config:
  use_sandbox: true

trades:
  - exchange: binance           # placed on the Binance testnet
    symbol: BTC/USDC
    type: limit
    side: buy
    amount: "100 USDC"
    price: mid_price

  - exchange: kraken            # checked by Kraken, not placed
    symbol: BTC/EUR
    type: limit
    side: buy
    amount: "100 EUR"
    price: best_bid
    params:
      validate: true
```

The checks use your real Kraken keys (`KRAKEN_API_KEY` and `KRAKEN_SECRET`), but nothing is placed on Kraken while `use_sandbox` is `true`. Kraken trades without `validate: true` are skipped. Checked trades may use only the params `validate`, `postOnly` and `timeInForce`. A check counts as passed only if Kraken's reply describes the order. Otherwise the tool warns that Kraken did not confirm it.

> **Warning:** With `use_sandbox: false`, a Kraken trade without `validate: true` places a real order. Do not rely on `validate` for other exchanges: they may ignore it and place a real order.

### CoinGecko IDs

CoinGecko identifies coins by ID, not by ticker. BTC, ETH, SOL, BNB, XRP, ADA, DOGE, LINK, USDC and USDT are built in. Add other coins to the strategy file, using the "API ID" from the coin's CoinGecko page:

```yaml
config:
  coingecko_ids:
    AVAX: avalanche-2
```

An entry for a built-in ticker replaces the built-in ID. Trades of coins without an ID are skipped.

## Python API

Use this to run a strategy from your own script, for example on a schedule. `check_balances_and_confirm` only checks the trades; `execute_trades` places the orders.

```python
from crypto_dca import check_balances_and_confirm, execute_trades

validated = check_balances_and_confirm("strategies/weekly.yaml", interactive=False)
if validated and validated.trades:
    execute_trades(validated_config=validated)
```

With `interactive=False` nobody is asked to confirm, and a low balance only logs a warning.

## Development

Create a virtual environment with Python 3.14 in the repository folder:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test,dev]"
python -m pytest
python -m basedpyright
```

While the environment is active, `crypto-dca` runs the code from this repository. Run `deactivate` to leave it.

After pulling changes, run `python -m pip install -e ".[test,dev]"` again to install what the repository now requires. About once a month, run these commands afterwards to also update pip and the other packages:

```bash
python -m pip install --upgrade pip
python -m pip install --upgrade --upgrade-strategy eager --uploaded-prior-to P7D -e ".[test,dev]"
```

The second command skips releases younger than 7 days, in case one is broken or compromised. It does not change `basedpyright`, which is pinned in `pyproject.toml`, and keeps packages within the versions CCXT allows, even if `pip list --outdated` shows newer ones. Run the tests and the type check again afterwards.

The tests mock all exchange and CoinGecko requests. They need no API keys. The whole suite runs in four parallel processes, except on GitHub. Use `python -m pytest -n 0` to run it in one, for example to use a debugger.

To report a problem or propose a change, see [CONTRIBUTING.md](https://github.com/mgt-l/crypto-dca/blob/main/CONTRIBUTING.md).

## License

Licensed under the Apache License, Version 2.0. See `LICENSE` and `NOTICE`. The software is provided without warranty of any kind.
