"""Checks for the values of a trade, shared by the funding check and the execution."""

import math
import reprlib
from collections.abc import Mapping

from crypto_dca.core.types import Number, Trade

PRICE_INSTRUCTIONS = ("best_bid", "best_ask", "mid_price")


def _finite_number(value: object) -> float | None:
    """Return a number or numeric string as a finite float, or None if it is not one."""
    # YAML reads words such as yes and on as booleans, which Python would count as 1.
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_amount(value: object) -> tuple[float, str | None]:
    """Split an amount such as 0.05 or "100 EUR" into its value and upper-case currency."""
    if value is None:
        raise ValueError("Missing 'amount' configuration.")

    currency: str | None = None
    number_part = value
    if isinstance(value, str):
        parts = value.split()
        if len(parts) == 2:
            number_part, currency = parts[0], parts[1].upper()
        elif len(parts) > 2:
            raise ValueError(
                f"Invalid dynamic amount format: {reprlib.repr(value)}. "
                + "Format must be 'VALUE CURRENCY' (e.g., '100 EUR')."
            )

    number = _finite_number(number_part)
    if number is None or number <= 0:
        raise ValueError(
            f"Invalid dynamic amount format: {reprlib.repr(value)}. 'amount' must be a finite "
            + "number above zero, optionally followed by a currency (e.g., '100 EUR')."
        )
    return number, currency


def parse_price(value: object) -> Number | str:
    """Return a price instruction unchanged, or a fixed price as a number."""
    if isinstance(value, str) and value in PRICE_INSTRUCTIONS:
        return value
    number = _finite_number(value)
    if number is None or number <= 0:
        raise ValueError(
            "'price' must be a finite number above zero, best_bid, best_ask or mid_price, "
            + f"got {'no value' if value is None else reprlib.repr(value)}."
        )
    return value if isinstance(value, (int, float)) else number


def parse_max_deviation(value: object) -> float:
    """Return the price protection limit as a fraction."""
    number = _finite_number(value)
    if number is None or number < 0:
        raise ValueError(
            "'max_price_deviation' must be a finite number of zero or more, "
            + f"got {reprlib.repr(value)}."
        )
    return number


def check_trade_values(trade: Trade) -> Trade:
    """Return the trade with a price in quotes as a number.

    Raise a ValueError that names the first field with an invalid value.
    """
    _ = parse_amount(trade.get("amount"))
    price = trade.get("price")
    # Only limit orders need a price.
    if price is not None or trade.get("type") == "limit":
        trade = {**trade, "price": parse_price(price)}
    # A blank value must not switch off the price protection.
    if "max_price_deviation" in trade:
        _ = parse_max_deviation(trade["max_price_deviation"])
    params = trade.get("params")
    if params is not None and not isinstance(params, Mapping):
        raise ValueError(f"'params' must be a mapping, got {reprlib.repr(params)}.")
    return trade
