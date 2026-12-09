"""``fp-openapi``: write the API's OpenAPI 3.1 document (the REST contract; doc 05) to ``contracts/openapi.json``.
The web app generates its TypeScript types from it (``npm run gen:api``); CI fails when it is stale."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from factorypulse.api.app import create_app
from factorypulse.core.config import Settings

DEFAULT_OUT = Path(__file__).resolve().parents[4] / "contracts" / "openapi.json"


def render() -> str:
    app = create_app(Settings(dev_auth_enabled=True, log_level="WARNING"))
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fp-openapi")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true", help="exit 1 if the file is out of date")
    args = parser.parse_args(argv)
    text = render()
    if args.check:
        current = args.out.read_text() if args.out.exists() else ""
        if current != text:
            print(f"{args.out} is out of date: run `uv run fp-openapi`")
            return 1
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text)
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
