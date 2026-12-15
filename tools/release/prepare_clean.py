"""Prepare a local-only PartResolver demo from tracked code and verified offline wheels."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "backend"
sys.path.insert(0, str(APP))
from partresolver import sources  # noqa: E402


ASSET_IDS = (
    "DOC:W3:2003",
    "DOC:W3:issue-B",
    "DERIVED:W3-VERSIONS",
    "DERIVED:D003-CATALOGUE",
    "EVAL:W5-GOLD-36",
    "EVAL:W6-HELDOUT-14",
)


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def verified_wheels(directory, manifest):
    entries = {}
    with manifest.open(encoding="utf-8-sig", newline="") as handle:
        for name, size, expected in csv.reader(handle):
            if Path(name).name != name or not name.endswith(".whl") or name in entries:
                raise ValueError("Invalid wheel name in manifest: " + name)
            wheel = directory / name
            if wheel.stat().st_size != int(size) or digest(wheel) != expected.lower():
                raise ValueError("Wheel verification failed: " + name)
            entries[name] = wheel
    if not entries or set(entries) != {path.name for path in directory.glob("*.whl")}:
        raise ValueError("Wheel directory and manifest contain different sets of wheels")
    return list(entries.values())


def install_wheels(wheels):
    # The reviewed Windows wheel set contains both packaging 25.0 and 26.3.
    # The accepted reference environment used 25.0.
    paths = {wheel.name: wheel for wheel in wheels}
    if "packaging-25.0-py3-none-any.whl" in paths:
        paths.pop("packaging-26.3-py3-none-any.whl", None)
    return list(paths.values())


def verified_assets(asset_root=ROOT):
    asset_root = asset_root.resolve()
    registry = sources.load_registry()
    public = json.loads(sources.REGISTRY_PATH.read_text(encoding="utf-8-sig"))
    for source_id in ASSET_IDS:
        item = sources.require(registry, source_id, "read_local")
        relative = Path(item["path"])
        original = asset_root / relative
        if relative.is_absolute() or ".." in relative.parts or not original.resolve().is_relative_to(asset_root):
            raise ValueError("Asset path outside the authorized asset root: " + source_id)
        if original.suffix == ".sqlite":
            for suffix in ("-wal", "-journal"):
                side = original.with_name(original.name + suffix)
                if side.exists() and side.stat().st_size:
                    raise ValueError("Use a consistent SQLite snapshot; side file has data: " + str(side))
        actual = digest(original)
        expected = item.get("sha256") or item.get("sha256_prefix")
        if expected and not actual.startswith(expected.lower()):
            raise ValueError("Asset checksum differs from source registry: " + source_id)
        yield Path(sources.entry(public, source_id)["path"]), (relative, actual)


def prepare(destination, python, wheel_dir, wheel_manifest, asset_root=ROOT):
    wheels = verified_wheels(wheel_dir, wheel_manifest)
    selected = install_wheels(wheels)
    assets = dict(verified_assets(asset_root))
    archive = subprocess.check_output(["git", "archive", "--format=zip", "HEAD"], cwd=ROOT)
    with ZipFile(io.BytesIO(archive)) as tree:
        revision = tree.comment.decode("ascii")
        destination.mkdir(parents=True)
        tree.extractall(destination)
    for relative, (original, expected) in assets.items():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(asset_root / original, target)
        if digest(target) != expected:
            raise ValueError("Asset changed while copying: " + str(relative))

    env = {key: value for key, value in os.environ.items()
           if key.upper() not in ("PYTHONPATH", "PYTHONHOME")}
    venv = destination / ".venv"
    with tempfile.TemporaryDirectory(prefix="install-", dir=destination) as temp:
        env.update(TEMP=temp, TMP=temp, TMPDIR=temp)
        subprocess.run([str(python), "-I", "-m", "venv", str(venv)],
                       cwd=destination, env=env, check=True)
        launcher = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        pip = [str(launcher), "-I", "-m", "pip"]
        subprocess.run([*pip, "--isolated", "--disable-pip-version-check", "install", "--no-index",
                        "--no-deps", "--only-binary=:all:", *map(str, selected)],
                       cwd=destination, env=env, check=True)
        subprocess.run([*pip, "--isolated", "check"], cwd=destination, env=env, check=True)
    return {
        "revision": revision,
        "python": str(launcher),
        "wheel_count": len(wheels),
        "installed_wheel_count": len(selected),
        "wheel_manifest_sha256": digest(wheel_manifest),
        "assets": {relative.as_posix(): checksum for relative, (_, checksum) in assets.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--wheel-manifest", type=Path, required=True)
    parser.add_argument("--asset-root", type=Path, default=ROOT,
                        help="directory containing the registered relative data paths")
    args = parser.parse_args()
    destination = args.destination.resolve()
    if destination.exists():
        parser.error("destination must be a new directory")
    try:
        result = prepare(destination, args.python.resolve(), args.wheels.resolve(),
                         args.wheel_manifest.resolve(), args.asset_root.resolve())
    except subprocess.CalledProcessError as exc:
        parser.exit(1, "Clean demo subprocess exited %d; see the preceding output.\n" % exc.returncode)
    except (OSError, ValueError, sources.SourceNotAuthorized) as exc:
        parser.exit(1, "Clean demo preparation failed: %s\n" % exc)
    (destination / "preparation.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
