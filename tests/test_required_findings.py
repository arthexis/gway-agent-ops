"""Agent Ops requires report evidence, not merely Codex exit 0."""
import json

from gway_agent_ops.findings import MARKER, parse_findings
from gway_agent_ops.executor import build_issue_prompt


def test_valid_report():
    report = {
        "summary": "Dashboard checks were completed.",
        "findings": ["HTTP endpoint responded successfully."],
        "evidence": ["HTTP status 200 observed at the endpoint."],
        "limitations": "No browser screenshot available.",
    }
    assert parse_findings("codex logs\\n" + MARKER + json.dumps(report)) == report


def test_missing_and_incomplete_reports_rejected():
    assert parse_findings("all tests passed") is None
    assert parse_findings(MARKER + '{"summary":"done"}') is None


def test_secret_rejected():
    report = {
        "summary": "Dashboard checks were completed.",
        "findings": ["HTTP endpoint responded successfully."],
        "evidence": ["Credential ghp_123456789 leaked in logs."],
        "limitations": "No browser screenshot available.",
    }
    assert parse_findings(MARKER + json.dumps(report)) is None


def test_prompt_requires_structured_evidence():
    prompt = build_issue_prompt({"repository": "arthexis/example", "number": 1,
                                 "title": "Audit", "body": "Read-only checks"})
    assert MARKER in prompt
    assert "evidence" in prompt
    assert "could not be verified" in prompt


def test_reason_codes_and_sensitive_values():
    from gway_agent_ops.findings import diagnose_findings
    assert diagnose_findings("absent") == (None, "missing_marker")
    assert diagnose_findings(MARKER + "{") == (None, "malformed_json")
    assert diagnose_findings(MARKER + "{}") == (None, "shape_or_value")
    assert diagnose_findings(MARKER + "x" * 12001) == (None, "size_limit")
    report = {"summary": "A valid summary", "limitations": "None known",
              "findings": ["One observation"], "evidence": ["Bearer example-token"]}
    assert diagnose_findings(MARKER + json.dumps(report)) == (None, "sensitive_content")
    report["evidence"] = ["Observed HTTP status 200"]
    assert diagnose_findings(json.dumps(report), structured=True) == (report, None)


def test_schema_runner_only_reads_final_response():
    import subprocess
    from pathlib import Path
    from gway_agent_ops.findings import run_final, diagnose_findings, SCHEMA
    report = {"summary": "A valid summary", "limitations": "None known",
              "findings": ["One observation"], "evidence": ["Observed HTTP status 200"]}
    seen = []
    def runner(argv, **kwargs):
        seen.append(argv)
        assert json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text()) == SCHEMA
        final = Path(argv[argv.index("--output-last-message") + 1])
        final.write_text(json.dumps(report))
        return subprocess.CompletedProcess(argv, 0, "untrusted logs", "")
    result = run_final(runner, ["codex", "exec", "-"], prompt="test", structured=True)
    assert diagnose_findings(result.stdout, structured=True) == (report, None)
    assert not Path(seen[0][seen[0].index("--output-last-message") + 1]).exists()
    assert len(seen) == 1
