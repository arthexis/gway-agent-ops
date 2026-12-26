# Held release and effect observations for Remote #1250

Source only. No CLI, network, service, installer or admission caller.
A trusted single-process owner must authenticate the loaded code, exact
account and reviewed configuration, boot and independent writer inventory
before entry. Never accept an MCP caller's checkpoint or raw descriptor.
The supervisor retains its own manager, direct writer and publication
boundaries. Enter the existing canonical held_owner_boundary, then
maintenance_effects.observe. Do not take the release lock a second time.
The observer acquires it through release_observation and verifies all
six existing unit checks plus both reconciliation units. It never stops
them. An active timer or incomplete manager output blocks observation.

## Independent external evidence required

* Supply private existing owner lock paths and held exclusive descriptors for
  every named role with separately approved device and inode pins. Aliases,
  missing roles, unknown writers and changed capacity invalidate the attempt.
  The caller must enforce reviewed ordering and a hard outer timeout.
* Supply two independent, immutable, owner-private indexes under that hold.
  The durable intent authority and the settlement authority must authenticate
  the same complete per-generation sequence, including recovery after a
  crash. The supervisor pins their exact SHA-256 digests, generation identifier
  and sequence high-water mark through a channel independent of the files.
  The comparison digest returned by this module is not a signature.
* Each file is sorted-key compact JSON with no trailing newline and keys
  generation, kind (intent or settled), entries. Each ordered entry is
  [one-based sequence, writer role, operation binding digest, receipt binding
  digest]. The operation binding must cover owner, boot, request, attempt,
  release, rollback target and affected resources. Receipt bindings must
  cover the same identity, native outcome and verified cleanup. A projected
  intent index must include every durable start. A missing or unverified
  final binding remains unresolved. Never omit it, fabricate a settlement
  or equate process exit with cleanup. Zero requires independent proof of
  an empty generation. Rollback, prune and direct publication require their
  own evidence. No borrowed evidence survives context exit or failure.

The reader checks canonical local records and held kernel locks. It cannot
prove that all direct writers cooperate, that a checkpoint issuer exists, or
that every process and service is contained. The existing installers have
no such shared durable ledger. Only fixtures implement the independent
authorities. Rollout requires durable writer participation, trusted issuance,
full payload and descendant coverage, and separate review. Do not provision
empty files or locks as a migration. No backup or historical classification
is authorized.

