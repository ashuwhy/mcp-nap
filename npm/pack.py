"""Puts the programs out of the wheels into one npm package, and packs it.

    python3 npm/pack.py DIST [VERSION]

DIST has the wheels and gets mcp-nap-VERSION.tgz. VERSION is Cargo.toml's unless given.
"""

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

# The musl builds are static, so they run on every Linux.
PROGRAMS = {
    "darwin-arm64": "macosx_*_arm64",
    "darwin-x64": "macosx_*_x86_64",
    "linux-arm64": "musllinux_*_aarch64",
    "linux-x64": "musllinux_*_x86_64",
    "win32-arm64": "win_arm64",
    "win32-x64": "win_amd64",
}

here = pathlib.Path(__file__).resolve().parent
dist = pathlib.Path(sys.argv[1]).resolve()
cargo = (here.parent / "Cargo.toml").read_text(encoding="utf-8")
built = re.search(r'^version = "(.+)"', cargo, re.M)[1]

with tempfile.TemporaryDirectory() as tmp:
    package = pathlib.Path(tmp)
    for system, tag in PROGRAMS.items():
        [wheel] = dist.glob(f"mcp_nap-{built}-py3-none-{tag}.whl")
        with zipfile.ZipFile(wheel) as files:
            [name] = [name for name in files.namelist() if "/scripts/mcp-nap" in name]
            program = package / "bin" / system / name.rsplit("/", 1)[1]
            program.parent.mkdir(parents=True)
            program.write_bytes(files.read(name))
            program.chmod(0o755)
    for file in (here / "mcp-nap.js", here.parent / "README.md", here.parent / "LICENSE"):
        shutil.copy(file, package)
    about = json.loads((here / "package.json").read_text(encoding="utf-8"))
    about["version"] = sys.argv[2] if len(sys.argv) > 2 else built
    (package / "package.json").write_text(json.dumps(about, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["npm", "pack", "--pack-destination", str(dist)], cwd=package, check=True)
