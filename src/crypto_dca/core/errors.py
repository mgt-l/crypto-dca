"""Error messages that are safe to show and log."""

import importlib
import re
from typing import cast

from crypto_dca.core.types import CCXTModule

ccxt: CCXTModule = cast(
    CCXTModule, cast(object, importlib.import_module("ccxt"))
)


def error_text(error: Exception) -> str:
    """Return an error message without the query strings of request URLs.

    They can contain the request signature and the API key ID.
    """
    text = re.sub(r"(https?://[^\s?]+)\?\S*", r"\1", str(error))
    # For network errors, CCXT gives only the URL, so the type is the actual reason.
    if isinstance(error, (ccxt.NetworkError, ccxt.ExchangeError)):
        return f"{type(error).__name__}: {text}"
    return text
