import json
from dataclasses import asdict
from pathlib import Path

from gway_agent_ops.app_server_events import lifecycle_event
from gway_agent_ops.app_server_transport import SUPPORTED_VERSION


def fixtures():
    return json.loads((Path(__file__).parent / "fixtures/app_server_0_173_lifecycle.json").read_text())


def test_pinned_quota_events_are_distinct_from_terminal():
    data = fixtures()
    assert data["protocol"] == SUPPORTED_VERSION
    for key in ("error", "retry"):
        event = lifecycle_event(data[key])
        assert event.error_code == "usageLimitExceeded"
        assert event.will_retry is (key == "retry")
        assert not event.quota_terminal
        assert "synthetic" not in str(asdict(event))
    assert lifecycle_event(data["terminal"]).quota_terminal


def test_spend_limit_and_unknown_error_are_not_quota_terminal():
    for code in ("projectSpendLimitExceeded", "rateLimitExceeded", {"future": True}, None):
        data = fixtures()["terminal"]
        data["params"]["turn"]["error"]["codexErrorInfo"] = code
        assert not lifecycle_event(data).quota_terminal


def test_malformed_identity_status_and_request_fail_closed():
    data = fixtures()["terminal"]
    data["params"]["turn"]["status"] = "inProgress"
    assert lifecycle_event(data) is None
    data = fixtures()["error"]
    data["params"]["willRetry"] = 1
    assert lifecycle_event(data) is None
    data = fixtures()["error"]
    data["id"] = 1
    assert lifecycle_event(data) is None
    data = fixtures()["error"]
    data["params"]["threadId"] = "invalid"
    assert lifecycle_event(data) is None



def test_malformed_error_cannot_become_quota_terminal():
    data = fixtures()["terminal"]
    del data["params"]["turn"]["error"]["message"]
    assert not lifecycle_event(data).quota_terminal
    data = fixtures()["error"]
    del data["params"]["error"]["message"]
    assert lifecycle_event(data) is None


def test_known_object_variants_are_sanitized_and_not_quota():
    for code in ("httpConnectionFailed", "responseStreamConnectionFailed",
                 "responseStreamDisconnected", "responseTooManyFailedAttempts"):
        data = fixtures()["terminal"]
        data["params"]["turn"]["error"]["codexErrorInfo"] = {
            code: {"httpStatusCode": 429, "private": "SECRET"}}
        event = lifecycle_event(data)
        assert event.error_code == code and not event.quota_terminal
        assert "SECRET" not in str(asdict(event))


def test_unknown_or_malformed_variant_does_not_leak():
    for code in ("PRIVATE_PROVIDER_CODE", {"private": "SECRET"},
                 {"httpConnectionFailed": {"httpStatusCode": True}},
                 {"httpConnectionFailed": {}, "other": {}}):
        data = fixtures()["terminal"]
        data["params"]["turn"]["error"]["codexErrorInfo"] = code
        event = lifecycle_event(data)
        assert event.error_code is None and not event.quota_terminal
