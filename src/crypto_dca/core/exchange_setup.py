import os
import importlib
import hashlib
from collections.abc import Callable
from typing import cast
from crypto_dca.config import EXCHANGE_INSTANCE_TTL
from cachetools import TTLCache
from crypto_dca.core.errors import error_text
from crypto_dca.core.types import CCXTModule, Exchange


ccxt: CCXTModule = cast(
    CCXTModule, cast(object, importlib.import_module("ccxt"))
)

# Cached exchange instances with TTL to prevent memory growth.
# Reuse enables CCXT's internal caching (e.g., load_markets) and avoids
# repeated authentication overhead.
EXCHANGE_INSTANCES: TTLCache[str, Exchange] = TTLCache[str, Exchange](
    maxsize=20, ttl=EXCHANGE_INSTANCE_TTL
)

# Pre-compute supported exchanges set for O(1) lookups
ALL_EXCHANGES: set[str] = set(ccxt.exchanges)

# Exchanges without a testnet that can check an order without placing it. Sandbox
# strategies use their production credentials, but only for such checks.
VALIDATE_ONLY_EXCHANGES = frozenset({"kraken"})


def is_validate_only(exchange_id: str, use_sandbox: bool) -> bool:
    """Return whether a strategy may check orders on this exchange but not place them."""
    return bool(use_sandbox) and exchange_id.lower() in VALIDATE_ONLY_EXCHANGES


def is_supported_exchange(exchange_id: str | None) -> bool:
    """Validates that an exchange ID is supported by CCXT."""
    return isinstance(exchange_id, str) and exchange_id.lower() in ALL_EXCHANGES


def initialize_exchange(
    exchange_id: str | None,
    use_sandbox: bool = True,
    credentials: str | None = None,
    *,
    validate_only: bool = False,
) -> tuple[Exchange | None, list[str]]:
    """Initialize a CCXT exchange object with credentials and testnet state.
    
    Credentials are loaded from environment variables using a prefix derived
    from the exchange ID (or the optional credentials override) and sandbox mode.
    Instances are cached globally in EXCHANGE_INSTANCES with a TTL to enable 
    reuse across calls while preventing unbounded memory growth.
    
    Args:
        exchange_id: The exchange identifier (e.g. 'binance', 'kraken')
        use_sandbox: If True, read only testnet credentials, and return no exchange
            unless sandbox mode is enabled (except with validate_only)
        credentials: Optional env var prefix override. When provided,
            reads {CREDENTIALS}_API_KEY instead of {EXCHANGE}_API_KEY, and never
            falls back to it. Defaults to exchange_id if not specified.
        validate_only: Return a production client for a sandbox strategy. The caller
            must send every order with Kraken's validate flag.
    
    Returns:
        Tuple of (exchange or None, list of info/warning strings)
    """
    messages: list[str] = []
    exchange_name = cast(str, exchange_id)

    if not is_supported_exchange(exchange_id):
        messages.append(f"[-] Error: '{exchange_name.capitalize()}' is not a supported exchange in CCXT.")
        return None, messages

    if validate_only:
        if not is_validate_only(exchange_name, use_sandbox):
            raise ValueError(f"validate_only is not supported for {exchange_name}.")
        use_sandbox = False

    prefix = (exchange_name if credentials is None else credentials).upper()
    env_prefix = f"{prefix}_TESTNET" if use_sandbox else prefix
    
    api_key = os.getenv(f"{env_prefix}_API_KEY")
    secret = os.getenv(f"{env_prefix}_SECRET")

    if not api_key or not secret:
        mode_name = "Testnet" if use_sandbox else "Production"
        reason = f"Missing {mode_name} credentials for {exchange_name.capitalize()} in .env file."
        if credentials is not None:
            # The name is not shown, because it could be a key that was entered by mistake.
            variable = "<NAME>_TESTNET" if use_sandbox else "<NAME>"
            reason += (
                f" Set {variable}_API_KEY and {variable}_SECRET, where <NAME> is the name under "
                + "'credentials' in upper case. Then restart crypto-dca."
            )
        messages.append(f"[-] Error: {reason} Skipping.")
        messages.append("")
        return None, messages

    api_hash = hashlib.sha256(api_key.encode()).hexdigest()[:8]
    # Include prefix in cache key to distinguish sub-accounts even if they (erroneously) share keys
    mode = "validate-only" if validate_only else "sandbox" if use_sandbox else "production"
    cache_key = f"{exchange_name.lower()}_{prefix.lower()}_{mode}_{api_hash}"

    if cache_key in EXCHANGE_INSTANCES:
        return EXCHANGE_INSTANCES[cache_key], messages

    exchange_class = cast(Callable[[dict[str, object]], Exchange], getattr(ccxt, exchange_name.lower()))
    exchange = exchange_class({
        'apiKey': api_key,
        'secret': secret,
        'enableRateLimit': True,
    })

    if use_sandbox:
        try:
            _ = exchange.set_sandbox_mode(True)
        except Exception as e:
            # Without sandbox mode, orders would go to the live exchange.
            messages.append(f"[-] Error: {exchange_name.capitalize()} does not support sandbox mode or failed to enable it: {error_text(e)}. Skipping.")
            messages.append("")
            return None, messages
        # Price caches rely on this flag, but some CCXT exchanges, such as Bitget, do not set it.
        exchange.isSandboxModeEnabled = True
        messages.append(f"[*] {exchange_name.capitalize()} initialized in Testnet mode.")
    elif validate_only:
        messages.append(f"[*] {exchange_name.capitalize()} has no testnet. Using production keys to check orders without placing them.")
    else:
        messages.append(f"[!] {exchange_name.capitalize()} initialized in Production mode.")

    EXCHANGE_INSTANCES[cache_key] = exchange
    return exchange, messages
