# Repository guidance

`crypto-dca` is a command-line tool and Python package that places dollar-cost
averaging orders on cryptocurrency exchanges through CCXT. It can spend real
money, so prefer refusing an order over guessing. See `README.md` for usage,
`ARCHITECTURE.md` for how the code works, and `STRUCTURE.md` for the repository
layout and where to add new code.

## Setup and checks

Use Python 3.14 in a `.venv` (see "Development" in `README.md`) and run these before every commit. The package supports Python 3.13 and 3.14, and GitHub tests both on every pull request.

```bash
python -m pip install -e ".[test,dev]"
python -m pytest
python -m basedpyright
```

## Order safety

- Never place live orders or use real API keys in tests or while developing. Mock all exchange and CoinGecko requests.
- With `use_sandbox: true`, never place a real order. Skip an exchange whose testnet keys or sandbox mode are unavailable; never fall back to production keys.
- Kraken spot has no testnet. In sandbox mode it uses production keys to read balances and trading fees and to check orders, and only for trades with `validate: true`.
- Send every order through `_create_order` in `core/execution.py`, which enforces these rules.
- Never resend an order whose outcome is unknown, such as after a network error or unreadable reply. Tell the user to check the exchange. Retry only after a definite rejection.
- Add a test for every change to order safety, and confirm that it fails without the change.

## Code and tests

- Test rejected input through the CLI or public functions, including the error message and exit code.
- Warnings about skipped trades and uncertain orders must stay visible with `--quiet`.
- Update `README.md` and `examples/` when strategy fields, options or defaults change.
- When a change adds, moves or removes a source file, or changes documented behavior, update `STRUCTURE.md` or `ARCHITECTURE.md` in the same pull request.
- Use plain, direct language in documentation, comments and messages.

## CCXT problems

- Report CCXT defects to `ccxt/ccxt` instead of adding error handling for them here. Keep a workaround only if the user agrees, and open an issue to remove it later.
- Include a short script that runs without API keys if possible, its exact output, the cause and the expected behavior. Say so if exchange replies are constructed.
- Show the user the draft before posting it.

## Branches and pull requests

- `main` is protected and changes only through pull requests. Create a feature branch before editing files.
- Do not commit, push, open a pull request or amend commits unless the user asks.
- In pull requests, summarize the change, the reason for it and how it was tested.

## Privacy

- Never commit `.env` files, API keys or personal strategies. Use generic amounts and coins in examples and tests.

## Releases

- Set the version in both `pyproject.toml` and `src/crypto_dca/__init__.py`, and tag it `vX.Y.Z`.
- Publishing a GitHub release uploads the package to PyPI and cannot be undone. Only a maintainer may do this.
