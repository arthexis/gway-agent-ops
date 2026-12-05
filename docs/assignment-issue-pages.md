# Bounded Assignments candidate pages

`agent issues-page --json` reads a single GitHub Search Issues page. The JSON
envelope's data is `{"issues": [...], "next_cursor": null}` on the last page.
Each issue has the existing issues row shape. The default is 25, range 1–50.
Use `--cursor VALUE` with exactly the same limit and optional filters.
The URL-safe opaque cursor expires after 15 minutes; restart on expiry.
A cursor is a read position, never a grant or proof of a submission.

Keep GitHub created-descending order and deduplicate by repository and issue
number when appending. The first request sets a creation-time ceiling. Existing
issues can still close or change labels, so this is not a frozen GitHub snapshot.
A filtered page can be empty and still return a continuation; stop only on null.
GitHub's 1,000-result and incomplete-response limits fail closed rather than
silently present a truncated listing as complete.

The existing discovery boundary is authenticated GitHub access to open issues
authored by the fixed owner. Each result's issue shape, repository identity,
author, state, and ordering are validated. `GWAY_AGENT_ALLOWED_REPOS` is the
legacy appliance deployment inventory, not an issue-discovery authority; the
pager does not use it to expand or narrow GitHub scope.

Unfiltered is the default. Optional `--node-filter gway-NNN` and
`--issue-label LABEL` query and verify exact labels; `--node-filter unassigned`
excludes any gway-digit label, not all labeled issues. Candidate visibility does
not change actual dispatch admission.

Actual local durable request and accepted receipts, not labels, exclude submitted
issues from this list. Ledger reads are capped (4 MiB accepted journal; 1,000
request markers of up to 16 KiB each) and fail closed on malformed evidence.
This is not a fleet-wide receipt view. Use exact observations and accepted
execution history separately; this command does not submit, retry, or observe
an execution. Existing full discovery, `agent issues`, and submit are unchanged.

The read-only MCP tool `assignment_candidates` uses the same candidate projection
with optional `limit` and `cursor`. Keep the same node and limit when following
the cursor. Use `issues` for the full issue/status view, including submitted
issues; the candidate page is not a drop-in replacement.
