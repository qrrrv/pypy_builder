#!/usr/bin/env python3
"""Проверка .pypy-обёртки (wrapper) через настоящий загрузчик Heroku 2.2.0.

Нативный .pypy проверяется в tests/test_pypy_loader.py.

Запускать Python'ом из Termux (там установлены зависимости Heroku):
  cd ~/pypy_builder
  PYTHONDONTWRITEBYTECODE=1 /data/data/com.termux/files/usr/bin/python3 tests/test_load.py dist/PypyDemo.wrapper.pypy

Переменные окружения:
  HEROKU_DIR          путь к установленному Heroku (по умолчанию ~/Heroku в Termux)
  EXPECTED_CLASS      ожидаемое имя класса
  EXPECTED_COMMANDS   команды через запятую (пусто — не проверять)
  EXPECTED_ASSET      путь ассета внутри пакета (например, assets/demo.png)
"""

import asyncio
import importlib
import importlib.machinery
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

HEROKU_DIR = Path(
    os.environ.get("HEROKU_DIR", "/data/data/com.termux/files/home/Heroku")
)
BUNDLE = Path(sys.argv[1] if len(sys.argv) > 1 else "dist/PypyDemo.wrapper.pypy").resolve()
EXPECTED_CLASS = os.environ.get("EXPECTED_CLASS", "PypyDemo")
EXPECTED_COMMANDS = [
    c.strip()
    for c in os.environ.get("EXPECTED_COMMANDS", "pypydemo,pypyextra").split(",")
    if c.strip()
]
EXPECTED_ASSET = os.environ.get("EXPECTED_ASSET", "assets/demo.png")


class FakeDB(dict):
    def get(self, owner, key, default=None):
        return super().get(owner, {}).get(key, default)

    def set(self, owner, key, value):
        self.setdefault(owner, {})[key] = value
        return True


class FakeClient:
    tg_id = 123456
    dispatcher = types.SimpleNamespace(raw_handlers=[])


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


async def amain():
    old_cwd = os.getcwd()
    os.chdir(HEROKU_DIR)  # Heroku's utils.get_base_dir() uses cwd
    sys.path.insert(0, str(HEROKU_DIR))
    sys.argv = ["heroku"]
    importlib.import_module("heroku.main")
    loader = importlib.import_module("heroku.loader")
    print("heroku package:", sys.modules["heroku"].__file__)
    print("loader loaded_modules:", loader.LOADED_MODULES_DIR)

    tmp = tempfile.mkdtemp(prefix="pypy_test_")
    loaded_dir = Path(tmp) / "loaded_modules"
    loaded_dir.mkdir()
    old_loaded = loader.LOADED_MODULES_DIR
    old_path = loader.LOADED_MODULES_PATH
    loader.LOADED_MODULES_DIR = str(loaded_dir)
    loader.LOADED_MODULES_PATH = loaded_dir
    try:
        db = FakeDB()
        client = FakeClient()
        mods = make_modules(loader, db, client)

        text = BUNDLE.read_text(encoding="utf-8")
        module_name = "heroku.modules.__extmod_pypy_test"
        spec = importlib.machinery.ModuleSpec(
            module_name,
            loader.StringLoader(text, "<external pypy test>"),
            origin="<external pypy test>",
        )
        instance = await mods.register_module(spec, module_name, "<string>", save_fs=True)
        print("registered class:", instance.__class__.__name__)
        print("class module:", instance.__class__.__module__)
        print("name:", getattr(instance, "name", None))
        print("origin:", instance.__origin__)
        if EXPECTED_CLASS:
            assert instance.__class__.__name__ == EXPECTED_CLASS, instance.__class__.__name__

        commands = loader.get_commands(instance)
        print("commands:", sorted(commands))
        for command in EXPECTED_COMMANDS:
            assert command in commands, (command, commands)

        mods.register_commands(instance)
        print("registered command names:", sorted(mods.commands))
        for command in EXPECTED_COMMANDS:
            assert command in mods.commands, (command, mods.commands)

        saved = loaded_dir / f"{instance.__class__.__name__}_{client.tg_id}.py"
        print("saved entry exists:", saved.exists(), saved)
        assert saved.exists()
        assert saved.read_text(encoding="utf-8") == text

        pkg_root = loaded_dir / "_pypy"
        pkgs = [p for p in pkg_root.iterdir() if p.is_dir()]
        print("extracted package dirs:", [p.name for p in pkgs])
        assert pkgs
        pkg = pkgs[0]
        if EXPECTED_ASSET:
            asset = pkg / EXPECTED_ASSET
            print("asset exists:", asset.exists(), asset)
            assert asset.is_file() and asset.stat().st_size > 0
            main_pkg = importlib.import_module(f"heroku.{pkg.name}.main")
            print("main.py __file__:", main_pkg.__file__)
            assert (Path(main_pkg.__file__).parent / EXPECTED_ASSET).is_file()

        # Simulate startup reload from the file saved into loaded_modules.
        restart_mods = make_modules(loader, db, client)
        reloaded = await restart_mods._register_modules([str(saved)], origin="<file>")
        print("reloaded from file:", [m.__class__.__name__ for m in reloaded])
        assert reloaded and reloaded[0].__class__.__name__ == instance.__class__.__name__
        print("reloaded commands:", sorted(loader.get_commands(reloaded[0])))
        for command in EXPECTED_COMMANDS:
            assert command in loader.get_commands(reloaded[0])

        # Re-registration of the same class (like a repeated .lm) must replace the module.
        mods2 = make_modules(loader, db, client)
        first = await mods2.register_module(
            importlib.machinery.ModuleSpec(
                "heroku.modules.__extmod_pypy_test2",
                loader.StringLoader(text, "<external pypy test 2>"),
                origin="<external pypy test 2>",
            ),
            "heroku.modules.__extmod_pypy_test2",
            "<string>",
            save_fs=False,
        )
        second = await mods2.register_module(
            importlib.machinery.ModuleSpec(
                "heroku.modules.__extmod_pypy_test3",
                loader.StringLoader(text, "<external pypy test 3>"),
                origin="<external pypy test 3>",
            ),
            "heroku.modules.__extmod_pypy_test3",
            "<string>",
            save_fs=False,
        )
        print("reinstall modules list:", [m.__class__.__name__ for m in mods2.modules])
        assert first is not second
        assert len(mods2.modules) == 1
        assert mods2.modules[0] is second
    finally:
        loader.LOADED_MODULES_DIR = old_loaded
        loader.LOADED_MODULES_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)
        os.chdir(old_cwd)
    print("OK")


if __name__ == "__main__":
    asyncio.run(amain())
