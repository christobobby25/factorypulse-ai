"""``fp-schemas``: export the event contracts as JSON Schema files (repo ``schemas/``).

The Pydantic models are the source of truth; ``tests/unit/test_event_schemas.py`` fails when the committed files
drift from them, so consumers in other languages can rely on ``schemas/``.

    fp-schemas export [--out ../schemas]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from factorypulse.events.models import EVENT_TYPES, SCHEMA_BASE, CloudEvent

DEFAULT_OUT = Path(__file__).resolve().parents[3].parent / "schemas"


def build() -> dict[str, dict[str, Any]]:
    """File name -> JSON Schema for each event payload, plus the CloudEvents envelope."""
    out: dict[str, dict[str, Any]] = {}
    for event_type, model in EVENT_TYPES.items():
        name = event_type.removeprefix("com.factorypulse.") + ".json"
        schema = model.model_json_schema(mode="serialization")
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": SCHEMA_BASE + name, **schema}
        schema["description"] = f"Payload (`data`) of CloudEvents type `{event_type}`. " + (
            schema.get("description") or ""
        ).strip("` ")
        out[name] = schema
    envelope = CloudEvent.model_json_schema(mode="serialization")
    out["cloudevent.envelope.json"] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_BASE + "cloudevent.envelope.json",
        **envelope,
    }
    return out


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def export(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, schema in build().items():
        path = out_dir / name
        path.write_text(render(schema))
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fp-schemas", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    ex = sub.add_parser("export", help="write JSON Schema files")
    ex.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    for path in export(args.out):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
