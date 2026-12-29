import json
import tarfile

import pytest

from qqsync import mirror
from qqsync.cli import main


@pytest.mark.parametrize("expr, ok", [
    ("MIT", True), ("MIT-0", True), ("MIT-CMU", True), ("Apache-2.0 OR MIT", True),
    ("GPL-3.0-only OR MIT", True), ("BSD-3-Clause AND MIT", True), ("(MIT OR GPL-2.0) AND ISC", True),
    ("MIT AND GPL-3.0-only", False), ("GPL-3.0-only", False), ("LGPL-2.1", False), ("mit", False),
    ("Apache-2.0 WITH LLVM-exception", False), (None, False), ("", False), ("MIT OR", False),
    ("BSD License", False), ("MIT; rm -rf /", False), ("(MIT", False),
])
def test_licence_allowed(expr, ok):
    assert mirror.licence_allowed(expr)[0] is ok


def vendor(tmp_path, packages):
    base = tmp_path / "vendor" / "server"
    (base / "dists").mkdir(parents=True)
    (base / "licenses").mkdir()
    for p in packages:
        for f in p.get("files", []) + p.get("license_files", []):
            (base / f).parent.mkdir(parents=True, exist_ok=True)
            (base / f).write_text(f"{f}\n")
    (base / "vendor.json").write_text(json.dumps({"schema": "qq-vendor/1", "packages": packages}))
    return tmp_path / "vendor"


def pkg(name, licence, source="index", lic_files=True):
    return {"name": name, "version": "1.0", "source": source, "license": licence,
            "files": [f"dists/{name}-1.0.pkg"], "license_files": [f"licenses/{name}/LICENSE"] if lic_files else []}


def test_check_keeps_allowed_and_lists_the_rest(tmp_path):
    v = vendor(tmp_path, [pkg("a", "MIT"), pkg("b", "GPL-3.0-only"), pkg("c", None),
                          pkg("own", None, source="vcs"), pkg("d", "MIT", lic_files=False)])
    m = mirror.check(v, tmp_path / "bundle")
    t = m["targets"]["server"]
    assert [p["name"] for p in t["mirrored"]] == ["a"]
    reasons = {p["name"]: p["reason"] for p in t["left_out"]}
    assert "not on the allowlist" in reasons["b"] and "upstream registry" in reasons["b"]
    assert reasons["c"].startswith("no readable licence")
    assert reasons["own"].startswith("not mirrored: git dependency, own repo")
    assert reasons["d"] == "no licence file to ship with it"
    files = sorted(str(p.relative_to(tmp_path / "bundle")) for p in (tmp_path / "bundle").rglob("*") if p.is_file())
    assert files == ["mirror.json", "server/dists/a-1.0.pkg", "server/licenses/a/LICENSE"]


@pytest.mark.parametrize("bad", ["../../etc/passwd", "/etc/passwd", "dists/missing.pkg"])
def test_check_refuses_paths_outside_the_vendor_folder(tmp_path, bad):
    p = pkg("a", "MIT")
    v = vendor(tmp_path, [p])
    report = v / "server" / "vendor.json"
    data = json.loads(report.read_text())
    data["packages"][0]["files"] = [bad]
    report.write_text(json.dumps(data))
    with pytest.raises(mirror.MirrorError):
        mirror.check(v, tmp_path / "bundle")


def test_check_refuses_another_schema_and_an_empty_folder(tmp_path):
    v = vendor(tmp_path, [pkg("a", "MIT")])
    report = v / "server" / "vendor.json"
    report.write_text(json.dumps({"schema": "qq-vendor/2", "packages": []}))
    with pytest.raises(mirror.MirrorError, match="schema"):
        mirror.check(v, tmp_path / "bundle")
    with pytest.raises(mirror.MirrorError, match="no <target>/vendor.json"):
        mirror.check(tmp_path / "nothing", tmp_path / "bundle2")


def test_pack_is_reproducible(tmp_path):
    v = vendor(tmp_path, [pkg("a", "MIT")])
    mirror.check(v, tmp_path / "bundle")
    d1 = mirror.pack(tmp_path / "bundle", tmp_path / "one.tar")
    import os
    os.utime(tmp_path / "bundle" / "mirror.json", (1, 1))
    d2 = mirror.pack(tmp_path / "bundle", tmp_path / "two.tar")
    assert d1 == d2 and (tmp_path / "one.tar").read_bytes() == (tmp_path / "two.tar").read_bytes()
    with tarfile.open(tmp_path / "one.tar") as t:
        assert all(m.mtime == 0 and m.uid == 0 for m in t.getmembers())


def test_pack_refuses_symlinks(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "link").symlink_to("/etc/passwd")
    with pytest.raises(mirror.MirrorError, match="symlinks"):
        mirror.pack(tmp_path / "b", tmp_path / "x.tar")


def test_cli(tmp_path, capsys):
    v = vendor(tmp_path, [pkg("a", "MIT"), pkg("b", "GPL-3.0-only")])
    assert main(["mirror", "check", str(v), "--dest", str(tmp_path / "bundle")]) == 0
    out = capsys.readouterr().out
    assert "server: 1 mirrored, 1 left out" in out and "left out b 1.0" in out
    assert main(["mirror", "pack", str(tmp_path / "bundle"), "--out", str(tmp_path / "b.tar")]) == 0
    assert capsys.readouterr().out.startswith("sha256:")
    assert main(["mirror", "check", str(v), "--dest", str(tmp_path / "bundle")]) == 1  # not empty


APACHE_CLASSIFIER = {"field": "Classifier", "value": "License :: OSI Approved :: Apache Software License"}


def apache(name, statements, lic_files=()):
    p = pkg(name, "Apache-2.0", lic_files=False)
    p["license_files"] = list(lic_files)
    p["license_statements"] = statements
    return p


def test_check_supplies_the_apache_text_only_for_an_exact_statement(tmp_path):
    v = vendor(tmp_path, [
        apache("expr", [{"field": "License-Expression", "value": "Apache-2.0"}, APACHE_CLASSIFIER]),
        apache("field", [{"field": "License", "value": "Apache License, Version 2.0"}],
               lic_files=["licenses/field/NOTICE"]),
        apache("vague", [APACHE_CLASSIFIER]),
        apache("missing", []),
        apache("conflict", [{"field": "License-Expression", "value": "Apache-2.0"},
                            {"field": "Classifier", "value": "License :: OSI Approved :: MIT License"}]),
        apache("other", [{"field": "License", "value": "Apache 2.0 with extra terms"}]),
        {**pkg("mit", "MIT", lic_files=False), "license_statements": [{"field": "License", "value": "MIT"}]},
    ])
    m = mirror.check(v, tmp_path / "bundle")
    t = m["targets"]["server"]
    kept = {p["name"]: p for p in t["mirrored"]}
    assert sorted(kept) == ["expr", "field"]
    reasons = {p["name"]: p["reason"] for p in t["left_out"]}
    assert "does not state Apache-2.0 exactly" in reasons["vague"]
    assert "no licence statement" in reasons["missing"]
    assert "MIT License" in reasons["conflict"] and "with extra terms" in reasons["other"]
    assert reasons["mit"] == "no licence file to ship with it"
    s = kept["field"]["supplied_license"]
    assert s["license_text"] == "supplied by the mirror" and s["stated_in"] == ["License: Apache License, Version 2.0"]
    assert s["sha256"] == mirror.SUPPLIED["Apache-2.0"]["sha256"] and "31ba1a50e5" in s["text_source"]
    # The NOTICE travels with it, and the supplied text is the pinned file, byte for byte.
    assert kept["field"]["license_files"] == ["licenses/field/NOTICE", s["file"]]
    bundle = tmp_path / "bundle" / "server"
    assert (bundle / "licenses/field/NOTICE").exists()
    shipped = (bundle / s["file"]).read_bytes()
    import hashlib
    assert hashlib.sha256(shipped).hexdigest() == s["sha256"]
    assert shipped.startswith(b"Apache License\nVersion 2.0, January 2004")
    assert kept["expr"]["supplied_license"]["stated_in"] == ["License-Expression: Apache-2.0"]


def test_check_refuses_a_changed_supplied_text(tmp_path, monkeypatch):
    monkeypatch.setitem(mirror.SUPPLIED["Apache-2.0"], "sha256", "0" * 64)
    v = vendor(tmp_path, [apache("expr", [{"field": "License-Expression", "value": "Apache-2.0"}])])
    with pytest.raises(mirror.MirrorError, match="pinned sha256"):
        mirror.check(v, tmp_path / "bundle")


def test_a_package_with_its_own_licence_file_gets_nothing_supplied(tmp_path):
    v = vendor(tmp_path, [apache("own", [APACHE_CLASSIFIER], lic_files=["licenses/own/LICENSE", "licenses/own/NOTICE"])])
    kept = mirror.check(v, tmp_path / "bundle")["targets"]["server"]["mirrored"]
    assert [p["name"] for p in kept] == ["own"] and "supplied_license" not in kept[0]


def known(entries):
    return {"schema": "qq-mirror-known/1", "left_out": entries}


def test_gaps_fail_only_on_a_new_one(tmp_path, capsys):
    manifest = {"targets": {"server": {"mirrored": [], "left_out": [
        {"name": "composio", "version": "0.18.3", "reason": "no licence file to ship with it"},
        {"name": "xo-launchpad", "version": "0.2.0", "reason": "not mirrored: git dependency"}]}}}
    accepted = known({"server": [{"name": "composio", "why": "Apache classifier, no version"},
                                 {"name": "xo-launchpad", "why": "own git dependency"},
                                 {"name": "fixed", "why": "was missing a licence file"}]})
    new, still, gone = mirror.gaps(manifest, accepted)
    assert new == [] and len(still) == 2 and gone == ["server/fixed"]
    manifest["targets"]["server"]["left_out"].append({"name": "newpkg", "version": "1", "reason": "licence GPL"})
    new, _, _ = mirror.gaps(manifest, accepted)
    assert new == ["server/newpkg 1: licence GPL"]
    # Another target with the same name is not covered by the first target's entry.
    manifest["targets"]["worker"] = {"mirrored": [], "left_out": [{"name": "composio", "version": "x", "reason": "r"}]}
    assert "worker/composio x: r" in mirror.gaps(manifest, accepted)[0]
    with pytest.raises(mirror.MirrorError, match="schema"):
        mirror.gaps(manifest, {"schema": "nope"})
    # Through the command line: exit 1 and the new gap named.
    (tmp_path / "m.json").write_text(json.dumps(manifest))
    (tmp_path / "k.json").write_text(json.dumps(accepted))
    assert main(["mirror", "gaps", str(tmp_path / "m.json"), "--known", str(tmp_path / "k.json")]) == 1
    out = capsys.readouterr().out
    assert "NEW GAP: server/newpkg" in out and "known, still fetched upstream: server/composio" in out


def test_trial_adds_only_the_known_left_out_packages(tmp_path):
    v = vendor(tmp_path, [pkg("a", "MIT"), pkg("composio", "Apache-2.0", lic_files=False),
                          pkg("gpl", "GPL-3.0-only")])
    mirror.check(v, tmp_path / "bundle")
    accepted = known({"server": [{"name": "composio", "why": "classifier names no version"}]})
    added = mirror.trial(v, tmp_path / "bundle", accepted, tmp_path / "trial")
    assert added == ["server/composio"]
    files = sorted(str(p.relative_to(tmp_path / "trial")) for p in (tmp_path / "trial").rglob("*") if p.is_file())
    assert files == ["mirror.json", "server/dists/a-1.0.pkg", "server/dists/composio-1.0.pkg",
                     "server/licenses/a/LICENSE"]  # gpl stays out: a build needing it fails
