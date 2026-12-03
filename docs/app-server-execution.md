# Managed App Server execution evidence (P2, epic #157)

The existing opt-in backend now retains private, immutable-binding evidence per
accepted issue/dispatch timestamp under dispatch/app-server. No new admission
route, credentials, network listener, auto-retry or automatic activation.

| Phase | Evidence |
| --- | --- |
| prepared | Existing admission, canonical workspace, protected Codex home, policy digest, private account partition, optional prior thread |
| launch_pending | Validated exact thread, durably recorded before turn/start |
| acknowledged | Exact turn ID from correlated response |
| terminal_observed | Matching terminal notification and allowlisted error code |
| process_reaped | Existing bounded App Server process cleanup succeeded |

A missing acknowledgment may conceal a launched turn. An acknowledged turn or
even a terminal notification does not prove external effects, process cleanup,
report delivery or authorization to resume. The existing accepted dispatch
and repository reservation remain authoritative. Only a reaped matching
terminal result can enter existing reporting/yield handling, and successful
legacy-shaped output must match the recorded thread. Never retry uncertain
launches or fall back to codex exec mid-flight. Keep journal data private;
it contains no prompt, raw answer, error text, credentials, or raw account ID.

This increment adds durable evidence, not automatic reconciliation. Next P2
work: read-only exact thread/turn reconciliation against this binding,
explicit interrupt handling under existing authorization, and safe recovery
tests. P3 owns quota suspension/resumption. Canary remains gway-001 only,
feature flags unchanged.


## Read-only recovery inspection

`agent app-server-inspect OWNER/REPO#NUMBER --at TIMESTAMP --json` inspects a
recorded dispatch only. With the recorded account and Codex home still matching,
a separate bounded stdio server issues exactly `thread/read` with includeTurns.
The returned thread, canonical workspace and unique exact acknowledged turn must
match. An unacknowledged launch never searches for a guessed turn. Output contains
fixed states and allowlisted error codes, no history items, raw IDs, binding paths
or account hashes. It refuses inconsistent or racing observations.

This command does not prove the original process stopped, nor release or update
the original dispatch, journal, reservation or outbox. A terminal history
record is evidence only. Full-history reads have a 4 MiB cap and 15s RPC deadline;
large/paginated histories remain unavailable rather than silently substituting
another turn. A later increment may add bounded pagination. Interrupt must be
delivered to the original live connection (not blindly resume a thread on a
new server). No inference or automatic retry is performed.


## Local interruption

`agent app-server-interrupt OWNER/REPO#NUMBER --at TIMESTAMP --json` is a
same-owner local request (not a new MCP surface or remote authorization).
It requires an acknowledged journal and atomically records a single request.
The original worker polls at most four times per second, claims the exact
thread/turn and persists send intent before issuing one `turn/interrupt`
RPC on its existing pipe. Duplicate requests do not resend. Pending operator
answers are discarded once claimed; privileged requests remain unanswered.
An acknowledgment is not termination, release, reporting, or retry authority.
A matching terminal notification and process cleanup are still required.
If cancellation races a successful yield, keep the dispatch unresolved rather
than start another segment. A dead worker cannot consume a request; use
read-only inspection and existing explicit recovery procedures. No separate
credential or listener is introduced; same-user processes are not an OS
security boundary.
