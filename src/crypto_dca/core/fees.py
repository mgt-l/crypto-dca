"""Trading fee estimates for DCA funding checks."""

import importlib
import logging
import math
from collections.abc import Mapping
from typing import cast

from crypto_dca.core.debug import log_request
from crypto_dca.core.types import CCXTModule, Exchange, Number

ccxt: CCXTModule = cast(
    CCXTModule, cast(object, importlib.import_module("ccxt"))
)

logger = logging.getLogger(__name__)

# Added when the fee is unknown. Covers both the fee and price changes.
FALLBACK_BUFFER = 0.01

# Added when the price may still change between the funding check and the order.
PRICE_BUFFER = 0.002

# CCXT returns percentages instead of fractions for some exchanges, such as 0.4 for 0.4%
# on Bitstamp. Higher rates are therefore treated as unknown.
MAX_FEE_RATE = 0.02


class _FeeUnknown(Exception):
    """The fee is not usable. The message contains no reply from the exchange."""


class TradingFees:
    """The trading fees requested during one funding check."""

    def __init__(self) -> None:
        self._fees: dict[tuple[str, str], Mapping[str, object]] = {}
        # Pairs, or whole exchanges after a network error.
        self._failed: set[tuple[str, str] | str] = set()

    def fetch(self, exchange: Exchange, symbol: str) -> Mapping[str, object]:
        """Return the fees of a pair, or raise an error if they are not available.

        A failed request is not repeated. After a network error, the exchange is not asked for
        other pairs either, because each request could wait for the full timeout.
        """
        key = (exchange.id, symbol)
        if key not in self._fees:
            if key in self._failed or exchange.id in self._failed:
                raise _FeeUnknown("not requested after an earlier error")
            try:
                with log_request(exchange.id.capitalize(), f"fetch_trading_fee {symbol}"):
                    # CCXT uses fetchTradingFees here if there is no endpoint for a single pair.
                    self._fees[key] = exchange.fetch_trading_fee(symbol)
            except Exception as error:
                self._failed.add(exchange.id if isinstance(error, ccxt.NetworkError) else key)
                raise
        return self._fees[key]


def estimate_buy_buffer(
    fees: TradingFees,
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
        rate = _validated_rate(fees.fetch(exchange, symbol).get(role))
    except Exception as error:
        reason = str(error) if isinstance(error, _FeeUnknown) else type(error).__name__
        logger.debug(
            f"[debug] {exchange.id.capitalize()} fee of {symbol} unknown ({reason}), "
            + f"adding {FALLBACK_BUFFER:.0%} instead"
        )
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
        raise _FeeUnknown("the exchange returned no valid rate")
    if value > MAX_FEE_RATE:
        raise _FeeUnknown("the rate is too high to be a fraction")
    return value
