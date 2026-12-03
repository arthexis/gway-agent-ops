import pytest

from gway_agent_ops.app_server_events import ERROR_CODES
from gway_agent_ops.quota_outcome import CATEGORIES, classify_record, terminal_category
from gway_agent_ops.app_server_journal import Journal
from test_background_continuation import REF, AT, THREAD
from test_managed_app_server import TURN


def test_every_pinned_code_has_an_explicit_category():
    assert set(CATEGORIES) == ERROR_CODES


@pytest.mark.parametrize("code,expected", [
    ("usageLimitExceeded", "included_usage_exhausted"),
    ("rateLimitExceeded", "rate_limited"),
    ("sessionBudgetExceeded", "session_budget_exhausted"),
    ("apiKeySpendLimitExceeded", "spend_limit"),
    ("projectSpendLimitExceeded", "spend_limit"),
    ("organizationSpendLimitExceeded", "spend_limit"),
    ("serverOverloaded", "service_capacity"),
    ("inferenceHookDenied", "policy_block"),
    ("responseStreamDisconnected", "transport_error"),
    ("unauthorized", "authentication"),
    ("future", "unknown_failure"), (None, "unknown_failure"),
])
def test_only_included_quota_failure_is_candidate(code, expected):
    result = classify_record({"phase": "process_reaped", "terminal_status": "failed",
                              "error_code": code})
    assert result["category"] == expected
    assert result["quota_recovery_candidate"] is (code == "usageLimitExceeded")


@pytest.mark.parametrize("phase,status,interrupt", [
    ("prepared", None, None), ("launch_pending", None, None),
    ("acknowledged", None, None), ("terminal_observed", "failed", None),
    ("process_reaped", "completed", None),
    ("process_reaped", "interrupted", None),
    ("process_reaped", "failed", "requested"),
    ("process_reaped", "failed", "sent"),
    ("process_reaped", "failed", "acknowledged"),
])
def test_nonterminal_unclean_and_cancelled_never_resume(phase, status, interrupt):
    row = {"phase": phase, "terminal_status": status,
           "error_code": "usageLimitExceeded", "interrupt": interrupt}
    assert not classify_record(row)["quota_recovery_candidate"]


def test_durable_record_classification_survives_restart(tmp_path):
    j = Journal(REF, AT, root=tmp_path).create(workspace=tmp_path, codex_home=tmp_path,
        policy="a"*64, account="b"*64)
    j.transition("launch_pending", thread_id=THREAD)
    j.transition("acknowledged", thread_id=THREAD, turn_id=TURN)
    j.transition("terminal_observed", thread_id=THREAD, turn_id=TURN,
                 status="failed", error_code="usageLimitExceeded")
    assert not j.classify()["quota_recovery_candidate"]
    j.transition("process_reaped")
    reopened = Journal(REF, AT, root=tmp_path)
    result = reopened.classify()
    assert result["quota_recovery_candidate"]
    assert result["category"] == "included_usage_exhausted"
    assert "account" not in result and "thread_id" not in result
