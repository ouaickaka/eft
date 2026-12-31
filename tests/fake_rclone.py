#!/usr/bin/env python3
"""Stands in for rclone in the tests: "r2:bucket/path" is a folder under FAKE_R2. Every call is logged to FAKE_R2.log.
FAKE_RCLONE_FAIL makes a call whose command line contains it fail, as a network or permission error would."""

from __future__ import annotations

import fnmatch
import os
import shutil
import sys
from pathlib import Path


def local(name: str) -> Path:
    return Path(os.environ["FAKE_R2"]) / name[3:] if name.startswith("r2:") else Path(name)


def files(root: Path, excluded: list[str]) -> set[str]:
    found = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} if root.is_dir() else set()
    return {name for name in found if not any(fnmatch.fnmatch(name, pattern.replace("**", "*")) for pattern in excluded)}


def main(argv: list[str]) -> int:
    with Path(os.environ["FAKE_R2"] + ".log").open("a") as log:
        log.write(" ".join(argv) + "\n")
    fail = os.environ.get("FAKE_RCLONE_FAIL")
    if fail and fail in " ".join(argv):
        key = os.environ.get("R2_SECRET_ACCESS_KEY", "")
        print(f"Failed: AccessDenied: Access Denied\n\tstatus code: 403, key {key}", file=sys.stderr)
        return 1
    excluded = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--exclude"]
    command, *paths = [a for i, a in enumerate(argv) if not a.startswith("-") and (i == 0 or argv[i - 1] != "--exclude")]
    source = local(paths[0])
    if command == "lsf":
        print("".join(f"{name}\n" for name in sorted(files(source, []))), end="")
    elif command == "deletefile":
        source.unlink()
    elif command == "copyto":
        local(paths[1]).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, local(paths[1]))
    elif command == "sync":
        target = local(paths[1])
        kept = files(source, excluded)
        for name in files(target, excluded) - kept:
            (target / name).unlink()
        for name in kept:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target / name)
    else:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
