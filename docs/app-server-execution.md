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
