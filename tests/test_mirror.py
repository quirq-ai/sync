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
