# Provider deployment broker

Deployment development and unit tests are cloud-first. Use AgentOps development
only if an identified local hardware or exclusive environment dependency cannot
be exercised via remote execution. Deployment and live acceptance alone do not
justify delegating portable development to AgentOps.

For an already authorized node, stage a clean detached full-SHA checkout under
the installation user's `~/.local/share/gway-agent-ops/checkouts/<sha>`.
Use only a reviewed, CI-approved revision. The root publication playbook
`ansible/publish-mcp.yml` accepts `agentops_deployment_checkout` and
`agentops_deployment_revision` together. This registers the fixed
`broker-deploy.sh` from that checkout; it does not grant OAuth execute access.
The existing installed provider revision is independent of the deployment target.
Subsequent publication without a new pin preserves the previous declaration.
Refresh the pin explicitly through root-controlled publication; never fetch
mutable main in the runner. Invalid or dirty checkouts fail closed.
Publication verification restores the previous manifest on failure. Existing
application rollback remains the responsibility of the provider installer.
Do not remove a checkout referenced by the manifest or an active deployment.

The installer exports the approved Git commit into a private, temporary build
directory under the owner-managed deployment lock before invoking pip. Build
backend output is discarded with that directory on success or failure, leaving
the pinned checkout clean for repeated broker deployment. Untracked files are
not included in the build. Retain earlier checkout pins until no longer
referenced by a deployment receipt; refresh the declaration explicitly.


### Release pointer recovery during MCP publication

The canonical `deploy.sh` holds the owner release lock through the existing
manifest publisher. If publication or its Ansible verification fails, Ansible
restores the prior manifest and the owner installer restores the prior
`current`, `previous`, and CLI pointers. A failed first activation leaves no
active release pointer. Failed activation is not added to verification history.
This does not restart a provider, stop jobs, or remove the staged release.
Live MCP health and recovery time are recorded by the caller separately.

### Interrupted deployment reconciliation (#222)

Do not re-run a timed-out installation merely to repair verification history.
After independent executor cleanup is confirmed, use the reviewed recovery
checkout, as the installation owner, with explicit approved active and previous
SHAs:

    sh deploy.sh --reconcile --expected-sha "$ACTIVE_SHA" --expected-previous-sha "$PREVIOUS_SHA"

The preview checks the actual CLI/current/previous pointers, prior verification,
root-managed provider manifest, fresh MCP initialize/ping and idle admission.
It returns an evidence digest; repeat with
`--commit-evidence "$EVIDENCE_SHA256"` only after explicit approval.
The entry records independent verification, never retroactive installation
success. If the 32-entry history is full, a private digest-named byte-exact
archive preserves the preceding history before its ordinary rotation.
No installation, restart, rollback, prune or report mutation occurs.

A declaration refresh is separate from runtime verification. Stage the
explicitly approved clean descendant checkout using the existing pinned
provisioning procedure. With the reviewed current manifest digest:

    sh deploy.sh --refresh-declaration --expected-sha "$ACTIVE_SHA" --expected-previous-sha "$PREVIOUS_SHA" --approved-deployment-sha "$TARGET_SHA" --expected-manifest-sha256 "$MANIFEST_SHA256"

The owner lock serializes canonical installers and refreshes; the existing
root publisher compares the exact manifest checksum before publication and
verifies the unchanged runtime fields and live MCP SHA. Root administrators
must serialize out-of-band publication with the same owner lock; the checksum
guard is not a kernel CAS against unrelated privileged writers. No runner is
invoked by refresh. Use the existing typed GWay Remote deployment broker for
a separately approved actual installation, not generic 60-second node_exec.
See GWay Remote #1043 for privileged runner lifecycle acceptance.
