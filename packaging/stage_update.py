"""Stage only new or changed files from two already-verified release bundles."""
import argparse
import hashlib
import json
from pathlib import Path, PureWindowsPath
import shutil


_ENTRYPOINTS = (
    "MajestyGuard/MajestyGuard.exe",
    "MajestyGuardDaemon/MajestyGuardDaemon.exe",
    "MajestyGuardUI/MajestyGuardUI.exe",
)


def _inventory(root):
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"Linked bundle entry: {path}")
        if path.is_file():
            with path.open("rb") as stream:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def stage(previous, current, output, *, manifest=None):
    previous, current, output = map(Path.resolve, (previous, current, output))
    if (previous == current or output.exists() or output.is_relative_to(previous)
            or output.is_relative_to(current)):
        raise ValueError("Use distinct bundle folders and a new staging folder outside both")
    base, target = _inventory(previous), _inventory(current)
    if not all(name in base and name in target for name in _ENTRYPOINTS):
        raise ValueError("Both bundles must include all three executables")
    removed = sorted(base.keys() - target.keys())
    if removed:
        raise ValueError(f"A full installer is required because old paths were removed: {removed[:5]}")
    changed = sorted(name for name, digest in target.items() if base.get(name) != digest)
    if not changed:
        raise ValueError("The new bundle does not change any files")
    output.mkdir(parents=True)
    for name in changed:
        dest = output / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(current / name, dest)
    if _inventory(output) != {name: target[name] for name in changed}:
        raise ValueError("Staged payload does not match target bundle")
    if manifest is not None:
        # Outside the payload: Inno embeds this solely for pre-install checks.
        if manifest.resolve().is_relative_to(output):
            raise ValueError("The reuse manifest cannot be part of the installed payload")
        with manifest.open("x", encoding="utf-8-sig", newline="\r\n") as stream:
            for name in sorted(base):
                if base[name] == target[name]:
                    stream.write(f"{base[name]} {PureWindowsPath(name)}\n")
    return {
        "base_executables": {name: base[name] for name in _ENTRYPOINTS},
        "files": changed,
        "bytes": sum((output / name).stat().st_size for name in changed),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("previous", "current", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    print(json.dumps(stage(args.previous, args.current, args.output, manifest=args.manifest), indent=2))
