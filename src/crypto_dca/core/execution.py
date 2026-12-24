import logging
import re
import yaml
import importlib
from concurrent.futures import ThreadPoolExecutor, as_completed, Future
from collections.abc import Mapping
from typing import NamedTuple, cast, override
from crypto_dca.config import COINGECKO_IDS
from crypto_dca.core.balances import fetch_free_balances
from crypto_dca.core.errors import error_text
from crypto_dca.core.exchange_setup import (
    VALIDATE_ONLY_EXCHANGES,
    initialize_exchange,
    is_supported_exchange,
    is_validate_only,
)
from crypto_dca.core.fees import estimate_buy_buffer
from crypto_dca.core.pricing_engine import (
    calculate_dynamic_amount,
    calculate_dynamic_price,
    fetch_last_price,
    prefetch_coingecko_prices,
    prefetch_tickers,
    is_valid_symbol
)
from crypto_dca.core.types import CCXTModule, Exchange, Number, Trades
from crypto_dca.core.validation import MARKET_BUY_PRICE_SETTING, check_trade_values


ccxt: CCXTModule = cast(
    CCXTModule, cast(object, importlib.import_module("ccxt"))
)

logger = logging.getLogger(__name__)

class ValidatedConfig(NamedTuple):
    """Configuration object containing validated trades and config flags."""
    trades: Trades
    use_sandbox: bool
    coingecko_ids: Mapping[str, str] = COINGECKO_IDS


# Slugs are joined into a comma-separated CoinGecko query.
_COINGECKO_SLUG = re.compile(r"[a-z0-9-]+")


def _merge_coingecko_ids(overrides: object) -> dict[str, str]:
    """Return the default CoinGecko mapping extended by a strategy's validated entries."""
    if not isinstance(overrides, Mapping):
        raise ValueError("Invalid strategy file: 'config.coingecko_ids' must be a mapping.")

    custom: dict[str, str] = {}
    for ticker, slug in cast(Mapping[object, object], overrides).items():
        # YAML reads unquoted tickers such as ON, NO or 123 as non-strings.
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError(
                "Invalid strategy file: 'config.coingecko_ids' tickers must be non-empty "
                + f"strings, got {ticker!r}. Try putting the ticker in quotes."
            )
        if not isinstance(slug, str) or not _COINGECKO_SLUG.fullmatch(slug):
            raise ValueError(
                f"Invalid strategy file: 'config.coingecko_ids' entry {ticker!r} must be a "
                + f"CoinGecko ID of lowercase letters, digits and hyphens, got {slug!r}."
            )
        key = ticker.strip().upper()
        if key in custom:
            raise ValueError(
                f"Invalid strategy file: 'config.coingecko_ids' lists {key!r} more than once."
            )
        custom[key] = slug
    return {**COINGECKO_IDS, **custom}


def _yaml_error_text(error: yaml.YAMLError, text: str) -> str:
    """Describe a YAML syntax error by its line, without quoting the file."""
    if isinstance(error, yaml.reader.ReaderError):
        line = text.count("\n", 0, cast(int, error.position)) + 1
        return f"character #x{cast(int, error.character):04x} is not allowed, in line {line}"
    if not isinstance(error, yaml.MarkedYAMLError):
        return "the file could not be read"
    message = error.problem or "the file could not be read"
    line = error.problem_mark.line + 1 if error.problem_mark else None
    if line:
        message += f", in line {line}"
    # An unclosed quote, for example, is only noticed at the end of the file.
    if error.context and error.context_mark and error.context_mark.line + 1 != line:
        message += f" ({error.context} that starts in line {error.context_mark.line + 1})"
    return message


class _StrategyLoader(yaml.SafeLoader):
    """Refuse duplicate keys, of which PyYAML would silently use the last one."""

    @override
    def compose_mapping_node(self, anchor: object) -> yaml.MappingNode:
        # Checked here, because a merge key (<<) is resolved later and may repeat a key.
        node = super().compose_mapping_node(cast(dict[object, yaml.Node], anchor))
        seen: set[str] = set()
        for key, _ in cast(list[tuple[yaml.Node, yaml.Node]], node.value):
            if not isinstance(key, yaml.ScalarNode):
                continue
            name = cast(str, key.value)
            if name in seen:
                raise yaml.MarkedYAMLError(
                    problem=f"the key {name!r} appears more than once", problem_mark=key.start_mark
                )
            seen.add(name)
        return node


def parse_strategy_file(config_file: str) -> tuple[bool, Trades, dict[str, str]]:
    """Return the sandbox flag, trades, and CoinGecko mapping."""
    with open(config_file, 'r') as file:
        text = file.read()
    try:
        data: object = cast(object, yaml.load(text, Loader=_StrategyLoader))
    except yaml.YAMLError as e:
        # The original error quotes the file, which a traceback would show.
        raise ValueError(
            f"Invalid strategy file: YAML syntax error: {_yaml_error_text(e, text)}."
        ) from None
    except ValueError as e:
        # For example an impossible date, for which PyYAML gives no line.
        raise ValueError(f"Invalid strategy file: a value could not be read: {e}.") from None

    if not isinstance(data, Mapping) or 'trades' not in data:
        raise ValueError(
            "Invalid strategy file. Expected current format: a mapping containing a 'trades' list."
        )

    data_dict = cast(Mapping[str, object], data)
    config_value = data_dict.get('config', {})
    if not isinstance(config_value, Mapping):
        raise ValueError("Invalid strategy file: 'config' must be a mapping.")

    trades_value = data_dict.get('trades')
    if not isinstance(trades_value, list):
        raise ValueError("Invalid strategy file: 'trades' must be a list.")

    trades: Trades = []
    for trade in cast(list[object], trades_value):
        if not isinstance(trade, Mapping):
            raise ValueError("Invalid strategy file: each entry in 'trades' must be a mapping.")
        trades.append(cast(dict[str, object], trade))

    config = cast(Mapping[str, object], config_value)
    use_sandbox = config.get('use_sandbox', True)
    # A blank or misspelled value must never select production.
    if not isinstance(use_sandbox, bool):
        raise ValueError(
            "Invalid strategy file: 'config.use_sandbox' must be true or false, "
            + f"got {use_sandbox!r}."
        )
    coingecko_ids = _merge_coingecko_ids(config.get('coingecko_ids', {}))

    return use_sandbox, trades, coingecko_ids

def collect_prefetch_requirements(
    trades: Trades,
) -> tuple[list[tuple[str, str]], dict[str, set[str]]]:
    """Scans a list of trades and collects both CoinGecko and Ticker requirements.
    
    This prediction allows us to batch network requests into single API calls per
    provider/exchange, minimizing total latency.

    Two scenarios trigger a CoinGecko lookup:
      1. Sanity check (max_price_deviation is set) — needs (base_coin, quote_coin)
      2. Dynamic amount in a non-base currency — needs (base_coin, target_currency)

    Three scenarios trigger an Exchange Ticker prefetch:
      1. Sanity check (max_price_deviation) - needs the execution pair ticker
      2. Dynamic amount sizing (Level 1 or Level 2) - needs native or alt-native tickers
      3. Pre-trade balance check (Buy orders) - needs tickers to estimate cost in quote currency
    
    :param trades: List of trade dicts from the YAML strategy file.
    :returns: A tuple of (cg_requests, ticker_requests) where ticker_requests is
              a dictionary mapping exchange IDs to sets of required symbols.
    """
    cg_requests: set[tuple[str, str]] = set()
    ticker_requests: dict[str, set[str]] = {}  # exchange_id -> set(symbols)

    for trade in trades:
        # The funding check and execution warn about malformed trades and skip them.
        symbol = trade.get('symbol')
        raw_exch_id = trade.get('exchange')
        if not isinstance(symbol, str) or not is_valid_symbol(symbol):
            continue
        if not isinstance(raw_exch_id, str) or not raw_exch_id:
            continue
        exch_id = raw_exch_id.lower()

        raw_side = trade.get('side')
        if not isinstance(raw_side, str) or raw_side.lower() not in ['buy', 'sell']:
            continue
        side = raw_side.lower()

        if exch_id not in ticker_requests:
            ticker_requests[exch_id] = set()

        base_coin, quote_coin = symbol.split('/')
        amount_config = trade.get('amount')

        # Sanity check requires both CoinGecko global price and exchange ticker
        if trade.get('max_price_deviation') is not None:
            cg_requests.add((base_coin, quote_coin))
            ticker_requests[exch_id].add(symbol)

        # Dynamic amount sizing — parse target currency to determine price source
        if isinstance(amount_config, str):
            try:
                parts = amount_config.strip().split()
                if len(parts) >= 2:
                    target_currency = parts[1].upper()
                    if target_currency == quote_coin:
                        ticker_requests[exch_id].add(symbol)
                    elif target_currency != base_coin:
                        # Alternate pair or CoinGecko fallback needed
                        ticker_requests[exch_id].add(f"{base_coin}/{target_currency}")
                        cg_requests.add((base_coin, target_currency))
            except (IndexError, ValueError):
                pass

        # Buy orders with dynamic prices need ticker for cost estimation
        if side == 'buy' and not isinstance(trade.get('price'), (int, float)):
             ticker_requests[exch_id].add(symbol)

    return list(cg_requests), ticker_requests


def get_exchange(
    exch_id: str,
    use_sandbox: bool,
    exchanges: dict[str, Exchange | None],
    exch_messages: dict[str, list[str]] | None,
) -> Exchange | None:
    """Return a cached exchange instance or initialize a new one.
    
    The `exch_id` string is passed to `initialize_exchange()` which uses
    `exchange_id` as its parameter name. Both refer to the same exchange
    identifier (e.g. "binance"). The local `exchanges` dict provides
    request-scope caching, while `initialize_exchange()` maintains a
    global TTLCache for cross-request reuse.
    """
    if exch_id not in exchanges:
        if is_validate_only(exch_id, use_sandbox):
            result = cast(object, initialize_exchange(exch_id, use_sandbox, validate_only=True))
        else:
            result = cast(object, initialize_exchange(exch_id, use_sandbox))
        if isinstance(result, tuple):
            exchange, messages = cast(tuple[Exchange | None, list[str]], result)
            exchanges[exch_id] = exchange
            if exch_messages is not None and messages:
                exch_messages[exch_id] = messages
        else:
            exchanges[exch_id] = cast(Exchange | None, result)
    return exchanges[exch_id]


def _log_exchange_messages(
    exch_id: str,
    exchanges: dict[str, Exchange | None],
    exch_messages: dict[str, list[str]],
) -> None:
    """Log an exchange's setup messages once, as warnings if its trades will be skipped."""
    level = logging.INFO if exchanges.get(exch_id) else logging.WARNING
    for msg in exch_messages.pop(exch_id, []):
        logger.log(level, msg)


# CCXT gives most post-only rejections a general type, so the message must identify them.
# Coinbase repeats the order in its replies, so a quoted field or value such as "post_only"
# does not count on its own.
_POST_ONLY_TERM = r"(?:post[\s_-]?only|limit[\s_-]?maker)"
_POST_ONLY_REJECTION = re.compile(
    rf"(?<![\"']){_POST_ONLY_TERM}|{_POST_ONLY_TERM}(?![\"'\\])|would immediately (?:match|execute)",
    re.IGNORECASE,
)


def _is_post_only_rejection(error: Exception) -> bool:
    """Return whether the exchange refused an order because it would not have been a maker order."""
    # The request URL can contain "LIMIT_MAKER", so match only the text without it.
    return isinstance(error, ccxt.OrderImmediatelyFillable) or (
        isinstance(error, ccxt.ExchangeError)
        and _POST_ONLY_REJECTION.search(error_text(error)) is not None
    )


def _has_validate_flag(params: object) -> bool:
    return (
        isinstance(params, Mapping)
        and cast(Mapping[str, object], params).get('validate') is True
    )


def _is_order_check(exchange_id: str, params: object) -> bool:
    """Return whether the exchange only checks an order with these params."""
    return exchange_id.lower() in VALIDATE_ONLY_EXCHANGES and _has_validate_flag(params)


def _drop_unvalidated_trades(trades: Trades, use_sandbox: bool) -> Trades:
    """Return the trades without those that would place a real order in sandbox mode."""
    accepted: Trades = []
    for trade in trades:
        exch_id = str(trade.get('exchange'))
        if is_validate_only(exch_id, use_sandbox) and not _has_validate_flag(trade.get('params')):
            name = exch_id.capitalize()
            logger.warning(
                f"[-] SKIPPED: {trade.get('symbol')} on {name}. {name} has no testnet, so in "
                + "sandbox mode its trades need 'validate: true' under 'params'."
            )
        else:
            accepted.append(trade)
    return accepted


def _drop_invalid_trades(trades: Trades) -> Trades:
    """Return the trades without those that have an invalid value, such as a negative amount.

    A price in quotes is returned as a number.
    """
    accepted: Trades = []
    for trade in trades:
        try:
            checked_trade = check_trade_values(trade)
        except ValueError as e:
            logger.warning(
                f"[-] SKIPPED: {trade.get('symbol')} on {str(trade.get('exchange')).capitalize()}. {e}"
            )
        else:
            accepted.append(checked_trade)
    return accepted


# Other params, such as a percentage price, make CCXT send Kraken a JSON body. The
# validate flag would then be a JSON string instead of a boolean.
_ORDER_CHECK_PARAMS = frozenset({'validate', 'postOnly', 'timeInForce'})


def _is_check_confirmed(order: Mapping[str, object]) -> bool:
    """Return whether the reply contains Kraken's description of the checked order.

    CCXT can turn a blank or unreadable reply into an order without one.
    """
    info = order.get('info')
    descr = cast(Mapping[str, object], info).get('descr') if isinstance(info, Mapping) else None
    text = cast(Mapping[str, object], descr).get('order') if isinstance(descr, Mapping) else None
    return isinstance(text, str) and bool(text.strip())


class _OrderRefused(Exception):
    """An order was refused locally and never sent to the exchange."""


def _create_order(
    exchange: Exchange,
    exchange_id: str,
    use_sandbox: bool,
    *,
    symbol: str,
    type: str,
    side: str,
    amount: Number,
    price: object,
    params: Mapping[str, object],
) -> str:
    """Submit an order and return the success message.

    Every order goes through here, so that a validate-only exchange never receives one
    without its validate flag, and CCXT never sends one twice.
    """
    # CCXT would resend the order by itself after a timeout, although it may have been placed.
    # It accepts the option under both names.
    for name in ("maxRetriesOnFailure", "defaultMaxRetriesOnFailure"):
        if name in params:
            raise _OrderRefused(f"The param {name} could place an order more than once. Remove it.")
    validate_only = is_validate_only(exchange_id, use_sandbox)
    is_order_check = _is_order_check(exchange_id, params)
    if validate_only and not is_order_check:
        raise _OrderRefused("Refusing to place a real order in sandbox mode.")
    if is_order_check:
        unsupported = sorted(str(key) for key in params.keys() - _ORDER_CHECK_PARAMS)
        if unsupported:
            raise _OrderRefused(
                f"{exchange_id.capitalize()} order checks support only the params "
                + f"{', '.join(sorted(_ORDER_CHECK_PARAMS))}. Remove: {', '.join(unsupported)}."
            )
        # CCXT would encode True as "True", but Kraken documents "true".
        params = {**params, 'validate': 'true'}

    order = exchange.create_order(
        symbol=symbol, type=type, side=side, amount=amount, price=price, params=params
    )
    if is_order_check:
        if not _is_check_confirmed(order):
            raise ccxt.BadResponse("The reply does not describe the checked order.")
        return "Order check passed. No order was placed."
    order_id = order.get('id')
    if order_id:
        return f"Order ID: {order_id}"
    # CCXT can turn a blank or unreadable reply into an order without an ID.
    raise ccxt.BadResponse("The exchange returned no order ID.")


def _short_error_text(error: Exception) -> str:
    # An error page can be long enough to hide the warning.
    return " ".join(error_text(error).split())[:300]


def _report_order_error(
    error: Exception, exchange_id: str, side: str, symbol: str, params: Mapping[str, object]
) -> None:
    """Warn about a failed order without claiming that it was not placed.

    CCXT's error types do not reliably tell a rejection from a timeout.
    """
    name = exchange_id.capitalize()
    order = f"{side.upper()} {symbol}"
    if isinstance(error, _OrderRefused):
        logger.warning(f"[-] SKIPPED: {symbol} on {name}. {error}")
    else:
        if isinstance(error, ccxt.InsufficientFunds):
            logger.warning(f"[-] SKIPPED: Insufficient funds for {order} on {name}.")
        elif _is_order_check(exchange_id, params):
            logger.warning(
                f"[-] {name} did not confirm the order check for {order}. No order was placed."
            )
        else:
            logger.warning(
                f"[-] The {order} order on {name} may or may not have been placed. "
                + "Check the exchange before running again."
            )
        logger.warning(f"    Details: {_short_error_text(error)}")
    logger.info("")
    logger.info("="*45)


def check_balances_and_confirm(config_file: str, *, interactive: bool = True) -> ValidatedConfig | None:
    """Calculates required funds for all trades and compares against actual balances."""
    
    while True:
        # Reload on each iteration to support 'r' (re-check) without restarting
        use_sandbox, trades, coingecko_ids = parse_strategy_file(config_file)

        valid_trades: Trades = []
        logger.info("="*45)
        logger.info("📊 PRE-TRADE FUNDING CHECK")
        logger.info("="*45)

        requirements: dict[str, dict[str, Number]] = {}
        # Request-scope cache; shares global TTLCache via initialize_exchange()
        exchanges: dict[str, Exchange | None] = {}
        
        insufficient_funds = False
        accepted_trades = _drop_invalid_trades(_drop_unvalidated_trades(trades, use_sandbox))
        config_errors = len(accepted_trades) < len(trades)
        trades = accepted_trades
        balance_error_exchanges: set[str] = set()

        # Batch all required price lookups before entering the trade loop
        cg_requests, ticker_reqs_by_exch = collect_prefetch_requirements(trades)

        # Parallelize CoinGecko and Ticker prefetching
        with ThreadPoolExecutor() as executor:
            futures_to_info: dict[Future[object], tuple[str, str | None]] = {}
            if cg_requests:
                f = cast(Future[object], executor.submit(prefetch_coingecko_prices, cg_requests, coingecko_ids))
                futures_to_info[f] = ("cg", None)

            exch_messages: dict[str, list[str]] = {}
            for exch_id, symbols in ticker_reqs_by_exch.items():
                exchange = get_exchange(exch_id, use_sandbox, exchanges, exch_messages)
                if exchange:
                    f = cast(Future[object], executor.submit(prefetch_tickers, exchange, list(symbols)))
                    futures_to_info[f] = ("ticker", exch_id)
                else:
                    _log_exchange_messages(exch_id, exchanges, exch_messages)

            results: dict[str, object] = {}
            ticker_warnings: dict[str, str] = {}
            for future in as_completed(futures_to_info):
                type, exch_id = futures_to_info[future]
                try:
                    result = future.result()
                except Exception as e:
                    if type == "ticker" and exch_id:
                        _log_exchange_messages(exch_id, exchanges, exch_messages)
                    logger.warning(f"Prefetch task failed: {error_text(e)}")
                    continue

                if type == "ticker" and exch_id:
                    _log_exchange_messages(exch_id, exchanges, exch_messages)

                try:
                    if result:
                        if type == "cg":
                            cg_result = cast(list[str], result)
                            results["cg"] = cg_result
                            logger.info(f"[+] Successfully cached {len(cg_result)} CoinGecko price(s): {', '.join(cg_result)}.")
                            logger.info("")
                        elif type == "ticker" and exch_id:
                            symbols, warning = cast(tuple[list[str], str | None], result)
                            results[exch_id] = symbols
                            if warning:
                                ticker_warnings[exch_id] = warning

                            requested_count = len(ticker_reqs_by_exch[exch_id])
                            logger.info(f"[*] Prefetching {requested_count} price(s) on {exch_id.capitalize()}...")
                            if warning:
                                logger.warning(f"[-] Ticker prefetch failed for {exch_id.capitalize()}: {warning}.")
                            if symbols:
                                pairs_str = ', '.join(symbols)
                                logger.info(f"[+] Successfully cached {len(symbols)} price(s) on {exch_id.capitalize()}: {pairs_str}.")
                                logger.info("")
                except Exception as e:
                    logger.warning(f"Prefetch task failed: {error_text(e)}")

        for i, trade in enumerate(trades):
            if i > 0:
                logger.info("")
            # Reject unsupported or malformed exchange IDs
            raw_exch_id = cast(str | None, trade.get('exchange'))
            if not is_supported_exchange(raw_exch_id):
                logger.warning(f"[-] SKIPPED: Invalid or unsupported exchange ID '{raw_exch_id or ''}'.")
                config_errors = True
                continue

            # Normalize to lowercase for consistent cache key matching
            # with initialize_exchange() which expects the same format
            exch_id = cast(str, raw_exch_id).lower()
            exchange = get_exchange(exch_id, use_sandbox, exchanges, exch_messages)
            _log_exchange_messages(exch_id, exchanges, exch_messages)
            if not exchange: 
                config_errors = True
                continue

            if exch_id not in requirements:
                requirements[exch_id] = {}

            symbol = trade.get('symbol')
            if not is_valid_symbol(symbol):
                logger.warning(f"[-] SKIPPED: Invalid symbol format '{symbol}' for {exch_id.capitalize()}. Expected 'BASE/QUOTE'.")
                config_errors = True
                continue

            symbol = cast(str, symbol)
            base_coin, quote_coin = symbol.split('/')

            # Validate side to prevent crashes from missing/invalid config
            raw_side = trade.get('side')
            if not isinstance(raw_side, str) or raw_side.lower() not in ['buy', 'sell']:
                logger.warning(f"[-] SKIPPED: Invalid or missing side '{raw_side}' for {symbol} on {exch_id.capitalize()}.")
                config_errors = True
                continue
            side = raw_side.lower()

            # Validate order type to prevent API rejections
            order_type = trade.get('type')
            if order_type not in ['limit', 'market']:
                logger.warning(f"[-] SKIPPED: Type must be 'limit' or 'market', got '{order_type}' for {symbol} on {exch_id.capitalize()}.")
                config_errors = True
                continue

            raw_amount_config = trade.get('amount')

            # Missing CoinGecko mapping prevents price lookups
            if base_coin.upper() not in coingecko_ids:
                logger.error(f"[-] Error: '{base_coin}' not found in CoinGecko mapping. Add its CoinGecko ID under config.coingecko_ids in the strategy file.")
                config_errors = True
                continue

            max_deviation = cast(Number | str | None, trade.get('max_price_deviation'))
            
            # Calculate trade amount (includes deviation sanity check)
            try:
                amount = calculate_dynamic_amount(exchange, symbol, raw_amount_config, side, max_deviation, coingecko_ids)
            except Exception as e:
                logger.error(f"[-] Error calculating dynamic amount for {symbol}: {error_text(e)}")
                config_errors = True
                continue

            if side == 'sell':
                # Sell orders require the base coin
                requirements[exch_id][base_coin] = requirements[exch_id].get(base_coin, 0.0) + amount
                
            elif side == 'buy':
                # Buy orders require the quote coin
                price_config = trade.get('price')
                is_fixed_price = isinstance(price_config, (int, float))
                if is_fixed_price:
                    estimated_price = price_config
                else:
                    try:
                        estimated_price = fetch_last_price(exchange, symbol)
                    except Exception as e:
                        logger.warning(
                            f"[-] SKIPPED: Could not get the price of {symbol} on {exch_id.capitalize()}: {error_text(e)}"
                        )
                        config_errors = True
                        continue

                buffer = estimate_buy_buffer(
                    exchange,
                    symbol,
                    cast(str, order_type),
                    trade.get('params'),
                    is_fixed_price=is_fixed_price,
                )
                cost: Number = amount * estimated_price * (1 + buffer)
                requirements[exch_id][quote_coin] = requirements[exch_id].get(quote_coin, 0.0) + cost

            # Only trades that passed every check above are offered for execution
            valid_trades.append(trade)

        if requirements or config_errors:
            logger.info("")
            logger.info("="*45)

        # 2. Compare Requirements vs. Actual Free Balances (Parallelized)
        def fetch_and_check(
            exch_id: str, reqs: dict[str, Number]
        ) -> tuple[str, list[str], bool, bool]:
            exch_errors = False
            exch_insufficient = False
            results: list[str] = []
            try:
                exchange = cast(Exchange, exchanges[exch_id])
                free_balances = fetch_free_balances(exchange)
                for coin, needed in reqs.items():
                    available = cast(Number, free_balances.get(coin, 0.0))
                    status = "✅  OK" if available >= needed else "❌ INSUFFICIENT"
                    if available < needed: 
                        exch_insufficient = True
                    results.append(f"  {coin}: Needed ~{needed:.4f} | Available: {available:.4f} | {status}")
            except Exception as e:
                name = exch_id.capitalize()
                results.append(
                    f"  [-] SKIPPED: All trades on {name}. Failed to fetch balance for {name}: {error_text(e)}"
                )
                exch_errors = True
            return exch_id, results, exch_insufficient, exch_errors

        with ThreadPoolExecutor() as executor:
            balance_futures = [executor.submit(fetch_and_check, eid, r) for eid, r in requirements.items()]
            for future in as_completed(balance_futures):
                eid, res_lines, e_insufficient, e_errors = future.result()
                logger.info("")
                logger.info(f"[{eid.capitalize()}]")
                for line in res_lines:
                    logger.log(logging.WARNING if e_errors else logging.INFO, line)
                if e_errors:
                    # These trades are skipped, so a low balance no longer matters.
                    config_errors = True
                    balance_error_exchanges.add(eid)
                elif e_insufficient:
                    insufficient_funds = True

        if balance_error_exchanges:
            # Never allow a trade through to execution when its balance page set
            # could not be read completely, even if the user confirms the warning.
            valid_trades = [
                trade
                for trade in valid_trades
                if cast(str, trade.get('exchange', '')).lower() not in balance_error_exchanges
            ]

        logger.info("")
        logger.info("="*45)

        # 3. Final Warning and Prompt
        if insufficient_funds or config_errors:
            logger.warning("⚠️  WARNING: Pre-trade checks found issues:")
            if insufficient_funds:
                logger.warning("   - Insufficient funds detected for one or more trades.")
                logger.warning(
                    "     If you proceed, their orders will still be sent. The exchange may reject some or all of them."
                )
            if config_errors:
                logger.warning("   - Configuration or API errors detected (e.g., missing CoinGecko IDs).")
                logger.warning("     If you proceed, the affected trades will be skipped.")
        
        if not interactive:
            return ValidatedConfig(
                trades=valid_trades,
                use_sandbox=use_sandbox,
                coingecko_ids=coingecko_ids,
            )

        count = f"{len(valid_trades)} trade{'' if len(valid_trades) == 1 else 's'}"
        mode = "sandbox" if use_sandbox else "REAL ORDERS"
        user_input = input(
            f"\nProceed with {count} ({mode})? (Press Enter or 'y' to continue, "
            + "'n' to abort, 'r' to reload yaml file and re-check): "
        ).strip().lower()
        
        if user_input in ['', 'y', 'yes']:
            # Returns ValidatedConfig object containing trades and config flags
            return ValidatedConfig(
                trades=valid_trades,
                use_sandbox=use_sandbox,
                coingecko_ids=coingecko_ids,
            )
        elif user_input == 'r':
            logger.info("[*] Re-fetching live balances...")
            continue
        else:
            return None

def _uses_market_buy_price(exchange: Exchange) -> bool:
    """Return whether CCXT can calculate what a market buy order spends from a price.

    The value of the setting does not matter: Bybit declares False, but for its classic accounts
    CCXT would send the coin amount as the amount to spend if it got no price.
    """
    nested = exchange.options.get("createOrder")
    return MARKET_BUY_PRICE_SETTING in exchange.options or (
        isinstance(nested, Mapping) and MARKET_BUY_PRICE_SETTING in nested
    )


def execute_trades(
    config_file: str | None = None,
    validated_config: ValidatedConfig | None = None,
):
    """Reads the trade config and executes orders with robust error handling and fallback logic.

    Args:
        config_file: Optional path to the strategy YAML config file.
                  Used when validated_config is not provided.
        validated_config: Optional ValidatedConfig from check_balances_and_confirm.
                     If provided, extracts trades and config flags directly.
    """
    if validated_config is not None:
        use_sandbox = validated_config.use_sandbox
        trades = validated_config.trades
        coingecko_ids = validated_config.coingecko_ids
    elif config_file is not None:
        use_sandbox, trades, coingecko_ids = parse_strategy_file(config_file)
    else:
        raise ValueError("Either config_file or validated_config must be provided.")

    trades = _drop_invalid_trades(_drop_unvalidated_trades(trades, use_sandbox))

    # Batch all price lookups before execution
    cg_requests, ticker_reqs_by_exch = collect_prefetch_requirements(trades)

    # Request-scope cache; shares global TTLCache via initialize_exchange()
    exchanges: dict[str, Exchange | None] = {}
    exch_messages: dict[str, list[str]] = {}

    # 1. Prefetch everything before starting execution loop (Parallelized)
    logger.info("")
    with ThreadPoolExecutor() as executor:
        futures_to_exchange: dict[Future[object], str | None] = {}
        if cg_requests:
            future = cast(Future[object], executor.submit(prefetch_coingecko_prices, cg_requests, coingecko_ids))
            futures_to_exchange[future] = None

        for exch_id, symbols in ticker_reqs_by_exch.items():
            exchange = get_exchange(exch_id, use_sandbox, exchanges, exch_messages)
            if exchange:
                future = cast(Future[object], executor.submit(prefetch_tickers, exchange, list(symbols)))
                futures_to_exchange[future] = exch_id
            else:
                _log_exchange_messages(exch_id, exchanges, exch_messages)

        for future in as_completed(futures_to_exchange):
            exch_id = futures_to_exchange[future]
            try:
                _ = future.result()
            except Exception as e:
                if exch_id:
                    _log_exchange_messages(exch_id, exchanges, exch_messages)
                logger.warning(f"[-] Warning: Prefetch task failed: {error_text(e)}")
            else:
                if exch_id:
                    _log_exchange_messages(exch_id, exchanges, exch_messages)

    for i, trade in enumerate(trades):
        if i > 0:
            logger.info("")
        # Reject unsupported or malformed exchange IDs
        raw_exch_id = trade.get('exchange')
        if not isinstance(raw_exch_id, str) or not is_supported_exchange(raw_exch_id):
            logger.warning(f"[-] SKIPPED: Invalid or unsupported exchange ID '{raw_exch_id or ''}'.")
            continue

        exchange_id = raw_exch_id.lower()
        exchange = get_exchange(exchange_id, use_sandbox, exchanges, exch_messages)
        _log_exchange_messages(exchange_id, exchanges, exch_messages)
        if not exchange: 
            continue

        symbol = trade.get('symbol')
        if not isinstance(symbol, str) or not is_valid_symbol(symbol):
            logger.warning(f"[-] SKIPPED: Invalid symbol format '{symbol}' for {exchange_id.capitalize()}. Expected 'BASE/QUOTE'.")
            continue

        # Validate side to prevent crashes from missing/invalid config
        raw_side = trade.get('side')
        if not isinstance(raw_side, str) or raw_side.lower() not in ['buy', 'sell']:
            logger.warning(f"[-] SKIPPED: Invalid or missing side '{raw_side}' for {symbol} on {exchange_id.capitalize()}.")
            continue
        side = raw_side.lower()

        # Validate order type to prevent API rejections
        order_type = trade.get('type')
        if order_type not in ['limit', 'market']:
            logger.warning(f"[-] SKIPPED: Type must be 'limit' or 'market', got '{order_type}' for {symbol} on {exchange_id.capitalize()}.")
            continue

        raw_amount_config = trade.get('amount')
        raw_price = trade.get('price')
        raw_params = trade.get('params')
        params = cast(
            Mapping[str, object], {} if raw_params is None else raw_params
        )

        # Pull deviation setting from trades.yaml
        max_deviation = cast(Number | str | None, trade.get('max_price_deviation'))

        # Guard against missing CoinGecko mapping (user may have overridden warnings)
        base_coin = symbol.split('/')[0]
        if base_coin.upper() not in coingecko_ids:
            logger.warning(f"[-] SKIPPED: Cannot execute {symbol} because '{base_coin}' was not found in CoinGecko mapping. Add its CoinGecko ID under config.coingecko_ids in the strategy file.")
            continue
       
        # Calculate trade amount (includes deviation sanity check)
        order_type = cast(str, order_type)
        try:
            amount = calculate_dynamic_amount(exchange, symbol, raw_amount_config, side, max_deviation, coingecko_ids)
        except Exception as e:
            logger.error(f"[-] Error calculating dynamic amount for {symbol}: {error_text(e)}")
            logger.info("")
            logger.info("="*45)
            continue

        final_price: Number | None = None
        if order_type == 'limit':
            try:
                logger.info("")
                final_price = calculate_dynamic_price(exchange, symbol, raw_price)
            except Exception as e:
                logger.error(f"[-] Error calculating dynamic price for {symbol}: {error_text(e)}")
                logger.info("")
                logger.info("="*45)
                continue
        elif side == 'buy' and _uses_market_buy_price(exchange):
            try:
                final_price = fetch_last_price(exchange, symbol)
            except Exception as e:
                logger.warning(
                    f"[-] SKIPPED: Could not get the price of {symbol} on {exchange_id.capitalize()}: {error_text(e)}"
                )
                logger.info("")
                logger.info("="*45)
                continue

        logger.info("")
        logger.info(f"[*] Executing {side.upper()} {amount} {symbol} on {exchange_id.capitalize()}...")
        if order_type == 'limit':
            logger.info("")
            logger.info(f"[*] Target Price: {final_price}")
        elif final_price is not None:
            logger.info("")
            logger.info(f"[*] Spending about {amount * final_price:.8g} {symbol.split('/')[1]} at the last price of {final_price}")

        try:
            outcome = _create_order(
                exchange,
                exchange_id,
                use_sandbox,
                symbol=symbol,
                type=order_type,
                side=side,
                amount=amount,
                price=final_price,
                params=params,
            )
            logger.info(f"[+] Success! {outcome}")
            logger.info("")
            logger.info("="*45)

        except Exception as e:
            can_retry = raw_price == "mid_price" and params.get('postOnly') and _is_post_only_rejection(e)
            if not can_retry:
                _report_order_error(e, exchange_id, side, symbol, params)
                continue

            # mid_price + postOnly rejection → fallback to maker-friendly price
            logger.info("")
            logger.warning("[-] Mid-price order rejected. Initiating fallback...")
            logger.warning(f"    Details: {_short_error_text(e)}")

            # The rejection suggests that the market has moved, so the price needs a new order book.
            # best_bid/best_ask ensures the order sits on the book as a maker
            fallback_instruction = "best_bid" if side == "buy" else "best_ask"
            try:
                logger.info("")
                fallback_price = calculate_dynamic_price(
                    exchange, symbol, fallback_instruction, refresh=True
                )
            except Exception as price_e:
                logger.warning(
                    f"[-] SKIPPED: Could not get the {fallback_instruction} price to retry {symbol}: "
                    + error_text(price_e)
                )
                logger.info("")
                logger.info("="*45)
                continue

            try:
                logger.info("")
                logger.info(f"[*] Retrying {side.upper()} at {fallback_instruction} ({fallback_price})...")
                outcome = _create_order(
                    exchange,
                    exchange_id,
                    use_sandbox,
                    symbol=symbol,
                    type=order_type,
                    side=side,
                    amount=amount,
                    price=fallback_price,
                    params=params,
                )
                logger.info(f"[+] Success on fallback! {outcome}")
                logger.info("")
                logger.info("="*45)
            except Exception as retry_e:
                _report_order_error(retry_e, exchange_id, side, symbol, params)
