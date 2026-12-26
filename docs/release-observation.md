# AgentOps local release observation

Source prerequisite for arthexis/gway-remote#1250 and #1251. No production
caller, broker decision, historical classification, service operation or
permission change. The output deliberately cannot satisfy the Remote writer
schema. A failed or incomplete observation must block integration.

A trusted coordinator would first authenticate the account, code, current
and rollback releases, expected provider manifest digest and exact digests
of all six reviewed user units independently of observed files. Retain the
canonical maintenance_boundary.held_owner_boundary in the same process.
It keeps its own dispatch, mailbox, background and cooperating lease checks
and may initialize its existing producer locks. Never use a copied report.
Within that context enter release_observation.observe, which acquires the
existing release_state.LOCK exclusively and nonblocking, without creating it.
Busy means defer. Do not call install, prune, recovery or another lock owner
from the reader. Preserve any separate external gates throughout.

Use a new random lowercase 64-hex challenge for every sample. Enforce an
outer process timeout as well as a monotonic deadline within 30 seconds.
Read again before leaving the protected interval. Discard the whole series
on any failure including exit. No sample survives either context.

## Evidence and remaining review

* The reader rechecks live owner and lock identity, known lease directories,
  release and rollback pointers, build completion records, history, retention
  plan, trusted manifest and user unit files. It rejects incomplete or legacy
  builds, interrupted temporary stages, missing executables and unknown entries
  in releases. It never repairs or deletes state.
* All six services and timers must be loaded, inactive and dead with no job,
  reload or drop-in. An active timer blocks observation. No unit is stopped.
  Validate the exact systemctl property format (including explicit Job=0)
  against target versions before integration. Repeated transition timestamps
  cannot fence external systemd actions or prove descendant cleanup.
* Activation and rollback currently use in-memory compensation. Prune has no
  durable per-deletion completion journal. Build markers and pointer agreement
  cannot prove an interrupted publication, partial removal or rollback fully
  settled. Require durable transaction and cleanup evidence for every writer,
  including direct Ansible, detached builds and quarantine, plus an independent
  complete release payload check. Keep unknown effects blocking even if the
  CLI is healthy. No automatic acceptance of older installations.
* Authenticate and fence all remaining external writers and leases separately.
  Keep the Repo #30 caller compatibility and LCD/Sound #153 external coverage
  and systemd review requirements independent of this checkpoint.

## Current publication only

The default observation still requires full build completion. For a narrower
question, an independently authenticated coordinator can pass a frozen
`publication_review.PublicationReview` to `release_observation.observe`.
Pin the exact producer journal SHA-256 and a sorted tuple of relative name,
device, inode, mtime_ns and ctime_ns for **every** retained staging root
and release outside current and previous. Bind the inputs to the same
protected review as the expected revisions, manifest and unit hashes.
Never authorize a directory by copying a discovery result into the review.
If independent inputs are unavailable, defer.

Under the normal owner and release locks, every sample checks those identities,
the paired event chain, local return, pending markers, current and rollback
evidence, manifest, executable links and unit transitions. An unregistered
stage, changed root, busy lock or incomplete transaction blocks the reading.
A local return is evidence of a return only. History is bounded and absence
from it proves neither activity nor cleanup.

`publication_only=True` is explicitly unsuitable as a full inventory proof.
`retained_unverified` counts roots, including inactive releases. Root identity
does not cover nested writes or payload contents. Keep detached and external
writers independently excluded and verify selected contents during capture.
The reading never admits backup, resolves unknown effects, modifies files or
authorizes removal. Existing callers retain their original strict mode.

For the Box supervisor, build the isolated publication observer from a clean
reviewed tree with `python3 -IBS scripts/build-publication-observer.py OUTPUT.pyz`.
Authenticate the archive independently before use. This entry reuses the build
inventory and paired event verifier under the parent's existing kernel lock.
It never acquires or inherits a lock descriptor. It checks current and rollback
links and the reviewed retained root set. Manager, workspace and lease checks
remain mandatory in the surrounding supervisor. The result binds one challenge
and is never a backup or cleanup receipt.
