# Contributing

## Reporting a problem

- **Vulnerabilities:** do not open a public issue. Follow [SECURITY.md](SECURITY.md).
- **Bugs and ideas:** [open an issue](https://github.com/mgt-l/crypto-dca/issues). For a bug, include the version of `crypto-dca`, CCXT and Python, the output, and the steps to reproduce it, with a sandbox strategy if possible. Do not run a live strategy again just to reproduce a problem.

Never include API keys, your `.env` file, account details or your personal strategies. Use generic coins and amounts.

## Changing the code

For anything larger than a small fix, open an issue first, so that we can agree on the approach.

1. Fork and clone the repository, and set up the project as described under [Development](README.md#development) in the README.
2. Read [AGENTS.md](AGENTS.md). Its rules on order safety, tests and documentation apply to everyone, not only to AI agents. Instructions about asking "the user" are for AI agents. [STRUCTURE.md](STRUCTURE.md) shows where new code belongs, and [ARCHITECTURE.md](ARCHITECTURE.md) explains how the tool works.
3. Create a branch, make the change and run the tests and the type check. Never use real API keys or place real orders while developing.
4. Open a pull request against `main` that says what changed, why, and how you tested it.
