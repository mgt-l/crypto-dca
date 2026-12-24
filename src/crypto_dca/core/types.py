"""Local types for the untyped CCXT and YAML boundaries."""

from collections.abc import Callable, Iterable, Mapping
from typing import Protocol


Number = int | float
Trade = dict[str, object]
Trades = list[Trade]
Ticker = Mapping[str, object]


class Exchange(Protocol):
    """The subset of the CCXT exchange interface used by this package."""

    id: str
    has: Mapping[str, object]
    markets: Mapping[str, object]
    options: Mapping[str, object]
    isSandboxModeEnabled: bool

    def fetch_ticker(self, symbol: str) -> Ticker: ...

    def fetch_tickers(self, symbols: list[str]) -> Mapping[str, Ticker]: ...

    def fetch_order_book(self, symbol: str, *, limit: int) -> Mapping[str, object]: ...

    def fetch_balance(
        self, params: Mapping[str, object] | None = None
    ) -> Mapping[str, object]: ...

    def fetch_trading_fee(self, symbol: str) -> Mapping[str, object]: ...

    def load_markets(self) -> object: ...

    def price_to_precision(self, symbol: str, price: Number) -> str: ...

    def amount_to_precision(self, symbol: str, amount: Number) -> str: ...

    def create_order(
        self,
        *,
        symbol: str,
        type: str,
        side: str,
        amount: Number,
        price: object,
        params: Mapping[str, object],
    ) -> Mapping[str, object]: ...

    def set_sandbox_mode(self, enabled: bool) -> object: ...


class CCXTModule(Protocol):
    """The dynamically exposed parts of the untyped CCXT module."""

    exchanges: Iterable[str]
    InsufficientFunds: type[Exception]
    NetworkError: type[Exception]
    BadResponse: type[Exception]
    ExchangeError: type[Exception]
    OrderImmediatelyFillable: type[Exception]

    def __getattr__(self, name: str) -> Callable[[dict[str, object]], Exchange]: ...
