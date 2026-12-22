"""Offline release and account preference tests. No real Telegram or GitHub calls."""
import asyncio
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_limits as base
import pypy_updates as U

PL = base.PL
OLD, NEW = "0.10.0", "999.0.0"


def fixture(version, extra=None):
    files = {"pypy_build.py": f'TOOL_VERSION = "{version}"\n'.encode(),
             "pypy_sdk.py": b"pass", "pypy_preview.py": b"pass",
             "PypyLoader.py": (f'_BU_CURRENT = "{version}"\n__version__ = (999, 0, 0)\n'
                               'class PypyLoader(loader.Module): pass\n').encode(),
             "example/main.py": version.encode(), "README.md": version.encode()}
    files.update(extra or {})
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, blob in files.items():
            archive.writestr("pypy_builder/" + name, blob)
    raw = stream.getvalue()
    tag = "v" + version
    name = "pypy_builder_" + tag + ".zip"
    target = U._BU_SITE + "download/" + tag + "/" + name
    asset = dict(browser_download_url=target, digest="sha256:" + hashlib.sha256(raw).hexdigest(),
                 size=len(raw), name=name, state="uploaded")
    doc = dict(html_url=U._BU_SITE + "tag/" + tag, tag_name=tag, draft=False, prerelease=False,
               body="### Добавили\nКнопки\n### Исправили\n<b>ошибку</b>", assets=[asset])
    return files, raw, doc


class Updates(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base._reset_loaded()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "pypy_builder"
        self.current, self.future = fixture(OLD), fixture(NEW)
        for name, data in self.current[0].items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        self.script = self.root / "pypy_build.py"
        self.secret = self.root / "projects/MyApp/data.json"
        self.secret.parent.mkdir(parents=True)
        self.secret.write_bytes(b"personal")
        self.sent, self.saved, self.requests = [], [], []
        self.owner = 121
        self.client = SimpleNamespace(tg_id=self.owner, send_message=mock.AsyncMock(side_effect=self.saved_message))
        self.inline = SimpleNamespace(init_complete=True, generate_markup=lambda rows: rows,
                                      bot=SimpleNamespace(send_message=mock.AsyncMock(side_effect=self.send_message)))
        self.core = SimpleNamespace(_check_pass=mock.AsyncMock(return_value=False),
                                    load_module=mock.AsyncMock(return_value=True))
        self.loader = self.instance()
        for patch in (mock.patch.dict(os.environ, {"PYPY_CONFIG": str(self.root.parent / "config.json"),
                                                   "PYPY_BUILDER_PATH": str(self.script)}),
                      mock.patch.object(PL, "_bu_fetch", self.fetch), mock.patch.object(U, "_bu_fetch", self.fetch)):
            patch.start()
            self.addCleanup(patch.stop)

    def instance(self):
        mod = PL.PypyLoader()
        mod._client, mod.inline, mod.mods = self.client, self.inline, {"LoaderMod": self.core}
        return mod

    def send_message(self, user, text, **opts):
        self.assertEqual(user, self.owner)
        self.sent.append((text, opts.get("reply_markup")))

    def saved_message(self, user, text, **opts):
        self.assertEqual(user, "me")
        self.saved.append(text)

    def fetch(self, url, limit, host):
        self.requests.append(url)
        for _, raw, doc in (self.current, self.future):
            if url == U._BU_API + "tags/" + doc["tag_name"] or (url == U._BU_API + "latest" and doc is self.future[2]):
                self.assertEqual(host, "api.github.com")
                return json.dumps(doc).encode()
            if url == doc["assets"][0]["browser_download_url"]:
                self.assertEqual(host, "github.com")
                return raw
        self.fail(url)

    async def press(self, data, who=None):
        call = SimpleNamespace(data=data, sender_id=who or self.owner, answer=mock.AsyncMock(), edit=mock.AsyncMock())
        await self.loader.pypy_release_callback(call)
        return call

    def state(self):
        return U._bu_read(self.loader._release_path())

    async def test_one_prompt_off_and_owner(self):
        await asyncio.gather(self.loader._release_tick(), self.loader._release_tick())
        await self.instance()._release_tick()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.sent[0][1]), 3)
        await self.press(self.sent[0][1][1][0]["data"], who=self.owner + 1)
        self.assertNotIn("mode", self.state())
        await self.press(self.sent[0][1][2][0]["data"])
        await self.press(self.sent[0][1][1][0]["data"])
        await self.instance()._release_tick()
        self.assertEqual(self.state()["mode"], "off")
        self.assertEqual(self.requests, [])
        self.assertTrue(U._bu_read(U._bu_cli_config(self.root))["managed"])

    async def test_ask_skip_repeat_changed_release(self):
        await self.loader._release_tick()
        await self.press(self.sent[0][1][0][0]["data"])
        await self.loader._release_tick()
        self.assertIn("Исправили", self.sent[-1][0])
        self.assertIn("&lt;b&gt;", self.sent[-1][0])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.script.read_bytes(), self.current[0]["pypy_build.py"])
        await self.instance()._release_tick()
        self.assertEqual(len(self.sent), 2)
        actions = self.sent[-1][1][0]
        await self.press(actions[1]["data"])
        self.assertEqual(self.state()["skip"], NEW)
        await self.press(actions[0]["data"])
        state = self.state()
        state["checked"] = 0
        U._bu_save(self.loader._release_path(), state)
        await self.loader._release_tick()
        self.assertEqual(len(self.sent), 2)
        await self.loader._release_action("check", None)
        self.future = fixture(NEW, {"extra": b"different contents"})
        with self.assertRaisesRegex(ValueError, "изменились"):
            await self.loader._release_action("install", None, version=NEW)
        self.core.load_module.assert_not_awaited()

    async def test_auto_saved_messages_newer_and_backup(self):
        self.inline.init_complete = False
        await self.loader._release_tick()
        self.assertIn("pypyupdates auto", self.saved[0])
        await self.loader._release_action("auto", None)
        (self.root / "example/main.py").write_bytes(b"modified")
        await self.loader._release_tick()
        self.assertEqual(self.script.read_bytes(), self.future[0]["pypy_build.py"])
        self.assertEqual(self.secret.read_bytes(), b"personal")
        self.assertEqual((self.root / "example/main.py").read_bytes(), b"modified")
        self.assertIn("установлено", self.saved[-1])
        self.assertIn("Добавили", self.saved[-1])
        self.assertEqual((Path(self.state()["backup"]) / "pypy_build.py").read_bytes(), self.current[0]["pypy_build.py"])
        self.core._check_pass.assert_awaited_once()
        self.core.load_module.assert_awaited_once()
        self.assertEqual(self.core.load_module.await_args.kwargs, {"save_fs": True})
        await self.instance()._release_tick()
        self.assertEqual(len(self.saved), 2)

    async def test_failed_delivery_only_retries_receipt(self):
        await self.loader._release_action("auto", None)
        with mock.patch.object(self.loader, "_release_message", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.loader._release_tick()
        self.assertIn("receipt", self.state())
        await self.instance()._release_tick()
        self.assertNotIn("receipt", self.state())
        self.assertIn("установлено", self.sent[-1][0])
        self.core.load_module.assert_awaited_once()

    async def test_manual_install_without_builder(self):
        self.script.unlink()
        await self.loader._release_action("ask", None)
        await self.loader._release_tick()
        await self.press(self.sent[-1][1][0][0]["data"])
        self.assertEqual(self.state()["installed"], NEW)
        self.core.load_module.assert_awaited_once()
        self.assertFalse(self.script.exists())

    async def test_older_builder_only(self):
        self.future = fixture(PL._BU_CURRENT)
        await self.loader._release_action("auto", None)
        await self.loader._release_tick()
        self.assertEqual(self.state()["installed"], PL._BU_CURRENT)
        self.assertEqual(U._bu_script_version(self.script.read_bytes()), PL._BU_CURRENT)
        self.core.load_module.assert_not_awaited()

    async def test_permissions_and_rollback(self):
        await self.loader._release_action("auto", None)
        for blocked in (True, False):
            self.core._check_pass.return_value = blocked
            self.core.load_module.return_value = False
            with self.assertRaises(ValueError):
                await self.loader._release_tick()
            self.assertEqual(self.script.read_bytes(), self.current[0]["pypy_build.py"])
            self.assertEqual((self.root / "README.md").read_bytes(), OLD.encode())
        self.core.load_module.assert_awaited_once()

    async def test_modified_files_stop_install(self):
        await self.loader._release_action("auto", None)
        self.script.write_bytes(self.script.read_bytes() + b"# local changes")
        with self.assertRaisesRegex(ValueError, "правки"):
            await self.loader._release_tick()
        self.assertTrue(self.script.read_bytes().endswith(b"local changes"))
        self.core.load_module.assert_not_awaited()

    async def test_reject_bad_zip_and_release(self):
        for attr, bad in (("draft", True), ("prerelease", True), ("tag_name", "v2-beta"), ("html_url", "https://example.org")):
            with mock.patch.dict(self.future[2], {attr: bad}), self.assertRaises(ValueError):
                U._bu_release()
        with self.assertRaises(ValueError):
            U._bu_validate_url("https://example.org", "github.com")
        with mock.patch.dict(self.future[2]["assets"][0], {"digest": "sha256:" + "a"*64}):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                U._bu_files(U._bu_release())
        self.future = fixture(NEW, {"../extra": b"no"})
        with self.assertRaisesRegex(ValueError, "путь"):
            U._bu_files(U._bu_release())
        self.assertFalse((self.root.parent / "extra").exists())
        self.assertTrue(U._bu_newer("0.10.0", "0.9.9"))
        self.assertFalse(U._bu_newer("0.10.0", "0.10.1"))

    async def test_cli_once_and_manual(self):
        with mock.patch("builtins.input", side_effect=["1", "н"]) as prompt:
            U.cli_updates(self.root, OLD)
            U.cli_updates(self.root, OLD)
            self.assertEqual(prompt.call_count, 2)
        self.assertEqual(U._bu_script_version(self.script.read_bytes()), OLD)
        U.cli_updates(self.root, OLD, ["check"])
        U.cli_updates(self.root, OLD, ["install", NEW])
        self.assertEqual(U._bu_script_version(self.script.read_bytes()), NEW)
        self.assertEqual(self.secret.read_bytes(), b"personal")

    async def test_interrupted_write(self):
        changes, _ = U._bu_plan(self.root, OLD, U._bu_release(), self.future[0])
        patch = U._BuilderPatch(self.root, changes)
        write = U._bu_write
        def fail(path, *args):
            if path == self.script:
                raise OSError("no space")
            return write(path, *args)
        with mock.patch.object(U, "_bu_write", fail), self.assertRaises(OSError):
            patch.apply()
        self.assertEqual((self.root / "README.md").read_bytes(), OLD.encode())


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(base.TMP, ignore_errors=True)
