#!/usr/bin/env python3
"""
repopack — flatten a repo into one file, and restore it back.

    python repopack.py pack   ./myrepo -o repo.pack
    python repopack.py unpack repo.pack -d ./restored
    python repopack.py list   repo.pack

Format (byte-framed, so payloads never need escaping):

    ### REPOPACK v1
    ### FILE <mode_octal> <enc> <nbytes> <relpath>\n
    <exactly nbytes of payload>\n
    ...

enc is `raw` (utf-8 decodable) or `b64` (binary). Byte framing means a file
containing the delimiter string is still round-tripped exactly.
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import os
import subprocess
import sys
from pathlib import Path

MAGIC = b"### REPOPACK v1"
HDR = "### FILE "

EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", "node_modules", ".venv", "venv", "env", "dist", "build",
    "target", ".next", ".idea", ".vscode", ".tox", ".eggs",
}
EXCLUDE_GLOBS = ["*.pyc", "*.pyo", "*.so", "*.o", "*.a", "*.dll", "*.dylib",
                 "*.exe", "*.class", "*.egg-info", "*.pack", ".DS_Store"]


# ---------------------------------------------------------------- discovery

def _git_files(root: Path) -> list[Path] | None:
    """Tracked + untracked-but-not-ignored files. None if not a git repo."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-c", "-o",
             "--exclude-standard", "-z"],
            capture_output=True, check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return [root / p.decode() for p in out.split(b"\0") if p]


def _walk_files(root: Path) -> list[Path]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for name in filenames:
            found.append(Path(dirpath) / name)
    return found


def discover(root: Path, use_git: bool, extra_globs: list[str],
             max_bytes: int) -> list[Path]:
    files = (_git_files(root) if use_git else None) or _walk_files(root)
    globs = EXCLUDE_GLOBS + extra_globs
    keep = []
    for f in sorted(files):
        if not f.is_file() or f.is_symlink():
            continue
        rel = f.relative_to(root).as_posix()
        if any(part in EXCLUDE_DIRS for part in rel.split("/")):
            continue
        if any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(f.name, g)
               for g in globs):
            continue
        if max_bytes and f.stat().st_size > max_bytes:
            print(f"skip (size): {rel}", file=sys.stderr)
            continue
        keep.append(f)
    return keep


# --------------------------------------------------------------------- pack

def pack(root: Path, out: Path, use_git: bool, extra_globs: list[str],
         max_bytes: int) -> None:
    root = root.resolve()
    files = discover(root, use_git, extra_globs, max_bytes)
    with open(out, "wb") as fh:
        fh.write(MAGIC + b"\n")
        for f in files:
            blob = f.read_bytes()
            try:
                blob.decode("utf-8")
                enc, payload = "raw", blob
            except UnicodeDecodeError:
                enc, payload = "b64", base64.b64encode(blob)
            mode = oct(f.stat().st_mode & 0o777)[2:]
            rel = f.relative_to(root).as_posix()
            fh.write(f"{HDR}{mode} {enc} {len(payload)} {rel}\n".encode())
            fh.write(payload + b"\n")
    print(f"packed {len(files)} files -> {out} ({out.stat().st_size:,} bytes)")


# ------------------------------------------------------------------- unpack

def _entries(data: bytes):
    i = 0
    n = len(data)
    while i < n:
        j = data.find(b"\n", i)
        if j == -1:
            break
        line = data[i:j].decode("utf-8", "replace")
        i = j + 1
        if not line.startswith(HDR):
            continue                      # magic line / stray comment
        mode, enc, size, rel = line[len(HDR):].split(" ", 3)
        size = int(size)
        payload = data[i:i + size]
        i += size + 1                     # +1 for the framing newline
        yield rel, int(mode, 8), enc, payload


def _safe_join(dest: Path, rel: str) -> Path:
    p = (dest / rel).resolve()
    if not str(p).startswith(str(dest.resolve()) + os.sep):
        raise ValueError(f"unsafe path in pack: {rel}")
    return p


def unpack(pack_path: Path, dest: Path, force: bool) -> None:
    data = pack_path.read_bytes()
    if not data.startswith(MAGIC):
        raise SystemExit("not a repopack file")
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    for rel, mode, enc, payload in _entries(data):
        target = _safe_join(dest, rel)
        if target.exists() and not force:
            print(f"exists, skipping: {rel}", file=sys.stderr)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(payload) if enc == "b64"
                           else payload)
        os.chmod(target, mode)
        count += 1
    print(f"restored {count} files -> {dest}")


def list_pack(pack_path: Path) -> None:
    for rel, _mode, enc, payload in _entries(pack_path.read_bytes()):
        print(f"{len(payload):>10}  {enc}  {rel}")


# --------------------------------------------------------------------- cli

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pack")
    p.add_argument("root", type=Path)
    p.add_argument("-o", "--out", type=Path, default=Path("repo.pack"))
    p.add_argument("--no-git", action="store_true",
                   help="ignore .gitignore, plain filesystem walk")
    p.add_argument("--exclude", action="append", default=[],
                   help="extra glob to skip (repeatable)")
    p.add_argument("--max-bytes", type=int, default=2_000_000,
                   help="skip files larger than this; 0 = no limit")

    u = sub.add_parser("unpack")
    u.add_argument("pack", type=Path)
    u.add_argument("-d", "--dest", type=Path, default=Path("."))
    u.add_argument("-f", "--force", action="store_true",
                   help="overwrite existing files")

    l = sub.add_parser("list")
    l.add_argument("pack", type=Path)

    a = ap.parse_args()
    if a.cmd == "pack":
        pack(a.root, a.out, not a.no_git, a.exclude, a.max_bytes)
    elif a.cmd == "unpack":
        unpack(a.pack, a.dest, a.force)
    else:
        list_pack(a.pack)


if __name__ == "__main__":
    main()
