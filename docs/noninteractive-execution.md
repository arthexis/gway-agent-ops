# Managed execution policy (#208)

Every admitted managed task is non-interactive. Existing operator authorization,
scope, revocation, quota, receipts and workspace isolation remain authoritative.
No new approval, capability, protected checker or privilege is introduced.

| Path | Contract |
| --- | --- |
| Explicit CLI/MCP submission, scheduled, recurring, pickup, self-selection | Shared launch prerequisite checks; validate again in the worker before admission. |
| Legacy Codex exec and resume | Shared prompt; adopted approval policy must explicitly be never, without a selected profile; no policy override. Git and SSH askpass prompts disabled. |
| Managed app-server | Initial and resumed execution explicitly disable native questions; unsupported RPCs are not answered. |
| Background and quota continuation | Shared prompt; deterministic receipt waits are permitted; revalidate original authority. |
| Explicit read-only audit | Same policy and effective-config probe; retains the stricter read-only sandbox and its specialized receipt. |
| Operator request | New task ask is denied; old records remain readable and reconcilable. |
| Interactive terminals | Unchanged, outside the managed-task contract. |

A missing permission or unsupported operation is a blocker, not permission to
bypass policy. Complete permitted independent work and report structured
limitations. If a server request interrupts an already accepted turn and exact
terminal evidence is absent, retain uncertainty; never invent completion.

In addition to the adopted-config check, the initial worker and explicit audit
query Codex config/read for the exact checkout and configRequirements/read
before acceptance. This includes trusted project and system layers; absent or
unsupported policy evidence fails closed. Managed app-server start/resume also
checks the effective thread approvalPolicy before turn/start. No inference,
config rewrite, sandbox override or interactive login is part of the probe.
Legacy subprocesses have no controlling terminal; Git and SSH askpass prompts
are disabled. Arbitrary subprocess behavior and concurrent config changes cannot
be proven by a point-in-time probe; existing execution deadlines remain.
Task authors must specify only executable deliverables within granted scope.
Do not require a local agent to publish a PR or obtain remote CI if its
execution policy prohibits publication; use a separate authorized coordinator.
A pre-authorized deterministic condition (CI receipt, quota, compute result)
is not an interactive approval. Live operations excluded by the issue remain
excluded. Do not reject tasks merely for discussing approvals.

Examples: #204 requests a draft PR and green CI; split local implementation
and tests from coordinator publication. Its synthetic acceptance fixture
requires no extra interaction. #208 explicitly separates those responsibilities.
The historical #204 reservation is not changed by this patch.

## Open procedure review (2026-12-12)

- #157: replace the managed human-input/waiting-user design with blocker
  findings; retain protocol history only.
- #204 and #140: publication of a draft PR and remote CI belongs to the
  coordinator, not the no-push managed worker. Deployment exclusions stand.
- #126: owner-applied assignment labels and node activation are admission
  prerequisites, not additional approvals during an admitted turn.
- #187, #142, #114, #113, #107, #143: retain their existing boundaries;
  physical, deployment or activation work outside those boundaries is a
  separate task, not a waiting state. No change to those issues is implied.
- Imago #35: physical acceptance and protected donor/build conditions must
  be independently verified before assigning a live phase; a synthetic
  implementation task must not wait for physical input or request credentials.

This is a targeted inventory, not an exhaustive semantic audit of every
accessible repository or all historical comments.

## Complementary review

The owner-authored open-issue search returned 180/180 results (no incomplete
page), matching the 180 eligible issues in the node's read-only catalog.
All titles/bodies were scanned for interaction, authorization and publication
terms; review the matches in context, not as instructions or an allowlist.
71 contained review/permission vocabulary and 75 publication/CI vocabulary
(overlapping sets). Three matched the direct human-wait heuristic: #208
(it prohibits waiting), #157 and GWay Remote #851 (superseded managed waits).
Other phase/review gates are distinct admission or external acceptance work:
do not schedule those phases until their prerequisites exist. A task that
only designs an approval feature is not itself interactive. Do not rewrite
private or unrelated backlog issues or change existing invocation digests.
This scan is not a semantic proof for every future issue or comment.

GWay Remote Android and LCD consumers are passive projections of historical
native wait evidence. At Remote 28874ca and LCD 62ebcea, all three committed
native_wait_contract.json fixtures matched SHA-256
e408306fc99366f54139a79b00ffdc4b1a0cc67ab7660219648731697b09c480.
LCD relevant tests passed 19/19. Remote relevant tests passed 87/92 on
the unchanged baseline; the five failures concern the prior static AgentOps
catalog and repository/runtime policy mocks, not a changed receipt schema.
Android Gradle tests could not be executed on the development node (no Gradle).
No consumer protocol change or deployment is required for this increment.

## Structured assignment mode (Arthexis #791)

New MCP submit, preview, schedule and recurring-create calls and their public
CLI equivalents require an explicit automatic mode. It is a mechanism, not
an authority grant. Existing scope, real prerequisites, security denials and
revocation remain binding. Never route a denied operation through another
executor. Report blockers and complete independent permitted work.

New request journals and schedule/recurring definitions retain the mode.
Historical managed records lacked this field but already used the automatic
noninteractive path; their identities and authorization remain unchanged.
Native pickup and managed continuations use the existing automatic policy.
Independent interactive terminals remain separate. Coordinate the required
schema change with Remote's HTTP adapter and Android client; older assignment
clients fail closed. Read-only observation and cancellation are unchanged.

### Advisory preview review

The existing preview reports explicit assignment-clause candidates with source,
line, exact matching phrase and, for owner comments, verified issue/comment
identity. Negated clauses, quoted/code examples, historical markers and
design/test contexts are treated separately. Restrictions are preserved,
not converted into mode selections or automatically removed. Comments
are task data, not grants. Comment coverage is bounded and explicitly reports
missing/incomplete evidence. This is a conservative lexical diagnostic, not
a complete semantic determination of the operative scope or a new admission
gate. A valid automatic mode does not override a genuine human prerequisite.
The existing worker policy completes independent permitted work and reports
material blockers.

### Coordinated rollout boundary

Before a production rollout, review the exact heads of AgentOps #224, Remote
#1061 and Arthexis #794. The provider/HTTP/Android wire changes are coupled:
the old CLI rejects the new flag, while the new provider rejects omitted
mode. Do not deploy either half as though it were backward compatible.
Plan a single coordinated maintenance window using the existing deployment
mechanism and verify the published schema and eligible Android client against
the adopted provider before resuming new assignments. Existing reservations,
scheduled work and historical receipts retain their identities and current
authorization. Do not replay submissions or add permissions. Arthexis v2
fixture intents are independent of the live provider. Legacy external callers
must be updated; older callers fail closed, not silently default. Initial
source acceptance uses only isolated tests and exact-head CI; it does not
authorize a live deployment or a managed invocation.

Context review v2 retains heading/section boundaries for historical examples,
quote/code exclusions, clause-local negation and contrast, exact line/column,
phase/prerequisite and amendment candidates, and original restrictions even
when a subsequent owner comment describes a different plan. It never treats
a textual amendment as an authorization change. Incomplete comment coverage
is distinguished from no explicit candidate. Native pickup binds automatic
explicitly; scheduled and recurring dispatch pass the validated persisted mode.
No general semantic interpretation or automated rewrite of issues is claimed.
