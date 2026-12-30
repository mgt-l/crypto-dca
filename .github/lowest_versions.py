"""Print the lowest allowed version of each runtime dependency as an exact pin."""

import re
import tomllib
from pathlib import Path

pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
dependencies = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
if not dependencies:
    raise SystemExit("pyproject.toml lists no dependencies.")

for dependency in dependencies:
    # Anything else would let pip choose a newer version without an error.
    match = re.fullmatch(r"([\w.-]+)>=([\w.]+)", dependency)
    if not match:
        raise SystemExit(f"Expected 'name>=version' in pyproject.toml, got {dependency!r}.")
    print(f"{match[1]}=={match[2]}")
