import json
import tarfile
from pathlib import Path

import pytest

from qqsync import mirror
from qqsync.cli import main

POLICY = Path(__file__).resolve().parent.parent / "mirror" / "licences.json"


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
        p = dict(p)
        for f in p.get("files", []) + p.get("license_files", []) + p.get("nested_license_files", []):
            (base / f).parent.mkdir(parents=True, exist_ok=True)
            (base / f).write_text(p.get("contents", {}).get(f, f"{f}\n"))
    (base / "vendor.json").write_text(json.dumps({"schema": "qq-vendor/1", "packages": [
        {k: v for k, v in p.items() if k != "contents"} for p in packages]}))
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
    assert main(["mirror", "check", str(v), "--dest", str(tmp_path / "bundle"), "--licences", str(POLICY)]) == 0
    out = capsys.readouterr().out
    assert "server: 1 mirrored, 1 left out" in out and "left out b 1.0" in out
    assert main(["mirror", "pack", str(tmp_path / "bundle"), "--out", str(tmp_path / "b.tar")]) == 0
    assert capsys.readouterr().out.startswith("sha256:")
    assert main(["mirror", "check", str(v), "--dest", str(tmp_path / "bundle"), "--licences", str(POLICY)]) == 1  # not empty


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


def stated(name, licence, statements, files=("LICENSE",), contents=None):
    p = pkg(name, licence, lic_files=False)
    p["license_files"] = [f"licenses/{name}/{f}" for f in files]
    p["license_statements"] = [{"field": f, "value": v} for f, v in statements]
    texts = {"LICENSE": "MIT License\n\nPermission is hereby granted, free of charge, to any person\n"}
    texts.update(contents or {})
    p["contents"] = {f"licenses/{name}/{k}": v for k, v in texts.items()}
    return p


GPL3_CLASSIFIER = ("Classifier", "License :: OSI Approved :: GNU General Public License v3 (GPLv3)")
MIT_CLASSIFIER = ("Classifier", "License :: OSI Approved :: MIT License")


def test_every_statement_must_agree_and_a_real_licence_file_is_needed(tmp_path):
    v = vendor(tmp_path, [
        stated("ok", "MIT", [("License-Expression", "MIT"), MIT_CLASSIFIER, ("Classifier", "License :: OSI Approved")]),
        stated("either", "Apache-2.0 OR MIT", [("License", "MIT License"),
                                                ("Classifier", "License :: OSI Approved :: Apache Software License")]),
        stated("gplclass", "MIT", [("License", "MIT"), GPL3_CLASSIFIER]),
        stated("twoexpr", "MIT", [("License-Expression", "MIT"), ("License", "GPL-3.0")]),
        stated("noncomm", "MIT", [("License", "Free for non-commercial use only"), MIT_CLASSIFIER]),
        stated("gpltext", "MIT", [("License", "GPLv3 only, see terms"), MIT_CLASSIFIER]),
        stated("gplfile", "MIT", [("License", "MIT")],
               contents={"LICENSE": "                    GNU GENERAL PUBLIC LICENSE\n Version 3\n"}),
        stated("authors", "MIT", [("License", "MIT")], files=("AUTHORS",)),
        stated("readme", "MIT", [("License", "MIT")], files=("licenses/README.md",)),
        stated("empty", "MIT", [("License", "MIT")], contents={"LICENSE": "  \n"}),
        stated("apachegpl", "Apache-2.0", [("License", "Apache-2.0"), GPL3_CLASSIFIER], files=("AUTHORS",)),
        stated("mentions", "MIT-CMU", [("License-Expression", "MIT-CMU")],
               contents={"LICENSE": "Permission to use, copy, modify\nThe bundled libfoo is under the GNU LGPL 2.1.\n"}),
    ])
    m = mirror.check(v, tmp_path / "bundle")
    t = m["targets"]["server"]
    kept = {p["name"]: p for p in t["mirrored"]}
    assert sorted(kept) == ["either", "mentions", "ok"]
    reasons = {p["name"]: p["reason"] for p in t["left_out"]}
    assert "GPL-3.0 is not on the allowlist" in reasons["twoexpr"]
    for n in ("gplclass", "apachegpl"):  # a classifier the mirror has no mapping for counts against
        assert "GNU General Public License v3" in reasons[n] and "can read" in reasons[n], reasons[n]
    for n in ("noncomm", "gpltext"):
        assert "not one the mirror can read" in reasons[n], reasons[n]
    assert "GNU GPL-family" in reasons["gplfile"]
    for n in ("authors", "readme", "empty"):
        assert reasons[n].startswith("no licence file to ship with it"), reasons[n]
    assert kept["mentions"]["review_files"] == ["licenses/mentions/LICENSE"] and "review" not in kept["ok"]
    import hashlib
    for f, h in kept["ok"]["sha256"].items():
        assert hashlib.sha256((tmp_path / "bundle" / "server" / f).read_bytes()).hexdigest() == h
    assert set(kept["ok"]["sha256"]) == {"dists/ok-1.0.pkg", "licenses/ok/LICENSE"}


@pytest.mark.parametrize("name, version", [("/../../../../ESC/x", "1.0"), ("ok", "../x"), ("a/b", "1")])
def test_a_name_that_is_not_plain_is_left_out_and_writes_nothing(tmp_path, name, version):
    p = apache("x", [{"field": "License-Expression", "value": "Apache-2.0"}])
    p["name"], p["version"] = name, version
    v = vendor(tmp_path, [p])
    m = mirror.check(v, tmp_path / "bundle")
    assert m["targets"]["server"]["mirrored"] == []
    assert "not plain" in m["targets"]["server"]["left_out"][0]["reason"]
    assert sorted(x.name for x in (tmp_path / "bundle").rglob("*")) == ["mirror.json"]
    assert not (tmp_path / "ESC").exists()


def test_a_file_the_report_does_not_list_is_named(tmp_path):
    v = vendor(tmp_path, [pkg("a", "MIT")])
    (v / "server" / "dists" / "odd-1.0.tar.bz2").write_bytes(b"x")
    left = mirror.check(v, tmp_path / "bundle")["targets"]["server"]["left_out"]
    assert left == [{"name": "odd-1.0.tar.bz2", "version": None,
                     "reason": "a file in the vendor folder that its report does not list"}]


def test_an_allowed_expression_with_a_disallowed_part_is_refused(tmp_path):
    v = vendor(tmp_path, [
        stated("andgpl", "MIT", [("License", "MIT AND GPL-3.0-only"), MIT_CLASSIFIER]),
        stated("withcc", "Apache-2.0", [("License", "Apache-2.0 WITH Commons-Clause")],
               contents={"LICENSE": "Apache License\n"}),
        stated("orgpl", "MIT", [("License", "MIT OR GPL-3.0-only"), MIT_CLASSIFIER]),
    ])
    t = mirror.check(v, tmp_path / "bundle")["targets"]["server"]
    assert [p["name"] for p in t["mirrored"]] == ["orgpl"]  # a choice that includes an allowed licence
    reasons = {p["name"]: p["reason"] for p in t["left_out"]}
    assert "not on the allowlist" in reasons["andgpl"] and "not on the allowlist" in reasons["withcc"]


def test_the_review_list(tmp_path):
    mit = "Permission is hereby granted, free of charge\n"
    carrier = stated("carrier", "MIT", [("License-Expression", "MIT")])
    carrier["nested_license_files"] = ["licenses/carrier/nested/_vendor/auto/LICENSE"]
    carrier["contents"]["licenses/carrier/nested/_vendor/auto/LICENSE"] = "GNU  LESSER\n  GENERAL PUBLIC   LICENSE\n"
    carrier["nested_metadata"] = [{"path": "x/METADATA", "name": "auto", "version": "2.2.2",
                                   "license_statements": [{"field": "License", "value": "LGPLv3"}]}]
    compiled = stated("compiled", "MIT", [("License-Expression", "MIT")])
    compiled["compiled"] = {"count": 3, "files": ["a.so"]}
    sbom = stated("sbom", "MIT", [("License-Expression", "MIT")])
    sbom["compiled"] = {"count": 1, "files": ["a.so"]}
    sbom["sbom"] = {"files": ["licenses/sbom/sboms/x.json"], "licenses": ["MIT", "LGPL-2.1-or-later"]}
    pointer = stated("pointer", "MIT", [("License-Expression", "MIT")], contents={"LICENSE": "See our website.\n"})
    bsl = stated("bsl", "MIT", [("License-Expression", "MIT")],
                 contents={"LICENSE": mit + "Business Source License 1.1 applies to the server.\n"})
    agpl = stated("agpl", "MIT", [("License-Expression", "MIT")], contents={"LICENSE": mit + "parts are AGPL\n"})
    clean = stated("clean", "MIT", [("License-Expression", "MIT")])
    v = vendor(tmp_path, [carrier, compiled, sbom, pointer, bsl, agpl, clean])
    kept = {p["name"]: p for p in mirror.check(v, tmp_path / "bundle")["targets"]["server"]["mirrored"]}
    assert sorted(kept) == ["agpl", "bsl", "carrier", "clean", "compiled", "pointer", "sbom"]
    r = {n: " | ".join(p.get("review", [])) for n, p in kept.items()}
    assert "GNU GPL, LGPL or AGPL" in r["carrier"] and "auto 2.2.2" in r["carrier"]
    assert kept["carrier"]["review_files"] == ["licenses/carrier/nested/_vendor/auto/LICENSE"]
    assert (tmp_path / "bundle/server/licenses/carrier/nested/_vendor/auto/LICENSE").exists()
    assert "3 compiled libraries, no SBOM" in r["compiled"]
    assert "1 compiled library" in r["sbom"] and "no SBOM" not in r["sbom"] and "LGPL-2.1-or-later" in r["sbom"]
    assert "no licence file is recognisably the text of MIT" in r["pointer"]
    assert "business source" in r["bsl"] and "AGPL" in r["agpl"]
    assert r["clean"] == ""


def test_check_refuses_to_run_without_a_licence_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "ALLOWED", frozenset())
    with pytest.raises(mirror.MirrorError, match="no licence policy"):
        mirror.check(tmp_path, tmp_path / "bundle")


def test_bundle_names_its_licence_policy(tmp_path):
    v = vendor(tmp_path, [pkg("idna", "BSD-3-Clause")])
    m = mirror.check(v, tmp_path / "bundle")
    assert m["licence_policy"] == "sha256:" + __import__("hashlib").sha256(POLICY.read_bytes()).hexdigest()


@pytest.mark.parametrize("change, match", [
    (lambda d: d.update(schema="other/1"), "schema"),
    (lambda d: d.update(allowed=["MIT", "OR"]), "allowed"),
    (lambda d: d["fingerprints"].pop("MIT"), "fingerprints"),
    (lambda d: d["classifiers"].update({"GNU GPL": ["GPL-3.0-only"]}), "classifiers"),
    (lambda d: d.update(plain_names=[]), "plain_names"),
])
def test_licence_policy_is_validated(tmp_path, change, match):
    data = json.loads(POLICY.read_text())
    change(data)
    bad = tmp_path / "licences.json"
    bad.write_text(json.dumps(data))
    with pytest.raises(mirror.MirrorError, match=match):
        mirror.load_licences(bad)
    with pytest.raises(mirror.MirrorError, match="cannot read"):
        mirror.load_licences(tmp_path / "missing.json")
