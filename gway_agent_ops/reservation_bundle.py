"""Check the exact upstream source snapshot inside the installed release."""
import hashlib
import importlib.resources
import json
import re

REVISION = "d5959e3b33699bd0c94f947f73c6236300f4ab16"
FILES = {"__init__.py", "core.py", "cli.py", "install.py"}


def verify():
    package = importlib.resources.files("gway_reserve")
    pin = json.loads(package.joinpath("PIN.json").read_text(encoding="utf-8"))
    if (pin.get("schema") != 1 or pin.get("repository") != "arthexis/gway-reserve"
            or pin.get("revision") != REVISION or set(pin.get("git_blobs", {})) != FILES):
        raise ValueError("reservation_bundle_pin_invalid")
    for name, expected in pin["git_blobs"].items():
        data = package.joinpath(name).read_bytes()
        digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        if not re.fullmatch(r"[a-f0-9]{40}", expected) or digest != expected:
            raise ValueError("reservation_bundle_blob_mismatch")
    return {"repository": pin["repository"], "revision": REVISION, "verified": True}


if __name__ == "__main__":
    print(json.dumps(verify(), sort_keys=True))
