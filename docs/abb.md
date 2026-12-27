# ABB operational diagnostic (#247)

This is a standalone AgentOps profile, disabled by absence. The only offload
from 001 in this revision is a manual capacity assessment. Use it instead of
opening a 001 agent session for that assessment. No queue migration, arbitrary
prompt, repo checkout, log access, development, build, test or production write.
The result is advisory. It cannot authorize anything.

## Authority and compatibility

* Residency requires both literal kernel hostname ocpp-abb-1 and a locally
  pinned machine ID from independently verified inventory. Never clone the
  pin or enable this profile on 001, 002, 004, 005 or other hosts.
* The production operation allowlist is status, diagnose and cancel. Delegate
  each **separately** using exact local sudoers command arguments, NOSETENV,
  env_reset and trusted PATH. The root controller receives no operator name,
  node, arbitrary argument or permission flag. Only the OS authenticates
  the operator. Do not delegate systemctl, Python, a shell or systemd-run.
  Example exact command specification for an independently approved reader
  (validate with visudo before granting):

      %abb-readers ALL=(root) NOSETENV: /usr/local/sbin/abb-diagnostic status

  Give diagnose only to operators approved to submit these metrics to the
  model and use this identity. Cancel can interrupt the single running task.
  Root and the read-only image supply chain are trusted.
* #52 remains applicable to remote targets. Production can host operational
  agents. Maintenance still needs independent approval for the operator,
  operation, exact node, repository, revision and window in the protected
  channel. This controller implements **no** maintenance verb. Use existing
  reviewed application-specific recipes outside it.
* Remote main 45e2af017c66dbda09c17eab65184317059f9d8e:
  gway_remote/agentops_auto_admission.py limits automatic installation
  to 001. mcp_gateway_federation.py has 001-specific AgentOps routes.
  manual_deploy_policy.py and manual_deploy_recipe.py pair ABB with
  arthexis/ocpp-reports. None is a grant for this worker. No Remote
  changes, MCP manifest, shell fallback, GitHub routing, GWay Repo tools
  or dependency on #1248. Remote cannot start or see this local slot.
  Before any remote use review an exact node + provider + verb + operator
  contract and cancellation together. Do not widen 001 routes.
  The general deploy.sh, adoption, issue, schedule and worker-slot paths
  remain unchanged. Do **not** install the appliance bundle on ABB.

## Future installation only after approval and green CI

1. On an isolated equivalent system first, verify a clean, detached reviewed
   SHA. Check systemd >= 257, unified cgroup v2 with cpu/memory/io/pids,
   BPF IP filtering, namespaces and an effective independent egress firewall
   for the dedicated UID allowing only the approved IPv4 CONNECT proxy port
   3128. The proxy must restrict destinations to approved Codex API endpoints
   and deny internal destinations. Test denial independently. Do not proceed
   on missing isolation. No inherited proxy auth, SSH agent or host sockets.
2. Provision a locked system user and private group abb-agent, no home,
   /usr/sbin/nologin, no supplementary groups or sudo. Reserve an **existing**
   dedicated 64–256 MiB ext4 partition on the same NVMe as the runtime,
   mounted nodev,nosuid,noexec at /var/lib/abb-scratch, root:root 0700.
   The entire filesystem bounds work, temp files and caches. Do not
   repartition production. If absent, stop for storage review. The baseline
   establishes free space only. No fallback to SD or shared scratch.
3. Stage /opt/abb-diagnostic as a minimal root-owned immutable runtime
   tree on a direct NVMe partition, with /usr/bin/python3 (3.11+), stdlib,
   loader/libraries, CA certificates, empty /work, /proc, /sys, /dev and
   /run mount points. No shell, checkout, host configuration, tools, MCP
   or secrets. Install verified native Codex CLI 0.179.0 as
   /codex-0.179.0 inside it (0555). Independently verify provenance and pin
   its SHA-256. From the reviewed source root install only these files
   as root into trusted directories:

       install -o root -g root -m 0555 packaging/abb/worker.py /opt/abb-diagnostic/worker.py
       install -o root -g root -m 0555 packaging/abb/controller.py /usr/local/sbin/abb-diagnostic

4. Create /etc/abb-diagnostic root:root 0700. Owner must separately
   authorize API billing and provision a new dedicated restricted project
   key directly via secret management into identity (root:root 0400).
   No interactive login, copied auth.json, adoption or credentials from
   001. systemd delivers a temporary credential only to the unit. Only
   Codex receives CODEX_API_KEY. Treat it as exposed to the trusted CLI.
   Supply policy.json root:root 0600 with locally verified values. Example
   placeholders are intentionally unusable. Check every actual service name.

       {
         "machine_id": "<verified machine-id>",
         "environment": "production",
         "proxy_ipv4": "<approved proxy>",
         "codex_sha256": "<verified digest>",
         "units": {
           "csms": "CSMS.service", "collector": "COLLECTOR.service",
           "ingest": "INGEST.service", "dashboard": "DASHBOARD.service",
           "arthexis": "ARTHEXIS.service", "nginx": "nginx.service"
         }
       }

5. Coordinate an idle window with local operators. Under Remote #1262,
   AgentOps owns its local worker lock, checks and result. Remote only
   transports authorized operations within its execution limits. No
   Remote reservation or global lease is required or implied.
   Check backups, deploys, charging sessions, connectivity, CSMS transactions,
   Reports freshness/ingest/dashboard responses, Arthexis and nginx before
   and after. No conflicting work, reboot, service changes or timers.
   Run abb-diagnostic status first (no model). The not_active list identifies
   affected roles without emitting unit names or raw service messages.
   Incomplete reports are refused. Any non-active role blocks diagnosis
   and stops the worker at the next health check. Only on separate approval run one
   abb-diagnostic diagnose. Compare latency, errors, RAM, load and disk I/O,
   inspect the transient unit cgroup and verify cleanup. Cancel immediately
   with abb-diagnostic cancel if service health changes. An active unit is
   not proof of application health. Record actual impact before expansion.

Refuse below 1792 MiB available, load >=1 or less than 8 GiB free on root.
Recheck every five seconds. One lock and fixed transient unit, low weights,
25% of one CPU, 384/512 MiB memory high/max, zero swap, 32 tasks, 4/1 MiB/s
read/write and 180 s maximum. Only numeric metrics and fixed role names
go to the model. Only normal/review/insufficient returns. No application
logs beyond generic failures. OS audit and systemd lifecycle events remain.
After controller loss the unit times out independently. Stale scratch is
removed before reuse. Check for a stopped unit before manual recovery.

## Rollback

Revoke diagnose first. Cancel and confirm the unit and cgroup are gone.
Revoke remaining grants, remove the controller, revoke the project key,
remove policy and identity, clear only the verified dedicated job directory,
unmount scratch and retire the image, proxy rule and account after checking
ownership. No application restart, Remote rollback or changes to 001.
