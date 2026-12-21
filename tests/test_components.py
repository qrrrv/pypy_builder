"""Local and CI tests of the compiled SDK and PypyLoader host."""
import asyncio
import io
import json
import os
import shutil
import sys
import types
import unittest
import zipfile
from unittest import mock

import test_limits as base
from test_features import B, PL, TMP, SOURCE, load
from test_dev import cli
import pypy_components as C
import pypy_engine as engine

ROOT = base.BUILDER_DIR


class Components(unittest.TestCase):
    def setUp(self):
        base._reset_loaded()
        self.src = TMP / self._testMethodName
        self.out = self.src.with_suffix(".pypy")

    def build(self, **kw):
        return B.build(str(self.src), out=str(self.out), **kw)

    def test_examples(self):
        languages = os.environ.get("PYPY_TEST_LANGS", "wasm,c,cpp").split(",")
        for lang in languages:
            with self.subTest(lang=lang):
                folder = self.src / lang
                cli("init", "Sample", "--lang", lang, "-d", folder)
                self.assertFalse((folder / "main.py").exists())
                result = cli("test", folder, "--scenario", folder / "tests/demo.json")
                self.assertIn("42", result)
                if lang != "wasm":
                    self.assertIn("Привет!", result)
        output = cli("test", ROOT / "example_components", "--scenario",
                     ROOT / "example_components/tests/demo.json")
        self.assertIn("Очки 42", output)

    def test_archive(self):
        C.init_component("Example", self.src, "wasm", "@dev", "wasm")
        original = self.build()
        self.assertEqual(original["metadata"], ["# meta developer: @dev"])
        self.assertEqual(original["version"], (1, 0, 0))
        self.assertFalse(any(f.startswith("src/") or f == "pypy.toml" for f in original["files"]))
        self.assertIn("math", original["components"]["components"])
        self.assertIn("Pypy ABI 1", cli("doctor", self.src, "--strict"))
        self.assertIn("add", cli("doctor", self.src))
        repo = B.build_repo(str(self.src), out_dir=str(self.src.parent / "release-example"))
        self.assertIsNone(repo["wrapper"])
        self.assertEqual(B.inspect_archive(str(repo["native"]))["commands"], ["sum"])
        with self.assertRaises(B.BuildError):
            self.build(fmt="wrapper")
        self.assertEqual(self.out.read_bytes(), original["zip_bytes"])
        raw = self.out.read_bytes()
        manifest = PL._parse_manifest(raw)
        self.assertEqual(PL._permission_report(raw, manifest)[1], {"wasm"})
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            files = {n: z.read(n) for n in z.namelist()}
        for name in ("main.py", "sdk.py", "extra.py", "_pypy_bin/math/wasm.wasm"):
            altered = B._make_zip({**files, name: b"print(0)"})
            with self.assertRaises(PL.ArchiveRejected):
                PL._permission_report(altered, PL._parse_manifest(altered))
        with mock.patch.object(PL.shutil, "which", return_value=None):
            with self.assertRaisesRegex(PL.ArchiveRejected, "Node"):
                PL._component_policy(manifest, {"status": "unsigned"})

    def test_validation(self):
        C.init_component("Validate", self.src, "wasm", "@dev", "wasm")
        cfg = self.src / "pypy.toml"
        initial = cfg.read_text()
        for bad in (initial.replace("main.wasm", "../../main.wasm"),
                    initial.replace("i32,i32->i32", "i64->i64"),
                    initial.replace("math.add", "x.add"),
                    initial.replace("32\n", "4096\n"),
                    initial.replace("permissions = []", 'permissions = ["system"]'),
                    initial + '\n[unknown]\nkey = 1\n'):
            cfg.write_text(bad)
            with self.assertRaises(B.BuildError):
                self.build()
        cfg.write_text(initial)
        (self.src / "src/main.wasm").write_bytes(b"not wasm")
        with self.assertRaisesRegex(B.BuildError, "wasm"):
            self.build()
        self.assertFalse(self.out.exists())

    def test_hybrid_and_lib(self):
        self.src.mkdir()
        (self.src / "main.py").write_text(SOURCE + "\nfrom . import sdk\nfrom .libraries import Bonus\n")
        (self.src / "pypy.toml").write_text(
            '[module]\nmode="hybrid"\n[components.score]\nsource="score.cpp"\n'
            'exports={add="i32,i32->i32", echo="bytes->bytes", as_text="text->text"}\n')
        (self.src / "score.cpp").write_text(C.C_START + '\nextern "C" int as_text(int n) {return n;}\n')
        code = TMP / "bonus.c"
        code.write_text("int twice(int x) {return 2*x;}")
        lib = self.src / "libraries/Bonus.pypylib"
        cli("lib", code, "--name", "Bonus", "--export", "twice=i32->i32", "-o", lib)
        info = self.build()
        self.assertNotIn("score.cpp", info["files"])
        self.assertNotIn("libraries/Bonus.pypylib", info["files"])
        mod, folder = load(info["zip_bytes"])
        async def run():
            subtotal = await mod.sdk.score.add(20, 1)
            self.assertEqual(await mod.Bonus.twice(subtotal), 42)
            self.assertEqual(await mod.sdk.native.score.echo(b"\x00\xff"), b"\x00\xff")
            self.assertEqual(await mod.sdk.components.score.as_text("🌍"), "🌍")
            with self.assertRaises(ValueError):
                await mod.sdk.score.add(2**32, 0)
            with self.assertRaises(RuntimeError):
                await mod.sdk.score.echo(b"x" * 70000)
            (folder / "_pypy_bin/score/wasm.wasm").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "изменён"):
                await mod.sdk.score.add(1, 1)
        asyncio.run(run())

    def test_limits(self):
        self.src.mkdir()
        source = self.src / "work.c"
        source.write_text("int spin(void){volatile int x = 1; while (x){} return 0;}\n"
                          "int grow(void){return __builtin_wasm_memory_grow(0, 64);}")
        exports = {"spin": "->i32", "grow": "->i32"}
        _, bins, _ = C.compile_component(self.src, {"source": "work.c", "exports": exports}, 32)
        request = dict(types=[], args=[], input=None, buffer=False)
        self.assertEqual(engine.wasm_worker(bins["wasm"], exports, dict(request, symbol="grow"), 2, 5000), "-1")
        with self.assertRaises(TimeoutError):
            engine.wasm_worker(bins["wasm"], exports, dict(request, symbol="spin"), 2, 400)
        fake_import = bytes.fromhex("0061736d01000000010401600000020a0103656e760266730000")
        with self.assertRaisesRegex(ValueError, "Импорт"):
            engine._wasm_abi(fake_import, {}, 2)

    def test_permissions(self):
        C.init_component("Events", self.src, "c", "@dev", "wasm")
        doc = self.src / "pypy.toml"
        with (self.src / "src/main.c").open("a") as f:
            f.write('\nint tick(void){return 1;}\n')
        doc.write_text(doc.read_text().replace("[components.math.exports]", '[components.math.exports]\ntick="->i32"').replace("permissions = []",
                       'permissions = ["storage","background","settings","secrets","assets"]') +
                       '\n[settings]\ncity="Moscow"\n[secrets]\nweather="Weather API"\n'
                       '[tasks.tick]\ncall="math.tick"\nseconds=20\n')
        (self.src / "assets/example.json").write_text("[42]")
        mod, folder = load(self.build()["zip_bytes"])
        async def run():
            owner = mod.Events()
            op = mod.runtime._operation
            self.assertEqual(await op(owner, mod.sdk, "setting", ["city"]), "Moscow")
            self.assertFalse(await op(owner, mod.sdk, "secret.ready", ["weather"]))
            self.assertEqual(await op(owner, mod.sdk, "asset.json", ["example"]), [42])
            self.assertEqual(await op(owner, mod.sdk, "storage.increment", ["games"]), 1)
            with self.assertRaises(PermissionError):
                await op(owner, mod.sdk, "call", ["math.add", 1, 2])
            with self.assertRaises(PermissionError):
                await op(owner, mod.sdk, "os.system", [])
            await owner.client_ready()
            self.assertEqual(len(mod.sdk.scheduler._tasks), 1)
            await owner.on_unload()
            self.assertFalse(mod.sdk.scheduler._tasks)
        with mock.patch.object(base.utils_stub, "_pypy_preview", True, create=True):
            asyncio.run(run())

    @unittest.skipUnless(shutil.which("llvm-nm") or shutil.which("nm"), "nm not installed")
    def test_native_exports(self):
        C.init_component("Functions", self.src, "c", "@dev", "native")
        path = self.src / "src/main.c"
        path.write_text(path.read_text().replace("int add(", "int missing("))
        with self.assertRaisesRegex(B.BuildError, "экспорты native"):
            self.build()

    def test_native_selection(self):
        C.init_component("NativeTest", self.src, "c", "@dev", "both")
        data = self.build()["zip_bytes"]
        manifest = PL._parse_manifest(data)
        self.assertIn("native_code", PL._permission_report(data, manifest)[1])
        host = engine.component_platform()
        self.assertIn(host, manifest["_components"]["components"]["math"]["hashes"])
        mod, _ = load(data)
        with mock.patch.object(mod.runtime, "_native", side_effect=AssertionError("unexpected native")):
            self.assertEqual(asyncio.run(mod.sdk.math.add(1, 1)), 2)
        mod.runtime._PKG.PYPY_NATIVE = True
        with mock.patch.object(base.utils_stub, "_pypy_preview", True, create=True):
            self.assertEqual(asyncio.run(mod.sdk.math.add(35, 7)), 42)
            self.assertEqual(asyncio.run(mod.sdk.math.echo("Мир")), "Мир")
        with mock.patch.dict(os.environ, {"PYPY_NATIVE": "1"}):
            manifest["_components"]["components"]["math"]["hashes"].pop("wasm")
            with self.assertRaisesRegex(PL.ArchiveRejected, "PYPY_NATIVE"):
                PL._component_policy(manifest, {"status": "unsigned"})
            PL._component_policy(manifest, {"status": "trusted"})

    def test_signed_native_install(self):
        C.init_component("TrustedScore", self.src, "c", "@dev", "native")
        key = TMP / "temporary.pypykey"
        identity = B.generate_keypair(out=str(key), owner="@dev")
        raw = self.build(sign_key=str(key))["zip_bytes"]
        state = PL._load_state()
        state["trusted_keys"][identity["key_id"]] = {"owner": "@dev", "public_key": identity["public_key"]}
        PL._save_state(state)
        loaded = {}
        async def record(shim, msg, save_fs):
            ns = {"__package__": "heroku.modules"}
            exec(shim, ns)
            loaded["sdk"] = sys.modules[ns["TrustedScore"].__module__].sdk
            return True
        core = types.SimpleNamespace(load_module=record)
        ldr = PL.PypyLoader()
        ldr.mods = {"LoaderMod": core}
        async def run():
            with mock.patch.dict(os.environ, {"PYPY_NATIVE": "0"}):
                self.assertFalse(await ldr._install_bytes(raw, base.Msg(), core))
                self.assertNotIn("sdk", loaded)
                self.assertFalse(ldr._pending_passports())
            with mock.patch.dict(os.environ, {"PYPY_NATIVE": "1"}):
                self.assertFalse(await ldr._install_bytes(raw, base.Msg(), core))
                code = next(iter(ldr._pending_passports()))
                await ldr.pypypass(base.Msg(args_raw="install " + code))
                self.assertEqual(await loaded["sdk"].math.add(20, 22), 42)
                changed = PL._load_state()
                changed["guard_mode"] = "all"
                PL._save_state(changed)
                with self.assertRaises(PermissionError):
                    await loaded["sdk"].math.add(20, 22)
                changed["guard_mode"] = "untrusted"
                changed["trusted_keys"].clear()
                PL._save_state(changed)
                with self.assertRaises(PermissionError):
                    await loaded["sdk"].math.add(20, 22)
        asyncio.run(run())

    def test_scaffold(self):
        cli("init", "Mixed", "--with-component", "wasm", "--with-component", "c", "-d", self.src)
        self.assertIn("42", cli("test", self.src, "--scenario", self.src / "tests/mix.json"))
        self.assertFalse((self.src / "_pypy_bin").exists())
        self.assertIn("WASM OK", cli("toolchains"))
        info = self.build(protect=True)
        mod, _ = load(info["zip_bytes"])
        self.assertEqual(asyncio.run(mod.sdk.step1.add(2, 4)), 6)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
