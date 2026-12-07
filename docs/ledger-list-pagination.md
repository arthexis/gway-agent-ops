# Scheduled and recurring MCP list pages

Existing calls with no arguments are unchanged. The CLI list commands,
OAuth scopes, and transport selection are also unchanged.

| Tool | First-page arguments | Response keys | Sort key |
| --- | --- | --- | --- |
| `scheduled_list` | `{"limit": 10}` | `schedules`, `next_cursor` | `(run_at, schedule_id)` |
| `recurring_list` | `{"section": "definitions", "limit": 10}` | `definitions`, `next_cursor` | `id` |
| `recurring_list` | `{"section": "issues", "limit": 10}` | `issues`, `next_cursor` | `(definition_id, issue)` |
| `recurring_list` | `{"section": "audit", "limit": 10}` | `audit`, `next_cursor` | `id` |

Pass the opaque `next_cursor` back to the same tool and section until it is
null. The cursor is a position, not a secret or an authorization grant.
Page size defaults to 10 in paged mode, with a range of 1 to 50. These are
live reads, not a snapshot across requests: rows inserted before the cursor
are not included in later pages. Restart at the first page to see them.
If a page returns `list_page_too_large`, retry the same cursor with a
smaller limit. If a single record is too large, the pager reports the error
rather than truncating data or skipping that record.

The provider reads at most `limit + 1` rows per page. The extra row only
indicates whether another page exists. Scheduled execution observations are
limited to the page and run after the ledger connection closes. Recurring
pages read data only from the selected table. Their primary keys are already
indexed. The schedule sort index is added by the existing scheduler write
path, not by a list. Until that path runs on an existing ledger, a schedule
read can still sort or scan rows internally. Missing ledger paths return
empty pages without creating a ledger; existing ownership checks apply.

Before any later HTTPS cutover, verify the deployed provider schema, compare
matching populated pages and check frame sizes. This change does not enable
or deploy an HTTPS route.
