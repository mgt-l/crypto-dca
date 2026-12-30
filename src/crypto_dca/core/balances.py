"""Free balances for the funding check."""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import cast

from crypto_dca.core.debug import log_request
from crypto_dca.core.types import Exchange


_MAX_REPLIES = 10


def fetch_free_balances(exchange: Exchange) -> Mapping[str, object]:
    """Fetch the free balances, or raise an error if a reply is not JSON or pages are missing.

    CCXT would otherwise show such a balance as missing funds. JSON without the expected
    fields is not detected.
    """
    with log_request(exchange.id.capitalize(), "fetch_balance"), _checked_replies(exchange):
        if exchange.id == "coinbase":
            # CCXT's default Coinbase endpoint reads only one page of accounts.
            balance = exchange.fetch_balance({"v3": True})
        else:
            balance = exchange.fetch_balance()

    info = balance.get("info")
    if isinstance(info, Mapping) and cast(Mapping[str, object], info).get("has_next") is True:
        raise ValueError("The balance is incomplete, because the exchange has more pages.")
    return cast(Mapping[str, object], balance.get("free", {}))


@contextmanager
def _checked_replies(exchange: Exchange) -> Generator[None]:
    """Refuse endless paging, and replies that are not a JSON object or list.

    A client must not be used by another thread meanwhile, because its reply hook is replaced.
    """
    original = exchange.on_rest_response
    replies = 0

    def check(code: int, *args: object) -> str:
        nonlocal replies
        replies += 1
        if replies > _MAX_REPLIES:
            raise ValueError(f"The balance has more than {_MAX_REPLIES} pages.")
        body = original(code, *args)
        # CCXT reports error statuses itself, but reads a blank page or HTML as no funds.
        if code < 400 and exchange.parse_json(body) is None:
            problem = "not a JSON object or list" if body else "blank"
            raise ValueError(f"The balance reply is {problem} (HTTP {code}).")
        return body

    exchange.on_rest_response = check
    try:
        yield
    finally:
        exchange.on_rest_response = original
