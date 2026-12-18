#!/usr/bin/env python3
"""Тесты лимитов, очистки, защиты, .pypydlm, .pypyinfo и CLI билдера. Heroku НЕ нужен.

Heroku подменяется заглушками, поэтому тест запускается где угодно:
  PYTHONDONTWRITEBYTECODE=1 python3 tests/test_limits.py
"""

import asyncio
import http.server
import importlib.util
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import types
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILDER_DIR = HERE.parent
sys.path.insert(0, str(BUILDER_DIR))

TMP = Path(tempfile.mkdtemp(prefix="pypy_limits_test_"))
LOADED = TMP / "loaded_modules"
LOADED.mkdir()

ANSWERS: list[str] = []


class _Module:
    strings: dict = {}
    mods: dict = {}

    def lookup(self, name):
        return self.mods.get(name)


def _tds(cls):
    return cls


def _command(**_kwargs):
    return lambda func: func


async def _answer(_message, text, *args, **kwargs):
    ANSWERS.append(str(text))


def _get_args_raw(message):
    return getattr(message, "args_raw", "")


heroku = types.ModuleType("heroku")
heroku.__path__ = []
modules_pkg = types.ModuleType("heroku.modules")
modules_pkg.__path__ = []
loader_stub = types.ModuleType("heroku.loader")
loader_stub.Module = _Module
loader_stub.tds = _tds
loader_stub.command = _command
loader_stub.LOADED_MODULES_DIR = str(LOADED)
utils_stub = types.ModuleType("heroku.utils")
utils_stub.answer = _answer
utils_stub.escape_html = lambda text: str(text)
utils_stub.get_args_raw = _get_args_raw
heroku.loader = loader_stub
heroku.utils = utils_stub
heroku.modules = modules_pkg
for name, mod in {
    "heroku": heroku,
    "heroku.modules": modules_pkg,
    "heroku.loader": loader_stub,
    "heroku.utils": utils_stub,
}.items():
    sys.modules[name] = mod

herokutl = types.ModuleType("herokutl")
herokutl.__path__ = []
tl = types.ModuleType("herokutl.tl")
tl.__path__ = []
types_mod = types.ModuleType("herokutl.tl.types")
types_mod.Message = object
for name, mod in {
    "herokutl": herokutl,
    "herokutl.tl": tl,
    "herokutl.tl.types": types_mod,
}.items():
    sys.modules[name] = mod

spec = importlib.util.spec_from_file_location(
    "heroku.modules.pypyloader", BUILDER_DIR / "PypyLoader.py"
)
PL = importlib.util.module_from_spec(spec)
sys.modules["heroku.modules.pypyloader"] = PL
spec.loader.exec_module(PL)

import pypy_build  # noqa: E402


def make_zip(files: dict, manifest: dict | None = None, extra=None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        if manifest is None:
            manifest = {
                "format": PL.NATIVE_FORMAT,
                "format_version": PL.NATIVE_FORMAT_VERSION,
                "entry": "main.py",
                "class": "Demo",
                "name": "Demo",
                "metadata": ["# meta developer: @tester"],
                "version_repr": "(1, 0, 0)",
                "builder": {"name": "pypy_build", "version": pypy_build.TOOL_VERSION},
            }
        archive.writestr(PL.NATIVE_MANIFEST_NAME, json.dumps(manifest))
        for name, data in files.items():
            archive.writestr(name, data)
        if extra:
            extra(archive)
    return buf.getvalue()


def expect_rejected(raw: bytes, needle: str):
    try:
        PL._parse_manifest(raw)
    except PL.ArchiveRejected as exc:
        assert needle in str(exc), (needle, str(exc))
        return
    raise AssertionError(f"архив не отклонён (ждали {needle!r})")


GOOD = {
    "main.py": (
        b"from .. import loader\n"
        b"@loader.tds\n"
        b"class Demo(loader.Module):\n"
        b"    @loader.command()\n"
        b"    async def democmd(self, m):\n"
        b"        pass\n"
    ),
    "__init__.py": b"",
}
PASSED = []


def ok(name):
    PASSED.append(name)
    print("ok  ", name)


def test_good_archive():
    manifest = PL._parse_manifest(make_zip(GOOD))
    assert manifest["class"] == "Demo" and manifest["entry"] == "main.py"
    ok("нормальный архив проходит")


def test_archive_too_big():
    old = PL.MAX_ARCHIVE_BYTES
    PL.MAX_ARCHIVE_BYTES = 100
    try:
        expect_rejected(make_zip(GOOD), "слишком большой")
    finally:
        PL.MAX_ARCHIVE_BYTES = old
    ok("лимит размера самого .pypy")


def test_too_many_files():
    files = dict(GOOD)
    for i in range(PL.MAX_FILES + 5):
        files[f"f{i}.txt"] = b"x"
    expect_rejected(make_zip(files), "слишком много файлов")
    ok("лимит числа файлов")


def test_zip_bomb_declared():
    files = dict(GOOD)
    files["bomb.bin"] = b"\0" * (PL.MAX_FILE_UNPACKED + 1024 * 1024)
    raw = make_zip(files)
    assert len(raw) < PL.MAX_ARCHIVE_BYTES
    expect_rejected(raw, "после распаковки")
    ok("zip-бомба (один огромный файл) отклонена")


def test_total_unpacked():
    files = dict(GOOD)
    chunk = PL.MAX_FILE_UNPACKED - 1024
    for i in range(3):
        files[f"part{i}.bin"] = b"\0" * chunk
    expect_rejected(make_zip(files), "больше")
    ok("лимит суммарного размера")


def test_manifest_too_big():
    manifest = {
        "format": PL.NATIVE_FORMAT,
        "format_version": PL.NATIVE_FORMAT_VERSION,
        "entry": "main.py",
        "class": "Demo",
        "pad": "A" * (PL.MAX_MANIFEST_BYTES + 10),
    }
    expect_rejected(make_zip(GOOD, manifest=manifest), "манифест больше")
    ok("огромный манифест отклонён")


def test_future_format_version_hint():
    manifest = {
        "format": PL.NATIVE_FORMAT,
        "format_version": PL.NATIVE_FORMAT_VERSION + 1,
        "entry": "main.py",
        "class": "Demo",
    }
    try:
        PL._parse_manifest(make_zip(GOOD, manifest=manifest))
    except ValueError as exc:
        assert "обнови PypyLoader" in str(exc), str(exc)
    else:
        raise AssertionError("новая format_version прошла")
    ok("подсказка 'обнови PypyLoader' для новой format_version")


def test_symlink_rejected():
    def add_link(archive):
        info = zipfile.ZipInfo("link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")

    expect_rejected(make_zip(GOOD, extra=add_link), "симлинки")
    ok("симлинки в архиве отклонены")


def test_encrypted_is_clean_error():
    raw = bytearray(make_zip(GOOD))
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        pos = 0
        while (pos := raw.find(sig, pos)) != -1:
            off = 6 if sig == b"PK\x03\x04" else 8
            raw[pos + off] |= 0x01
            pos += 4
    try:
        PL._parse_manifest(bytes(raw))
    except ValueError as exc:
        assert "не читается манифест" in str(exc), str(exc)
    else:
        raise AssertionError("зашифрованный zip прошёл")
    ok("зашифрованный zip -> понятная ошибка, а не падение")


def test_extract_traversal():
    def add_evil(archive):
        archive.writestr("../evil.py", "boom")

    raw = make_zip(GOOD, extra=add_evil)
    manifest = PL._parse_manifest(raw)
    try:
        PL._extract_native(raw, manifest, "_pypy_trav_test", "deadbeef")
    except ValueError as exc:
        assert "опасный путь" in str(exc)
    else:
        raise AssertionError("path traversal не пойман")
    assert not (LOADED / "_pypy" / "_pypy_trav_test").exists()
    assert not (LOADED / "evil.py").exists()
    ok("path traversal отклонён, мусор убран")


def test_extract_streaming_limit():
    raw = make_zip({**GOOD, "big.bin": b"\0" * 5000})
    manifest = PL._parse_manifest(raw)
    old = PL.MAX_FILE_UNPACKED
    PL.MAX_FILE_UNPACKED = 1000
    try:
        try:
            PL._extract_native(raw, manifest, "_pypy_stream_test", "cafe")
        except PL.ArchiveRejected as exc:
            assert "превышен лимит" in str(exc)
        else:
            raise AssertionError("лимит при распаковке не сработал")
    finally:
        PL.MAX_FILE_UNPACKED = old
    assert not (LOADED / "_pypy" / "_pypy_stream_test").exists()
    ok("лимит при потоковой распаковке + откат папки")


def test_extract_happy():
    raw = make_zip({**GOOD, "assets/a.png": b"png"})
    manifest = PL._parse_manifest(raw)
    target = PL._extract_native(raw, manifest, "_pypy_happy_test", "abc123")
    assert (target / "main.py").is_file()
    assert (target / "assets" / "a.png").read_bytes() == b"png"
    assert not (target / PL.NATIVE_MANIFEST_NAME).exists()
    assert (target / PL.MARKER_NAME).is_file()
    shutil.rmtree(target)
    ok("нормальная распаковка")


def _mkpkg(name: str, age: float = 10_000, with_marker: bool = False, cls: str = "Demo"):
    path = LOADED / "_pypy" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "main.py").write_text("x=1")
    if with_marker:
        (path / PL.MARKER_NAME).write_text(
            json.dumps({"sha256": "deadbeef", "class": cls, "name": cls, "entry": "main.py"}),
            encoding="utf-8",
        )
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))
    return path


def _reset_loaded():
    shutil.rmtree(LOADED, ignore_errors=True)
    LOADED.mkdir()


def test_cleanup():
    _reset_loaded()
    manifest = {"entry": "main.py", "class": "Demo", "metadata": [], "version_repr": None}
    native_shim = PL._render_shim(manifest, "_pypy_demo_native111")
    (LOADED / "Demo_1.py").write_text(native_shim, encoding="utf-8")
    wrapper_text = 'import x\n_PYPY_PACKAGE = "_pypy_demo_wrapper222"\n'
    (LOADED / "Wrap_1.py").write_text(wrapper_text, encoding="utf-8")

    kept1 = _mkpkg("_pypy_demo_native111")
    kept2 = _mkpkg("_pypy_demo_wrapper222")
    orphan_old = _mkpkg("_pypy_demo_old333")
    orphan_fresh = _mkpkg("_pypy_demo_fresh444", age=0)
    kept_explicit = _mkpkg("_pypy_demo_keepme555")
    foreign = LOADED / "_pypy" / "not_a_package"
    foreign.mkdir()

    found = {p.name for p in PL._find_orphans(grace=0)}
    assert found == {
        "_pypy_demo_old333",
        "_pypy_demo_fresh444",
        "_pypy_demo_keepme555",
    }, found

    removed = PL._cleanup_orphans(keep={"_pypy_demo_keepme555"}, grace=PL.AUTO_CLEAN_GRACE)
    assert removed == ["_pypy_demo_old333"], removed
    assert kept1.exists() and kept2.exists() and kept_explicit.exists()
    assert orphan_fresh.exists() and foreign.exists() and not orphan_old.exists()

    removed = PL._cleanup_orphans()
    assert sorted(removed) == ["_pypy_demo_fresh444", "_pypy_demo_keepme555"], removed
    assert kept1.exists() and kept2.exists() and foreign.exists()
    ok("очистка: native и wrapper защищены, свежие и чужие папки целы")


def test_cleanup_guard():
    _reset_loaded()
    pkg = _mkpkg("_pypy_lonely_999")
    assert PL._find_orphans() is None
    assert PL._cleanup_orphans() is None
    assert pkg.exists()
    (LOADED / "Bad_1.py").write_bytes(b"\xff\xfe\x00bad")
    assert PL._cleanup_orphans() is None and pkg.exists()
    ok("защита: без читаемых .py ничего не удаляется")


def test_builder_wrapper_reference():
    out = TMP / "demo.wrapper.pypy"
    info = pypy_build.build(
        str(BUILDER_DIR / "example"), out=str(out), fmt="wrapper"
    )
    text = out.read_text(encoding="utf-8")
    assert PL._PACKAGE_REF_RE.findall(text) == [info["package"]]
    ok("wrapper из билдера опознаётся очисткой")


def test_builder_limits():
    src = TMP / "big_module"
    src.mkdir()
    (src / "main.py").write_text(
        "from .. import loader\n\n@loader.tds\nclass Big(loader.Module):\n    pass\n"
    )
    (src / "blob.bin").write_bytes(os.urandom(2048))
    old = pypy_build.MAX_FILE_UNPACKED
    pypy_build.MAX_FILE_UNPACKED = 1024
    try:
        try:
            pypy_build.build(str(src), out=str(TMP / "big.pypy"))
        except pypy_build.BuildError as exc:
            assert "blob.bin" in str(exc)
        else:
            raise AssertionError("билдер не отклонил большой файл")
    finally:
        pypy_build.MAX_FILE_UNPACKED = old
    assert not (TMP / "big.pypy").exists()
    ok("билдер отклоняет превышение лимитов до записи файла")


def test_builder_requirements_and_pypyignore():
    src = TMP / "req_ignore_mod"
    src.mkdir()
    (src / "main.py").write_text(
        "# meta developer: @tester\n"
        "# requires: requests aiohttp\n"
        "__version__ = (1, 0, 0)\n"
        "from .. import loader\n"
        "@loader.tds\n"
        "class ReqMod(loader.Module):\n"
        "    pass\n",
        encoding="utf-8",
    )
    (src / "requirements.txt").write_text(
        "# комментарий\n"
        "requests\n"
        "pillow>=10.0  # inline comment\n"
        "-r other.txt\n",
        encoding="utf-8",
    )
    (src / ".pypyignore").write_text(
        "*.bak\n"
        "drafts/\n"
        "assets/raw_*.psd\n",
        encoding="utf-8",
    )
    (src / "temp.bak").write_text("trash", encoding="utf-8")
    (src / "drafts").mkdir()
    (src / "drafts" / "wip.py").write_text("x = 1\n", encoding="utf-8")
    (src / "assets").mkdir()
    (src / "assets" / "raw_banner.psd").write_bytes(b"psd")
    (src / "assets" / "ok.png").write_bytes(b"png")

    out_native = TMP / "ReqMod.pypy"
    info = pypy_build.build(str(src), out=str(out_native))
    assert "# requires: requests aiohttp pillow>=10.0" in info["metadata"], info["metadata"]
    assert any("-r other.txt" in w for w in info["warnings"]), info["warnings"]
    assert "temp.bak" not in info["files"]
    assert "drafts/wip.py" not in info["files"]
    assert "assets/raw_banner.psd" not in info["files"]
    assert "assets/ok.png" in info["files"]

    out_wrap = TMP / "ReqMod.wrapper.pypy"
    pypy_build.build(str(src), out=str(out_wrap), fmt="wrapper")
    assert "# requires: requests aiohttp pillow>=10.0" in out_wrap.read_text(encoding="utf-8")
    ok("requirements.txt автоподхват + дедупликация + .pypyignore")


def test_builder_cli_init_inspect_unpack():
    proj_dir = TMP / "init_cool_mod"
    rc = pypy_build.main(["init", "CoolMod", "-d", str(proj_dir), "--developer", "@dev"])
    assert rc == 0 and (proj_dir / "main.py").is_file() and (proj_dir / ".pypyignore").is_file()

    native_out = TMP / "CoolMod.pypy"
    rc = pypy_build.main([str(proj_dir), "-o", str(native_out)])
    assert rc == 0 and native_out.is_file()

    wrapper_out = TMP / "CoolMod.wrapper.pypy"
    rc = pypy_build.main(["build", str(proj_dir), "--format", "wrapper", "-o", str(wrapper_out)])
    assert rc == 0 and wrapper_out.is_file()

    insp_n = pypy_build.inspect_archive(str(native_out))
    assert insp_n["format"] == "native"
    assert set(insp_n["commands"]) >= {"coolmod", "coolmodping"}
    assert insp_n["findings"] == []

    insp_w = pypy_build.inspect_archive(str(wrapper_out))
    assert insp_w["format"] == "wrapper"
    assert set(insp_w["commands"]) >= {"coolmod", "coolmodping"}

    unpacked_dir = TMP / "CoolMod_unpacked"
    pypy_build.unpack_archive(str(native_out), out_dir=str(unpacked_dir))
    assert (unpacked_dir / "main.py").is_file()
    assert not (unpacked_dir / pypy_build.NATIVE_MANIFEST_NAME).exists()

    try:
        pypy_build.unpack_archive(str(native_out), out_dir=str(unpacked_dir))
    except pypy_build.BuildError:
        pass
    else:
        raise AssertionError("unpack перезаписал непустую папку без --force")

    rebuilt = TMP / "CoolMod_rebuilt.pypy"
    pypy_build.build(str(unpacked_dir), out=str(rebuilt))
    assert rebuilt.is_file()

    unpacked_w = TMP / "CoolMod_wrap_unpacked"
    pypy_build.unpack_archive(str(wrapper_out), out_dir=str(unpacked_w))
    assert (unpacked_w / "main.py").is_file()
    ok("CLI билдера: init, build, inspect, unpack (native + wrapper) и round-trip")


async def test_lm_status_info_and_dlm():
    _reset_loaded()
    loaded = []

    async def load_module(doc, message, save_fs=True):
        loaded.append(doc)
        (LOADED / "Demo_1.py").write_text(doc, encoding="utf-8")

    async def check_pass(message):
        return False

    core = types.SimpleNamespace(
        strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
        load_module=load_module,
        _check_pass=check_pass,
    )
    inst = PL.PypyLoader()
    inst.mods = {"LoaderMod": core}

    class Msg:
        def __init__(self, data=b"", args_raw="", declared_size=None, has_file=True):
            self.data = data
            self.args_raw = args_raw
            self.downloaded = False
            self.file = (
                types.SimpleNamespace(size=declared_size) if has_file else None
            )
            self.media = object() if has_file else None

        async def download_media(self, file=bytes):
            self.downloaded = True
            return self.data

        async def get_reply_message(self):
            return None

    huge_msg = Msg(b"", declared_size=PL.MAX_ARCHIVE_BYTES + 1024)
    ANSWERS.clear()
    await inst.lm(huge_msg)
    assert not huge_msg.downloaded, "файл не должен был скачиваться!"
    assert len(loaded) == 0
    assert any("отклонён" in a and "слишком большой" in a for a in ANSWERS), ANSWERS
    ok(".lm: отсекает гигантский файл ДО download_media (anti-OOM)")

    _mkpkg("_pypy_demo_stale777", with_marker=True, cls="OldDemo")
    ANSWERS.clear()
    await inst.lm(Msg(make_zip(GOOD)))
    assert len(loaded) == 1, ANSWERS
    assert not (LOADED / "_pypy" / "_pypy_demo_stale777").exists()
    pkgs = [p.name for p in (LOADED / "_pypy").iterdir()]
    assert len(pkgs) == 1 and pkgs[0].startswith("_pypy_demo_"), pkgs

    ANSWERS.clear()
    bomb = make_zip({**GOOD, "bomb.bin": b"\0" * (PL.MAX_FILE_UNPACKED + 1)})
    await inst.lm(Msg(bomb))
    assert len(loaded) == 1
    assert any("отклонён" in a for a in ANSWERS), ANSWERS

    del core._check_pass
    ANSWERS.clear()
    await inst.lm(Msg(make_zip(GOOD)))
    assert len(loaded) == 1
    assert any("_check_pass" in a for a in ANSWERS), ANSWERS
    core._check_pass = check_pass

    _mkpkg("_pypy_demo_orphan888", with_marker=True, cls="GhostMod")
    ANSWERS.clear()
    await inst.pypystatus(Msg(b""))
    status_text = ANSWERS[-1]
    assert "Активных нативных .pypy-пакетов: <b>1</b>" in status_text, status_text
    assert "Demo" in status_text
    assert "GhostMod" not in status_text, f"осиротевший модуль попал в активные: {status_text}"
    assert "pypyclean" in status_text, status_text
    ok(".pypystatus: осиротевшие папки не попадают в список активных")

    ANSWERS.clear()
    await inst.pypyclean(Msg(b""))
    assert any("Удалено" in a for a in ANSWERS), ANSWERS
    ANSWERS.clear()
    await inst.pypyclean(Msg(b""))
    assert any("Чистить нечего" in a for a in ANSWERS), ANSWERS

    ANSWERS.clear()
    await inst.pypyinfo(Msg(make_zip(GOOD)))
    clean_info = ANSWERS[-1]
    assert "Инспекция .pypy" in clean_info and "democmd" in clean_info, clean_info
    assert "явных опасных вызовов не найдено" in clean_info, clean_info

    risky_files = {
        "main.py": (
            b"import subprocess\n"
            b"from .. import loader\n"
            b"class Risky(loader.Module):\n"
            b"    async def runcmd(self, m):\n"
            b"        eval('1+1')\n"
            b"        x = self._client.session\n"
        ),
        "__init__.py": b"",
    }
    risky_zip = make_zip(
        risky_files,
        manifest={
            "format": PL.NATIVE_FORMAT,
            "format_version": PL.NATIVE_FORMAT_VERSION,
            "entry": "main.py",
            "class": "Risky",
            "name": "Risky",
            "metadata": [],
            "version_repr": None,
        },
    )
    ANSWERS.clear()
    await inst.pypyinfo(Msg(risky_zip))
    risky_info = ANSWERS[-1]
    assert "subprocess" in risky_info and "eval" in risky_info and ".session" in risky_info, risky_info

    ANSWERS.clear()
    await inst.pypyinfo(Msg(b"print('plain python')"))
    assert any("не нативный zip-архив" in a for a in ANSWERS), ANSWERS
    ok(".pypyinfo: чистый архив, AST-аудит опасных вызовов и fallback на текст")

    good_zip = make_zip(GOOD)
    plain_py = b"# meta developer: @url\nprint('ok')\n"

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/Demo.pypy":
                self.send_response(200)
                self.send_header("Content-Length", str(len(good_zip)))
                self.end_headers()
                self.wfile.write(good_zip)
            elif self.path == "/Plain.py":
                self.send_response(200)
                self.send_header("Content-Length", str(len(plain_py)))
                self.end_headers()
                self.wfile.write(plain_py)
            elif self.path == "/HugeHeader.pypy":
                self.send_response(200)
                self.send_header("Content-Length", str(PL.MAX_ARCHIVE_BYTES + 100))
                self.end_headers()
            elif self.path == "/HugeStream.pypy":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"A" * 2048)
            else:
                self.send_response(404)
                self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        before = len(loaded)
        ANSWERS.clear()
        await inst.pypydlm(Msg(args_raw=f"http://127.0.0.1:{port}/Demo.pypy", has_file=False))
        assert len(loaded) == before + 1, ANSWERS

        before = len(loaded)
        ANSWERS.clear()
        await inst.pypydlm(Msg(args_raw=f"http://127.0.0.1:{port}/Plain.py", has_file=False))
        assert len(loaded) == before + 1 and loaded[-1] == plain_py.decode("utf-8"), ANSWERS

        ANSWERS.clear()
        await inst.pypyinfo(Msg(args_raw=f"http://127.0.0.1:{port}/Demo.pypy", has_file=False))
        assert any("Инспекция .pypy" in a and "Demo" in a for a in ANSWERS), ANSWERS

        before = len(loaded)
        ANSWERS.clear()
        await inst.pypydlm(Msg(args_raw=f"http://127.0.0.1:{port}/HugeHeader.pypy", has_file=False))
        assert len(loaded) == before
        assert any("отклонён" in a for a in ANSWERS), ANSWERS

        old_max = PL.MAX_ARCHIVE_BYTES
        PL.MAX_ARCHIVE_BYTES = 512
        try:
            ANSWERS.clear()
            await inst.pypydlm(Msg(args_raw=f"http://127.0.0.1:{port}/HugeStream.pypy", has_file=False))
            assert len(loaded) == before
            assert any("отклонён" in a for a in ANSWERS), ANSWERS
        finally:
            PL.MAX_ARCHIVE_BYTES = old_max

        ANSWERS.clear()
        await inst.pypydlm(Msg(args_raw="file:///etc/passwd", has_file=False))
        assert len(loaded) == before
        assert any("http:// и https://" in a for a in ANSWERS), ANSWERS

        del core._check_pass
        ANSWERS.clear()
        await inst.pypydlm(Msg(args_raw=f"http://127.0.0.1:{port}/Demo.pypy", has_file=False))
        assert len(loaded) == before
        assert any("_check_pass" in a for a in ANSWERS), ANSWERS
        core._check_pass = check_pass
    finally:
        server.shutdown()
        server.server_close()

    ok(".pypydlm + .pypyinfo по URL: native, plain .py, лимиты, anti-SSRF, fail-closed")


def main():
    try:
        for func in (
            test_good_archive,
            test_archive_too_big,
            test_too_many_files,
            test_zip_bomb_declared,
            test_total_unpacked,
            test_manifest_too_big,
            test_future_format_version_hint,
            test_symlink_rejected,
            test_encrypted_is_clean_error,
            test_extract_traversal,
            test_extract_streaming_limit,
            test_extract_happy,
            test_cleanup,
            test_cleanup_guard,
            test_builder_wrapper_reference,
            test_builder_limits,
            test_builder_requirements_and_pypyignore,
            test_builder_cli_init_inspect_unpack,
        ):
            func()
        asyncio.run(test_lm_status_info_and_dlm())
        print(f"\nOK: {len(PASSED)} проверок")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
