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


    def test_embed(self):
        import pypy_embed as E
        url = "https://example.org/icon.png"
        original = 'from __future__ import annotations\n' + SOURCE + f'''
LOGO = "{url}"
async def demo(msg):
    await msg.respond(LOGO, file=LOGO)
    await msg.send_file(1, "{url}")
'''
        self.main.write_text(original)
        data = (base.BUILDER_DIR / "example/assets/icon.png").read_bytes()
        with mock.patch.object(E, "_download", return_value=data) as get:
            self.build()
            get.assert_not_called()
            m, directory = load(self.build(embed_assets=True)["zip_bytes"])
            get.assert_called_once()
            msg = mock.AsyncMock()
            asyncio.run(m.demo(msg))
            path = msg.respond.call_args.kwargs["file"]
            self.assertEqual(msg.respond.call_args.args[0], url)
            self.assertEqual(msg.send_file.call_args.args[1], path)
            self.assertEqual(base.Path(path).read_bytes(), data)
            self.assertEqual(self.main.read_text(), original)
        with mock.patch.object(E, "_download", return_value=b"<html>"):
            with self.assertRaises(B.BuildError):
                self.build(embed_assets=True)
        for link in ("https://127.0.0.1/logo.png", "https://[::1]/a.png", url + "?auth=1"):
            with self.assertRaises(ValueError):
                E._download(link, 1024)


    def test_library(self):
        component = TMP / "BannerMaker"
        component.mkdir()
        (component / "__init__.py").write_text("from .style import color\n")
        (component / "style.py").write_text(
            'from pathlib import Path\ncolor = Path(__file__).with_name("color.txt").read_text()\n')
        (component / "color.txt").write_text("red")
        target = self.src / "libraries/BannerMaker.pypylib"
        self.assertEqual(B.main(["lib", str(component), "-o", str(target)]), 0)
        self.main.write_text(SOURCE + "\nfrom .libraries import BannerMaker\nCOLOR = BannerMaker.color\n")
        for protect in (False, True):
            info = self.build(protect=protect)
            self.assertNotIn("libraries/BannerMaker.pypylib", info["files"])
            m, directory = load(info["zip_bytes"])
            self.assertEqual(m.COLOR, "red")
        with zipfile.ZipFile(target, "a") as z:
            z.writestr("../main.py", "raise RuntimeError")
        with self.assertRaises(B.BuildError):
            self.build()


    def test_secrets(self):
        import types
        self.main.write_text(SOURCE + '\nfrom . import sdk\n')
        m, directory = load(self.build(protect=True)["zip_bytes"])
        owner = m.FeatureTest()
        other = m.FeatureTest()
        hidden = object()
        def field(name, default, doc, validator):
            self.assertIs(validator, hidden)
            return name, default
        attrs = dict(ConfigValue=field, ModuleConfig=lambda *pairs: dict(pairs),
                     validators=types.SimpleNamespace(Hidden=lambda: hidden))
        api = m.sdk.secrets
        with mock.patch.multiple(base.loader_stub, create=True, **attrs):
            api.configure(owner, weather_api="Weather API")
            self.assertIsNone(asyncio.run(api.get("weather_api", message=base.Msg())))
            self.assertIn("config", base.ANSWERS[-1])
            owner.config["weather_api"] = "mock-value-42"
            self.assertEqual(asyncio.run(api.get("weather_api")), "mock-value-42")
            self.assertEqual(api.status(), {"weather_api": True})
            api.configure(other, weather_api="Weather API")
            self.assertIsNone(asyncio.run(api.get("weather_api", module=other)))
            with self.assertRaises(ValueError):
                asyncio.run(api.get("weather_api"))
            with self.assertRaises(KeyError):
                asyncio.run(api.get("missing", module=owner))
        self.assertNotIn("mock-value-42", str(base.ANSWERS))
        self.assertNotIn(b"mock-value-42", self.out.read_bytes())


    def test_passport(self):
        async def run():
            from types import SimpleNamespace
            ldr = PL.PypyLoader()
            core = SimpleNamespace(load_module=mock.AsyncMock(return_value=True))
            ldr.mods = {"LoaderMod": core}
            self.main.write_text(SOURCE + "\nimport socket\n")
            declaration = self.src / "permissions.json"
            declaration.write_text('["profiles"]')
            raw = self.build()["zip_bytes"]
            self.assertFalse(await ldr._install_bytes(raw, base.Msg(), core))
            core.load_module.assert_not_called()
            self.assertIn("профили", base.ANSWERS[-1])
            self.assertIn("сеть", base.ANSWERS[-1])
            key = next(iter(ldr._pending_passports()))
            await ldr.pypypass(base.Msg(args_raw="cancel " + key))
            await ldr.pypypass(base.Msg(args_raw="install " + key))
            core.load_module.assert_not_called()
            ok, text = await ldr._panel_install_raw(raw, core)
            self.assertFalse(ok)
            key = text.split()[-1]
            await ldr.pypypass(base.Msg(args_raw=key))
            await ldr.pypypass(base.Msg(args_raw="install " + key))
            self.assertEqual(core.load_module.await_count, 1)
            rec = PL._load_state()["modules"]["FeatureTest"]
            self.assertEqual(rec["permissions"], ["network", "profiles"])
            declaration.write_text('["messages", "profiles"]')
            self.assertFalse(await ldr._install_bytes(self.build()["zip_bytes"], base.Msg(), core))
            self.assertIn("Новые права — чтение сообщений", base.ANSWERS[-1])
            self.assertEqual(core.load_module.await_count, 1)
            declaration.write_text('["invalid"]')
            with self.assertRaises(B.BuildError):
                self.build()
        asyncio.run(run())


    def test_release_checks(self):
        target = TMP / "first-release"
        previous = B.build_repo(str(self.src), out_dir=str(target))
        old = previous["native"].read_bytes()
        with self.assertRaisesRegex(B.BuildError, "предыдущей сборки"):
            B.build_repo(str(self.src), out_dir=str(target), protect=True)
        self.assertEqual(previous["native"].read_bytes(), old)
        self.assertTrue(previous["wrapper"].is_file())
        self.main.write_text(SOURCE + '\nAPI_KEY = "dummy-private-value"\n')
        with self.assertRaises(B.BuildError) as err:
            self.build(protect=True)
        self.assertNotIn("dummy-private-value", str(err.exception))
        self.main.write_text(SOURCE)
        private = self.src / "private.session"
        private.write_bytes(b"dummy")
        with self.assertRaises(B.BuildError):
            self.build()
        private.unlink()
        (self.src / "asset.txt").write_text("one")
        dest = TMP / "private-release"
        (dest / ".git").mkdir(parents=True)
        (dest / ".git/config").write_text("test")
        (dest / "notes.txt").write_text("not public")
        repo = B.build_repo(str(self.src), out_dir=str(dest), protect=True, zip_out=str(TMP / "closed.zip"))
        with zipfile.ZipFile(repo["zip"]) as z:
            self.assertEqual({base.Path(n).name for n in z.namelist()},
                             {"FeatureTest.pypy", "pypy.json", "full.txt", "README.md"})
        raw = repo["native"].read_bytes()
        manifest = PL._parse_manifest(raw)
        digest = hashlib.sha256(raw).hexdigest()
        pkg = PL._package_name(manifest["class"], digest)
        directory = PL._extract_native(raw, manifest, pkg, digest)
        shim = PL._render_shim(manifest, pkg)
        (directory / "asset.txt").write_text("two")
        with self.assertRaisesRegex(RuntimeError, "целостность"):
            exec(shim, {"__package__": "heroku.modules"})


    def test_database(self):
        import sqlite3
        self.main.write_text(SOURCE + '\nfrom . import sdk\n')
        async def run():
            m, directory = load(self.build()["zip_bytes"])
            db = m.sdk.db
            self.assertIsNone(await db.get("players", 3))
            self.assertEqual(await db.insert("players", {"id": 3, "wins": 7}), 3)
            await db.insert("players", {"id": 3, "name": "O'Brien"})
            await asyncio.gather(*(db.increment("players", 3, "wins") for _ in range(12)))
            self.assertEqual((await db.get("players", 3))["wins"], 19)
            self.assertEqual(await db.increment("players", 9, "wins"), 1)
            self.assertEqual((await db.top("players", "wins"))[0]["id"], 3)
            with self.assertRaises(ValueError):
                await db.migrate(1, {"players": {"bonus": "REAL", "bad": "BAD"}})
            self.assertNotIn("bonus", await db.get("players", 3))
            self.assertTrue(await db.migrate(1, {"players": {"bonus": "REAL"}}))
            self.assertFalse(await db.migrate(1, {}))
            with self.assertRaises(ValueError):
                await db.get("players; DROP TABLE players", 3)
            backup = await db.backup()
            updated, directory = load(self.build(protect=True)["zip_bytes"])
            db = updated.sdk.db
            self.assertEqual((await db.get("players", 3))["name"], "O'Brien")
            self.assertTrue(await db.delete("players", 3))
            self.assertIsNone(await db.get("players", 3))
            check = sqlite3.connect(backup)
            try:
                self.assertEqual(check.execute("SELECT wins FROM players WHERE id=3").fetchone()[0], 19)
            finally:
                check.close()
        asyncio.run(run())


    def test_packs(self):
        import types
        self.assertEqual(B.PACK_EXTENSIONS, PL.PACK_EXTENSIONS)
        key = TMP / "test-pack.pypykey"
        other = TMP / "other-pack.pypykey"
        B.generate_keypair(out=str(key), owner="@test")
        B.generate_keypair(out=str(other), owner="@other")
        self.main.write_text(SOURCE + '\nfrom . import sdk\n')
        raw = self.build(sign_key=str(key))["zip_bytes"]
        ldr = PL.PypyLoader()
        modules = []
        async def run_shim(shim, msg, save_fs=True):
            ns = {"__package__": "heroku.modules"}
            exec(shim, ns)
            modules.append(sys.modules[ns["FeatureTest"].__module__])
            return True
        core = types.SimpleNamespace(load_module=run_shim, _check_pass=mock.AsyncMock(return_value=False))
        ldr.mods = {"LoaderMod": core}
        self.assertTrue(asyncio.run(ldr._install_bytes(raw, base.Msg(), core)))
        sdk = modules[-1].sdk
        self.assertEqual(sdk.packs(), {})
        folder = TMP / "Winter"
        folder.mkdir()
        (folder / "items.json").write_text('["ice"]')
        (folder / "icon.png").write_bytes((base.BUILDER_DIR / "example/assets/icon.png").read_bytes())
        out = TMP / "Winter.pypypack"
        def make(rev, signer=key):
            return B.build_pack(folder, module="FeatureTest", name="Winter", revision=rev,
                                key=str(signer), out=out).read_bytes()
        first = make(1)
        asyncio.run(ldr.pypypack(base.Msg(reply=base.Msg(first), has_file=False)))
        self.assertEqual(sdk.packs(), {"Winter": 1})
        original = sdk.pack("Winter")
        self.assertEqual(original.image("icon").suffix, ".png")
        self.assertEqual(original.json("items"), ["ice"])
        (folder / "items.json").write_text('["snow"]')
        with self.assertRaises(PL.ArchiveRejected):
            PL._install_pack(make(2, other))
        new = make(2)
        with zipfile.ZipFile(out) as z:
            files = {path: z.read(path) for path in z.namelist()}
        for name in ("assets/../bad.txt", "assets/bad.py", "assets/items.json"):
            with self.assertRaises(PL.ArchiveRejected):
                PL._install_pack(B._make_zip({**files, name: b"bad"}))
        self.assertEqual(sdk.packs(), {"Winter": 1})
        PL._install_pack(new)
        self.assertEqual(sdk.pack("Winter").json("items"), ["snow"])
        self.assertEqual(original.json("items"), ["ice"])
        with self.assertRaises(PL.ArchiveRejected):
            PL._install_pack(first)
        (folder / "plugin.py").write_text("print(1)")
        with self.assertRaises(B.BuildError):
            make(3)
        protected = self.build(sign_key=str(key), protect=True)["zip_bytes"]
        self.assertFalse(asyncio.run(ldr._install_bytes(protected, base.Msg(), core)))
        code = next(iter(ldr._pending_passports()))
        asyncio.run(ldr.pypypass(base.Msg(args_raw="install " + code)))
        self.assertEqual(len(modules), 2)
        self.assertEqual(modules[-1].sdk.packs(), {"Winter": 2})


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
