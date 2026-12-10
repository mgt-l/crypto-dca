from crypto_dca.core.execution import execute_trades, check_balances_and_confirm
from crypto_dca.core.exchange_setup import initialize_exchange
from crypto_dca.core.pricing_engine import calculate_dynamic_amount, calculate_dynamic_price
from crypto_dca.config import COINGECKO_IDS

__version__ = "1.0.0"
__all__ = [
    "execute_trades",
    "check_balances_and_confirm",
    "initialize_exchange",
    "calculate_dynamic_amount",
    "calculate_dynamic_price",
    "COINGECKO_IDS",
]
