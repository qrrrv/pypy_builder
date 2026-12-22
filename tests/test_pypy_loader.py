#!/usr/bin/env python3
"""Тесты PypyLoader: перехват .lm, нативный .pypy и fallback на .py/wrapper.

Запускать Python'ом Termux:
  PYTHONDONTWRITEBYTECODE=1 HEROKU_NO_GIT=1 /data/data/com.termux/files/usr/bin/python3 tests/test_pypy_loader.py
"""

import asyncio
import importlib
import importlib.machinery
import io
import os
import shutil
import sys
import tempfile
import types
import zipfile
from unittest import mock
from pathlib import Path

HEROKU_DIR = Path(
    os.environ.get("HEROKU_DIR", "/data/data/com.termux/files/home/Heroku")
)
HERE = Path(__file__).resolve().parent
BUILDER_DIR = HERE.parent
NATIVE_BUNDLE = BUILDER_DIR / "dist" / "PypyDemo.pypy"
WRAPPER_BUNDLE = BUILDER_DIR / "dist" / "PypyDemo.wrapper.pypy"
LOADER_SRC = (BUILDER_DIR / "PypyLoader.py").read_text(encoding="utf-8")


class FakeDB(dict):
    def get(self, owner, key, default=None):
        return super().get(owner, {}).get(key, default)

    def set(self, owner, key, value):
        self.setdefault(owner, {})[key] = value
        return True


class FakeClient:
    tg_id = 123456
    dispatcher = types.SimpleNamespace(raw_handlers=[])


class FakeFile:
    name = "PypyDemo.pypy"


class FakeMessage:
    def __init__(self, data: bytes):
        self.data = data
        self.file = FakeFile()
        self.media = object()

    async def download_media(self, file=bytes):
        return self.data

    async def get_reply_message(self):
        return None


def make_modules(loader, db, client):
    mods = object.__new__(loader.Modules)
    mods._initial_registration = True
    mods.commands = {}
    mods._command_handlers = {}
    mods.inline_handlers = {}
    mods.callback_handlers = {}
    mods.aliases = {}
    mods.modules = []
    mods.libraries = []
    mods.watchers = []
    mods._log_handlers = []
    mods._core_commands = []
    mods._approve = []
    mods.allclients = []
    mods.client = client
    mods._db = db
    mods.db = db
    mods.translator = None
    mods.secure_boot = False
    mods._ready_sent = False
    mods.inline = None
    return mods


async def register_source(loader, mods, source, module_name, origin="<string>", save_fs=True):
    spec = importlib.machinery.ModuleSpec(
        module_name,
        loader.StringLoader(source, f"<test {module_name}>"),
        origin=f"<test {module_name}>",
    )
    return await mods.register_module(spec, module_name, origin, save_fs=save_fs)


async def amain():
    old_cwd = os.getcwd()
    os.chdir(HEROKU_DIR)
    sys.path.insert(0, str(HEROKU_DIR))
    sys.argv = ["heroku"]
    importlib.import_module("heroku.main")
    loader = importlib.import_module("heroku.loader")
    utils = importlib.import_module("heroku.utils")

    tmp = tempfile.mkdtemp(prefix="pypy_loader_test_")
    loaded_dir = Path(tmp) / "loaded_modules"
    loaded_dir.mkdir()
    old_loaded = loader.LOADED_MODULES_DIR
    old_path = loader.LOADED_MODULES_PATH
    loader.LOADED_MODULES_DIR = str(loaded_dir)
    loader.LOADED_MODULES_PATH = loaded_dir

    orig_answer = utils.answer
    answers = []
    menus = []

    async def fake_answer(message, text, *args, **kwargs):
        answers.append(str(text))
        if kwargs.get("reply_markup"):
            menus.append(kwargs["reply_markup"])
        return message

    utils.answer = fake_answer

    try:
        db = FakeDB()
        client = FakeClient()

        # 1. Имитируем ядро: команда loadmod с алиасом lm.
        mods = make_modules(loader, db, client)
        core_src = '''from .. import loader

@loader.tds
class FakeCore(loader.Module):
    """Fake core loader"""
    strings = {"name": "FakeCore"}

    @loader.command(alias="lm")
    async def loadmod(self, message):
        """Fake core loadmod"""
'''
        core = await register_source(
            loader, mods, core_src, "heroku.modules.FakeCore", origin="<core fake>", save_fs=False
        )
        mods.register_commands(core)
        assert "loadmod" in mods.commands, mods.commands
        assert "lm" not in mods.commands

        # 2. Регистрируем PypyLoader как обычный внешний модуль.
        pypy_inst = await register_source(
            loader, mods, LOADER_SRC, "heroku.modules.PypyLoader_test", origin="<test>", save_fs=True
        )
        mods.register_commands(pypy_inst)
        print("registered commands:", sorted(mods.commands))
        for cmd in (
            "lm", "dlm", "pypydlm", "pypypanel", "pypyhub", "pypywm", "pypyguard", "pypytop", "pypyadvisory", "pypyweb", "pypyupdate", "pypyrollback", "pypytrust",
            "pypyinfo", "pypycat", "pypygrep", "pypypin", "pypyunpin",
            "pypyrm", "pypylog", "pypynotify", "pypyskill", "pypyupdates", "pypybuild", "pypydoctor", "pypyclean", "pypystatus",
        ):
            assert cmd in mods.commands, (cmd, sorted(mods.commands))
        assert pypy_inst.__class__.__name__ == "PypyLoader"
        await pypy_inst.pypyskill(FakeMessage(b""))
        assert all(f"/pypy-builder.{ext}" in answers[-1] for ext in ("zip", "skill", "md"))
        answers.clear()

        # 3. Прямая команда .lm должна перекрывать алиас ядра.
        txt, handlers = mods.dispatch_candidates("lm")
        print("dispatch lm:", txt, [h.__self__.__class__.__name__ for h in handlers])
        assert handlers and handlers[-1].__self__ is pypy_inst, handlers
        txt, handlers = mods.dispatch_candidates("loadmod")
        print("dispatch loadmod:", txt, [h.__self__.__class__.__name__ for h in handlers])
        assert handlers and handlers[-1].__self__ is core, handlers

        # Вспомогательный фейковый LoaderMod для проверки обработчика .lm.
        fake_loader = types.SimpleNamespace(name="LoaderMod")
        fake_loader.strings = {
            "provide_module": "provide",
            "loading_module_via_file": "loading",
            "bad_unicode": "bad_unicode",
        }
        fake_loader.loaded = []

        async def fake_check_pass(message):
            return False

        async def fake_load_module(doc, message, save_fs=True):
            fake_loader.loaded.append((doc, message, save_fs))
            return True

        fake_loader._check_pass = fake_check_pass
        fake_loader.load_module = fake_load_module
        mods.modules.append(fake_loader)

        # 4. Нативный .pypy через .lm.
        native_raw = NATIVE_BUNDLE.read_bytes()
        message = FakeMessage(native_raw)
        await pypy_inst.lm(message)
        print("answers after native lm:", answers)
        assert any("loading" in a for a in answers), answers
        assert len(fake_loader.loaded) == 1, fake_loader.loaded
        shim, msg_arg, save_fs = fake_loader.loaded[0]
        assert msg_arg is message
        assert save_fs is True
        print("generated shim head:\n", "\n".join(shim.splitlines()[:12]))
        assert "# meta developer: @JavaScript_XD" in shim
        assert "PypyDemo = getattr(_pypy_module, _PYPY_CLASS)" in shim
        compile(shim, "<generated shim>", "exec")

        pkg_root = loaded_dir / "_pypy"
        pkgs = [p for p in pkg_root.iterdir() if p.is_dir()]
        print("extracted native packages:", [p.name for p in pkgs])
        assert len(pkgs) == 1
        pkg = pkgs[0]
        assert (pkg / "main.py").is_file()
        assert (pkg / "assets" / "demo.png").is_file()
        assert (pkg / "_pypy_manifest.json").exists() is False
        assert (pkg / ".pypy_payload").is_file()

        # 5. Сгенерированный shim грузится обычным загрузчиком (как после рестарта)
        check_mods = make_modules(loader, db, client)
        native_inst = await register_source(
            loader,
            check_mods,
            shim,
            "heroku.modules.PypyDemo_native_test",
            origin="<string>",
            save_fs=True,
        )
        print("native class:", native_inst.__class__.__name__, native_inst.__class__.__module__)
        assert native_inst.__class__.__name__ == "PypyDemo"
        assert native_inst.__class__.__module__.startswith("heroku._pypy_")
        check_mods.register_commands(native_inst)
        print("native commands:", sorted(check_mods.commands))
        assert "pypydemo" in check_mods.commands
        assert "pypyextra" in check_mods.commands
        saved_native = loaded_dir / f"PypyDemo_{client.tg_id}.py"
        print("native shim saved:", saved_native.exists())
        assert saved_native.exists()
        assert saved_native.read_text(encoding="utf-8") == shim

        # 6. Fallback: старая .pypy-обёртка (self-extracting Python) через .lm.
        wrapper_text = WRAPPER_BUNDLE.read_text(encoding="utf-8")
        message = FakeMessage(wrapper_text.encode("utf-8"))
        before = len(fake_loader.loaded)
        await pypy_inst.lm(message)
        assert len(fake_loader.loaded) == before + 1
        doc, msg_arg, save_fs = fake_loader.loaded[-1]
        assert doc == wrapper_text
        assert msg_arg is message
        print("wrapper fallback OK")

        # 7. Ошибочный zip не должен регистрироваться.
        bad_zip = io.BytesIO()
        with zipfile.ZipFile(bad_zip, "w") as archive:
            archive.writestr("hello.txt", "not a pypy archive")
        bad_message = FakeMessage(bad_zip.getvalue())
        answers.clear()
        before = len(fake_loader.loaded)
        await pypy_inst.lm(bad_message)
        print("bad zip answers:", answers)
        assert len(fake_loader.loaded) == before
        assert any("не .pypy-архив" in a for a in answers), answers

        # 8. Команда статуса.
        answers.clear()
        await pypy_inst.pypystatus(message)
        print("status answer:", answers)
        assert any("PypyLoader активен" in a for a in answers), answers
        assert any("PypyDemo" in a for a in answers), answers

        # 9. Команда .pypyinfo + постоянная папка _pypy_data.
        answers.clear()
        info_msg = FakeMessage(native_raw)
        info_msg.raw_text = ".pypyinfo"
        info_msg.text = info_msg.message = ".pypyinfo"
        await pypy_inst.pypyinfo(info_msg)
        assert any("Инспекция .pypy" in a and "PypyDemo" in a for a in answers), answers
        assert any("pypydemo" in a and "pypyextra" in a for a in answers), answers
        assert (loaded_dir / "_pypy_data" / "PypyDemo").is_dir()
        assert hasattr(native_inst, "pypy_data_dir")

        # 10. Новый SDK с настоящей регистрацией Heroku. Кнопки вызываем локально.
        pulse = BUILDER_DIR / "dist" / "Pulse.pypy"
        msg = FakeMessage(pulse.read_bytes())
        msg.message = ".pulsecount"
        await pypy_inst.lm(msg)
        pulse_inst = await register_source(
            loader, check_mods, fake_loader.loaded[-1][0], "heroku.modules.Pulse_test"
        )
        check_mods.register_commands(pulse_inst)
        await check_mods.commands["pulsecount"](msg)
        assert "Значение 0" in answers[-1]
        for row, col, expected in [(0, 1, "Значение 1"), (1, 0, "1/3"), (0, 0, "DATA_DIR")]:
            button = menus[-1][row][col]
            await button["callback"](msg, *button["args"])
            assert expected in answers[-1], answers[-1]
        print("Pulse SDK + вызовы кнопок OK")

        # 11. Standalone C/C++ guest. No Python from the module author.
        guest = FakeMessage((BUILDER_DIR / "dist/Arena.pypy").read_bytes())
        guest.message = guest.raw_text = guest.text = ".lm"
        before = len(fake_loader.loaded)
        await pypy_inst.lm(guest)
        assert len(fake_loader.loaded) == before and "WASM" in answers[-1], answers[-1]
        key = next(iter(pypy_inst._pending_passports()))
        guest.message = guest.raw_text = guest.text = ".pypypass install " + key
        await pypy_inst.pypypass(guest)
        assert len(fake_loader.loaded) == before + 1, answers[-1]
        arena = await register_source(loader, check_mods, fake_loader.loaded[-1][0], "heroku.modules.Arena_test")
        check_mods.register_commands(arena)
        await arena.client_ready(client, db)
        guest.message = guest.raw_text = guest.text = ".arena"
        await check_mods.commands["arena"](guest)
        assert "Арена" in answers[-1], answers[-1]
        btn = menus[-1][0][0]
        await btn["callback"](guest, *btn["args"])
        assert "Очки 1" in answers[-1], answers[-1]
        guest.message = guest.raw_text = guest.text = ".arenasum 40 2"
        await check_mods.commands["arenasum"](guest)
        assert answers[-1] == "42", answers[-1]
        await arena.on_unload()
        print("Arena C + C++ WASM, SQLite and button OK")
        # 12. One prompt in Saved Messages, persistent policy, and a hot reload.
        sent = []
        async def send_private(peer, text, **kwargs):
            assert peer == "me"
            sent.append(text)
        client.send_message = send_private
        env = mock.patch.dict(os.environ, {"PYPY_CONFIG": str(Path(tmp) / "config.json"),
                                            "PYPY_BUILDER_PATH": str(Path(tmp) / "no-builder.py")})
        env.start()
        await pypy_inst.client_ready(client, db)
        await pypy_inst._release_tick()
        assert len(sent) == 1 and "Спрашивать" in sent[0], sent
        msg.sender_id = client.tg_id
        msg.message = msg.raw_text = msg.text = ".pypyupdates off"
        await pypy_inst.pypyupdates(msg)
        assert "Отключить" in answers[-1], answers[-1]
        await pypy_inst.on_unload()
        assert pypy_inst._updates_task.done()
        reloaded = await register_source(loader, mods, LOADER_SRC, "heroku.modules.PypyLoader_v181")
        await reloaded.client_ready(client, db)
        await reloaded._release_tick()
        assert len(sent) == 1
        active = []
        async def reload_module(source, message, save_fs):
            assert message is None and save_fs
            new = await register_source(loader, mods, source, "heroku.modules.PypyLoader_v182", origin="<string>")
            mods.register_commands(new)
            await new.client_ready(client, db)
            active.append(new)
            return True

        fake_loader.load_module = reload_module
        module = sys.modules[type(reloaded).__module__]
        next_builder = str(int(module._BU_CURRENT.split(".")[0]) + 1) + ".0.0"
        next_loader = (module.__version__[0] + 1, 0, 0)
        upcoming = LOADER_SRC.replace(f'_BU_CURRENT = "{module._BU_CURRENT}"', f'_BU_CURRENT = "{next_builder}"').replace(
            f'__version__ = {module.__version__}', f'__version__ = {next_loader}')
        version = dict(sha="a" * 64, notes="Fix", version=next_builder)
        with mock.patch.object(module, "_bu_release", return_value=version), mock.patch.object(
                module, "_bu_files", return_value={"PypyLoader.py": upcoming.encode()}):
            await reloaded._release_action("auto", None)
            await reloaded._release_tick()
        assert len(active) == 1 and active[0].__version__ == next_loader
        assert "установлено" in sent[-1] and "Fix" in sent[-1]
        assert reloaded._updates_task.done()
        assert (loaded_dir / f"PypyLoader_{client.tg_id}.py").read_text() == upcoming
        await active[0]._release_tick()
        assert len(sent) == 2, sent
        await active[0].on_unload()
        env.stop()
        print("PypyBuilder update preference + live loader replacement OK")
        print("OK")
    finally:
        utils.answer = orig_answer
        loader.LOADED_MODULES_DIR = old_loaded
        loader.LOADED_MODULES_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)
        os.chdir(old_cwd)


if __name__ == "__main__":
    asyncio.run(amain())
