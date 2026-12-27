"""Build a reproducible source-only observer from the reviewed checkout."""
from pathlib import Path
import sys
from zipfile import ZipFile, ZipInfo

root = Path(__file__).resolve().parents[1]
with ZipFile(sys.argv[1], "x") as out:
    out.writestr(ZipInfo("__main__.py"), b"from gway_agent_ops.box_publication import main\nmain()\n")
    for path in sorted((root / "gway_agent_ops").rglob("*.py")):
        if not path.is_file() or path.resolve() != path:
            raise ValueError("unexpected source")
        out.writestr(ZipInfo(path.relative_to(root).as_posix()), path.read_bytes())
