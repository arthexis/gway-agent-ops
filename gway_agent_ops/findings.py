"""Validate a bounded, explicitly structured agent findings report."""
from __future__ import annotations

import json
import re

MARKER = "AGENT_OPS_FINDINGS_JSON:"
REQUIRED = ("summary", "findings", "evidence", "limitations")
SECRET = re.compile(r"(?i)(bearer\s+[a-z0-9._-]+|gh[pousr]_[a-z0-9_]+|sk-[a-z0-9_-]+|-----BEGIN [^-]+PRIVATE KEY-----)")


REASONS = frozenset(("missing_marker", "malformed_json", "shape_or_value", "size_limit", "sensitive_content"))
CONSTRAINTS = (" Exactly four fields: summary (10–1200 characters), limitations (3–1200), "
               "findings and evidence (each 1–12 strings of 8–500 characters). "
               "Lengths exclude surrounding whitespace. JSON must be at most 12000 characters. "
               "No Markdown fences, trailing prose, secrets or credentials.")

def diagnose_findings(stdout: str, *, structured: bool = False) -> tuple[dict | None, str | None]:
    """Return only validated findings or a stable, content-free rejection code."""
    if not isinstance(stdout, str):
        return None, "missing_marker"
    if structured:
        raw = stdout.strip()
    else:
        start = stdout.rfind(MARKER)
        if start < 0:
            return None, "missing_marker"
        raw = stdout[start + len(MARKER):].strip()
    if len(raw) > 12000:
        return None, "size_limit"
    try:
        report = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None, "malformed_json"
    if not isinstance(report, dict) or set(report) != set(REQUIRED):
        return None, "shape_or_value"
    if not isinstance(report["summary"], str) or not 10 <= len(report["summary"].strip()) <= 1200:
        return None, "shape_or_value"
    if not isinstance(report["limitations"], str) or not 3 <= len(report["limitations"].strip()) <= 1200:
        return None, "shape_or_value"
    for field in ("findings", "evidence"):
        rows = report[field]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
            return None, "shape_or_value"
        if any(not isinstance(row, str) or not 8 <= len(row.strip()) <= 500 for row in rows):
            return None, "shape_or_value"
    if any(SECRET.search(value) for value in [report["summary"], report["limitations"], *report["findings"], *report["evidence"]]):
        return None, "sensitive_content"
    return report, None


def parse_findings(stdout: str) -> dict | None:
    """Compatibility wrapper for existing consumers."""
    return diagnose_findings(stdout)[0]


# The CLI schema constrains structure; the same stricter local validator
# still enforces trimmed lengths, total size, and sensitive-content checks.
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": list(REQUIRED),
    "properties": {
        "summary": {"type": "string", "minLength": 10, "maxLength": 1200},
        "limitations": {"type": "string", "minLength": 3, "maxLength": 1200},
        **{field: {"type": "array", "minItems": 1, "maxItems": 12,
                   "items": {"type": "string", "minLength": 8, "maxLength": 500}}
           for field in ("findings", "evidence")},
    },
}

def schema_supported(executable, environment):
    """Capability probe before executing any agent work; never retry a turn."""
    import subprocess
    try:
        result = subprocess.run([executable, "exec", "--help"], env=environment,
                                capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return (result.returncode == 0 and "--output-schema" in result.stdout
            and "--output-last-message" in result.stdout)


def run_final(runner, command, *, prompt, structured=False, **options):
    """Prefer a private final-message file; never use logs as schema output."""
    if not structured:
        return runner(command, input=prompt, **options)
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory(prefix="agentops-findings-") as directory:
        schema = Path(directory) / "schema.json"
        final = Path(directory) / "final.json"
        schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
        argv = command[:-1] + ["--output-schema", str(schema),
                                "--output-last-message", str(final), command[-1]]
        # The final instruction overrides only the output envelope, not scope.
        result = runner(argv, input=prompt + "\nReturn the bare schema-constrained JSON object, without the marker. " + CONSTRAINTS,
                        **options)
        if result.returncode == 0:
            try:
                with final.open(encoding="utf-8") as stream:
                    result.stdout = stream.read(12001)
            except (OSError, UnicodeError):
                result.stdout = ""
        return result
