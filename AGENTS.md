# Repository guidance

`crypto-dca` is a command-line tool and Python package that places dollar-cost
averaging orders on cryptocurrency exchanges through CCXT. It can spend real
money, so prefer refusing an order over guessing. See `README.md` for usage.

## Setup and checks

Run these before every commit. The package supports Python 3.13 and 3.14.

```bash
python -m pip install -e ".[test,dev]"
python -m pytest
python -m basedpyright
```

## Order safety

- Never place live orders or use real API keys in tests or while developing. Mock all exchange and CoinGecko requests.
- With `use_sandbox: true`, never place a real order. Skip an exchange whose testnet keys or sandbox mode are unavailable; never fall back to production keys.
- Kraken spot has no testnet. In sandbox mode it uses production keys only to check orders, and only for trades with `validate: true`.
- Send every order through `_create_order` in `core/execution.py`, which enforces these rules.
- Never resend an order whose outcome is unknown, such as after a network error or unreadable reply. Tell the user to check the exchange. Retry only after a definite rejection.
- Add a test for every change to order safety, and confirm that it fails without the change.

## Code and tests

- Test rejected input through the CLI or public functions, including the error message and exit code.
- Warnings about skipped trades and uncertain orders must stay visible with `--quiet`.
- Update `README.md` and `examples/` when strategy fields, options or defaults change.
- Use plain, direct language in documentation, comments and messages.

## Privacy

- Never commit `.env` files, API keys or personal strategies. Use generic amounts and coins in examples and tests.

## Releases

- Set the version in both `pyproject.toml` and `src/crypto_dca/__init__.py`, and tag it `vX.Y.Z`.
- Publishing a GitHub release uploads the package to PyPI and cannot be undone. Only a maintainer may do this.
