# Managed execution policy (#208)

Every admitted managed task is non-interactive. Existing operator authorization,
scope, revocation, quota, receipts and workspace isolation remain authoritative.
No new approval, capability, protected checker or privilege is introduced.

| Path | Contract |
| --- | --- |
| Explicit CLI/MCP submission, scheduled, recurring, pickup, self-selection | Shared launch prerequisite checks; validate again in the worker before admission. |
| Legacy Codex exec and resume | Shared prompt; adopted approval policy must explicitly be never, without a selected profile; no policy override. Git terminal prompts disabled. |
| Managed app-server | Initial and resumed execution explicitly disable native questions; unsupported RPCs are not answered. |
| Background and quota continuation | Shared prompt; deterministic receipt waits are permitted; revalidate original authority. |
| Operator request | New task ask is denied; old records remain readable and reconcilable. |
| Interactive terminals | Unchanged, outside the managed-task contract. |

A missing permission or unsupported operation is a blocker, not permission to
bypass policy. Complete permitted independent work and report structured
limitations. If a server request interrupts an already accepted turn and exact
terminal evidence is absent, retain uncertainty; never invent completion.

The configuration check is a conservative prerequisite, not a full inspection
of every effective Codex policy layer or arbitrary subprocess behavior.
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
