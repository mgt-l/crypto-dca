import os
from dotenv import find_dotenv, load_dotenv

# Search from the working directory, because an installed package lives in site-packages.
# This must run before the settings below are read.
_dotenv_path = find_dotenv(usecwd=True)
if _dotenv_path:
    _ = load_dotenv(_dotenv_path)

def get_env_int(key: str, default: int) -> int:
    """Safely retrieves an integer from environment variables.
    
    Returns the default value if the key is missing, empty, or not a valid integer.
    Ensures the returned value is non-negative.
    """
    value = os.getenv(key)
    if value is None or value.strip() == "":
        return default
    try:
        parsed_value = int(value)
        return max(0, parsed_value)
    except ValueError:
        return default

# True = testnet/fake-money, False = production.
# Some exchanges (e.g., Kraken) override this at trade-level execution.
USE_SANDBOX = False 

# Cache TTLs (in seconds)
# Allows runtime tuning of data freshness vs API rate limit consumption.
TICKER_CACHE_TTL = get_env_int("TICKER_CACHE_TTL", 60)
ORDERBOOK_CACHE_TTL = get_env_int("ORDERBOOK_CACHE_TTL", 60)
EXCHANGE_INSTANCE_TTL = get_env_int("EXCHANGE_INSTANCE_TTL", 3600)

# CoinGecko uses slug IDs instead of tickers.
# Strategy files can add or override entries with config.coingecko_ids.
COINGECKO_IDS: dict[str, str] = {
    'BTC': 'bitcoin',
    'ETH': 'ethereum',
    'SOL': 'solana',
    'BNB': 'binancecoin',
    'XRP': 'ripple',
    'ADA': 'cardano',
    'DOGE': 'dogecoin',
    'LINK': 'chainlink',
    'USDC': 'usd-coin',
    'USDT': 'tether',
}
