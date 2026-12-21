"""Тесты PypyBuilder 0.9.0. Для запуска Heroku и Telegram не нужны."""
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import test_limits as base

B = base.pypy_build
PL = base.PL
ROOT = base.BUILDER_DIR
TMP = base.TMP
DEMO = ROOT / "example_sdk"


def cli(*args, stdin="", ok=True):
    proc = subprocess.run(
        [sys.executable, "-B", str(ROOT / "pypy_build.py"), *map(str, args)],
        input=stdin, text=True, capture_output=True, timeout=60, cwd=TMP,
    )
    assert proc.returncode == (0 if ok else 1), (proc.stdout, proc.stderr)
    return proc.stdout + proc.stderr


def test_checks():
    src = B.init_project("MyPulse", directory=str(TMP / "My Module"), create_sdk=True)
    assert "update_url" not in (src / "main.py").read_text()
    out = TMP / "pulse.pypy"
    result = B.build(str(src), out=str(out))
    assert "sdk.py" in result["files"] and "tests/demo.json" not in result["files"]
    assert not (src / "sdk.py").exists() and result["update_url"] is None
    original = out.read_bytes()
    extra = src / "extra.py"
    clean = extra.read_text()
    extra.write_text(clean + "\ndef broken(\n")
    for fmt in ("native", "wrapper"):
        try:
            B.build(str(src), out=str(out), fmt=fmt)
        except B.BuildError as exc:
            assert "extra.py:" in str(exc)
        else:
            raise AssertionError("Сборка с испорченным миксином прошла")
        assert out.read_bytes() == original
    extra.write_text(clean)
    assert "папку" in cli("doctor", src / "main.py", ok=False)
    extra.write_text(clean + '\nraise RuntimeError("doctor импортировал проект")\n'
                     'def f(): return sdk.asset("missing.png")\n')
    assert "assets/missing.png" in cli("doctor", src, "--strict", ok=False)
    extra.write_text(clean)
    (src / "sdk.py").write_text("CUSTOM = 1\n")
    B.build(str(src), out=str(out))
    with base.zipfile.ZipFile(out) as archive:
        assert archive.read("sdk.py") == b"CUSTOM = 1\n"
    (src / "sdk.py").unlink()
    assert "sdk.py" in cli("doctor", src, "--strict")
    print("OK  диагностика, сохранение последней сборки, подключение SDK")


async def test_loader():
    base._reset_loaded()
    instance = PL.PypyLoader()
    refused = mock.AsyncMock(return_value=False)
    core = types.SimpleNamespace(load_module=refused, _check_pass=mock.AsyncMock(return_value=False))
    instance.mods = {"LoaderMod": core}
    raw = (ROOT / "dist/Pulse.pypy").read_bytes()
    msg = base.Msg(args_raw="Pulse")
    for data in (raw, b"class Example: pass"):
        assert not await instance._install_bytes(data, msg, core)
        assert not (await instance._panel_install_raw(data, core))[0]
    assert not PL._load_state()["modules"]
    core.load_module.return_value = True
    assert await instance._install_bytes(raw, msg, core)
    src = TMP / "v2"
    shutil.copytree(DEMO, src)
    main = src / "main.py"
    main.write_text(main.read_text().replace("(1, 0, 0)", "(2, 0, 0)"))
    newer = B.build(str(src), out=str(TMP / "new.pypy"))["zip_bytes"]
    assert await instance._install_bytes(newer, msg, core)
    before = PL._load_state()["modules"]["Pulse"]
    core.load_module.return_value = False
    await instance.pypyrollback(msg)
    assert "отклонил" in base.ANSWERS[-1]
    assert PL._load_state()["modules"]["Pulse"] == before
    src = TMP / "My Module"
    for path in (str(src), f'"{src}"'):
        assert PL._build_args(path + " --install") == (src, {"--install"})
    base.RESPONDED_FILES.clear()
    await instance.pypybuild(base.Msg(args_raw=f'"{src}"'))
    assert base.RESPONDED_FILES[-1][1] == "My Module.pypy"
    await instance.pypydoctor(base.Msg(args_raw=str(src)))
    assert "MyPulse" in base.ANSWERS[-1] and "sdk.py" in base.ANSWERS[-1]
    old = TMP / "old.py"
    old.write_text('TOOL_VERSION = "0.2.0"\nraise AssertionError()')
    with mock.patch.dict(os.environ, {"PYPY_BUILDER_PATH": str(old)}):
        await instance.pypybuild(base.Msg(args_raw=str(src)))
        assert "0.2.0" in base.ANSWERS[-1] and "0.9.0" in base.ANSWERS[-1]
    print("OK  отказ установки и отката, пути, .pypydoctor, старый билдер")


async def test_sdk():
    base._reset_loaded()
    for protect in (False, True):
        raw = B.build(str(DEMO), out=str(TMP / "sdk.pypy"), protect=protect)["zip_bytes"]
        manifest = PL._parse_manifest(raw)
        digest = hashlib.sha256(raw).hexdigest()
        pkg = PL._package_name(manifest["class"], digest)
        directory = PL._extract_native(raw, manifest, pkg, digest)
        ns = {"__package__": "heroku.modules"}
        exec(compile(PL._render_shim(manifest, pkg), "<shim>", "exec"), ns)
        sdk = sys.modules[f"heroku.{pkg}.sdk"]
        assert sdk.storage.get("count", 0) == int(protect)
        assert sdk.storage.increment("count") == int(protect) + 1
        sdk.storage.set("list", ["мир"])
        assert sdk.storage.get("list") == ["мир"] and sdk.storage.delete("list")
        test_file = directory / "assets" / "hello.txt"
        test_file.parent.mkdir(exist_ok=True)
        test_file.write_text("demo")
        assert sdk.asset("hello.txt") == test_file
        for bad in ("../main.py", str(test_file)):
            try:
                sdk.asset(bad)
            except ValueError:
                pass
            else:
                raise AssertionError(bad)
        sdk.cache.set("a", 9, ttl=20)
        assert sdk.cache.get("a") == 9
        with mock.patch.object(sdk.time, "monotonic", return_value=10**14):
            assert sdk.cache.get("a") is None
        msg = base.Msg()
        await sdk.success(msg, "<a>")
        assert "&lt;a&gt;" in base.ANSWERS[-1]
        await sdk.progress(msg, 300)
        assert "100%" in base.ANSWERS[-1]
        assert sdk.t({"en": {"key": "Hi {name}"}}, "key", name="Dev") == "Hi Dev"
        tick = asyncio.Event()
        async def callback():
            tick.set()
        task = sdk.scheduler.every(.01, callback)
        await asyncio.wait_for(tick.wait(), timeout=3)
        await sdk.scheduler.close()
        assert task.cancelled()
    print("OK  SDK, постоянные данные, кэш, локализация, фоновые задачи и ассеты")


def test_preview():
    assert "5/5" in cli("test", DEMO, "--scenario", DEMO / "tests/demo.json")
    text = cli("test", ROOT / "example", ".pypydemo <Мир>", ".pypyextra")
    assert "&lt;Мир&gt;" in text and "demo.png" in text
    cli("test", DEMO, stdin=".pulsecount\n:tap +1\n:save repeat.json\n:quit\n")
    record = TMP / "repeat.json"
    assert "Значение 1" in cli("test", DEMO, "--scenario", record)
    steps = json.loads(record.read_text())
    steps[-1]["expect"] = "missing!"
    record.write_text(json.dumps(steps))
    assert "missing!" in cli("test", DEMO, "--scenario", record, ok=False)
    controls = TMP / "Lifecycle.py"
    controls.write_text("""from .. import loader, utils
from . import sdk
class Lifecycle(loader.Module):
    async def client_ready(self, client, db):
        self.set('value', 'ready')
    @loader.command(alias='get')
    async def read(self, message):
        reply = await message.get_reply_message()
        await utils.answer(message, self.get('value') + ' ' + reply.raw_text)
    @loader.command()
    @sdk.safe
    async def fail(self, message):
        raise ValueError('demo error')
    async def on_unload(self):
        print('UNLOADED')
""")
    text = cli("test", controls, ".get", "--reply", "here")
    assert "ready here" in text and "UNLOADED" in text
    assert "demo error" in cli("test", controls, ".fail", ok=False)
    print("OK  команды, запись и повтор нажатий, обнаружение регрессии, загрузка и выгрузка")


if __name__ == "__main__":
    try:
        os.environ["PYPY_CONFIG"] = str(TMP / "config.json")
        os.environ["PYPY_BUILDER_PATH"] = str(ROOT / "pypy_build.py")
        test_checks()
        asyncio.run(test_loader())
        asyncio.run(test_sdk())
        test_preview()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
