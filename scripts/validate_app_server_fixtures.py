#!/usr/bin/env python3
"""Offline validation of synthetic lifecycle fixtures against pinned Codex schemas.

Requires jsonschema only for this development check, not in the runtime.
Does not start an App Server or read account/configuration data.
"""
import argparse
import hashlib
import json
from pathlib import Path

from jsonschema import Draft7Validator

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/app_server_0_173_lifecycle.json"
SCHEMAS = {
    "ErrorNotification": ("error", "retry"),
    "TurnCompletedNotification": ("terminal",),
}


def validate(schema_dir, fixture_path=FIXTURE):
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    if fixture.get("protocol") != "codex-cli 0.173.0":
        raise ValueError("unsupported_fixture_protocol")
    for name, keys in SCHEMAS.items():
        matches = sorted(schema_dir.rglob(name + ".json"))
        if len(matches) != 1:
            raise ValueError("schema_missing_or_ambiguous: " + name)
        raw = matches[0].read_bytes()
        if hashlib.sha256(raw).hexdigest() != fixture["schema_sha256"][name]:
            raise ValueError("schema_fingerprint_mismatch: " + name)
        schema = json.loads(raw)
        Draft7Validator.check_schema(schema)
        validator = Draft7Validator(schema)
        for key in keys:
            expected_method = "error" if name == "ErrorNotification" else "turn/completed"
            if fixture[key].get("method") != expected_method or "id" in fixture[key]:
                raise ValueError("fixture_envelope_invalid: " + key)
            validator.validate(fixture[key]["params"])
            print(key + ": valid")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema_dir", type=Path)
    args = parser.parse_args()
    validate(args.schema_dir)


if __name__ == "__main__":
    main()
