"""Mirror bundles (V1-SYN-01): a target's dependencies, licence-checked, as one reproducible tarball.

A build tool writes a vendor folder per target: its files and a `vendor.json` report
(`qq-vendor/1`, written by quirq-ai/recipes `vendor`). This module never looks inside the files: it
reads the report, keeps only packages whose licence is on the allowlist, and packs the kept files
with their licence files. Nothing is assumed: a package with no readable licence, a licence off the
list, no licence file (unless its metadata states exactly a licence in SUPPLIED, whose standard text
the mirror then ships, marked as supplied), or a dependency that comes from a version-control repo
is left out and listed in the bundle
manifest with the reason, so a build that needs it still depends on its upstream.

    check VENDOR_DIR --dest DIR     copy what may be mirrored into DIR, with DIR/mirror.json
    pack DIR --out FILE.tar         a reproducible tarball of DIR; prints its sha256
    gaps DIR/mirror.json --known F  fail only on a left-out package F does not list
    trial VENDOR_DIR DIR --known F --dest D   DIR plus F's packages, for the blocked-registry build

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

# The licence policy is data, read from a qq-mirror-licences/1 file (this repo's
# mirror/licences.json) by load_licences(), so the core names no ecosystem. ALLOWED: licences whose
# terms allow redistributing the package as it is, with its licence files (coordinator, 2026-12-28
# and 2026-12-29). Anything else, and anything unreadable, is left out. Empty until loaded, so
# nothing is mirrored without a policy.
LICENCES_SCHEMA = "qq-mirror-licences/1"
ALLOWED: frozenset[str] = frozenset()
LICENCES_DIGEST: str | None = None
# The one licence whose standard text the mirror may supply when a package states it but ships no
# licence file (coordinator, 2026-12-29). The text is SPDX's, unmodified, pinned by hash.
SUPPLIED = {
    "Apache-2.0": {
        "file": "licences/Apache-2.0.txt",
        "sha256": "074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff",
        "source": "https://github.com/spdx/license-list-data/blob/"
                  "31ba1a50e5397e00a304dbadc76531740e89ee48/text/Apache-2.0.txt",  # v3.29.0
        # What counts as stating exactly this licence: these fields with exactly these values.
        "exact": {"License-Expression": {"Apache-2.0"},
                  "License": {"Apache-2.0", "Apache 2.0", "Apache License 2.0",
                              "Apache License, Version 2.0"}},
        # Said alongside an exact statement, these agree with it; on their own they name no version.
        "agrees": {"Classifier": {"License :: OSI Approved :: Apache Software License"}},
    },
}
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


def supplied_text(pkg: dict) -> tuple[dict | None, str]:
    """The licence text the mirror may supply for a package with none, and why not.

    Only for a licence in SUPPLIED, and only when every licence statement in the package's metadata
    agrees and at least one states it exactly: missing, vague (a classifier with no version) or
    conflicting statements are refused."""
    spec = SUPPLIED.get(pkg.get("license"))
    if spec is None:
        return None, "no licence file to ship with it"
    statements = pkg.get("license_statements")
    if not isinstance(statements, list) or not statements:
        return None, "no licence file to ship with it, and no licence statement to supply one for"
    exact = []
    for st in statements:
        field, value = (st.get("field"), st.get("value")) if isinstance(st, dict) else (None, None)
        if value in spec["exact"].get(field, ()):
            exact.append(f"{field}: {value}")
        elif value not in spec["agrees"].get(field, ()):
            return None, f"no licence file to ship with it, and its metadata also says {field}: {value!r}"
    if not exact:
        said = "; ".join(f"{st.get('field')}: {st.get('value')}" for st in statements if isinstance(st, dict))
        return None, (f"no licence file to ship with it, and its metadata does not state {pkg['license']}"
                      f" exactly (only {said})")
    text = Path(__file__).parent / spec["file"]
    data = text.read_bytes()
    if hashlib.sha256(data).hexdigest() != spec["sha256"]:
        raise MirrorError(f"{text}: does not match its pinned sha256; the supplied licence text was changed")
    return {"license_text": "supplied by the mirror", "spdx": pkg["license"], "sha256": spec["sha256"],
            "text_source": spec["source"], "stated_in": exact, "path": text}, ""


PLAIN_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
PLAIN_VERSION = re.compile(r"[A-Za-z0-9!+_.-]{1,64}")
LICENCE_TEXT_NAMES = ("license", "licence", "copying")
NOT_LICENCE_TEXT = ("authors", "notice", "readme", "contributors", "changelog", "history")
GPL_HEADING = re.compile(r"GNU\s+((LESSER|LIBRARY|AFFERO)\s+)?GENERAL\s+PUBLIC\s+LICEN[CS]E", re.I)
GPL_MENTION = re.compile(r"\b([AL]?GPL|GNU\s+((LESSER|LIBRARY|AFFERO)\s+)?GENERAL\s+PUBLIC\s+LICEN[CS]E)", re.I)
# Words that mark a licence text as not the plain permissive one its metadata states.
DOUBTFUL = re.compile(r"business\s+source|non-?\s*commercial|commons\s+clause|eclipse\s+public\s+license"
                      r"|server\s+side\s+public|elastic\s+license|creative\s+commons\s+attribution", re.I)
# From the policy file: a phrase each allowed licence's own text carries, to tell its text from a
# one-line pointer or another licence (whitespace collapsed and case ignored before matching), and
# what each licence classifier, or a common plain-text licence name, can mean. A statement agrees
# with a package's licence when it names at least one of its licence ids.
FINGERPRINTS: dict[str, tuple[str, ...]] = {}
CLASSIFIER_IDS: dict[str, set[str]] = {}
TEXT_IDS: dict[str, set[str]] = {}


def load_licences(path: Path) -> str:
    """Read the licence policy (qq-mirror-licences/1) into this module; return its sha256."""
    global ALLOWED, FINGERPRINTS, CLASSIFIER_IDS, TEXT_IDS, LICENCES_DIGEST
    try:
        raw = Path(path).read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError) as e:
        raise MirrorError(f"licence policy {path}: cannot read ({e})") from None
    if not isinstance(data, dict) or data.get("schema") != LICENCES_SCHEMA:
        raise MirrorError(f"licence policy {path}: schema {data.get('schema') if isinstance(data, dict) else None!r},"
                          f" expected {LICENCES_SCHEMA}")

    def strings(v) -> bool:
        return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x for x in v)

    allowed, prints = data.get("allowed"), data.get("fingerprints")
    tables = (data.get("classifiers"), data.get("plain_names"))
    if not strings(allowed) or any(not TOKEN.fullmatch(a) or a in ("AND", "OR", "WITH") for a in allowed):
        raise MirrorError(f"licence policy {path}: `allowed` must list licence ids")
    if (not isinstance(prints, dict) or set(prints) != set(allowed)
            or not all(strings(v) for v in prints.values())):
        raise MirrorError(f"licence policy {path}: `fingerprints` must give phrases for exactly the allowed ids")
    for table in tables:
        if not isinstance(table, dict) or not all(
                isinstance(k, str) and strings(v) and set(v) <= set(allowed) for k, v in table.items()):
            raise MirrorError(f"licence policy {path}: `classifiers` and `plain_names` map names to allowed ids")
    ALLOWED = frozenset(allowed)
    FINGERPRINTS = {k: tuple(p.lower() for p in v) for k, v in prints.items()}
    CLASSIFIER_IDS, TEXT_IDS = ({k: set(v) for k, v in t.items()} for t in tables)
    LICENCES_DIGEST = "sha256:" + hashlib.sha256(raw).hexdigest()
    return LICENCES_DIGEST


def _plain(value, pattern) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value)) and ".." not in value


def _ids(expr: str) -> set[str]:
    return {t for t in TOKEN.findall(expr or "") if t not in ("(", ")") and t.upper() not in ("AND", "OR", "WITH")}


def _is_spdx(text: str) -> bool:
    ok, why = licence_allowed(text)
    return ok or why.endswith("is not on the allowlist")  # parsed, whatever it names


def statements_agree(pkg: dict) -> tuple[bool, str]:
    """Whether every licence statement in the package's metadata agrees with its licence.

    A statement agrees when it names at least one of the licence's ids: an SPDX expression (in
    License-Expression or License), a licence classifier, or a common licence name. A statement the
    mirror cannot read (free text such as "non-commercial use only") or one naming another licence
    leaves the package out. The generic "License :: OSI Approved" classifier says nothing either way."""
    ids = _ids(pkg.get("license"))
    for st in pkg.get("license_statements") or []:
        field, value = (st.get("field"), st.get("value")) if isinstance(st, dict) else (None, None)
        if not isinstance(value, str):
            return False, "a licence statement it cannot read"
        if field == "Classifier":
            name = value.split(" :: ")[-1]
            if value.strip() == "License :: OSI Approved":
                continue
            said = CLASSIFIER_IDS.get(name)
        elif field in ("License-Expression", "License"):
            text = value.strip()
            said = TEXT_IDS.get(text.lower().rstrip("."))
            if said is None and _is_spdx(text):
                allowed, why = licence_allowed(text)
                if not allowed:  # an expression must itself be allowed: `MIT AND GPL-3.0-only` is not
                    return False, f"its licence statement {field}: {value[:120]!r}: {why}"
                said = _ids(text)
        else:
            return False, f"a licence statement in field {field!r} it does not know"
        if not said:
            return False, f"its licence statement {field}: {value[:120]!r} is not one the mirror can read"
        if not said & ids:
            return False, f"its licence statement {field}: {value[:120]!r} conflicts with {pkg.get('license')}"
    return True, ""


def _is_licence_text(path: Path, rel: str) -> bool:
    """A non-empty LICENSE, LICENCE or COPYING-type file, or a file in a licences folder that is not
    an AUTHORS, NOTICE or README file."""
    parts = PurePosixPath(rel).parts
    base = parts[-1].lower()
    in_licence_dir = any(p.lower() in ("licenses", "licences", "license", "licence") for p in parts[:-1])
    named = base.startswith(LICENCE_TEXT_NAMES) or (in_licence_dir and not base.startswith(NOT_LICENCE_TEXT))
    return named and path.stat().st_size > 0 and bool(path.read_bytes().strip())


def _gpl_heading(path: Path) -> bool:
    return bool(GPL_HEADING.search(path.read_text("utf-8", "replace")[:400]))


def _flat(path: Path) -> str:
    return re.sub(r"\s+", " ", path.read_text("utf-8", "replace")).lower()


def review(pkg: dict, texts: list[tuple[str, Path]], nested: list[tuple[str, Path]]) -> tuple[list[str], list[str]]:
    """Why an owner should look at a mirrored package before the bundle is public, and which files.

    Not a refusal: the package's own licence is allowed and agrees. These are the things that
    licence does not cover or that the mirror cannot judge: GPL-family text in any licence file
    (its own or a vendored package's), vendored packages' metadata naming another licence, SBOM
    licences off the allowlist, compiled libraries (with or without an SBOM), and a licence file
    that is not recognisably the text of the stated licence."""
    reasons, files = [], []
    for rel, path in texts + nested:
        if GPL_MENTION.search(path.read_text("utf-8", "replace")):
            files.append(rel)
    if files:
        reasons.append("a licence file mentions the GNU GPL, LGPL or AGPL")
    odd_nested = [m for m in pkg.get("nested_metadata") or [] if isinstance(m, dict) and any(
        GPL_MENTION.search(str(st.get("value", ""))) or not statements_agree(
            {"license": pkg["license"], "license_statements": [st]})[0]
        for st in m.get("license_statements") or [] if isinstance(st, dict))]
    if odd_nested:
        reasons.append("it carries vendored packages whose metadata states another licence: " + ", ".join(
            f"{m.get('name')} {m.get('version')}" for m in odd_nested[:10]))
    sbom = pkg.get("sbom") or {}
    off = [lic for lic in sbom.get("licenses") or [] if not licence_allowed(lic)[0]]
    if off:
        reasons.append("its SBOM states licences off the allowlist: " + ", ".join(off[:10]))
    compiled = (pkg.get("compiled") or {}).get("count") or 0
    if compiled:
        reasons.append(f"it ships {compiled} compiled librar{'y' if compiled == 1 else 'ies'}"
                       + ("" if sbom.get("files") else ", no SBOM"))
    ids = _ids(pkg["license"])
    flat = [(rel, _flat(path)) for rel, path in texts]
    if not any(any(f in text for i in ids for f in FINGERPRINTS.get(i, ())) for _, text in flat):
        reasons.append(f"no licence file is recognisably the text of {pkg['license']}")
        files += [rel for rel, _ in flat if rel not in files]
    doubtful = [rel for rel, text in flat if DOUBTFUL.search(text)]
    if doubtful:
        reasons.append("a licence file uses terms such as business source, non-commercial or EPL")
        files += [rel for rel in doubtful if rel not in files]
    return reasons, files




def check(vendor_dir: Path, dest: Path) -> dict:
    """Copy every mirrorable package of every target under VENDOR_DIR into DEST; return the manifest."""
    if not ALLOWED:
        raise MirrorError("no licence policy loaded (load_licences, or `qqsync mirror check --licences`)")
    vendor_dir = Path(vendor_dir)
    reports = sorted(vendor_dir.glob("*/vendor.json"))
    if not reports:
        raise MirrorError(f"{vendor_dir}: no <target>/vendor.json; run the build tool's vendor step first")
    if dest.exists() and any(dest.iterdir()):
        raise MirrorError(f"{dest} is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": MIRROR_SCHEMA, "allowed_licences": sorted(ALLOWED),
                "licence_policy": LICENCES_DIGEST, "targets": {}}
    for report in reports:
        target = report.parent.name
        try:
            data = json.loads(report.read_text())
        except ValueError as e:
            raise MirrorError(f"{report}: not JSON: {e}") from None
        if data.get("schema") != VENDOR_SCHEMA:
            raise MirrorError(f"{report}: schema {data.get('schema')!r}, expected {VENDOR_SCHEMA}")
        kept, left_out = [], []
        listed = set()
        for pkg in data.get("packages", []):
            name, version = pkg.get("name"), pkg.get("version")
            listed.update(pkg.get("files", []))

            def leave(reason, **extra):
                left_out.append({"name": name, "version": version, "license": pkg.get("license"),
                                 "reason": reason, **extra})

            if pkg.get("source") == "vcs":
                left_out.append({"name": name, "version": version,
                                 "reason": "not mirrored: git dependency, own repo; fetched from its repo"})
                continue
            if not (_plain(name, PLAIN_NAME) and _plain(version, PLAIN_VERSION)):
                leave("name or version is not plain; not used in a path")
                continue
            ok, why = licence_allowed(pkg.get("license"))
            if not ok:
                leave(why + "; a build that needs it still uses the upstream registry")
                continue
            agree, why = statements_agree(pkg)
            if not agree:
                leave(why + "; a build that needs it still uses the upstream registry")
                continue
            files = [_inside(report.parent, f) for f in pkg.get("files", [])]
            licences = [_inside(report.parent, f) for f in pkg.get("license_files", [])]
            nested = [_inside(report.parent, f) for f in pkg.get("nested_license_files", [])]
            nested_rels = [str(f.relative_to(report.parent.resolve())) for f in nested]
            if not files:
                raise MirrorError(f"{report}: package {name!r} lists no files")
            root = report.parent.resolve()
            rels = [str(f.relative_to(root)) for f in licences]
            gpl_heading = [r for f, r in zip(licences, rels) if _gpl_heading(f)]
            if gpl_heading and not any("GPL" in i for i in _ids(pkg["license"])):
                leave(f"its licence file {gpl_heading[0]} is a GNU GPL-family licence, which its"
                      f" metadata ({pkg['license']}) does not say")
                continue
            supplied = None
            if not any(_is_licence_text(f, r) for f, r in zip(licences, rels)):
                supplied, why = supplied_text(pkg)
                if supplied is None:
                    leave(why)
                    continue
            digests = {}
            for src in files + licences + nested:
                rel = src.relative_to(root)
                out = dest / target / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, out)
                digests[str(rel)] = hashlib.sha256(out.read_bytes()).hexdigest()
            entry = {"name": name, "version": version, "license": pkg["license"],
                     "files": [str(f.relative_to(root)) for f in files],
                     "license_files": rels, "nested_license_files": nested_rels, "sha256": digests}
            texts = [(r, f) for f, r in zip(licences, rels) if _is_licence_text(f, r)]
            reasons, review_files = review(pkg, texts, list(zip(nested_rels, nested)))
            if reasons:
                entry["review"] = reasons
                entry["review_files"] = review_files
            if supplied is not None:
                rel = f"licenses/{name}-{version}/LICENSE.{supplied['spdx']}.supplied.txt"
                out = dest / target / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(supplied.pop("path"), out)
                entry["license_files"] = rels + [rel]
                entry["sha256"][rel] = supplied["sha256"]
                entry["supplied_license"] = {**supplied, "file": rel}
            kept.append(entry)
        for f in sorted(p for p in (report.parent / "dists").glob("*") if p.is_file()) \
                if (report.parent / "dists").is_dir() else []:
            rel = str(f.relative_to(report.parent))
            if rel not in listed:
                left_out.append({"name": f.name, "version": None,
                                 "reason": "a file in the vendor folder that its report does not list"})
        manifest["targets"][target] = {"mirrored": kept, "left_out": left_out}
    (dest / "mirror.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


KNOWN_SCHEMA = "qq-mirror-known/1"


def gaps(manifest: dict, known: dict) -> tuple[list[str], list[str], list[str]]:
    """Compare a bundle's left-out packages with a repo's list of known ones.

    Returns (new, known_still_out, no_longer_out), each as "target/name" lines with the reason. Only
    `new` is a failure: a known gap (one the repo has accepted, with why) stays listed, not red, and a
    known one that is now mirrored is a note to trim the list. Matching is by target and name, so a
    version bump of a known package is not a new gap."""
    if known.get("schema") != KNOWN_SCHEMA:
        raise MirrorError(f"known left-out list: schema {known.get('schema')!r}, expected {KNOWN_SCHEMA}")
    accepted = {(t, e["name"]) for t, entries in known.get("left_out", {}).items() for e in entries}
    out = {(t, p["name"]): p for t, v in manifest.get("targets", {}).items() for p in v["left_out"]}
    new = [f"{t}/{n} {p.get('version')}: {p['reason']}" for (t, n), p in sorted(out.items())
           if (t, n) not in accepted]
    still = [f"{t}/{n} {p.get('version')}: {p['reason']}" for (t, n), p in sorted(out.items())
             if (t, n) in accepted]
    gone = [f"{t}/{n}" for t, n in sorted(accepted - set(out))]
    return new, still, gone


def trial(vendor_dir: Path, bundle: Path, known: dict, dest: Path) -> list[str]:
    """A vendor folder for the blocked-registry build: the bundle, plus the files of the known
    left-out packages taken from VENDOR_DIR (standing in for the upstream fetch a real build still
    makes for them). Only the known ones are added, so a build that needs any other package fails.
    Returns the "target/name" of each added package."""
    if known.get("schema") != KNOWN_SCHEMA:
        raise MirrorError(f"known left-out list: schema {known.get('schema')!r}, expected {KNOWN_SCHEMA}")
    accepted = {(t, e["name"]) for t, entries in known.get("left_out", {}).items() for e in entries}
    if dest.exists() and any(dest.iterdir()):
        raise MirrorError(f"{dest} is not empty")
    shutil.copytree(bundle, dest, dirs_exist_ok=True)
    added = []
    for report in sorted(Path(vendor_dir).glob("*/vendor.json")):
        target = report.parent.name
        for pkg in json.loads(report.read_text()).get("packages", []):
            if (target, pkg.get("name")) not in accepted:
                continue
            for f in pkg.get("files", []):
                src = _inside(report.parent, f)
                out = dest / target / src.relative_to(report.parent.resolve())
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, out)
            added.append(f"{target}/{pkg['name']}")
    return added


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
