"""Exercise the public wrapper against real local Ansible on an ephemeral Actions runner."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or not os.getuid():
        raise RuntimeError("requires a non-root GitHub Actions runner")
    # The hosted runner disposes of the root-owned registry with its temporary files.
    fixture = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
    home, tools, registry = fixture / "home", fixture / "tools", fixture / "registry"
    for path in (home, tools, registry):
        path.mkdir(mode=0o700)
    root = home / ".local/share/gway-agent-ops"
    manifest = registry / "agentops.json"
    history = root / "verified-releases.json"
    units = home / ".config/systemd/user"
    entry = home / ".local/bin/agent"
    current, previous = root / "current", root / "previous"
    source = fixture / "source"
    subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout",
                    str(Path(__file__).resolve().parents[1]), str(source)], check=True)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("checkout", "--quiet", "--detach", "HEAD")
    first = git("rev-parse", "HEAD")
    ansible = shutil.which("ansible-playbook")
    assert ansible and Path(ansible).is_absolute()
    # Preserve the wrapper command and playbook. Only redirect the privileged
    # subprocess to the runner's Ansible binary and this fixture's paths.
    adapter = tools / "sudo"
    adapter.write_text("""#!/bin/sh
set -eu
test "$1" = -n
test "$2" = ansible-playbook
shift 2
exec /usr/bin/sudo -n "$FIXTURE_ANSIBLE" "$@" \\
  -e "agentops_checkout_owner=$(id -un)" -e "agentops_owner_home=$HOME" \\
  -e "agentops_manifest_dir=$FIXTURE_REGISTRY" \\
  -e "agentops_test_inject_verify_failure=$FIXTURE_FAULT"
""")
    adapter.chmod(0o700)

    def wrapper(*args, fault=False, error=None):
        env = dict(os.environ, HOME=str(home), PATH=f"{tools}:{os.environ['PATH']}",
                   PYTHONDONTWRITEBYTECODE="1", FIXTURE_ANSIBLE=ansible,
                   FIXTURE_REGISTRY=str(registry), FIXTURE_FAULT=str(fault).lower())
        result = subprocess.run(["sh", str(source / "deploy.sh"), *args], cwd=fixture,
                                env=env, text=True, capture_output=True, timeout=480)
        if error:
            assert result.returncode == 1 and error in result.stderr, result.stderr[-2500:]
            assert not result.stdout.strip(), result.stdout[:200]
            return
        assert result.returncode == 0, result.stderr[-2500:]
        if "--expected-sha" in args:
            assert "Ansible publication controller core=2.16." in result.stderr
        return json.loads(result.stdout)

    def check_publication(phase):
        import hashlib
        import sys
        sys.path.insert(0, str(source))
        from gway_agent_ops import maintenance_effects as effects, maintenance_boundary
        from types import SimpleNamespace

        def digest(value):
            return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

        def read(path):
            assert path.lstat().st_uid == 0 and path.lstat().st_mode & 0o777 == 0o600
            return subprocess.check_output(["/usr/bin/sudo", "-n", "/usr/bin/cat", str(path)])

        raw = read(registry / (".agentops-publication-" + phase))
        row = json.loads(raw)
        assert row["owner"] == os.getuid() and row["node"] == os.uname().nodename
        assert row["boot"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        op = digest(row)
        journal = registry / ".agentops-effects"
        stem = row["nonce"]
        assert read(journal / (stem + ".operation")) == raw
        intent = read(journal / (stem + ".intent"))
        final = journal / (stem + ".settled")
        if phase == "rolled-back":
            assert not final.exists()
            assert json.loads(read(journal / (stem + ".rollback"))) == dict(operation=op, restored=row["prior"])
            return
        gen = digest(["agentops-manifest-v1", op])
        actual = hashlib.sha256(manifest.read_bytes()).hexdigest()
        expected = [[1, "ansible", op, digest(["agentops.json", op, actual, "verified-readback"])]]
        for kind, data in (("intent", intent), ("settled", read(final))):
            # Validate the exact bytes as the owner, never execute the checkout as root.
            with tempfile.NamedTemporaryFile(dir=fixture) as projection:
                projection.write(data)
                projection.flush()
                pin = digest(dict(generation=gen, kind=kind, entries=expected))
                rows, _ = effects._index(Path(projection.name), pin, kind,
                    SimpleNamespace(generation=gen, high_water=1), maintenance_boundary._ObservationBudget())
                assert rows == expected
        print("Verified both protected publication indexes with AgentOps reader")

    def install(sha, discarded=0):
        receipt = wrapper("--expected-sha", sha)
        assert receipt["discarded_pending"] == discarded
        release = root / "releases" / sha
        assert receipt["installed_sha"] == receipt["live_mcp_sha"] == sha
        assert receipt["prune_enabled"] and receipt["timings_us"]["total"] > 0
        assert current.resolve(strict=True) == release
        assert entry.resolve(strict=True) == release / "bin/agent"
        assert manifest.stat().st_uid == 0
        assert json.loads(manifest.read_bytes())["revision"] == sha
        assert json.loads(history.read_bytes())["verified"][-1]["sha"] == sha
        assert not list(registry.glob(".agentops-rollback-*"))
        check_publication("returned")
        assert git("status", "--porcelain", "--untracked-files=all") == ""

    wrapper("--expected-sha", first, fault=True, error="previous manifest restored")
    check_publication("rolled-back")
    assert not manifest.exists() and not history.exists()
    assert not any(link.is_symlink() for link in (entry, current, previous))
    assert not list(units.iterdir())
    assert not list(registry.glob(".agentops-rollback-*"))
    print("First-install failure restored absent state")
    install(first)
    assert len(list(units.iterdir())) == 6
    for suffix in ("service", "timer"):
        name = "gway-agent-ops-quota-display." + suffix
        assert (units / name).read_bytes() == (source / "packaging/systemd" / name).read_bytes()
    # Parse the installed pair as user units without running a manager or Codex.
    runtime = fixture / "xdg-runtime"
    runtime.mkdir(mode=0o700)
    pair = sorted(units.glob("gway-agent-ops-quota-display.*"))
    subprocess.run(["systemd-analyze", "--user", "--man=no", "--generators=no",
                    "verify", *pair], check=True, env={
        "HOME": str(home), "XDG_RUNTIME_DIR": str(runtime), "PATH": os.environ["PATH"]})
    stable = [entry, current, manifest, history, registry, *units.iterdir()]
    before = [path.lstat().st_ctime_ns for path in stable]
    with (root / ".deploy.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wrapper("--expected-sha", first, error="BlockingIOError")
        wrapper("--prune", "--json", error="BlockingIOError")
    install(first)
    assert before == [path.lstat().st_ctime_ns for path in stable]
    print("First acceptance, lock contention and unchanged repeat passed")

    # A local-only commit forces different unit bytes and a distinct real venv.
    template = "systemd/gway-agent-report.timer"
    with (source / template).open("a") as stream:
        stream.write("\n# disposable upgrade fixture\n")
    git("add", template)
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "Isolated upgrade")
    second = git("rev-parse", "HEAD")
    prior = {path: path.read_bytes() for path in (manifest, history, *units.iterdir())}
    links = {path: path.readlink() for path in (current, entry)}
    wrapper("--expected-sha", second, fault=True, error="previous manifest restored")
    check_publication("rolled-back")
    assert all(path.read_bytes() == content for path, content in prior.items())
    assert all(path.readlink() == target for path, target in links.items())
    assert not previous.is_symlink() and not list(registry.glob(".agentops-rollback-*"))
    # Exercise both installed releases through their own Python environments.
    def scheduled(action):
        subprocess.run([str(current / "bin/python"), "-I", "-c", """
from datetime import datetime, timedelta, timezone
from gway_agent_ops import scheduler
from gway_agent_ops.task_ledger import TaskLedger
ref = "arthexis/test#140"
if ACTION == "after":
    assert scheduler.list_schedules() == []
if ACTION == "before":
    with TaskLedger(scheduler.ledger_path()) as ledger:
        ledger.discover(ref)
        ledger.decide(ref, "approve", actor="operator")
due = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
result = scheduler.create(ref, due, resolver=lambda _: dict(
    labels=["gway-001"], state="open", creator="arthexis"))
assert result["state"] == "scheduled"
""".replace("ACTION", repr(action))], env=dict(os.environ, HOME=str(home)), check=True)
    scheduled("before")
    install(second, discarded=1)
    scheduled("after")
    assert previous.resolve(strict=True) == root / "releases" / first
    assert (units / Path(template).name).read_bytes() == (source / template).read_bytes()
    preview = wrapper("--prune", "--json")
    assert preview["dry_run"] and not preview["candidates"] and not preview["errors"]
    assert {row["name"] for row in preview["protected"]} == {first, second}
    print("Upgrade rollback, retry and retention preview passed")


if __name__ == "__main__":
    main()
