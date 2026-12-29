"""Mirror bundles (V1-SYN-01): a target's dependencies, licence-checked, as one reproducible tarball.

A build tool writes a vendor folder per target: its files and a `vendor.json` report
(`qq-vendor/1`, written by quirq-ai/recipes `vendor`). This module never looks inside the files: it
reads the report, keeps only packages whose licence is on the allowlist, and packs the kept files
with their licence files. Nothing is assumed: a package with no readable licence, a licence off the
list, or a dependency that comes from a version-control repo is left out and listed in the bundle
manifest with the reason, so a build that needs it still depends on its upstream.

    check VENDOR_DIR --dest DIR     copy what may be mirrored into DIR, with DIR/mirror.json
    pack DIR --out FILE.tar         a reproducible tarball of DIR; prints its sha256

The bundle is pushed and pulled as an OCI layer (`oci://` pins, see pins.py); sync itself never
holds a registry token.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath

# Licences whose terms allow redistributing the package as it is, with its licence files
# (coordinator, 2026-12-28 and 2026-12-29). Anything else, and anything unreadable, is left out.
ALLOWED = frozenset({
    "MIT", "MIT-0", "MIT-CMU", "BSD-2-Clause", "BSD-3-Clause", "Apache-2.0", "ISC", "PSF-2.0",
    "Python-2.0", "MPL-2.0", "Unlicense", "0BSD", "CC0-1.0", "Zlib",
})
VENDOR_SCHEMA = "qq-vendor/1"
MIRROR_SCHEMA = "qq-mirror/1"
TOKEN = re.compile(r"\(|\)|[A-Za-z0-9.+-]+")


class MirrorError(Exception):
    """A vendor folder or report that cannot be used as it is."""


def licence_allowed(expr: str | None) -> tuple[bool, str]:
    """Whether an SPDX expression may be mirrored, and why not.

    OR needs one allowed side, AND needs both, WITH (an exception) is refused, and so is anything
    that does not parse. Matching is by exact SPDX id."""
    if not expr or not isinstance(expr, str):
        return False, "no readable licence"
    tokens = TOKEN.findall(expr)
    if "".join(tokens) != re.sub(r"\s+", "", expr):
        return False, f"licence {expr!r} is not an SPDX expression"
    pos = 0

    def parse_or():
        nonlocal pos
        ok = parse_and()
        while pos < len(tokens) and tokens[pos].upper() == "OR":
            pos += 1
            ok = parse_and() or ok
        return ok

    def parse_and():
        nonlocal pos
        ok = parse_atom()
        while pos < len(tokens) and tokens[pos].upper() == "AND":
            pos += 1
            ok = parse_atom() and ok
        return ok

    def parse_atom():
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError("ends early")
        t = tokens[pos]
        pos += 1
        if t == "(":
            ok = parse_or()
            if pos >= len(tokens) or tokens[pos] != ")":
                raise ValueError("unbalanced")
            pos += 1
            return ok
        if t in (")",) or t.upper() in ("AND", "OR", "WITH"):
            raise ValueError(f"unexpected {t}")
        if pos < len(tokens) and tokens[pos].upper() == "WITH":
            pos += 2  # an exception changes the terms: refused
            return False
        return t in ALLOWED

    try:
        ok = parse_or()
        if pos != len(tokens):
            raise ValueError("trailing text")
    except ValueError:
        return False, f"licence {expr!r} is not an SPDX expression"
    return (True, "") if ok else (False, f"licence {expr} is not on the allowlist")


def _inside(base: Path, rel: str) -> Path:
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise MirrorError(f"path {rel!r} in a vendor report leaves its folder")
    full = (base / p).resolve()
    if not full.is_relative_to(base.resolve()) or not full.is_file():
        raise MirrorError(f"{rel!r} in a vendor report is not a file in {base}")
    return full


def check(vendor_dir: Path, dest: Path) -> dict:
    """Copy every mirrorable package of every target under VENDOR_DIR into DEST; return the manifest."""
    vendor_dir = Path(vendor_dir)
    reports = sorted(vendor_dir.glob("*/vendor.json"))
    if not reports:
        raise MirrorError(f"{vendor_dir}: no <target>/vendor.json; run the build tool's vendor step first")
    if dest.exists() and any(dest.iterdir()):
        raise MirrorError(f"{dest} is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": MIRROR_SCHEMA, "allowed_licences": sorted(ALLOWED), "targets": {}}
    for report in reports:
        target = report.parent.name
        try:
            data = json.loads(report.read_text())
        except ValueError as e:
            raise MirrorError(f"{report}: not JSON: {e}") from None
        if data.get("schema") != VENDOR_SCHEMA:
            raise MirrorError(f"{report}: schema {data.get('schema')!r}, expected {VENDOR_SCHEMA}")
        kept, left_out = [], []
        for pkg in data.get("packages", []):
            name, version = pkg.get("name"), pkg.get("version")
            if pkg.get("source") == "vcs":
                left_out.append({"name": name, "version": version,
                                 "reason": "not mirrored: git dependency, own repo; fetched from its repo"})
                continue
            ok, why = licence_allowed(pkg.get("license"))
            if not ok:
                left_out.append({"name": name, "version": version, "license": pkg.get("license"),
                                 "reason": why + "; a build that needs it still uses the upstream registry"})
                continue
            files = [_inside(report.parent, f) for f in pkg.get("files", [])]
            licences = [_inside(report.parent, f) for f in pkg.get("license_files", [])]
            if not files:
                raise MirrorError(f"{report}: package {name!r} lists no files")
            if not licences:
                left_out.append({"name": name, "version": version, "license": pkg.get("license"),
                                 "reason": "no licence file to ship with it"})
                continue
            for src in files + licences:
                rel = src.relative_to(report.parent.resolve())
                out = dest / target / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, out)
            kept.append({"name": name, "version": version, "license": pkg["license"],
                         "files": [str(f.relative_to(report.parent.resolve())) for f in files],
                         "license_files": [str(f.relative_to(report.parent.resolve())) for f in licences]})
        manifest["targets"][target] = {"mirrored": kept, "left_out": left_out}
    (dest / "mirror.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def pack(src: Path, out: Path) -> str:
    """A tarball of SRC that depends only on file names and contents; return its sha256 digest."""
    src = Path(src)
    if any(p.is_symlink() for p in src.rglob("*")):
        raise MirrorError(f"{src}: symlinks are not packed")
    files = sorted(p for p in src.rglob("*") if p.is_file())
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for p in files:
            rel = p.relative_to(src).as_posix()
            info = tarfile.TarInfo(rel)
            data = p.read_bytes()
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    blob = buf.getvalue()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(blob)
    return "sha256:" + hashlib.sha256(blob).hexdigest()
