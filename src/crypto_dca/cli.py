import os
import logging
import argparse
import importlib
from typing import cast
from crypto_dca import __version__
from crypto_dca.core.execution import check_balances_and_confirm, execute_trades, ValidatedConfig


def _runtime_value(value: ValidatedConfig | None) -> object:
    """Keep the runtime validation branch for callers that monkeypatch the checker."""
    return value


def select_strategy_file(directory: str) -> str | None:
    """Prompt for a strategy file in a directory, returning None when the user quits."""
    if not os.path.isdir(directory):
        logging.error(f"[-] Strategy directory '{directory}' not found.")
        raise SystemExit(1)

    yaml_files = sorted(
        name
        for name in os.listdir(directory)
        if name.endswith(('.yaml', '.yml')) and os.path.isfile(os.path.join(directory, name))
    )
    if not yaml_files:
        logging.error(f"[-] No YAML strategy files found in '{directory}'.")
        raise SystemExit(1)

    # The list is part of the prompt, so it is printed even with --quiet.
    print("\nSelect a strategy file:")
    for number, name in enumerate(yaml_files, start=1):
        print(f"  [{number}] {name}")

    while True:
        user_input = input("\nEnter the number of the file to load (or 'q' to quit): ").strip().lower()
        if user_input == 'q':
            return None
        try:
            choice = int(user_input)
        except ValueError:
            choice = 0
        if 1 <= choice <= len(yaml_files):
            path = os.path.join(directory, yaml_files[choice - 1])
            logging.info(f"\n[*] Loaded configuration from: {path}\n")
            return path
        print(f"[-] Invalid input. Enter a number between 1 and {len(yaml_files)}, or 'q'.")


def main():
    parser = argparse.ArgumentParser(
        prog="crypto-dca", description="crypto-dca: dollar-cost averaging CLI"
    )
    _ = parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    _ = parser.add_argument("--quiet", "-q", action="store_true", help="Suppress info messages")
    _ = parser.add_argument(
        "--strategies-dir",
        metavar="PATH",
        default="strategies",
        help="Directory containing strategy YAML files (default: %(default)s)",
    )
    args = parser.parse_args()

    # Determine logging level based on flags
    verbose = cast(bool, args.verbose)
    level = logging.WARNING if cast(bool, args.quiet) and not verbose else logging.INFO

    # Configure logging to mimic print() for CLI users
    logging.basicConfig(level=level, format="%(message)s")
    # Its warnings can contain the full request URL, including the signature.
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    if verbose:
        # Only for this package: CCXT and urllib3 log API keys and request signatures at DEBUG.
        package_logger = logging.getLogger("crypto_dca")
        package_logger.setLevel(logging.DEBUG)
        ccxt_version = cast(str, importlib.import_module("ccxt").__version__)
        package_logger.debug(f"[debug] crypto-dca {__version__}, CCXT {ccxt_version}")

    config_path = select_strategy_file(cast(str, args.strategies_dir))

    if config_path:
        try:
            confirmed_trades = _runtime_value(check_balances_and_confirm(config_path))
        except ValueError as error:
            logging.error(f"\n[!] Invalid strategy configuration: {error}")
            raise SystemExit(1) from None

        if confirmed_trades is None:
            logging.info("\n[*] Trade execution aborted by user.")
        elif not isinstance(confirmed_trades, ValidatedConfig):
            logging.error("\n[!] Error: Invalid configuration object returned.")
        elif not confirmed_trades.trades:
            logging.info("\n[*] No valid trades to execute (all trades failed pre-checks).")
        else:
            logging.info("\n[*] Starting trade execution...")
            try:
                execute_trades(validated_config=confirmed_trades)
            except KeyboardInterrupt:
                # A traceback would hide the warning about an interrupted order.
                logging.error(
                    "\n[!] Interrupted. The remaining trades were not executed. "
                    + "Check the exchange for orders already placed before running again."
                )
                raise SystemExit(130) from None
    else:
        logging.info("\n[*] Exiting script.")

if __name__ == "__main__":
    main()
