"""Sanitized #791 corpus: candidates never grant authority or change scope."""
import json
import subprocess

from gway_agent_ops.assignment_diagnostics import owner_comments, review
from gway_agent_ops.executor import preview

ISSUE = {"repository": "arthexis/example", "number": 19,
         "url": "https://github.com/arthexis/example/issues/19",
         "title": "Implement the authorized fix", "body": "",
         "creator": "arthexis", "creator_id": 42001, "comments": 2}


def test_historical_corpus_review_and_preserve_restrictions():
    issue = {**ISSUE, "body": "\n".join((
        "This must be executed manually.",  # #154/#1057
        "Esperar confirmación antes de continuar.",
        "Publish a pull request.",  # #204/#140, worker cannot publish
        "Do not deploy.",  # real scope boundary
        "Manual tests must pass.",  # #142
        "No additional approval is needed.",
        "Never wait for operator.",
        "Wait for CI receipt.",
        "Historical: operator-only.",
        "> Wait for user.",
        "```", "wait for user", "```",
        "Design a workflow to request approval.",
        "No ejecutar todavía.",
    ))}
    data = review(issue)
    assert [f["category"] for f in data["findings"]] == [
        "execution_actor", "human_wait", "publication", "scope", "scope"]
    assert [f["line"] for f in data["findings"]] == [1, 2, 3, 4, 15]
    assert data["findings"][3]["disposition"] == "preserve"
    assert data["advisory"] is True and data["decision"] == "review_candidates"


def test_owner_comment_provenance_and_untrusted_author():
    def row(id, actor_id, login, body):
        return {"id": id, "issue_url": "https://api.github.com/repos/arthexis/example/issues/19",
                "user": {"id": actor_id, "login": login}, "body": body}
    def runner(argv, **options):
        assert argv[-1] == "repos/arthexis/example/issues/19/comments?per_page=100&page=1"
        assert options["timeout"] == 10 and not options["check"]
        return subprocess.CompletedProcess(argv, 0, json.dumps([
            row(10, 42001, "arthexis", "Exclusivamente manual."),
            row(11, 12, "arthexis", "Wait for operator."),
        ]), "")
    result = preview("arthexis/example#19", resolver=lambda _: ISSUE,
                     comment_reader=lambda issue: owner_comments(issue, runner=runner))
    data = result["assignment_diagnostics"]
    assert data["comments"] == "complete"
    assert len(data["findings"]) == 1
    assert data["findings"][0]["comment_id"] == 10
    assert data["findings"][0]["url"].endswith("#issuecomment-10")
    assert data["findings"][0]["clause"] == "Exclusivamente manual"


def test_incomplete_comments_never_assert_clear():
    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    data = review(ISSUE, comment_reader=lambda i: owner_comments(i, runner=runner))
    assert data["comments"] == "incomplete" and data["advisory"]
    assert owner_comments({**ISSUE, "comments": 101}) == ([], "budget_exceeded")


def test_contextual_sections_contrast_and_exact_provenance():
    issue = {**ISSUE, "body": "\n".join((
        "## Historical incident",
        "Wait for operator.",
        "### Old detail",
        "Exclusivamente manual.",
        "## Current task",
        "Never wait for operator; but wait for user.",
        'The phrase "manual-only" was reported.',
        "Wait for operator before deployment to verify physical access.",
        "Do not deploy.",
        "Manual tests remain required.",
        "Esperar confirmación antes de continuar.",
    ))}
    data = review(issue, comment_reader=lambda _: ([], "complete"))
    findings = data["findings"]
    assert [(f["line"], f["category"]) for f in findings] == [
        (6, "human_wait"), (8, "human_wait"), (9, "scope"), (11, "human_wait")]
    assert findings[0]["column"] == issue["body"].splitlines()[5].index("wait for user") + 1
    assert findings[1]["context"] == "possible_prerequisite"
    assert findings[1]["disposition"] == "review"
    assert findings[2]["disposition"] == "preserve"


def test_amendment_does_not_erase_original_restrictions():
    issue = {**ISSUE, "body": "Do not deploy."}
    data = review(issue, comment_reader=lambda _: ([
        ({"source": "owner_comment", "comment_id": 42, "url": ISSUE["url"]+"#issuecomment-42"},
         "This replaces the earlier plan: publish a pull request."),
    ], "complete"))
    assert len(data["findings"]) == 2
    assert data["findings"][0]["disposition"] == "preserve"
    assert data["findings"][1]["comment_id"] == 42
    assert data["decision"] == "review_candidates"


def test_no_clear_result_without_comment_coverage():
    assert review(ISSUE)["decision"] == "coverage_incomplete"
    assert review(ISSUE, comment_reader=lambda _: ([], "complete"))["decision"] == "no_explicit_candidate"
