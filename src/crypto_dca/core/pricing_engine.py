import math
import os
import re
import time
import threading
import requests
import logging
from collections.abc import Mapping
from typing import cast
from urllib.parse import unquote
from cachetools import cached, TTLCache
from requests.utils import get_environ_proxies, select_proxy
from urllib3.util import parse_url
from crypto_dca.config import COINGECKO_IDS, TICKER_CACHE_TTL, ORDERBOOK_CACHE_TTL
from crypto_dca.core.errors import error_text
from crypto_dca.core.types import Exchange, Number, Ticker
from crypto_dca.core.validation import parse_amount, parse_max_deviation, parse_price

logger = logging.getLogger(__name__)


def is_valid_symbol(symbol: object) -> bool:
    """Validates that a symbol string follows the 'BASE/QUOTE' format."""
    if not isinstance(symbol, str) or symbol.count('/') != 1:
        return False
    base, quote = symbol.split('/')
    return bool(base.strip()) and bool(quote.strip())


# Connection pooling reduces overhead across multiple CoinGecko requests
HTTP_SESSION = requests.Session()

# In-memory price cache shared across the execution lifecycle
PRICE_CACHE: dict[str, float] = {}
PRICE_LOCK = threading.Lock()

# Short-lived caches for exchange data to reduce redundant network calls
# Pre-populated during pre-trade check via prefetch_tickers(), then reused during trade execution
# via fetch_ticker_cached() which performs cache-first lookups. TTL ensures prices don't stale
# excessively while allowing reuse across multiple trade calculations without API calls.
TICKER_CACHE: TTLCache[str, Ticker] = TTLCache[str, Ticker](maxsize=100, ttl=TICKER_CACHE_TTL)
TICKER_LOCK = threading.Lock()

ORDERBOOK_CACHE: TTLCache[str, Mapping[str, object]] = TTLCache[str, Mapping[str, object]](
    maxsize=100, ttl=ORDERBOOK_CACHE_TTL
)
ORDERBOOK_LOCK = threading.Lock()

def normalize_cg_currency(currency: str) -> str:
    """Normalizes a target currency for CoinGecko API calls.
    
    CoinGecko doesn't support stablecoin tickers (USDC, USDT) directly — 
    it expects 'usd' instead. This helper centralizes that mapping so 
    every caller uses the same logic.
    """
    return 'usd' if currency.upper() in ('USDC', 'USDT') else currency.lower()


_COINGECKO_KEY_HEADER = "x-cg-demo-api-key"


def _coingecko_headers() -> dict[str, str]:
    """Return the request headers, with the API key if one is set."""
    headers = {"accept": "application/json"}
    api_key = os.getenv("COINGECKO_API_KEY", "").strip()
    if api_key:
        # For some of these characters, the HTTP client's error would contain the key.
        if not re.fullmatch(r"[!-~]+", api_key):
            raise ValueError(
                "COINGECKO_API_KEY contains invalid characters. Correct it in your environment "
                + "or .env file, then restart crypto-dca."
            )
        headers[_COINGECKO_KEY_HEADER] = api_key
    return headers


def _check_proxy(url: str) -> None:
    """Refuse a malformed proxy URL, because the HTTP client's error could show its password."""
    proxy = select_proxy(url, get_environ_proxies(url, no_proxy=None))
    if not proxy:
        return
    credentials, at, host = proxy.rpartition("@")
    credentials = credentials.split("://", 1)[-1]
    try:
        _ = parse_url(proxy)
        # The HTTP client encodes them this way, and its error would show the character.
        _ = unquote(credentials).encode("latin-1")
        # These characters end the host part, so the client would take the user name for the host.
        is_valid = re.search(r"[/?#\\\[\]]", credentials) is None and host != ""
    except ValueError:
        is_valid = False
    # Raised outside the except block, so that a traceback does not show the original error.
    if not is_valid:
        # Without an @, the host cannot be told apart from the user name and password.
        name = f" for '{host}'" if at and host else ""
        raise ValueError(
            f"The proxy URL{name} is invalid. Check the host and port, and percent-encode "
            + "special characters in the user name and password."
        )


def _market_id(exchange: Exchange) -> str:
    """Identify an exchange's prices in cache keys, keeping testnet and production apart."""
    # Older CCXT versions do not define the flag on production clients.
    is_sandbox = getattr(exchange, 'isSandboxModeEnabled', False) is True
    return f"{exchange.id}:sandbox" if is_sandbox else exchange.id


def _ticker_cache_key(exchange: Exchange, symbol: str) -> str:
    return f"{_market_id(exchange)}:{symbol}"


@cached(cache=TICKER_CACHE, key=_ticker_cache_key, lock=TICKER_LOCK)
def fetch_ticker_cached(exchange: Exchange, symbol: str) -> Ticker:
    """Fetches ticker data with a short-lived cache to reduce redundant network calls.
    
    Cache-first lookup: returns cached ticker if present and within TTL,
    otherwise fetches from exchange API and caches the result. This enables
    reuse of data pre-populated by prefetch_tickers() during pre-trade check.
    """
    # @cached(TICKER_CACHE) returns the stored value if present, skipping this body entirely
    return exchange.fetch_ticker(symbol)

def fetch_last_price(exchange: Exchange, symbol: str) -> Number:
    """Return the last price from the cached ticker, or raise an error if it is unusable."""
    price = fetch_ticker_cached(exchange, symbol).get('last')
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not 0 < price < math.inf:
        raise ValueError("the exchange returned no valid last price")
    return price


def prefetch_tickers(exchange: Exchange, symbols: list[str]) -> tuple[list[str], str | None]:
    """Pre-populates TICKER_CACHE with exchange ticker data ahead of trade execution.
    
    Called during pre-trade funding check to batch fetch multiple tickers in a single
    API call. Stores results in TICKER_CACHE for reuse by fetch_ticker_cached() during
    trade execution, avoiding redundant network calls.
    """
    if not symbols or not exchange.has.get('fetchTickers'):
        if symbols:
            return [], f"{exchange.id.capitalize()} does not support fetchTickers, falling back to individual requests"
        return [], None

    # Deduplicate and filter out already cached symbols
    with TICKER_LOCK:
        to_fetch = [s for s in set(symbols) if _ticker_cache_key(exchange, s) not in TICKER_CACHE]

    if not to_fetch:
        return [], None

    # Ensure markets are loaded to validate symbols against this exchange
    if hasattr(exchange, 'load_markets') and callable(exchange.load_markets):
        try:
            _ = exchange.load_markets()
        except Exception:
            pass  # Proceed without market filtering if load fails

    # Filter out symbols not traded on this exchange
    invalid_symbols: set[str] = set()
    if hasattr(exchange, 'markets') and exchange.markets:
        original_to_fetch = set(to_fetch)
        to_fetch = [s for s in to_fetch if s in exchange.markets]
        invalid_symbols = original_to_fetch - set(to_fetch)

    # Accumulate all failed symbols here
    all_failed = set(invalid_symbols)

    if not to_fetch:
        warning = f"{len(all_failed)} symbol(s) not available: {', '.join(sorted(all_failed))}"
        return [], warning

    try:
        # CCXT's fetchTickers typically takes a list of symbols
        tickers = exchange.fetch_tickers(to_fetch)

        # Partial success handling - process what we got into the cache
        requested_set = set(to_fetch)
        prefetched_symbols: list[str] = []
        
        if isinstance(tickers, dict):
            for symbol, ticker_data in tickers.items():
                if symbol in requested_set:
                    cache_key = _ticker_cache_key(exchange, symbol)
                    with TICKER_LOCK:
                        TICKER_CACHE[cache_key] = ticker_data
                    prefetched_symbols.append(symbol)

        # Detect symbols that failed to return in the batch
        failed_batch = requested_set - set(prefetched_symbols)
        all_failed.update(failed_batch)

        warning = f"{len(all_failed)} symbol(s) not available: {', '.join(sorted(all_failed))}" if all_failed else None

        return prefetched_symbols, warning

    except Exception as e:
        # Total failure: report invalid symbols + the batch failure
        warning_parts: list[str] = []
        if all_failed:
            warning_parts.append(f"{len(all_failed)} symbol(s) not available: {', '.join(sorted(all_failed))}")
        warning_parts.append(f"Batch fetch failed: {error_text(e)}")
        return [], ", ".join(warning_parts)

def _order_book_cache_key(exchange: Exchange, symbol: str, limit: int = 5) -> str:
    return f"{_market_id(exchange)}:{symbol}:{limit}"


@cached(cache=ORDERBOOK_CACHE, key=_order_book_cache_key, lock=ORDERBOOK_LOCK)
def fetch_order_book_cached(
    exchange: Exchange, symbol: str, limit: int = 5
) -> Mapping[str, object]:
    """Fetches order book data with a short-lived cache for spread-based pricing."""
    return exchange.fetch_order_book(symbol, limit=limit)

def prefetch_coingecko_prices(
    price_requests: set[tuple[str, str]] | list[tuple[str, str]],
    coingecko_ids: Mapping[str, str] = COINGECKO_IDS,
) -> list[str]:
    """Batches multiple CoinGecko price requests into a single API call.
    
    Instead of fetching each token individually (each triggering a 10s rate-limit sleep
    for free-tier users), this collects all needed (coin, currency) pairs and fetches
    them in one /simple/price call. Returns the list of coins that were successfully
    cached so callers can log the results.

    :param price_requests: List of (base_coin, target_currency) tuples.
    :param coingecko_ids: Mapping of upper-case tickers to CoinGecko slugs.
    :returns: List of formatted cache strings (e.g. ['BTC/USDC']) successfully prefetched.
    """
    if not price_requests:
        return []

    # Step 1: Deduplicate — figure out which (coin_id, currency) pairs we actually
    # need to fetch, skipping any that are already in the cache.
    ids_to_fetch: set[str] = set()
    currencies_to_fetch: set[str] = set()
    
    # Track the reverse mapping to format log output realistically (e.g. solana -> SOL)
    id_to_base: dict[str, str] = {}
    cg_target_to_currency: dict[str, str] = {}

    for base_coin, target_currency in price_requests:
        coin_id = coingecko_ids.get(base_coin.upper())
        if not coin_id:
            continue

        # Use the shared helper to normalize stablecoins (USDC/USDT -> usd)
        cg_target = normalize_cg_currency(target_currency)
        
        id_to_base[coin_id] = base_coin.upper()
        cg_target_to_currency[cg_target] = target_currency.upper()

        cache_key = f"{coin_id}_{cg_target}"
        with PRICE_LOCK:
            if cache_key not in PRICE_CACHE:
                ids_to_fetch.add(coin_id)
                currencies_to_fetch.add(cg_target)

    # If everything was already cached, no API call needed
    if not ids_to_fetch:
        return []

    # Build user-friendly symbols from CoinGecko IDs for logging
    log_bases = [id_to_base[cid] for cid in ids_to_fetch]
    log_quotes = [curr.upper() for curr in currencies_to_fetch]

    logger.info(f"[*] Prefetching CoinGecko prices for: {', '.join(sorted(log_bases))} in fiat currencies {', '.join(sorted(log_quotes))}.")

    url = "https://api.coingecko.com/api/v3/simple/price"
    params = {
        "ids": ",".join(ids_to_fetch),
        "vs_currencies": ",".join(currencies_to_fetch)
    }

    cached_keys: list[str] = []
    try:
        headers = _coingecko_headers()
        _check_proxy(url)
        # Timeout prevents hanging on unresponsive API calls
        response = HTTP_SESSION.get(url, params=params, headers=headers, timeout=10)
        response.raise_for_status()
        data = cast(dict[str, object], response.json())

        # Store each returned price in the cache, tracking which keys succeeded
        for coin_id, raw_prices in data.items():
            prices = cast(Mapping[str, object], raw_prices)
            for currency, price in prices.items():
                key = f"{coin_id}_{currency}"
                with PRICE_LOCK:
                    PRICE_CACHE[key] = float(cast(Number | str, price))
                
                # Reconstruct the original requested ticker for readable logging
                base = id_to_base.get(coin_id, coin_id.upper())
                quote = cg_target_to_currency.get(currency, currency.upper())
                cached_keys.append(f"{base}/{quote}")

        # Respect rate limits: 10s delay only for free-tier users (no API key)
        if _COINGECKO_KEY_HEADER not in headers:
            time.sleep(10.0)

    except requests.exceptions.Timeout:
        logger.error("CoinGecko prefetch timed out after 10 seconds.")
    except Exception as e:
        logger.warning(f"CoinGecko prefetch failed: {e}")

    return cached_keys

def get_coingecko_price(
    base_coin: str,
    target_currency: str,
    coingecko_ids: Mapping[str, str] = COINGECKO_IDS,
) -> float:
    """Fetches the current fiat price of a coin, using a cache to prevent rate limits."""
    coin_id = coingecko_ids.get(base_coin.upper())
    
    # Failsafe: We check this in the pre-check phase, but keeping it here prevents unexpected crashes.
    if not coin_id:
        raise ValueError(
            f"[-] '{base_coin}' not found in CoinGecko mapping. "
            + "Add its CoinGecko ID under config.coingecko_ids in the strategy file."
        )
        
    # Normalize stablecoins (USDC/USDT -> usd) using the shared helper
    cg_target = normalize_cg_currency(target_currency)
        
    cache_key = f"{coin_id}_{cg_target}"
    
    # Return cached price if available (avoids API rate limits)
    with PRICE_LOCK:
        if cache_key in PRICE_CACHE:
            return PRICE_CACHE[cache_key]
        
    url = "https://api.coingecko.com/api/v3/simple/price"
    params = {
        'ids': coin_id,
        'vs_currencies': cg_target
    }
    
    data: Mapping[str, object] | None = None
    try:
        headers = _coingecko_headers()
        _check_proxy(url)
        # params dict prevents URL injection vs manual string interpolation
        # Timeout prevents hanging on unresponsive API calls
        response = HTTP_SESSION.get(url, headers=headers, params=params, timeout=10)
        response.raise_for_status()
        data = cast(Mapping[str, object], response.json())
        
        prices = cast(Mapping[str, object], data[coin_id])
        price = prices[cg_target]
        if isinstance(price, bool):
            raise ValueError("CoinGecko price must not be a boolean")
        
        # Cache the price for subsequent lookups in this session
        with PRICE_LOCK:
            PRICE_CACHE[cache_key] = float(cast(Number | str, price))
        
        # Respect CoinGecko rate limits (10s for free tier, instant with API key)
        if _COINGECKO_KEY_HEADER not in headers:
            time.sleep(10.0)
        
        return float(cast(Number | str, price))
        
    except requests.exceptions.Timeout:
        logger.error(f"CoinGecko price fetch timed out for {base_coin}/{target_currency} after 10 seconds.")
        raise Exception(f"Network timeout fetching {base_coin}/{target_currency} price from CoinGecko.")
    except KeyError:
        # CoinGecko returned a response but the expected key is missing
        response_text = data if data is not None else "No data received"
        raise Exception(f"CoinGecko did not return a '{cg_target}' price for {coin_id}. Response: {response_text}")
    except Exception as e:
        raise Exception(f"Failed to fetch {base_coin}/{target_currency} price from CoinGecko: {e}")

def calculate_dynamic_price(
    exchange: Exchange, symbol: str, price_config: object, *, refresh: bool = False
) -> Number:
    """Calculate a dynamic price from the order book, or return a fixed price.

    With refresh, a new order book is requested even if one is cached.
    """
    price = parse_price(price_config)
    # Static prices don't need order book lookup
    if not isinstance(price, str):
        return price

    logger.info(f"[*] Fetching live order book for {symbol} to calculate dynamic price...")
    
    if refresh:
        # Removed first, so that a failed request cannot fall back to the old order book.
        with ORDERBOOK_LOCK:
            _ = ORDERBOOK_CACHE.pop(_order_book_cache_key(exchange, symbol), None)

    # Shallow depth (limit=5) is sufficient for spread calculation
    order_book = fetch_order_book_cached(exchange, symbol, limit=5)
    
    bids = cast(list[list[Number]], order_book['bids'])
    asks = cast(list[list[Number]], order_book['asks'])
    best_bid = bids[0][0]
    best_ask = asks[0][0]

    calculated_price: Number

    if price == "best_bid":
        calculated_price = best_bid
    elif price == "best_ask":
        calculated_price = best_ask
    else:
        calculated_price = (best_bid + best_ask) / 2

    # Format price to exchange tick size requirements
    _ = exchange.load_markets()
    
    # Format the calculated price to the exchange's required precision
    formatted_price = exchange.price_to_precision(symbol, calculated_price)
    
    logger.info(f"[*] Best Bid: {best_bid} | Best Ask: {best_ask}")
    logger.info(f"[*] Calculated '{price}' price: {formatted_price}")
    
    return float(formatted_price)

def calculate_dynamic_amount(
    exchange: Exchange,
    symbol: str,
    amount_config: object,
    side: str,
    max_deviation: Number | str | None = None,
    coingecko_ids: Mapping[str, str] = COINGECKO_IDS,
) -> float:
    """
    Calculates the required base amount based on a target fiat/quote spend, 
    or processes a fixed amount, and applies an asymmetrical sanity check against global prices.
    """
    target_value, amount_currency = parse_amount(amount_config)
    deviation_limit = None if max_deviation is None else parse_max_deviation(max_deviation)

    # Reject malformed symbols before attempting to parse them
    if not is_valid_symbol(symbol):
        raise ValueError(f"Invalid symbol format: '{symbol}'. Expected 'BASE/QUOTE'.")

    base_coin, quote_coin = symbol.split('/')
    
    # Base coin amounts don't need price conversion
    target_currency = amount_currency or base_coin
    is_fixed_base_amount = target_currency == base_coin

    # Price resolution uses a 3-level hierarchy, preferring exchange-native data:
    #   Level 1: Exact pair ticker (e.g., BTC/USDT)
    #   Level 2: Alternate pair on same exchange (e.g., BTC/EUR for EUR spend)
    #   Level 3: CoinGecko global price (fallback for unsupported fiats)
    _ = exchange.load_markets()
    current_price: Number | None = None

    if is_fixed_base_amount:
        logger.info(f"[*] Processing fixed amount for {target_value} {base_coin} ({symbol})...")
        raw_amount = target_value
        
    else:
        # Level 1: Exact pair — target currency matches the quote coin
        if target_currency == quote_coin:
            logger.info(f"[*] Calculating dynamic amount for {amount_config} via native {exchange.id.capitalize()} ticker ({symbol})...")
            ticker = fetch_ticker_cached(exchange, symbol)
            current_price = cast(Number, ticker['last'])
            
        # Level 2: Alternate pair — exchange supports the target currency with a different quote
        elif f"{base_coin}/{target_currency}" in exchange.markets:
            alt_symbol = f"{base_coin}/{target_currency}"
            logger.info(f"[*] Calculating dynamic amount for {amount_config} via native {exchange.id.capitalize()} ticker ({alt_symbol})...")
            ticker = fetch_ticker_cached(exchange, alt_symbol)
            current_price = cast(Number, ticker['last'])
            
        # Level 3: CoinGecko fallback — exchange doesn't support the target currency
        else:
            current_price = get_coingecko_price(base_coin, target_currency, coingecko_ids)
            logger.info(
                f"[*] Calculating amount for {target_value} {target_currency} via CoinGecko price ({base_coin}/{target_currency})..."
            )

        raw_amount = target_value / current_price

    # Asymmetrical sanity check: blocks exchange prices worse than global average,
    # but allows deviations in the user's favor (cheaper buys, more expensive sells)
    if deviation_limit is not None:
        exec_ticker = fetch_ticker_cached(exchange, symbol)

        # Prioritize mid_price for deviation check if liquidity allows (bid/ask both present and positive)
        # Fallback to 'last' price for illiquid or restricted ticker data
        bid_value = exec_ticker.get('bid')
        ask_value = exec_ticker.get('ask')
        if (bid_value is not None and
            ask_value is not None and
            cast(Number, bid_value) > 0 and cast(Number, ask_value) > 0):
            bid = cast(Number, bid_value)
            ask = cast(Number, ask_value)
            exec_price = (bid + ask) / 2
        else:
            exec_price = cast(Number, exec_ticker['last'])
        
        cg_check_price = get_coingecko_price(base_coin, quote_coin, coingecko_ids)
        
        # Positive deviation = exchange is more expensive than global average
        raw_deviation = (exec_price - cg_check_price) / cg_check_price
        
        logger.info(f"[*] Sanity Check ({symbol}): Exchange ({exec_price}) vs Global ({cg_check_price}) -> Deviation: {raw_deviation:+.2%}")
        
        # Block only deviations that work against the trade direction
        is_bad_deviation = False
        
        if side == 'buy' and raw_deviation > deviation_limit:
            is_bad_deviation = True  # Exchange is unfairly expensive
        elif side == 'sell' and raw_deviation < -deviation_limit:
            is_bad_deviation = True  # Exchange is unfairly cheap
            
        if is_bad_deviation:
            raise Exception(f"Price Protection Triggered! Exchange price for {symbol} deviated against you by {raw_deviation:+.2%} (Max allowed: {deviation_limit:.2%}).")
        elif abs(raw_deviation) > deviation_limit:
            # Deviation is in the user's favor — proceed
            logger.info(f"[*] Deviation in favor: Deviation of {raw_deviation:+.2%} works to your advantage for a {side.upper()} order.")

    # Round amount to exchange precision requirements
    formatted_amount = exchange.amount_to_precision(symbol, raw_amount)

    # Log conversion details only for dynamic amounts (fixed amounts are user-specified)
    if not is_fixed_base_amount:
        logger.info(f"[*] Converted {amount_config} -> {formatted_amount} {base_coin} (@ {current_price} {target_currency}/Coin)")

    return float(formatted_amount)
