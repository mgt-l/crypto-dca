"""Validated free-balance reads for DCA funding checks."""

import math
from collections.abc import Mapping
from typing import cast

from crypto_dca.core.debug import log_request
from crypto_dca.core.types import Exchange, Number


_COINBASE_BALANCE_PAGE_LIMIT = 10
_COINBASE_ACCOUNT_TYPES = {"ACCOUNT_TYPE_CRYPTO", "ACCOUNT_TYPE_FIAT"}


def fetch_free_balances(exchange: Exchange) -> Mapping[str, object]:
    """Fetch free balances for funding checks, paging through Coinbase v3 accounts."""
    if exchange.id.lower() == "coinbase":
        return _fetch_coinbase_free_balances(exchange)

    with log_request(exchange.id.capitalize(), "fetch_balance"):
        response = exchange.fetch_balance()
    return cast(Mapping[str, object], response.get("free", {}))


def _fetch_coinbase_free_balances(exchange: Exchange) -> dict[str, Number]:
    balances: dict[str, float] = {}
    seen_accounts: dict[str, tuple[str, str, float]] = {}
    requested_cursors: set[str] = set()
    cursor: str | None = None

    for page_number in range(1, _COINBASE_BALANCE_PAGE_LIMIT + 1):
        params: dict[str, object] = {"v3": True}
        if cursor is not None:
            params["cursor"] = cursor

        with log_request(exchange.id.capitalize(), f"fetch_balance page {page_number}"):
            raw_response: object = cast(object, exchange.fetch_balance(params))
        if not isinstance(raw_response, Mapping):
            raise ValueError(f"Coinbase balance page {page_number} must be a mapping.")
        response = cast(Mapping[str, object], raw_response)
        info = response.get("info")
        if not isinstance(info, Mapping):
            raise ValueError(f"Coinbase balance page {page_number} has no valid raw info.")
        info = cast(Mapping[str, object], info)

        accounts = info.get("accounts")
        if not isinstance(accounts, list):
            raise ValueError(f"Coinbase balance page {page_number} has no valid accounts list.")
        for index, raw_account in enumerate(cast(list[object], accounts)):
            if not isinstance(raw_account, Mapping):
                raise ValueError(
                    f"Coinbase balance page {page_number} account {index} must be a mapping."
                )
            raw_account = cast(Mapping[str, object], raw_account)
            account_type = raw_account.get("type")
            if not isinstance(account_type, str):
                raise ValueError(
                    f"Coinbase balance page {page_number} account {index} has no valid type."
                )
            if account_type not in _COINBASE_ACCOUNT_TYPES:
                continue

            account_id = raw_account.get("uuid")
            currency = raw_account.get("currency")
            available = raw_account.get("available_balance")
            if not isinstance(account_id, str) or not account_id.strip():
                raise ValueError(
                    f"Coinbase balance page {page_number} account {index} has no valid uuid."
                )
            if not isinstance(currency, str) or not currency.strip():
                raise ValueError(
                    f"Coinbase balance page {page_number} account {index} has no valid currency."
                )
            if not isinstance(available, Mapping):
                raise ValueError(
                    f"Coinbase balance page {page_number} account {index} has no valid available_balance."
                )
            available = cast(Mapping[str, object], available)
            available_currency = available.get("currency")
            if available_currency != currency:
                raise ValueError(
                    f"Coinbase balance page {page_number} account {index} has mismatched currencies."
                )
            amount = _validated_amount(
                available.get("value"),
                f"Coinbase balance page {page_number} account {index} available balance",
            )

            account = (account_type, currency, amount)
            previous_account = seen_accounts.get(account_id)
            if previous_account is not None:
                if previous_account != account:
                    raise ValueError("Coinbase account data changed between balance pages.")
                continue
            seen_accounts[account_id] = account
            balances[currency] = _validated_sum(
                balances.get(currency, 0.0), amount, f"Coinbase {currency} free balance"
            )

        has_next = info.get("has_next")
        if not isinstance(has_next, bool):
            raise ValueError(f"Coinbase balance page {page_number} has invalid has_next.")
        if not has_next:
            return balances

        next_cursor = info.get("cursor")
        if not isinstance(next_cursor, str) or not next_cursor.strip():
            raise ValueError(f"Coinbase balance page {page_number} has no valid next cursor.")
        if next_cursor in requested_cursors:
            raise ValueError("Coinbase balance pagination cursor did not advance.")
        requested_cursors.add(next_cursor)
        if page_number == _COINBASE_BALANCE_PAGE_LIMIT:
            raise ValueError(
                f"Coinbase balance pagination exceeded {_COINBASE_BALANCE_PAGE_LIMIT} pages."
            )
        cursor = next_cursor

    raise ValueError("Coinbase balance pagination ended unexpectedly.")


def _validated_amount(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{label} must be a finite non-negative number.")
    try:
        amount = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{label} must be a finite non-negative number.") from error
    if not math.isfinite(amount) or amount < 0:
        raise ValueError(f"{label} must be a finite non-negative number.")
    return amount


def _validated_sum(current: float, amount: float, label: str) -> float:
    total = current + amount
    if not math.isfinite(total):
        raise ValueError(f"{label} must be finite.")
    return total
