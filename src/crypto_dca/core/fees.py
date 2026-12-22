"""Trading fee estimates for DCA funding checks."""

import math
from collections.abc import Mapping
from typing import cast

from crypto_dca.core.types import Exchange, Number


# Added when the fee is unknown. Covers both the fee and price changes.
FALLBACK_BUFFER = 0.01

# Added when the price may still change between the funding check and the order.
PRICE_BUFFER = 0.002

# CCXT returns percentages instead of fractions for some exchanges, such as 0.4 for 0.4%
# on Bitstamp. Higher rates are therefore treated as unknown.
MAX_FEE_RATE = 0.02


def estimate_buy_buffer(
    exchange: Exchange,
    symbol: str,
    order_type: str,
    params: object,
    *,
    is_fixed_price: bool,
) -> float:
    """Return the share of a buy order's cost to add for fees and price changes."""
    price_buffer = 0.0 if is_fixed_price else PRICE_BUFFER

    if _is_fee_taken_from_bought_coin(exchange, symbol):
        return price_buffer

    # Only a post-only limit order is certain to pay the maker fee.
    is_post_only = (
        isinstance(params, Mapping)
        and cast(Mapping[str, object], params).get("postOnly") is True
    )
    role = "maker" if order_type == "limit" and is_post_only else "taker"
    try:
        # CCXT uses fetchTradingFees here if the exchange has no endpoint for a single pair.
        rate = _validated_rate(exchange.fetch_trading_fee(symbol).get(role))
    except Exception:
        return FALLBACK_BUFFER

    # A rebate is paid after the trade, so it does not lower the required balance.
    return max(rate, 0.0) + price_buffer


def _is_fee_taken_from_bought_coin(exchange: Exchange, symbol: str) -> bool:
    market = exchange.markets.get(symbol)
    if not isinstance(market, Mapping):
        return False
    # "get" means that the fee is charged in the currency the trader receives.
    return cast(Mapping[str, object], market).get("feeSide") in ("get", "base")


def _validated_rate(value: object) -> Number:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("the exchange returned no valid rate")
    if value > MAX_FEE_RATE:
        raise ValueError("the rate is too high to be a fraction")
    return value
