"""Embed the trusted WASM worker and pin the SDK in the downloadable single-file loader."""
import hashlib
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[1]
loader = root / "PypyLoader.py"
old = loader.read_text(encoding="utf-8")
start, end = "# BEGIN PYPY ENGINE\n", "# END PYPY ENGINE\n"
head, rest = old.split(start, 1)
tail = rest.split(end, 1)[1]
hashes = {dest: hashlib.sha256((root / src).read_bytes()).hexdigest() for dest, src in [
    ("sdk.py", "pypy_sdk.py"), ("_pypy_runtime.py", "pypy_runtime.py"), ("_pypy_assets.py", "pypy_assets.py")
]}
engine = (root / "pypy_engine.py").read_text(encoding="utf-8")
engine = "import threading\n\n" + engine[engine.index("COMPONENT_INDEX = "):]
updated = (head + start + engine.rstrip() + "\n\n_GUEST_HASHES = " + repr(hashes) +
           "\nloader._pypy_wasm_v1 = wasm_worker\n" + end + tail)
start, end = "# BEGIN SHARED UPDATES\n", "# END SHARED UPDATES\n"
shared = (root / "pypy_updates.py").read_text(encoding="utf-8").split(start, 1)[1].split(end, 1)[0]
before, rest = updated.split(start, 1)
updated = before + start + shared + end + rest.split(end, 1)[1]
if "--check" in sys.argv:
    if updated != old:
        raise SystemExit("Run python3 tools/sync_engine.py")
else:
    loader.write_text(updated, encoding="utf-8")
