# Architecture

`crypto-dca` reads one YAML strategy, checks prices and balances, and places the orders through CCXT. It runs as a single process with no database or scheduler, and its only state is in-memory caches. See `README.md` for usage and strategy fields, `AGENTS.md` for the rules, and `STRUCTURE.md` for where code belongs.

## Layers

```text
cli.py                      prompts, logging setup, exit codes
└── core/execution.py       parsing, funding check, order placement
    ├── exchange_setup.py   CCXT clients, credentials, sandbox mode
    ├── pricing_engine.py   prices, amounts, price protection, price caches
    ├── balances.py         free balances for the funding check, checks of the replies
    ├── fees.py             fee and price buffer for the funding check
    └── validation.py       checks of single trades
Shared: config.py (settings), core/errors.py (safe messages), core/debug.py (request
        times), core/types.py (types)
```

Imports point downward. Nothing in `core/` imports `cli.py`.

## Entry Points

- **CLI:** the `crypto-dca` command and `python -m crypto_dca` both call `cli.main`. It selects a file, then calls `check_balances_and_confirm` and `execute_trades`.
- **Python API:** the names exported by `crypto_dca/__init__.py`. `execute_trades(validated_config=...)` takes the result of the funding check. `execute_trades(config_file=...)` parses the file itself and places orders without a funding check or confirmation.

## Key Abstractions

- `ValidatedConfig`: the accepted trades, the sandbox flag, the CoinGecko mapping and the credentials names, passed from the funding check to execution.
- `Trade`: a plain dictionary from YAML. Its values stay untrusted until checked.
- `Exchange` and `CCXTModule`: protocols that describe the parts of untyped CCXT this package uses.

## Order Path

1. `parse_strategy_file` reads the YAML and returns the sandbox flag, trades, CoinGecko mapping and credentials names.
2. `_drop_invalid_trades` and then `_drop_unvalidated_trades` remove unacceptable trades with a warning. The former also turns a `price` in quotes into a number, and puts the exchange and side in lower case. It runs first, so that a sandbox Kraken trade with a misspelled `params` gets a warning that names the field.
3. `_prefetch_coingecko` requests all needed CoinGecko prices at once, because each request without an API key is followed by a pause. Exchange prices are fetched when a trade needs them, and cached.
4. `_calculate_requirements` calculates each amount and adds up the needs per exchange and coin. `_check_balances` compares them with free balances. If a balance is unreadable or incomplete, all trades of that exchange are dropped. A low balance only warns.
5. `check_balances_and_confirm`, which runs steps 1 to 5, shows the warnings. The user confirms, aborts or reloads. Reloading starts again at step 1. `interactive=False` skips the prompt.
6. `execute_trades` repeats steps 2 and 3, recalculates amounts and limit prices, and sends the orders one at a time in file order. `_execute_trade` handles one trade and sends its order through `_create_order`.

## Balance Reads

`fetch_free_balances` makes one CCXT balance call per exchange. CCXT reads all pages of Coinbase accounts, but only from the v3 endpoint, which is therefore selected with a param. CCXT reads a blank, HTML or cut-off reply as an empty balance, which would look like missing funds. During the call, `_checked_replies` therefore refuses replies that are not a JSON object or list on every exchange, and stops after 10 replies, because CCXT has no page limit. A result that still says `has_next` is refused too. `_compare_balance` refuses a needed balance that is not a finite number.

The client's reply hook is replaced during the call, so another thread must not use the same client meanwhile. The funding check reads each client once and finishes before any order is sent.

Errors in valid JSON are not detected, because the check only looks for JSON and remaining pages:

- **Any exchange:** a reply without the expected fields, such as `{}`, counts as no funds.
- **Coinbase:** an account repeated on two pages is counted twice, and a page without a valid `has_next` counts as the last one. CCXT leaves out accounts without a known `type`, an `available_balance` or a `hold` field.

A negative balance counts as a low balance. A wrong balance can cause a wrong warning or hide one, but it never changes the size of an order.

## Strategy Validation

A YAML syntax error, a duplicate key or an invalid file structure, including a `use_sandbox` value that is not a boolean or an unknown field under `config`, raises `ValueError` and stops the whole file. A problem in one trade skips only that trade. `validation.check_trade` refuses fields outside `_TRADE_FIELDS`, because a misspelled safety setting would otherwise be ignored, and checks exchange, symbol format, side, type, CoinGecko mapping, amount, price, deviation limit and params. It runs in both `check_balances_and_confirm` and `execute_trades`, because either function can be the entry point. Names inside `params` go to CCXT without a spelling check. CCXT decides whether the exchange has the symbol. A limit order needs a price, and a market order must have neither a price nor a param that changes its size (`_MARKET_SIZE_PARAMS`).

## Sandbox and Live Modes

`initialize_exchange` selects the credentials and client. If it returns no client, the exchange's trades are skipped. A name under `config.credentials` replaces `<EXCHANGE>` in the table, without a fallback to the default keys. `_parse_credentials` stops the file on any mistake, because orders could otherwise go to the wrong account, and never shows the name, because it could be a key that was entered by mistake.

| Strategy | Keys | Result |
| --- | --- | --- |
| `use_sandbox: true` | `<EXCHANGE>_TESTNET_*` | Testnet orders. No client is returned if keys are missing or CCXT cannot enable sandbox mode. |
| `use_sandbox: true`, exchange in `VALIDATE_ONLY_EXCHANGES` (Kraken) | `<EXCHANGE>_*` | Order checks only. The live account is also read for balances and fees. |
| `use_sandbox: false` | `<EXCHANGE>_*` | Real orders, except Kraken trades with `validate: true`, which are only checked. |

## Order Safety Enforcement

- **One exit:** `_create_order` contains the only call to CCXT's `create_order`. It raises `_OrderRefused` before sending if the params enable CCXT's own retries, if a sandbox Kraken order lacks `validate: true`, or if an order check has params outside `_ORDER_CHECK_PARAMS`.
- **Success:** an order needs an ID in the reply. Without one, `_create_order` raises `BadResponse`, and the outcome counts as unknown. Order checks return no ID and pass only if the reply contains Kraken's description of the order (`info.descr.order`). Otherwise the check is reported as not confirmed.
- **One retry:** `_execute_trade` resends only a `mid_price` order with `postOnly` that `_is_post_only_rejection` recognizes as refused. It uses `best_bid` for buys or `best_ask` for sells from a new order book, once, or skips the retry if that book is unavailable, and also goes through `_create_order`.
- **Unknown outcome:** `_report_order_error` says that nothing was placed only for local refusals, insufficient funds and failed order checks. Every other error warns that the order may have been placed, because CCXT error types do not reliably separate rejections from timeouts. Ctrl-C during an order shows the same warning and then stops the run.

## Pricing and Sizing

`calculate_dynamic_amount` converts a spend amount with the pair's own ticker, then another pair on the same exchange, then CoinGecko. It also applies price protection: the ticker's bid/ask midpoint, or its last price, is compared with CoinGecko, and only a deviation against the user blocks the trade. The order's own limit price is not part of that comparison. `calculate_dynamic_price` reads `best_bid`, `best_ask` and `mid_price` from the order book. Amounts and order-book prices are rounded to the exchange's precision; the value of a fixed price is not changed.

CCXT can turn the price of a market order into a different order size, so `_order_price` returns none. The exception is a market buy on an exchange whose CCXT options contain `createMarketBuyOrderRequiresPrice`, such as Coinbase or Bybit. It gets the last price from the ticker, and CCXT sends amount times price as the amount to spend. A few exchanges list the setting but take the coin amount, such as OKX. There, CCXT ignores the price.

## Caches

| Cache | Content | Lifetime |
| --- | --- | --- |
| `EXCHANGE_INSTANCES` | CCXT clients by exchange, credential prefix, mode and key hash | `EXCHANGE_INSTANCE_TTL` |
| `TICKER_CACHE` | Tickers | `TICKER_CACHE_TTL` |
| `ORDERBOOK_CACHE` | Order books | `ORDERBOOK_CACHE_TTL` |
| `PRICE_CACHE` | CoinGecko prices | Until the process ends |

`_market_id` keeps testnet and production prices apart. Execution reuses prices from the funding check while they are cached, except that the post-only retry replaces the cached order book, and reloading a strategy does not clear them. `config.py` loads `.env` and reads the lifetimes once, on import. Without a CoinGecko key, each successful CoinGecko request is followed by a pause for the rate limit.

## Logging and Credentials

`cli.main` sets the log levels. `--quiet` keeps warnings and errors, while prompts and the file list are always shown. `--verbose` enables DEBUG only for the `crypto_dca` logger, and `urllib3` is limited to errors, because CCXT and `urllib3` can log keys and signed URLs. `debug.log_request` logs the operation, duration and error type of each request, but never the error text. `errors.error_text` removes query strings from URLs in exchange errors. The CoinGecko key is sent only as a header and is checked first, so that a malformed key cannot appear in an error. For the same reason, `_check_proxy` refuses a malformed proxy URL.

## Exit Codes

- `0`: the run finished or the user quit or aborted. This includes skipped trades and failed or uncertain orders. Results of individual orders appear only in the log; `execute_trades` returns nothing.
- `1`: the strategy folder is missing or has no YAML files, or the file has a YAML syntax error, a duplicate key or an invalid structure. Uncaught errors also end with `1` and a traceback.
- `2`: invalid command-line options, from `argparse`.
- `130`: Ctrl-C. Before the trades are executed, Python also shows a traceback.
