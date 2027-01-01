# Structure

Where files belong and where to make changes. See `ARCHITECTURE.md` for how the parts work together and `AGENTS.md` for the rules and check commands.

## Directory Layout

```text
src/crypto_dca/
├── __init__.py          public Python API and version
├── __main__.py          python -m crypto_dca
├── cli.py               options, file selection, logging, exit codes
├── config.py            .env loading, cache lifetimes, built-in CoinGecko IDs
└── core/
    ├── execution.py       strategy parsing, funding check, order placement
    ├── exchange_setup.py  CCXT clients, credentials, sandbox and validate-only rules
    ├── pricing_engine.py  tickers, order books, CoinGecko, amounts, price protection
    ├── balances.py        free balances and checks of the replies
    ├── fees.py            fee and price buffer for buy orders
    ├── validation.py      checks of single trades
    ├── debug.py           request times for --verbose
    ├── errors.py          error text without signed URLs
    └── types.py           shared types and CCXT protocols
tests/                   pytest suite, fixtures in conftest.py
examples/                sandbox strategies, checked by tests/test_examples.py
.github/dependabot.yml   weekly updates of GitHub Actions and Python dependencies
.github/lowest_versions.py  prints the minimum versions from pyproject.toml for the workflows
.github/workflows/       tests.yml (tests and type check), dependencies.yml (weekly tests and
                         vulnerability check), publish.yml (PyPI)
.opencode/skills/        agent skills, including the release procedure
pyproject.toml           package metadata, dependencies, tool settings
CONTRIBUTING.md          how to report problems and propose changes
SECURITY.md              supported versions and how to report a vulnerability
```

A local `strategies/` folder and `.env` are private and ignored by Git.

## Code Conventions

- Use absolute imports, such as `from crypto_dca.core.errors import error_text`.
- Start module-private names with an underscore. Write constants and shared caches in upper case.
- Load CCXT with `importlib` and cast it to `CCXTModule`. Declare each CCXT method or error class you use in `core/types.py`.
- Treat YAML values and exchange replies as `object` until checked.
- Log through the module's `logger`. Messages start with `[*]` for progress, `[+]` for success, `[-]` for a problem or skipped trade, `[!]` for an important notice, and `[debug]` for a debug message.
- Pass caught exchange errors through `error_text` before logging them.
- Wrap each new kind of request in `log_request`.

## Where to Add New Code

| Change | Place |
| --- | --- |
| Command-line option | `cli.main` |
| Environment setting | `config.py`, with `get_env_int` for whole numbers |
| Built-in coin | `COINGECKO_IDS` in `config.py` |
| Field under `config` | `_CONFIG_FIELDS` and `parse_strategy_file`, and `ValidatedConfig` if execution needs it |
| Field of a trade | `_TRADE_FIELDS` and `check_trade` in `core/validation.py` |
| Check of a trade | `check_trade` in `core/validation.py`, which runs before both the funding check and execution |
| Check that needs the exchange client | `_funding_need` and `_execute_trade` in `core/execution.py` |
| Price instruction | `calculate_dynamic_price` |
| Amount conversion or price source | `calculate_dynamic_amount`, and `collect_coingecko_requests` if it needs CoinGecko |
| Exchange-specific balance reading | `fetch_free_balances` in `core/balances.py` |
| Order rule or param restriction | `_create_order` in `core/execution.py` |
| Exchange that can only check orders | `VALIDATE_ONLY_EXCHANGES`, after reviewing the Kraken-specific param handling and reply check in `_create_order` |
| Public Python function | `__all__` in `__init__.py` |

## Test Layout

| File | Covers |
| --- | --- |
| `test_main.py` | `cli.py`: file selection, entry point, exit codes |
| `test_config.py`, `test_config_ttl.py` | Built-in IDs, `.env` discovery, cache lifetimes |
| `test_coingecko_ids.py` | Custom CoinGecko IDs in strategies |
| `test_credentials.py` | API keys chosen in the strategy file |
| `test_balances.py` | Balance reads: Coinbase pages, unreadable and incomplete replies |
| `test_exchange_setup.py` | Credentials, sandbox mode, client cache |
| `test_execution.py` | Parsing, CoinGecko requests, funding check, execution |
| `test_order_safety.py` | Unclear replies, order check replies, the post-only retry, market order sizes, invalid values |
| `test_sandbox_mode.py` | Sandbox and live separation, Kraken order checks |
| `test_pricing_engine.py`, `test_fees.py` | Prices, amounts, CoinGecko, fee buffer |
| `test_output.py` | Credentials and debug messages in output, low-funds warnings, CoinGecko key, proxy password |
| `test_examples.py` | Every file in `examples/` |

## Test Conventions

- `conftest.py` disables `.env` loading before the package is imported and clears all shared caches before each test. Add any new cache to `clear_caches`.
- `conftest.py` also runs the whole suite in parallel with `pytest-xdist` from the `dev` extra. Selected files, and all runs on GitHub, use one process. Tests must therefore not depend on their order or on shared files.
- Use `mock_exchange` for a mocked client and `mock_env_vars` for fake keys.
- Patch a name where it is used, such as `crypto_dca.core.execution.initialize_exchange`.
- To test how exchange replies are interpreted, use a real CCXT client with a mocked session, as in `test_order_safety.py` and `test_balances.py`.
