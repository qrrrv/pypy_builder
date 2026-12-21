"""Offline release checks. No external packages or Telegram connection required."""
import asyncio
import hashlib
import json
import shutil
import sys
import unittest
import zipfile
from unittest import mock

import test_limits as base

B, PL, TMP = base.pypy_build, base.PL, base.TMP
SOURCE = """# meta developer: @test
__version__ = (1, 0, 0)
from .. import loader
class FeatureTest(loader.Module):
    strings = {"name": "FeatureTest"}
"""


def load(raw):
    manifest = PL._parse_manifest(raw)
    digest = hashlib.sha256(raw).hexdigest()
    pkg = PL._package_name(manifest["class"], digest)
    directory = PL._extract_native(raw, manifest, pkg, digest)
    ns = {"__package__": "heroku.modules"}
    exec(compile(PL._render_shim(manifest, pkg), "<shim>", "exec"), ns)
    return sys.modules[f"heroku.{pkg}.main"], directory


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        base._reset_loaded()
        self.src = TMP / self._testMethodName
        self.src.mkdir()
        self.main = self.src / "main.py"
        self.main.write_text(SOURCE)
        self.out = self.src.with_suffix(".pypy")

    def build(self, **kw):
        return B.build(str(self.src), out=str(self.out), **kw)

    def test_dependencies(self):
        site = TMP / "site"
        site.mkdir()
        for name, body in (("tinydep", "from leafdep import VALUE\n"), ("leafdep", "VALUE = 51\n")):
            (site / name).mkdir()
            (site / name / "__init__.py").write_text(body)
            info = site / f"{name}-1.0.dist-info"
            info.mkdir()
            requires = "Requires-Dist: leafdep>=1\n" if name == "tinydep" else ""
            (info / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n{requires}")
            (info / "WHEEL").write_text("Root-Is-Purelib: true\n")
            (info / "RECORD").write_text(f"{name}/__init__.py,,\n")
        self.main.write_text("# requires: tinydep>=1\n" + SOURCE +
                             "import os, tinydep as t\nRESULT = t.VALUE\n")
        with mock.patch.object(sys, "path", [str(site), *sys.path]), \
             mock.patch("importlib.metadata.packages_distributions", return_value={}):
            normal = self.build(bundle_deps=True)
            protected = self.build(bundle_deps=True, protect=True)
            assert not any("requires" in line for line in normal["metadata"])
            assert normal["bundled"] == {"tinydep": "1.0", "leafdep": "1.0"}
            (self.src / "requirements.txt").write_text("tinydep>=2\n")
            with self.assertRaisesRegex(B.BuildError, "tinydep"):
                self.build(bundle_deps=True)
        for info in (normal, protected):
            module, _ = load(info["zip_bytes"])
            self.assertEqual(module.RESULT, 51)
            self.assertNotIn("tinydep", sys.modules)
            self.assertNotIn("leafdep", sys.modules)


    def test_assets(self):
        self.main.write_text(SOURCE + '\nfrom . import sdk\nPIC = sdk.image("img/logo")\n')
        assets = self.src / "assets"
        (assets / "img").mkdir(parents=True)
        for path, data in {"img/logo.PNG": "one", "intro.ogg": "", "font.ttf": "",
                           "data.json": "[7]", "rows.csv": "id\n2", "web.css": "x",
                           "spin.tgs": "", "movie.mp4": "", "game.db": ""}.items():
            (assets / path).write_text(data)
        for protect in (False, True):
            info = self.build(protect=protect)
            self.assertNotIn("main.py:", str(info["warnings"]))
            m, directory = load(info["zip_bytes"])
            sdk = m.sdk
            self.assertEqual(m.PIC.read_text(), "one")
            self.assertEqual(sdk.json("data"), [7])
            self.assertEqual(sdk.csv("rows"), [{"id": "2"}])
            self.assertEqual(sdk.text("web"), "x")
            for kind, stem in [("audio","intro"), ("font","font"), ("animation","spin"),
                               ("video","movie"), ("sqlite","game")]:
                self.assertEqual(getattr(sdk, kind)(stem), sdk.asset(stem))
            with self.assertRaises(ValueError):
                sdk.image("../main")
            with self.assertRaises(FileNotFoundError):
                sdk.image("font.ttf")
            (directory / "assets/img/logo.jpg").write_text("two")
            with self.assertRaises(ValueError):
                sdk.image("img/logo")
        (assets / "img/logo.jpg").write_text("two")
        self.assertIn("расширение", str(self.build()["warnings"]))


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
