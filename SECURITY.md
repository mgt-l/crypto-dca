# Security policy

## Supported versions

Only the latest release gets security fixes. The README explains [how to update](README.md#updating).

## Reporting a vulnerability

Please do not open a public issue. [Report it privately on GitHub](https://github.com/mgt-l/crypto-dca/security/advisories/new) instead, and include:

- the version of `crypto-dca`, CCXT and Python
- what can happen, for example an exposed API key or an order that should not have been placed
- the steps to reproduce it, with a sandbox strategy if possible

Never include API keys, your `.env` file or account details. If a key may have been exposed, delete it on the exchange first.

Report vulnerabilities in CCXT or another dependency to that project, unless `crypto-dca` uses it in an unsafe way.
