import logging
import re
import reprlib
import yaml
import importlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Mapping
from types import MappingProxyType
from typing import NamedTuple, cast, override
from crypto_dca.config import COINGECKO_IDS
from crypto_dca.core.balances import fetch_free_balances
from crypto_dca.core.debug import log_request
from crypto_dca.core.errors import error_text
from crypto_dca.core.exchange_setup import (
    VALIDATE_ONLY_EXCHANGES,
    initialize_exchange,
    is_supported_exchange,
    is_validate_only,
)
from crypto_dca.core.fees import TradingFees, estimate_buy_buffer
from crypto_dca.core.pricing_engine import (
    calculate_dynamic_amount,
    calculate_dynamic_price,
    fetch_last_price,
    prefetch_coingecko_prices,
)
from crypto_dca.core.types import CCXTModule, Exchange, Number, Trades
from crypto_dca.core.validation import MARKET_BUY_PRICE_SETTING, check_trade, parse_amount


ccxt: CCXTModule = cast(
    CCXTModule, cast(object, importlib.import_module("ccxt"))
)

logger = logging.getLogger(__name__)

class ValidatedConfig(NamedTuple):
    """Configuration object containing validated trades and config flags."""
    trades: Trades
    use_sandbox: bool
    coingecko_ids: Mapping[str, str] = COINGECKO_IDS
    credentials: Mapping[str, str] = MappingProxyType({})


_CONFIG_FIELDS = ("use_sandbox", "coingecko_ids", "credentials")

# Used as the first part of environment variable names.
_CREDENTIALS_NAME = re.compile(r"[A-Za-z0-9_]+")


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


def _parse_credentials(value: object) -> dict[str, str]:
    """Return the credentials name per exchange ID in lower case.

    Every mistake is refused, because orders could otherwise go to the default account.
    """
    if not isinstance(value, Mapping):
        raise ValueError("Invalid 'credentials': expected a mapping of exchange IDs to names.")

    credentials: dict[str, str] = {}
    for exchange, name in cast(Mapping[object, object], value).items():
        if not isinstance(exchange, str) or not is_supported_exchange(exchange):
            raise ValueError(
                f"Invalid 'credentials': unsupported exchange ID {reprlib.repr(exchange)}."
            )
        exchange_id = exchange.lower()
        if exchange_id in credentials:
            raise ValueError(f"Invalid 'credentials': {exchange_id!r} is listed more than once.")
        # The value is not shown, because it could be a key that was entered by mistake.
        if not isinstance(name, str) or not _CREDENTIALS_NAME.fullmatch(name):
            hint = "" if isinstance(name, str) else " Put a name such as 123 or on in quotes."
            raise ValueError(
                f"Invalid 'credentials': the entry for {exchange_id!r} must be a name of letters, "
                + f"digits and underscores, such as binance_dca.{hint} Keep the API key itself in "
                + "the environment or .env file."
            )
        credentials[exchange_id] = name
    return credentials


def _is_credentials_misplaced(trade: Mapping[str, object]) -> bool:
    params = trade.get('params')
    return 'credentials' in trade or (isinstance(params, Mapping) and 'credentials' in params)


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


def parse_strategy_file(config_file: str) -> tuple[bool, Trades, dict[str, str], dict[str, str]]:
    """Return the sandbox flag, trades, CoinGecko mapping and credentials names."""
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

    if 'credentials' in data_dict or any(_is_credentials_misplaced(trade) for trade in trades):
        raise ValueError("Invalid strategy file: 'credentials' belongs under 'config'.")

    config = cast(Mapping[str, object], config_value)
    # A misspelled field would otherwise be ignored, and the default used instead.
    for field in config:
        if field not in _CONFIG_FIELDS:
            raise ValueError(
                f"Invalid strategy file: unknown field {reprlib.repr(field)} under 'config'. "
                + f"Expected {', '.join(_CONFIG_FIELDS)}."
            )
    use_sandbox = config.get('use_sandbox', True)
    # A blank or misspelled value must never select production.
    if not isinstance(use_sandbox, bool):
        raise ValueError(
            "Invalid strategy file: 'config.use_sandbox' must be true or false, "
            + f"got {use_sandbox!r}."
        )
    coingecko_ids = _merge_coingecko_ids(config.get('coingecko_ids', {}))

    credentials = _parse_credentials(config.get('credentials', {}))
    # Probably a wrong exchange ID, whose trades would use the default keys.
    for exchange_id in credentials.keys() - {str(trade.get('exchange')).lower() for trade in trades}:
        raise ValueError(
            f"Invalid 'credentials': no trade uses the exchange {exchange_id!r}. "
            + "Correct or remove the entry."
        )

    return use_sandbox, trades, coingecko_ids, credentials


def collect_coingecko_requests(trades: Trades) -> list[tuple[str, str]]:
    """Return the (coin, currency) prices that valid trades may need from CoinGecko.

    They are requested together, because each request without an API key is followed by a pause.
    """
    requests: set[tuple[str, str]] = set()
    for trade in trades:
        base_coin, quote_coin = cast(str, trade['symbol']).split('/')
        if trade.get('max_price_deviation') is not None:
            requests.add((base_coin, quote_coin))
        _, currency = parse_amount(trade['amount'])
        # Used if the exchange has no pair with this currency.
        if currency not in (None, base_coin, quote_coin):
            requests.add((base_coin, currency))
    return sorted(requests)


def _prefetch_coingecko(trades: Trades, coingecko_ids: Mapping[str, str]) -> None:
    requests = collect_coingecko_requests(trades)
    cached = prefetch_coingecko_prices(requests, coingecko_ids) if requests else []
    if cached:
        logger.info(f"[+] Successfully cached {len(cached)} CoinGecko price(s): {', '.join(cached)}.")
        logger.info("")


def get_exchange(
    exch_id: str,
    use_sandbox: bool,
    exchanges: dict[str, Exchange | None],
    credentials: Mapping[str, str],
) -> Exchange | None:
    """Return the client from `exchanges`, or initialize it and log its setup messages once.

    The messages are warnings if there is no client, because its trades will be skipped.
    """
    if exch_id not in exchanges:
        exchange, messages = initialize_exchange(
            exch_id,
            use_sandbox,
            credentials.get(exch_id),
            validate_only=is_validate_only(exch_id, use_sandbox),
        )
        exchanges[exch_id] = exchange
        for message in messages:
            logger.log(logging.INFO if exchange else logging.WARNING, message)
        if exchange and exch_id in credentials:
            logger.info(f"[*] {exch_id.capitalize()} uses the API key chosen with 'credentials'.")
    return exchanges[exch_id]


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


def _drop_invalid_trades(trades: Trades, coingecko_ids: Mapping[str, str]) -> Trades:
    """Return the trades without those that have a problem, such as a negative amount.

    The loops in the funding check and the execution rely on the values that check_trade returns.
    """
    accepted: Trades = []
    for trade in trades:
        try:
            checked_trade = check_trade(trade, coingecko_ids)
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
    sent_params = params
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
        sent_params = {**params, 'validate': 'true'}

    try:
        with log_request(exchange_id.capitalize(), f"create_order {symbol}"):
            order = exchange.create_order(
                symbol=symbol, type=type, side=side, amount=amount, price=price, params=sent_params
            )
    except KeyboardInterrupt as error:
        # The callers handle only exceptions after which the run can continue.
        _report_order_error(error, exchange_id, side, symbol, params)
        raise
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
    error: BaseException, exchange_id: str, side: str, symbol: str, params: Mapping[str, object]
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
        details = _short_error_text(error) if isinstance(error, Exception) else "interrupted"
        logger.warning(f"    Details: {details}")
    logger.info("")
    logger.info("="*45)


def check_balances_and_confirm(config_file: str, *, interactive: bool = True) -> ValidatedConfig | None:
    """Calculates required funds for all trades and compares against actual balances."""
    
    while True:
        # Reload on each iteration to support 'r' (re-check) without restarting
        use_sandbox, trades, coingecko_ids, credentials = parse_strategy_file(config_file)

        valid_trades: Trades = []
        logger.info("="*45)
        logger.info("📊 PRE-TRADE FUNDING CHECK")
        logger.info("="*45)

        requirements: dict[str, dict[str, Number]] = {}
        # Request-scope cache; shares global TTLCache via initialize_exchange()
        exchanges: dict[str, Exchange | None] = {}
        trading_fees = TradingFees()

        insufficient_funds = False
        accepted_trades = _drop_invalid_trades(
            _drop_unvalidated_trades(trades, use_sandbox), coingecko_ids
        )
        config_errors = len(accepted_trades) < len(trades)
        trades = accepted_trades
        balance_error_exchanges: set[str] = set()

        _prefetch_coingecko(trades, coingecko_ids)

        for i, trade in enumerate(trades):
            if i > 0:
                logger.info("")
            exch_id = cast(str, trade['exchange'])
            symbol = cast(str, trade['symbol'])
            side = cast(str, trade['side'])
            order_type = cast(str, trade['type'])
            base_coin, quote_coin = symbol.split('/')

            exchange = get_exchange(exch_id, use_sandbox, exchanges, credentials)
            if not exchange:
                config_errors = True
                continue

            if exch_id not in requirements:
                requirements[exch_id] = {}

            max_deviation = cast(Number | str | None, trade.get('max_price_deviation'))
            
            # Calculate trade amount (includes deviation sanity check)
            try:
                amount = calculate_dynamic_amount(exchange, symbol, trade['amount'], side, max_deviation, coingecko_ids)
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
                    trading_fees,
                    exchange,
                    symbol,
                    order_type,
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
                if trade['exchange'] not in balance_error_exchanges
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
                credentials=credentials,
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
                credentials=credentials,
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
        # Checked again, because a script can create the config itself.
        credentials = _parse_credentials(validated_config.credentials)
    elif config_file is not None:
        use_sandbox, trades, coingecko_ids, credentials = parse_strategy_file(config_file)
    else:
        raise ValueError("Either config_file or validated_config must be provided.")

    trades = _drop_invalid_trades(_drop_unvalidated_trades(trades, use_sandbox), coingecko_ids)

    # Request-scope cache; shares global TTLCache via initialize_exchange()
    exchanges: dict[str, Exchange | None] = {}

    logger.info("")
    # Created before the first order, so that an unexpected error cannot stop a half-finished run.
    for trade in trades:
        _ = get_exchange(cast(str, trade['exchange']), use_sandbox, exchanges, credentials)
    _prefetch_coingecko(trades, coingecko_ids)

    for i, trade in enumerate(trades):
        if i > 0:
            logger.info("")
        exchange_id = cast(str, trade['exchange'])
        symbol = cast(str, trade['symbol'])
        side = cast(str, trade['side'])
        order_type = cast(str, trade['type'])

        exchange = get_exchange(exchange_id, use_sandbox, exchanges, credentials)
        if not exchange:
            continue

        raw_price = trade.get('price')
        raw_params = trade.get('params')
        params = cast(
            Mapping[str, object], {} if raw_params is None else raw_params
        )

        # Pull deviation setting from trades.yaml
        max_deviation = cast(Number | str | None, trade.get('max_price_deviation'))

        # Calculate trade amount (includes deviation sanity check)
        try:
            amount = calculate_dynamic_amount(exchange, symbol, trade['amount'], side, max_deviation, coingecko_ids)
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
