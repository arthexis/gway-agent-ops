"""Inside the read-only runtime image. No host paths or operator prompts."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys

BINARY = Path("/codex-0.179.0")
ENV = {"HOME": "/work", "TMPDIR": "/work", "CODEX_HOME": "/work",
       "PATH": "/usr/bin", "LANG": "C.UTF-8"}


def check_caps(group, disk):
    def read(name):
        return (group / name).read_text().strip()

    quota, period = map(int, read("cpu.max").split())
    if not (0 < quota * 4 <= period and int(read("memory.max")) <= 512*1024**2
            and read("memory.swap.max") == "0" and int(read("pids.max")) <= 32):
        raise ValueError
    row = next(line.split()[1:] for line in read("io.max").splitlines()
               if line.split()[0] == disk)
    limits = dict(item.split("=") for item in row)
    if int(limits["rbps"]) > 4194304 or int(limits["wbps"]) > 1048576:
        raise ValueError


def execute(disk, digest, uid, gid, proxy, facts):
    if (not os.getuid() or os.getuid() != int(uid) or os.getgid() != int(gid)
            or set(os.getgroups()) - {int(gid)}):
        raise ValueError
    relative = next(line[3:] for line in Path("/proc/self/cgroup").read_text()
                    .splitlines() if line.startswith("0::"))
    check_caps(Path("/sys/fs/cgroup") / relative.lstrip("/"), disk)
    with BINARY.open("rb") as binary:
        if hashlib.file_digest(binary, "sha256").hexdigest() != digest:
            raise ValueError
    if subprocess.check_output([BINARY, "--version"], env=ENV, timeout=10,
                               text=True).strip() != "codex-cli 0.179.0":
        raise ValueError
    key = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "identity").read_text().strip()
    if not key:
        raise ValueError
    prompt = ("Assess operating headroom on a two CPU 3.7 GiB charging server. "
              "Use only these metrics. No tools. Reply with exactly one word: "
              "normal, review or insufficient. " + facts)
    subprocess.run([BINARY, "exec", "--ephemeral", "--skip-git-repo-check",
                    "--sandbox", "read-only", "--output-last-message",
                    "/work/result", prompt], env=dict(ENV, CODEX_API_KEY=key,
                                         HTTPS_PROXY=f"http://{proxy}:3128"),
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=150, check=True)
    with Path("/work/result").open() as output:
        answer = output.read(32).strip()
    if answer not in {"normal", "review", "insufficient"}:
        raise ValueError
    print(answer)


if __name__ == "__main__":
    try:
        execute(*sys.argv[1:])
    except Exception:
        sys.exit(1)
