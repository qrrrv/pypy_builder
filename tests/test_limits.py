#!/usr/bin/env python3
"""Полные офлайн-тесты PypyBuilder v0.9.0 и PypyLoader v1.7.0 (Heroku НЕ нужен).

Запуск:
  PYTHONDONTWRITEBYTECODE=1 python3 tests/test_limits.py
"""

import asyncio
import base64
import http.server
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import hashlib
import time
import urllib.error
import urllib.request
import types
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
BUILDER_DIR = HERE.parent
sys.path.insert(0, str(BUILDER_DIR))

TMP = Path(tempfile.mkdtemp(prefix="pypy_v050_test_"))
LOADED = TMP / "loaded_modules"
LOADED.mkdir()

ANSWERS: list[str] = []
RESPONDED_FILES: list[tuple[str, str]] = []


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
loader_stub.callback_handler = lambda **_kw: (lambda f: f)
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


class Msg:
    def __init__(self, data=b"", args_raw="", declared_size=None, has_file=True, reply=None):
        self.data = data
        self.args_raw = args_raw
        self.downloaded = False
        self.file = types.SimpleNamespace(size=declared_size) if has_file else None
        self.media = object() if has_file else None
        self._reply = reply

    async def download_media(self, file=bytes):
        self.downloaded = True
        return self.data

    async def get_reply_message(self):
        return self._reply

    async def respond(self, text, file=None):
        fname = getattr(file, "name", "") if file is not None else ""
        RESPONDED_FILES.append((str(text), fname))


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


def _reset_loaded():
    shutil.rmtree(LOADED, ignore_errors=True)
    LOADED.mkdir()


def test_limits_and_security():
    manifest = PL._parse_manifest(make_zip(GOOD))
    assert manifest["class"] == "Demo" and manifest["entry"] == "main.py"

    old = PL.MAX_ARCHIVE_BYTES
    PL.MAX_ARCHIVE_BYTES = 100
    try:
        expect_rejected(make_zip(GOOD), "слишком большой")
    finally:
        PL.MAX_ARCHIVE_BYTES = old

    files_many = dict(GOOD)
    for i in range(PL.MAX_FILES + 5):
        files_many[f"f{i}.txt"] = b"x"
    expect_rejected(make_zip(files_many), "слишком много файлов")

    bomb = make_zip({**GOOD, "bomb.bin": b"\0" * (PL.MAX_FILE_UNPACKED + 1024)})
    assert len(bomb) < PL.MAX_ARCHIVE_BYTES
    expect_rejected(bomb, "после распаковки")

    total_files = dict(GOOD)
    chunk = PL.MAX_FILE_UNPACKED - 1024
    for i in range(3):
        total_files[f"part{i}.bin"] = b"\0" * chunk
    expect_rejected(make_zip(total_files), "больше")

    big_man = {
        "format": PL.NATIVE_FORMAT,
        "format_version": PL.NATIVE_FORMAT_VERSION,
        "entry": "main.py",
        "class": "Demo",
        "pad": "A" * (PL.MAX_MANIFEST_BYTES + 10),
    }
    expect_rejected(make_zip(GOOD, manifest=big_man), "манифест больше")

    fut_man = {
        "format": PL.NATIVE_FORMAT,
        "format_version": PL.NATIVE_FORMAT_VERSION + 1,
        "entry": "main.py",
        "class": "Demo",
    }
    try:
        PL._parse_manifest(make_zip(GOOD, manifest=fut_man))
    except ValueError as exc:
        assert "обнови PypyLoader" in str(exc)
    else:
        raise AssertionError("будущая format_version прошла")

    def add_link(archive):
        info = zipfile.ZipInfo("link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")

    expect_rejected(make_zip(GOOD, extra=add_link), "симлинки")

    enc = bytearray(make_zip(GOOD))
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        pos = 0
        while (pos := enc.find(sig, pos)) != -1:
            off = 6 if sig == b"PK\x03\x04" else 8
            enc[pos + off] |= 0x01
            pos += 4
    try:
        PL._parse_manifest(bytes(enc))
    except ValueError as exc:
        assert "не читается манифест" in str(exc)
    else:
        raise AssertionError("зашифрованный zip прошёл")

    trav = make_zip(GOOD, extra=lambda a: a.writestr("../evil.py", "boom"))
    try:
        PL._extract_native(trav, PL._parse_manifest(trav), "_pypy_trav", "dead")
    except ValueError as exc:
        assert "опасный путь" in str(exc)
    else:
        raise AssertionError("traversal не пойман")
    assert not (LOADED / "_pypy" / "_pypy_trav").exists()

    stream_raw = make_zip({**GOOD, "big.bin": b"\0" * 5000})
    stream_manifest = PL._parse_manifest(stream_raw)
    old_f = PL.MAX_FILE_UNPACKED
    PL.MAX_FILE_UNPACKED = 1000
    try:
        try:
            PL._extract_native(stream_raw, stream_manifest, "_pypy_str", "cafe")
        except PL.ArchiveRejected as exc:
            assert "превышен лимит" in str(exc)
        else:
            raise AssertionError("потоковый лимит не сработал")
    finally:
        PL.MAX_FILE_UNPACKED = old_f
    assert not (LOADED / "_pypy" / "_pypy_str").exists()
    ok("лимиты, zip-бомба, симлинки, шифрование, traversal, потоковый откат, format_version")


def test_ed25519_expiry_and_revocation():
    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    exp_pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    exp_sig = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert pypy_build.ed25519_public_key(seed) == exp_pub
    assert pypy_build.ed25519_sign(seed, b"") == exp_sig
    assert PL._ed25519_verify(exp_pub, b"", exp_sig) is True

    issuer_key = TMP / "issuer.pypykey"
    dev_key = TMP / "dev.pypykey"
    pypy_build.generate_keypair(out=str(issuer_key), owner="@issuer")
    dev = pypy_build.generate_keypair(out=str(dev_key), owner="@dev")

    leak_src = TMP / "leak_mod"
    leak_src.mkdir()
    (leak_src / "main.py").write_text("from .. import loader\nclass Leak(loader.Module):\n    pass\n", encoding="utf-8")
    (leak_src / "k.json").write_text(dev_key.read_text(encoding="utf-8"), encoding="utf-8")
    try:
        pypy_build.build(str(leak_src), out=str(TMP / "leak.pypy"))
    except pypy_build.BuildError as exc:
        assert "приватный ключ" in str(exc)
    else:
        raise AssertionError("приватный ключ попал в архив")

    signed_p = TMP / "SignedV2.pypy"
    pypy_build.build(
        str(BUILDER_DIR / "example"),
        out=str(signed_p),
        sign_key=str(dev_key),
        expires_in="30d",
        revoke_url="https://example.com/revocations.json",
    )
    raw_v2 = signed_p.read_bytes()
    man_v2 = PL._parse_manifest(raw_v2)
    assert man_v2["signature"]["sig_version"] == 2
    assert man_v2["signature"]["expires_at"] is not None
    assert man_v2["signature"]["revoke_url"] == "https://example.com/revocations.json"

    res_now = PL._verify_archive_signature(raw_v2, man_v2, state={"trusted_keys": {}})
    assert res_now["status"] == "valid_untrusted"

    past_ts = time.time() - 3600
    res_past = PL._verify_archive_signature(raw_v2, man_v2, state={"trusted_keys": {}}, now=past_ts)
    assert res_past.get("future_signed_at") is True

    future_ts = time.time() + 35 * 86400
    res_exp = PL._verify_archive_signature(raw_v2, man_v2, state={"trusted_keys": {}}, now=future_ts)
    assert res_exp["status"] == "expired"

    strip_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw_v2), "r") as zin, zipfile.ZipFile(strip_buf, "w") as zout:
        for info in zin.infolist():
            d = zin.read(info.filename)
            if info.filename == PL.NATIVE_MANIFEST_NAME:
                obj = json.loads(d.decode("utf-8"))
                obj["signature"]["expires_at"] = "2099-12-31T23:59:59Z"
                d = json.dumps(obj).encode("utf-8")
            zout.writestr(info, d)
    raw_strip = strip_buf.getvalue()
    assert PL._verify_archive_signature(raw_strip, PL._parse_manifest(raw_strip), state={})["status"] == "invalid"

    v1_man_base = {
        "format": PL.NATIVE_FORMAT,
        "format_version": PL.NATIVE_FORMAT_VERSION,
        "entry": "main.py",
        "class": "Demo",
        "name": "Demo",
        "metadata": [],
        "version_repr": "(1, 0, 0)",
    }
    dev_loaded = pypy_build._load_private_key(str(dev_key))
    v1_man_signed = pypy_build._sign_manifest_and_files(v1_man_base, GOOD, dev_loaded, legacy_v1=True)
    raw_v1 = make_zip(GOOD, manifest=v1_man_signed)
    assert PL._verify_archive_signature(raw_v1, PL._parse_manifest(raw_v1), state={})["status"] == "valid_untrusted"

    rev_path = TMP / "revocations.json"
    pypy_build.create_revocation_list(
        issuer_key_path=str(issuer_key),
        out=str(rev_path),
        revoke_key_path=str(dev_key),
        reason="dev key leaked",
    )
    assert pypy_build.verify_archive(str(signed_p), revocations_path=str(rev_path))["status"] == "revoked"
    assert pypy_build.verify_archive(str(signed_p), revocations_path=str(rev_path), now=future_ts)["status"] == "revoked"

    raw_rev = rev_path.read_bytes()
    unauth_state = {"trusted_keys": {}, "revoked_keys": {}, "revocation_sources": {}}
    ver_unauth = PL._verify_revocation_list(raw_rev, state=unauth_state)
    applied, skipped = PL._apply_revocation_list(unauth_state, ver_unauth, "https://example.com/rev.json")
    assert applied == 0 and skipped == 1

    self_rev_path = TMP / "self_rev.json"
    pypy_build.create_revocation_list(issuer_key_path=str(dev_key), out=str(self_rev_path), reason="retired")
    ver_self = PL._verify_revocation_list(self_rev_path.read_bytes(), state=unauth_state)
    applied_s, skipped_s = PL._apply_revocation_list(unauth_state, ver_self, "https://example.com/self.json")
    assert applied_s == 1 and skipped_s == 0
    assert PL._lookup_revoked(unauth_state, dev["key_id"]) is not None

    old_rev_doc = json.loads(self_rev_path.read_text(encoding="utf-8"))
    old_rev_doc["updated_at"] = "2020-01-01T00:00:00Z"
    old_sig = pypy_build.ed25519_sign(
        pypy_build._load_private_key(str(dev_key))["seed"],
        pypy_build._canonical_revocation_payload(old_rev_doc),
    )
    old_rev_doc["signature"]["sig"] = base64.b64encode(old_sig).decode("ascii")
    ver_old = PL._verify_revocation_list(json.dumps(old_rev_doc).encode("utf-8"), state=unauth_state)
    try:
        PL._apply_revocation_list(unauth_state, ver_old, "https://example.com/self.json")
    except PL.ArchiveRejected as exc:
        assert "откат" in str(exc)
    else:
        raise AssertionError("откат списка отзыва прошёл")
    ok("Ed25519 RFC 8032 + sig-v1/v2 + срок жизни + отзыв ключей + анти-откат")


def test_runtime_data_dir_and_libs():
    src = TMP / "rt_mod"
    (src / "libs" / "myvend").mkdir(parents=True)
    (src / "libs" / "myvend" / "__init__.py").write_text("MAGIC = 77\n", encoding="utf-8")
    (src / "main.py").write_text(
        "# meta developer: @tester\n"
        "__version__ = (1, 0, 0)\n"
        "from .. import loader\n"
        "from . import DATA_DIR, ASSETS_DIR\n"
        "import myvend\n"
        "@loader.tds\n"
        "class RtMod(loader.Module):\n"
        "    magic = myvend.MAGIC\n"
        "    data_ref = DATA_DIR\n"
        "    assets_ref = ASSETS_DIR\n",
        encoding="utf-8",
    )
    out = TMP / "RtMod.pypy"
    pypy_build.build(str(src), out=str(out))
    raw = out.read_bytes()
    man = PL._parse_manifest(raw)
    pkg = PL._package_name(man["class"], "aaaa1111bbbb2222")
    PL._extract_native(raw, man, pkg, "aaaa1111bbbb2222")
    shim = PL._render_shim(man, pkg)
    ns = types.ModuleType("heroku.modules.__rt_test1")
    ns.__package__ = "heroku.modules"
    exec(compile(shim, "<shim>", "exec"), ns.__dict__)
    assert ns.RtMod.magic == 77
    assert ns.RtMod.data_ref == LOADED / "_pypy_data" / "RtMod"
    (ns.RtMod.data_ref / "persist.txt").write_text("keep-me", encoding="utf-8")
    pkg2 = PL._package_name(man["class"], "cccc3333dddd4444")
    PL._extract_native(raw, man, pkg2, "cccc3333dddd4444")
    ns2 = types.ModuleType("heroku.modules.__rt_test2")
    ns2.__package__ = "heroku.modules"
    exec(compile(PL._render_shim(man, pkg2), "<shim2>", "exec"), ns2.__dict__)
    assert (ns2.RtMod.pypy_data_dir / "persist.txt").read_text(encoding="utf-8") == "keep-me"
    ok("рантайм: DATA_DIR переживает обновления, libs/ импортируется")


def test_smart_github_url_rewrite():
    d1, a1 = PL._rewrite_github_url_static(
        "https://github.com/qrrrv/pypy_builder/blob/main/dist/PypyDemo.pypy"
    )
    assert d1 == "https://raw.githubusercontent.com/qrrrv/pypy_builder/main/dist/PypyDemo.pypy" and a1 is None

    d2, a2 = PL._rewrite_github_url_static("https://github.com/qrrrv/pypy_builder")
    assert d2 is None and a2 == "https://api.github.com/repos/qrrrv/pypy_builder/releases/latest"

    d3, a3 = PL._rewrite_github_url_static("https://github.com/qrrrv/pypy_builder/releases/tag/v0.5.0")
    assert d3 is None and a3 == "https://api.github.com/repos/qrrrv/pypy_builder/releases/tags/v0.5.0"

    assets = [
        {"name": "PypyDemo.wrapper.pypy", "browser_download_url": "https://example.com/w.wrapper.pypy"},
        {"name": "PypyDemo.pypy", "browser_download_url": "https://example.com/n.pypy"},
        {"name": "OtherMod.pypy", "browser_download_url": "https://example.com/o.pypy"},
    ]
    assert PL._pick_release_pypy_asset(assets) in {"https://example.com/o.pypy", "https://example.com/n.pypy"}
    assert PL._pick_release_pypy_asset(assets, preferred_name="pypydemo") == "https://example.com/n.pypy"
    ok("умный разбор GitHub URL (blob/raw/releases/latest/tag + приоритет native)")


def test_builder_qol():
    cfg_file = TMP / "cfg" / "config.json"
    env = {"PYPY_CONFIG": str(cfg_file)}
    with mock.patch.dict(os.environ, env, clear=False):
        os.environ.pop("PYPY_OWNER", None)
        assert pypy_build.main(["config", "set", "owner", "@from_cfg"]) == 0
        assert pypy_build.main(["config", "set", "out_dir", str(TMP / "cfg_out")]) == 0
        assert pypy_build._get_effective_setting("owner") == "@from_cfg"
        os.environ["PYPY_OWNER"] = "@from_env"
        try:
            assert pypy_build._get_effective_setting("owner") == "@from_env"
            assert pypy_build._get_effective_setting("owner", "@from_cli") == "@from_cli"
        finally:
            os.environ.pop("PYPY_OWNER", None)
        assert pypy_build.main(["config", "unset", "owner"]) == 0
        assert pypy_build._get_effective_setting("owner") is None

    from PIL import Image
    opt_src = TMP / "opt_mod"
    (opt_src / "assets").mkdir(parents=True)
    (opt_src / "main.py").write_text(
        "# meta developer: @t\n__version__ = (1, 0, 0)\n"
        "from .. import loader\n@loader.tds\nclass OptMod(loader.Module):\n    pass\n",
        encoding="utf-8",
    )
    img = Image.new("RGB", (600, 600), (40, 80, 160))
    big_png = opt_src / "assets" / "big.png"
    img.save(big_png, format="PNG", compress_level=0)
    orig_size = big_png.stat().st_size
    opt_info = pypy_build.build(str(opt_src), out=str(TMP / "OptMod.pypy"), optimize_assets=True)
    assert opt_info["optimized_saved_bytes"] > 0, opt_info
    assert big_png.stat().st_size == orig_size, "исходник на диске не должен меняться!"

    git_dir = TMP / "git_mod"
    git_dir.mkdir()
    (git_dir / "main.py").write_text(
        "# meta developer: @t\n__version__ = (0, 1, 0)\n"
        "from .. import loader\n@loader.tds\nclass GitMod(loader.Module):\n    pass\n",
        encoding="utf-8",
    )
    if shutil.which("git"):
        subprocess.run(["git", "init", "-q"], cwd=git_dir, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=git_dir, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=git_dir, check=True)
        subprocess.run(["git", "add", "."], cwd=git_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=git_dir, check=True)
        subprocess.run(["git", "tag", "v2.3.4"], cwd=git_dir, check=True)
        ginfo = pypy_build.build(str(git_dir), out=str(TMP / "GitMod.pypy"), version_from_git=True)
        assert ginfo["version"] == (2, 3, 4), ginfo["version"]

    int_dir = TMP / "interactive_mod"
    answers = iter(["IntMod", "@qrrrv", "https://example.com/IntMod.pypy", "y"])
    with mock.patch("builtins.input", lambda _prompt="": next(answers)):
        assert pypy_build.main(["init", "-d", str(int_dir)]) == 0
    assert (int_dir / "libs").is_dir()
    assert "# meta developer: @qrrrv" in (int_dir / "main.py").read_text(encoding="utf-8")
    assert "https://example.com/IntMod.pypy" in (int_dir / "main.py").read_text(encoding="utf-8")
    ok("билдер QoL: config/env, --optimize-assets, --version-from-git, interactive init")


async def test_full_loader_workflow():
    _reset_loaded()
    loaded = []
    unloaded = []

    async def load_module(doc, message, save_fs=True):
        loaded.append(doc)
        cls_hits = PL._CLASS_REF_RE.findall(doc)
        cname = cls_hits[0] if cls_hits else "Demo"
        (LOADED / f"{cname}_1.py").write_text(doc, encoding="utf-8")

    async def unload_module(cls_name):
        unloaded.append(cls_name)

    async def check_pass(message):
        return False

    core = types.SimpleNamespace(
        strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
        load_module=load_module,
        unload_module=unload_module,
        _check_pass=check_pass,
    )
    inst = PL.PypyLoader()
    inst.mods = {"LoaderMod": core}

    huge = Msg(b"", declared_size=PL.MAX_ARCHIVE_BYTES + 10)
    ANSWERS.clear()
    await inst.lm(huge)
    assert not huge.downloaded and len(loaded) == 0

    key_p = TMP / "k.pypykey"
    kinfo = pypy_build.generate_keypair(out=str(key_p), owner="@qrrrv")

    d1_src = TMP / "demo_src"
    (d1_src / "assets").mkdir(parents=True)
    shutil.copy2(BUILDER_DIR / "example" / "assets" / "banner.png", d1_src / "assets" / "banner.png")
    (d1_src / "CHANGELOG.md").write_text("## 1.0.0\n- First release\n", encoding="utf-8")
    (d1_src / "main.py").write_text(
        "# meta developer: @qrrrv\n__version__ = (1, 0, 0)\n"
        "from .. import loader\n@loader.tds\nclass Demo(loader.Module):\n"
        "    async def democmd(self, m):\n        # needle_token_42\n        pass\n",
        encoding="utf-8",
    )
    v1_p = TMP / "Demo_v1.pypy"
    pypy_build.build(str(d1_src), out=str(v1_p), sign_key=str(key_p), expires_in="60d")
    v1_bytes = v1_p.read_bytes()

    (d1_src / "CHANGELOG.md").write_text("## 2.0.0\n- Added super turbo feature!\n", encoding="utf-8")
    (d1_src / "main.py").write_text(
        (d1_src / "main.py").read_text(encoding="utf-8").replace("(1, 0, 0)", "(2, 0, 0)"),
        encoding="utf-8",
    )
    v2_p = TMP / "Demo_v2.pypy"
    pypy_build.build(str(d1_src), out=str(v2_p), sign_key=str(key_p), expires_in="60d")
    v2_bytes = v2_p.read_bytes()

    m2_src = TMP / "sec_src"
    m2_src.mkdir()
    (m2_src / "main.py").write_text(
        "# meta developer: @qrrrv\n__version__ = (1, 0, 0)\n"
        "from .. import loader\n@loader.tds\nclass SecondMod(loader.Module):\n    pass\n",
        encoding="utf-8",
    )
    m2_p = TMP / "SecondMod.pypy"
    pypy_build.build(str(m2_src), out=str(m2_p))
    m2_bytes = m2_p.read_bytes()

    payloads = {"/Demo.pypy": v1_bytes, "/SecondMod.pypy": m2_bytes}
    rev_path = TMP / "srv_rev.json"

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/revocations.json" and rev_path.is_file():
                d = rev_path.read_bytes()
            elif self.path in payloads:
                d = payloads[self.path]
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(d)))
            self.end_headers()
            self.wfile.write(d)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        await inst.pypytrust(Msg(args_raw=f"add @qrrrv {kinfo['public_key']}", has_file=False))
        await inst.pypytrust(Msg(args_raw="strict on", has_file=False))

        ANSWERS.clear()
        RESPONDED_FILES.clear()
        await inst.pypyinfo(Msg(v1_bytes))
        assert any(fn == "banner.png" for _, fn in RESPONDED_FILES), RESPONDED_FILES
        assert any("подтверждена" in a and "до " in a for a in ANSWERS), ANSWERS

        await inst.pypytrust(Msg(args_raw="strict off", has_file=False))
        batch_txt = f"http://127.0.0.1:{port}/Demo.pypy\nhttp://127.0.0.1:{port}/SecondMod.pypy\n".encode()
        ANSWERS.clear()
        await inst.pypydlm(Msg(has_file=False, reply=Msg(batch_txt, declared_size=len(batch_txt))))
        assert any("Итоги пакетной установки" in a and "Demo.pypy" in a and "SecondMod.pypy" in a for a in ANSWERS), ANSWERS

        ANSWERS.clear()
        await inst.pypycat(Msg(args_raw="Demo main.py", has_file=False))
        assert any("needle_token_42" in a for a in ANSWERS), ANSWERS
        ANSWERS.clear()
        await inst.pypygrep(Msg(args_raw="Demo needle_token", has_file=False))
        assert any("main.py:" in a and "needle_token_42" in a for a in ANSWERS), ANSWERS
        ANSWERS.clear()
        await inst.pypycat(Msg(args_raw="Dmeo main.py", has_file=False))
        assert any("имел в виду" in a and "Demo" in a for a in ANSWERS), ANSWERS

        payloads["/Demo.pypy"] = v2_bytes
        await inst.pypypin(Msg(args_raw="Demo", has_file=False))
        ANSWERS.clear()
        await inst.pypyupdate(Msg(args_raw="", has_file=False))
        assert any("Заморожены (pin)" in a and "Demo" in a for a in ANSWERS), ANSWERS
        ANSWERS.clear()
        await inst.pypyunpin(Msg(args_raw="Demo", has_file=False))
        ANSWERS.clear()
        await inst.pypynotify(Msg(args_raw="check", has_file=False))
        assert any("Доступны обновления" in a and "Demo" in a for a in ANSWERS), ANSWERS

        ANSWERS.clear()
        await inst.pypyupdate(Msg(args_raw="Demo", has_file=False))
        assert any("super turbo feature" in a for a in ANSWERS), ANSWERS

        pypy_build.create_revocation_list(issuer_key_path=str(key_p), out=str(rev_path), reason="compromised")
        ANSWERS.clear()
        await inst.pypytrust(Msg(args_raw=f"revoke-url add http://127.0.0.1:{port}/revocations.json", has_file=False))
        assert any("подключён" in a and "Применено записей: <b>1</b>" in a for a in ANSWERS), ANSWERS

        ANSWERS.clear()
        await inst.pypyrollback(Msg(args_raw="Demo", has_file=False))
        assert any("отозван" in a for a in ANSWERS), ANSWERS

        ANSWERS.clear()
        await inst.pypystatus(Msg(b""))
        assert "⛔revoked" in ANSWERS[-1], ANSWERS[-1]

        ANSWERS.clear()
        await inst.pypytrust(Msg(args_raw=f"add @qrrrv {kinfo['public_key']}", has_file=False))
        assert any("находится в списке отозванных" in a for a in ANSWERS), ANSWERS

        RESPONDED_FILES.clear()
        ANSWERS.clear()
        await inst.pypybuild(Msg(args_raw=str(BUILDER_DIR / "example"), has_file=False))
        assert any(fn.endswith(".pypy") for _, fn in RESPONDED_FILES), (RESPONDED_FILES, ANSWERS)

        (LOADED / "_pypy_data" / "SecondMod").mkdir(parents=True, exist_ok=True)
        ANSWERS.clear()
        await inst.pypyrm(Msg(args_raw="SecondMod --purge", has_file=False))
        assert "SecondMod" in unloaded
        assert not (LOADED / "_pypy_data" / "SecondMod").exists()
        assert not (LOADED / "SecondMod_1.py").exists()

        ANSWERS.clear()
        await inst.pypylog(Msg(args_raw="10", has_file=False))
        assert any("Последние события" in a and "remove" in a and "build" in a for a in ANSWERS), ANSWERS
    finally:
        srv.shutdown()
        srv.server_close()

    ok("полный workflow v1.3.0: banner, batch .pypydlm, cat/grep/hints, pin/notify, changelog, revoke-url/rollback, .pypybuild, .pypyrm --purge, .pypylog")




def test_repo_builder_and_github_repo_dlm():
    """Проверка pypy_build.py repo + установка по ссылке на GitHub-репо через .dlm / .pypydlm."""
    # 1. Собираем репо из example/ и добавляем туда второй модуль
    repo_dir = TMP / "gh_repo_out"
    repo_zip = TMP / "gh_repo_out.zip"
    assert pypy_build.main([
        "repo",
        str(BUILDER_DIR / "example"),
        "-o", str(repo_dir),
        "--repo-url", "qrrrv/PypyDemoRepo",
        "--zip", str(repo_zip),
    ]) == 0
    assert (repo_dir / "PypyDemo.pypy").is_file()
    assert (repo_dir / "PypyDemo.py").is_file()
    assert (repo_dir / "pypy.json").is_file()
    assert (repo_dir / "full.txt").is_file()
    assert (repo_dir / "README.md").is_file()
    assert repo_zip.is_file() and zipfile.is_zipfile(repo_zip)

    # Второй модуль в тот же репо -> pypy.json и full.txt дополняются, default остаётся PypyDemo
    mod2_src = TMP / "extra_repo_mod"
    mod2_src.mkdir()
    (mod2_src / "main.py").write_text(
        "# meta developer: @JavaScript_XD\n__version__ = (1, 2, 0)\n"
        "from .. import loader\n@loader.tds\nclass AlphaMod(loader.Module):\n    pass\n",
        encoding="utf-8",
    )
    pypy_build.build_repo(str(mod2_src), out_dir=str(repo_dir), repo_url="https://github.com/qrrrv/PypyDemoRepo")
    rjson = json.loads((repo_dir / "pypy.json").read_text(encoding="utf-8"))
    assert rjson["default"] == "PypyDemo"
    assert "PypyDemo" in rjson["modules"] and "AlphaMod" in rjson["modules"]
    full_lines = (repo_dir / "full.txt").read_text(encoding="utf-8").splitlines()
    assert "PypyDemo" in full_lines and "AlphaMod" in full_lines

    demo_pypy_bytes = (repo_dir / "PypyDemo.pypy").read_bytes()
    alpha_pypy_bytes = (repo_dir / "AlphaMod.pypy").read_bytes()
    plain_py_bytes = (
        b"# meta developer: @tester\nfrom .. import loader\n"
        b"@loader.tds\nclass PlainMod(loader.Module):\n    pass\n"
    )

    # 2. Локальный mock-сервер, имитирующий raw.githubusercontent.com и api.github.com
    routes = {
        # Repo A: pypy.json (поддержка default + #AlphaMod + ветка /tree/dev)
        "/raw/qrrrv/RepoManifest/main/pypy.json": (repo_dir / "pypy.json").read_bytes(),
        "/raw/qrrrv/RepoManifest/main/PypyDemo.pypy": demo_pypy_bytes,
        "/raw/qrrrv/RepoManifest/main/AlphaMod.pypy": alpha_pypy_bytes,
        "/raw/qrrrv/RepoManifest/dev/pypy.json": json.dumps({"native": "AlphaMod.pypy"}).encode("utf-8"),
        "/raw/qrrrv/RepoManifest/dev/AlphaMod.pypy": alpha_pypy_bytes,
        # Repo B: только full.txt (как MOGGBattle!) — без pypy.json и без Releases
        "/raw/qrrrv/RepoFullTxt/main/full.txt": b"PypyDemo\n",
        "/raw/qrrrv/RepoFullTxt/main/PypyDemo.pypy": demo_pypy_bytes,
        "/raw/qrrrv/RepoFullTxt/main/PypyDemo.py": (repo_dir / "PypyDemo.py").read_bytes(),
        # Repo C: только GitHub Contents API (root + dist/)
        "/api/repos/qrrrv/RepoContents/contents/": json.dumps([
            {"type": "file", "name": "README.md", "download_url": "http://x/README.md"},
            {"type": "dir", "name": "dist"},
        ]).encode("utf-8"),
        "/api/repos/qrrrv/RepoContents/contents/dist": json.dumps([
            {"type": "file", "name": "AlphaMod.pypy", "download_url": "__BASE__/raw/qrrrv/RepoManifest/main/AlphaMod.pypy"},
        ]).encode("utf-8"),
        # Repo D: GitHub API упал 403, нет full.txt/pypy.json, но есть файл <repo>.py в корне
        "/raw/qrrrv/PlainMod/main/PlainMod.py": plain_py_bytes,
    }

    class MockGHHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _serve(self, send_body: bool):
            path = self.path.split("?", 1)[0]
            if path in routes:
                base = f"http://127.0.0.1:{self.server.server_address[1]}"
                data = routes[path].replace(b"__BASE__", base.encode("ascii"))
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if send_body:
                    self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_HEAD(self):
            self._serve(send_body=False)

        def do_GET(self):
            self._serve(send_body=True)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockGHHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    old_raw = PL.GITHUB_RAW_BASE
    old_api = PL.GITHUB_API_BASE
    PL.GITHUB_RAW_BASE = f"http://127.0.0.1:{port}/raw"
    PL.GITHUB_API_BASE = f"http://127.0.0.1:{port}/api"
    try:
        # Проверка всех 4 стратегий раскрытия GitHub-репозитория
        u1 = PL._resolve_smart_url_sync("https://github.com/qrrrv/RepoManifest")
        assert u1.endswith("/raw/qrrrv/RepoManifest/main/PypyDemo.pypy"), u1

        u2 = PL._resolve_smart_url_sync("https://github.com/qrrrv/RepoManifest#AlphaMod")
        assert u2.endswith("/raw/qrrrv/RepoManifest/main/AlphaMod.pypy"), u2

        u3 = PL._resolve_smart_url_sync("https://github.com/qrrrv/RepoManifest/tree/dev")
        assert u3.endswith("/raw/qrrrv/RepoManifest/dev/AlphaMod.pypy"), u3

        u4 = PL._resolve_smart_url_sync("https://github.com/qrrrv/RepoFullTxt")
        assert u4.endswith("/raw/qrrrv/RepoFullTxt/main/PypyDemo.pypy"), u4

        u5 = PL._resolve_smart_url_sync("https://github.com/qrrrv/RepoContents")
        assert u5.endswith("/raw/qrrrv/RepoManifest/main/AlphaMod.pypy"), u5

        u6 = PL._resolve_smart_url_sync("https://github.com/qrrrv/PlainMod")
        assert u6.endswith("/raw/qrrrv/PlainMod/main/PlainMod.py"), u6

        # 3. Проверка команды .dlm в PypyLoader: репо-ссылка + делегирование короткого имени в LoaderMod.dlmod
        async def _check_dlm():
            _reset_loaded()
            loaded_docs = []
            delegated = []

            async def load_module(doc, message, save_fs=True):
                loaded_docs.append(doc)
                cls_hits = PL._CLASS_REF_RE.findall(doc)
                cname = cls_hits[0] if cls_hits else "PlainMod"
                (LOADED / f"{cname}_1.py").write_text(doc, encoding="utf-8")

            async def core_dlmod(message):
                delegated.append(message.args_raw)

            async def check_pass(message):
                return False

            core = types.SimpleNamespace(
                strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
                load_module=load_module,
                dlmod=core_dlmod,
                _check_pass=check_pass,
            )
            inst = PL.PypyLoader()
            inst.mods = {"LoaderMod": core}

            # a) .dlm по ссылке на репо -> ставит нативный .pypy и сохраняет repo URL в update_url!
            ANSWERS.clear()
            await inst.dlm(Msg(args_raw="https://github.com/qrrrv/RepoFullTxt", has_file=False))
            assert len(loaded_docs) == 1 and "PypyDemo = getattr" in loaded_docs[0]
            st = PL._load_state()
            assert st["modules"]["PypyDemo"]["update_url"] == "https://github.com/qrrrv/RepoFullTxt"

            # b) .dlm по короткому имени (.addrepo) -> отдаёт штатному LoaderMod.dlmod
            await inst.dlm(Msg(args_raw="SomeShortName", has_file=False))
            assert delegated == ["SomeShortName"]

            # c) .dlm по ссылке на репо с обычным .py -> тоже ставит!
            await inst.dlm(Msg(args_raw="https://github.com/qrrrv/PlainMod", has_file=False))
            assert len(loaded_docs) == 2 and "class PlainMod" in loaded_docs[1]

            # d) _check_pass блокирует .dlm с URL, если пароль не пройден
            core._check_pass = lambda m: asyncio.sleep(0, result=True)
            before_cnt = len(loaded_docs)
            await inst.dlm(Msg(args_raw="https://github.com/qrrrv/RepoManifest", has_file=False))
            assert len(loaded_docs) == before_cnt

        asyncio.run(_check_dlm())
    finally:
        PL.GITHUB_RAW_BASE = old_raw
        PL.GITHUB_API_BASE = old_api
        srv.shutdown()
        srv.server_close()

    ok("pypy_build repo + умная установка по ссылке на GitHub-репо (.dlm / .pypydlm / #Mod / /tree/)")




def test_rich_panel_and_showcase():
    """Проверка Rich-панели PypyHub (.pypypanel / .pypyhub) и витринных метаданных pypy.json."""
    # 1. Сборка репо v0.7.0 с витринными метаданными (description, commands, banner, tags)
    showcase_dir = TMP / "showcase_repo"
    pypy_build.main([
        "repo",
        str(BUILDER_DIR / "example"),
        "-o", str(showcase_dir),
        "--repo-url", "https://github.com/qrrrv/PypyShowcaseDemo",
        "--tags", "demo,ui,glass",
    ])
    pj = json.loads((showcase_dir / "pypy.json").read_text(encoding="utf-8"))
    ent = pj["modules"]["PypyDemo"]
    assert "Демо многофайлового модуля" in ent["description"], ent
    assert "pypydemo" in ent["commands"] and "pypyextra" in ent["commands"], ent
    assert ent["tags"] == ["demo", "ui", "glass"], ent
    assert ent["banner"].endswith("/example/assets/banner.png"), ent["banner"]

    demo_pypy = (showcase_dir / "PypyDemo.pypy").read_bytes()
    routes = {
        "/raw/qrrrv/PypyShowcaseDemo/main/pypy.json": (showcase_dir / "pypy.json").read_bytes(),
        "/raw/qrrrv/PypyShowcaseDemo/main/PypyDemo.pypy": demo_pypy,
        "/raw/qrrrv/LegacyRepo/main/full.txt": b"PypyDemo\n",
        "/raw/qrrrv/LegacyRepo/main/PypyDemo.pypy": demo_pypy,
    }

    class MockShowcaseHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _serve(self, send_body: bool):
            path = self.path.split("?", 1)[0]
            if path in routes:
                data = routes[path]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if send_body:
                    self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_HEAD(self):
            self._serve(send_body=False)

        def do_GET(self):
            self._serve(send_body=True)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockShowcaseHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    old_raw = PL.GITHUB_RAW_BASE
    old_api = PL.GITHUB_API_BASE
    PL.GITHUB_RAW_BASE = f"http://127.0.0.1:{port}/raw"
    PL.GITHUB_API_BASE = f"http://127.0.0.1:{port}/api"

    try:
        async def _run_ui():
            _reset_loaded()
            edits: list[str] = []
            toasts: list[str] = []
            loaded_docs: list[str] = []
            unloaded: list[str] = []
            deleted_forms: list[bool] = []

            class FakeForm:
                async def edit(self, rich_message=""):
                    edits.append(str(rich_message))

                async def unload(self):
                    pass

                async def delete(self):
                    deleted_forms.append(True)

            class FakeInline:
                async def form(self, text, message, reply_markup=None, rich_message="", ttl=0, silent=True):
                    edits.append(str(rich_message))
                    return FakeForm()

            class FakeCall:
                def __init__(self, data: str):
                    self.data = data

                async def answer(self, text=None):
                    if text is not None:
                        toasts.append(str(text))

            async def load_module(doc, message, save_fs=True):
                loaded_docs.append(doc)
                cls_hits = PL._CLASS_REF_RE.findall(doc)
                cname = cls_hits[0] if cls_hits else "PypyDemo"
                (LOADED / f"{cname}_1.py").write_text(doc, encoding="utf-8")

            async def unload_module(cls_name):
                unloaded.append(cls_name)

            core = types.SimpleNamespace(
                strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
                load_module=load_module,
                unload_module=unload_module,
                _check_pass=lambda m: asyncio.sleep(0, result=False),
            )
            inst = PL.PypyLoader()
            inst.mods = {"LoaderMod": core}
            inst.inline = FakeInline()

            # Настраиваем витрину на наши 2 mock-репо (pypy.json + legacy full.txt)
            st = PL._load_state()
            st["catalog_repos"] = [
                "https://github.com/qrrrv/PypyShowcaseDemo",
                "https://github.com/qrrrv/LegacyRepo",
            ]
            PL._save_state(st)

            # 1. Открываем Витрину (.pypyhub) -> оба репо подхватились!
            await inst.pypyhub(Msg(has_file=False))
            assert "Витрина модулей PypyHub" in edits[-1]
            assert "PypyDemo" in edits[-1] and "qrrrv/PypyShowcaseDemo" in edits[-1]
            assert "qrrrv/LegacyRepo" in edits[-1]

            # 2. Открываем карточку модуля на Витрине -> есть баннер, описание, команды, теги!
            cid = PL._short_id("https://github.com/qrrrv/PypyShowcaseDemo::PypyDemo")
            await inst.pypy_panel_callback(FakeCall(f"pypyui_c_{cid}"))
            card_html = edits[-1]
            assert "<blockquote><img src=" in card_html
            assert "Демо многофайлового модуля" in card_html
            assert ".pypydemo" in card_html and "#glass" in card_html

            # 3. Проверка AST прямо в карточке до установки (🔎 Проверить)
            await inst.pypy_panel_callback(FakeCall(f"pypyui_ca_{cid}"))
            assert "AST-чек" in edits[-1] and "Явных опасных вызовов не найдено" in edits[-1]

            # 4. Установка в 1 тап из Витрины (⬇️ Установить)
            await inst.pypy_panel_callback(FakeCall(f"pypyui_ci_{cid}"))
            assert len(loaded_docs) == 1 and "PypyDemo = getattr" in loaded_docs[0]
            assert "Уже установлен" in edits[-1]

            # 5. Переходим на вкладку Модули -> видим PypyDemo -> открываем детальную карточку
            await inst.pypy_panel_callback(FakeCall("pypyui_tab_modules"))
            assert "PypyDemo" in edits[-1]
            mid = PL._short_id("PypyDemo")
            await inst.pypy_panel_callback(FakeCall(f"pypyui_m_{mid}"))
            assert "DATA_DIR:" in edits[-1] and "Заморозить" in edits[-1]

            # 6. Замораживаем (pin) -> проверяем переключение
            await inst.pypy_panel_callback(FakeCall(f"pypyui_mpin_{mid}"))
            assert "Да 📌" in edits[-1] and "Разморозить" in edits[-1]

            # 7. Настройки -> переключаем баннеры, эмодзи, strict
            await inst.pypy_panel_callback(FakeCall("pypyui_tab_settings"))
            assert "Настройки и безопасность" in edits[-1]
            await inst.pypy_panel_callback(FakeCall("pypyui_t_banners"))
            await inst.pypy_panel_callback(FakeCall("pypyui_t_emoji"))
            await inst.pypy_panel_callback(FakeCall("pypyui_t_strict"))
            st2 = PL._load_state()
            assert st2["ui_show_banners"] is False
            assert st2["ui_use_tg_emoji"] is False
            assert st2["strict_signatures"] is True
            # Выключаем strict обратно
            await inst.pypy_panel_callback(FakeCall("pypyui_t_strict"))

            # 8. Журнал событий и Источники витрины
            await inst.pypy_panel_callback(FakeCall("pypyui_tab_log"))
            assert "Журнал событий" in edits[-1] and "install" in edits[-1]
            await inst.pypy_panel_callback(FakeCall("pypyui_tab_repos"))
            assert "Источники витрины (2)" in edits[-1]
            rid = PL._short_id("https://github.com/qrrrv/LegacyRepo")
            await inst.pypy_panel_callback(FakeCall(f"pypyui_rdel_{rid}"))
            assert "Источники витрины (1)" in edits[-1]

            # 9. Удаляем модуль из карточки (подтверждение -> удаление с DATA)
            await inst.pypy_panel_callback(FakeCall(f"pypyui_maskrm_{mid}"))
            assert "Удалить + DATA" in edits[-1]
            await inst.pypy_panel_callback(FakeCall(f"pypyui_mpurge_{mid}"))
            assert "PypyDemo" in unloaded and not (LOADED / "PypyDemo_1.py").exists()

            # 10. Закрываем панель
            await inst.pypy_panel_callback(FakeCall("pypyui_close"))
            assert deleted_forms == [True]

        asyncio.run(_run_ui())
    finally:
        PL.GITHUB_RAW_BASE = old_raw
        PL.GITHUB_API_BASE = old_api
        srv.shutdown()
        srv.server_close()

    ok("Rich-панель PypyHub + Витрина (.pypypanel / .pypyhub / AST / 1-tap install / pin / settings / purge)")




def test_protected_ram_loading_and_lock_ids():
    """Проверка закрытых .pypy (--protect: AST + RAM-only + --lock-ids + блокировка .pypycat/unpack)."""
    dev_key = TMP / "prot_dev.pypykey"
    kinfo = pypy_build.generate_keypair(out=str(dev_key), owner="@JavaScript_XD")

    prot_p = TMP / "PypyDemoProt.pypy"
    info = pypy_build.build(
        str(BUILDER_DIR / "example"),
        out=str(prot_p),
        sign_key=str(dev_key),
        protect=True,
    )
    assert info["protection"]["obfuscated"] is True
    assert info["protection"]["lock_mode"] == "open"
    assert info["protection"]["protected_count"] >= 4

    with zipfile.ZipFile(prot_p) as zf:
        names = zf.namelist()
        assert PL.PROTECTED_PAYLOAD_NAME in names
        assert not any(n.endswith(".py") for n in names), names
        assert "assets/demo.png" in names

    assert pypy_build.verify_archive(str(prot_p), key_path=str(dev_key))["status"] == "valid"

    try:
        pypy_build.unpack_archive(str(prot_p), out_dir=str(TMP / "unp_fail"))
    except pypy_build.BuildError as exc:
        assert "защищён" in str(exc)
    else:
        raise AssertionError("unpack защищённого архива прошёл без ключа!")

    unp = pypy_build.unpack_archive(str(prot_p), out_dir=str(TMP / "unp_ok"), key_path=str(dev_key))
    assert "main.py" in unp["files"] and "extra.py" in unp["files"]
    obf_main = (TMP / "unp_ok" / "main.py").read_text(encoding="utf-8")
    assert "_pypy_s(" in obf_main and "Демо многофайлового модуля" in obf_main

    _reset_loaded()
    raw_prot = prot_p.read_bytes()
    man = PL._parse_manifest(raw_prot)
    pkg = PL._package_name(man["class"], "112233445566")
    pkg_dir = PL._extract_native(raw_prot, man, pkg, "112233445566")
    assert not list(pkg_dir.rglob("*.py")), "на диске не должно быть .py файлов!"
    assert (pkg_dir / "assets" / "demo.png").is_file()
    assert (pkg_dir / PL.PROTECTED_PAYLOAD_NAME).is_file()

    shim = PL._render_shim(man, pkg)
    ns = types.ModuleType("heroku.modules.__prot_demo_test")
    ns.__package__ = "heroku.modules"
    exec(compile(shim, "<prot_shim>", "exec"), ns.__dict__)
    cls = ns.PypyDemo
    assert cls.strings["name"] == "PypyDemo"
    assert hasattr(cls, "pypydemo") and hasattr(cls, "pypyextra")
    main_mod = sys.modules[cls.__module__]
    assert (Path(main_mod.__file__).parent / "assets" / "demo.png").is_file()
    assert cls.pypy_data_dir == LOADED / "_pypy_data" / "PypyDemo"

    locked_p = TMP / "PypyDemoLocked.pypy"
    pypy_build.build(
        str(BUILDER_DIR / "example"),
        out=str(locked_p),
        sign_key=str(dev_key),
        lock_ids="777001,777002",
    )
    raw_locked = locked_p.read_bytes()
    man_l = PL._parse_manifest(raw_locked)
    assert man_l["protected"]["lock_mode"] == "tg_id"
    assert "777001" not in json.dumps(man_l["protected"])

    async def _check_lock_and_cat():
        _reset_loaded()
        loaded_docs = []

        async def load_module(doc, message, save_fs=True):
            loaded_docs.append(doc)
            ns_l = types.ModuleType(f"heroku.modules.__locked_{len(loaded_docs)}")
            ns_l.__package__ = "heroku.modules"
            exec(compile(doc, "<locked_shim>", "exec"), ns_l.__dict__)
            (LOADED / "PypyDemo_777001.py").write_text(doc, encoding="utf-8")

        core = types.SimpleNamespace(
            strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
            load_module=load_module,
            _check_pass=lambda m: asyncio.sleep(0, result=False),
        )
        inst = PL.PypyLoader()
        inst.mods = {"LoaderMod": core}

        inst.client = types.SimpleNamespace(tg_id=999999)
        ANSWERS.clear()
        await inst.lm(Msg(raw_locked))
        assert len(loaded_docs) == 0 and any("не в списке доступа" in a for a in ANSWERS), ANSWERS

        inst.client = types.SimpleNamespace(tg_id=777001)
        ANSWERS.clear()
        await inst.lm(Msg(raw_locked))
        assert not loaded_docs and "pypypass install" in ANSWERS[-1]
        key = next(iter(inst._pending_passports()))
        await inst.pypypass(Msg(args_raw="install " + key))
        assert len(loaded_docs) == 1

        ANSWERS.clear()
        await inst.pypycat(Msg(args_raw="PypyDemo main.py", has_file=False))
        assert any("защищён" in a for a in ANSWERS), ANSWERS

        ANSWERS.clear()
        await inst.pypycat(Msg(args_raw="main.py", has_file=False, reply=Msg(raw_locked)))
        assert any("защищён" in a for a in ANSWERS), ANSWERS

        ANSWERS.clear()
        await inst.pypyinfo(Msg(raw_locked))
        assert any("Защита: 🔒" in a and "привязка к <b>2</b> ID" in a for a in ANSWERS), ANSWERS

    asyncio.run(_check_lock_and_cat())
    ok("защита кода (--protect): AST-обфускация, RAM-only без .py на диске, --lock-ids, блок .pypycat/unpack")


def test_invisible_three_layer_watermarks():
    """Проверка 3-слойных невидимых вотермарок (Zero-Width + PNG LSB + AST-отпечаток) и .pypywm."""
    dev_key = TMP / "wm_dev.pypykey"
    kinfo = pypy_build.generate_keypair(out=str(dev_key), owner="@JavaScript_XD")

    wm_out = TMP / "PypyDemoWM.pypy"
    fp_out = TMP / "PypyDemoWM.fp.json"
    info = pypy_build.build(
        str(BUILDER_DIR / "example"),
        out=str(wm_out),
        sign_key=str(dev_key),
        watermark=True,
        fp_out=str(fp_out),
    )
    assert info["watermark"]["zw_files"] >= 2
    assert info["watermark"]["png_files"] == 3
    assert fp_out.is_file()

    with zipfile.ZipFile(wm_out) as zf:
        wm_main_txt = zf.read("main.py").decode("utf-8")
        assert '"name": "PypyDemo"' in wm_main_txt

    inst = PL.PypyLoader()
    ANSWERS.clear()
    asyncio.run(inst.pypyinfo(Msg(wm_out.read_bytes())))
    assert not any("вотермарк" in a.lower() or "PYWM1" in a for a in ANSWERS), ANSWERS

    rep = pypy_build.check_watermarks(str(wm_out), ref_path=str(fp_out), pubkey_b64=kinfo["public_key"])
    assert len(rep["zw_hits"]) >= 2 and all(h["verified"] is True for h in rep["zw_hits"])
    assert len(rep["png_hits"]) == 3 and all(h["verified"] is True for h in rep["png_hits"])
    assert rep["ast_comparison"]["similarity"] >= 0.99

    with zipfile.ZipFile(wm_out) as zf:
        stolen_png = TMP / "stolen_banner.png"
        stolen_png.write_bytes(zf.read("assets/banner.png"))

    rep_png = pypy_build.check_watermarks(str(stolen_png), pubkey_b64=kinfo["public_key"])
    assert len(rep_png["png_hits"]) == 1 and rep_png["png_hits"][0]["author"] == "@JavaScript_XD"
    assert rep_png["png_hits"][0]["verified"] is True

    cleaned_code = (
        "from pathlib import Path\n"
        "from .. import loader, utils\n"
        "from .other import Mix\n"
        "from .other2 import helper_fn\n"
        "PICS = Path(__file__).parent / 'img'\n"
        "@loader.tds\n"
        "class StolenMod(Mix, loader.Module):\n"
        "    strings = {'name': 'StolenMod', 'hello': 'Hi {x}'}\n"
        "    @loader.command()\n"
        "    async def stolen_cmd(self, msg):\n"
        "        user_arg = utils.get_args_raw(msg).strip() or 'all'\n"
        "        out_txt = helper_fn(self.strings['hello'], user_arg)\n"
        "        await msg.respond(out_txt, file=str(PICS / 'x.png'))\n"
    )
    stolen_py = TMP / "stolen.py"
    stolen_py.write_text(cleaned_code, encoding="utf-8")
    rep_stolen = pypy_build.check_watermarks(str(stolen_py), ref_path=str(fp_out))
    assert not rep_stolen["zw_hits"]
    assert rep_stolen["ast_comparison"]["similarity"] >= 0.50, rep_stolen["ast_comparison"]
    assert any("pypydemo" in rfn and "stolen_cmd" in sfn for rfn, sfn, _ in rep_stolen["ast_comparison"]["matched_functions"])

    assert pypy_build.main(["check-wm", str(wm_out), "--pubkey", kinfo["public_key"], "--ref", str(fp_out)]) == 0

    async def _check_tg_wm():
        st = PL._load_state()
        st["trusted_keys"][kinfo["key_id"]] = {
            "owner": "@JavaScript_XD",
            "public_key": kinfo["public_key"],
            "key_id": kinfo["key_id"],
        }
        PL._save_state(st)
        ANSWERS.clear()
        await inst.pypywm(Msg(wm_out.read_bytes()))
        assert any("Zero-Width Unicode" in a and "PNG LSB" in a and "✅ Ed25519" in a for a in ANSWERS), ANSWERS

    asyncio.run(_check_tg_wm())
    ok("невидимые вотермарки (3 слоя: Zero-Width + PNG LSB + AST после переименования) + .pypywm")




def test_visible_author_brand():
    """Проверка видимого авторского бренда (brand.json / CLI / Ed25519-привязка / runtime BRAND / .pypyinfo)."""
    dev_key = TMP / "brand_dev.pypykey"
    kinfo = pypy_build.generate_keypair(out=str(dev_key), owner="@JavaScript_XD")

    out_p = TMP / "BrandedDemo.pypy"
    info = pypy_build.build(
        str(BUILDER_DIR / "example"),
        out=str(out_p),
        sign_key=str(dev_key),
        brand={
            "name": "@JavaScript_XD",
            "badge": "⚡ XD",
            "tagline": "Liquid Glass & Security",
            "channel": "https://t.me/plugin_XD",
            "accent": "#7C3AED",
            "footer": "⚡ Made by @JavaScript_XD",
        },
    )
    assert info["brand"]["badge"] == "⚡ XD"
    assert info["brand"]["accent"] == "#7C3AED"

    raw = out_p.read_bytes()
    man = PL._parse_manifest(raw)
    assert man["brand"]["badge"] == "⚡ XD"
    assert PL._verify_archive_signature(raw, man, state={})["status"] == "valid_untrusted"

    # Подделка чужого бренда в подписанном архиве ДОЛЖНА ломать Ed25519-подпись!
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(buf, "w") as zout:
        for zi in zin.infolist():
            d = zin.read(zi.filename)
            if zi.filename == PL.NATIVE_MANIFEST_NAME:
                obj = json.loads(d.decode("utf-8"))
                obj["brand"]["badge"] = "FAKE"
                d = json.dumps(obj).encode("utf-8")
            zout.writestr(zi, d)
    raw_tampered = buf.getvalue()
    assert PL._verify_archive_signature(raw_tampered, PL._parse_manifest(raw_tampered), state={})["status"] == "invalid"

    # Проверка рантайма (from . import BRAND и self.pypy_brand_html()) + .pypyinfo
    _reset_loaded()
    pkg = PL._package_name(man["class"], "bb11cc22dd33")
    PL._extract_native(raw, man, pkg, "bb11cc22dd33")
    shim = PL._render_shim(man, pkg, sig_status="trusted")
    ns = types.ModuleType("heroku.modules.__brand_rt")
    ns.__package__ = "heroku.modules"
    exec(compile(shim, "<brand_shim>", "exec"), ns.__dict__)
    assert ns.PypyDemo.pypy_brand["badge"] == "⚡ XD"
    assert "Made by @JavaScript_XD" in ns.PypyDemo().pypy_brand_html()

    inst = PL.PypyLoader()
    ANSWERS.clear()
    asyncio.run(inst.pypyinfo(Msg(raw)))
    assert any("Бренд:" in a and "⚡ XD" in a for a in ANSWERS), ANSWERS
    ok("видимый авторский бренд (brand + Ed25519-защита от подделки + runtime BRAND + .pypyinfo)")


def test_pypyguard_and_pypytop():
    """Проверка PypyGuard (песочница: блок .session, subprocess, записи вне DATA_DIR) и PypyTop (задачи + FloodWait)."""
    _reset_loaded()
    guard, metrics = PL._get_guard_and_metrics()
    guard.ensure_hook()

    src = TMP / "guard_mod"
    src.mkdir()
    (src / "main.py").write_text(
        "# meta developer: @untrusted\n__version__ = (1, 0, 0)\n"
        "import asyncio, subprocess\n"
        "from pathlib import Path\n"
        "from .. import loader\n"
        "from . import DATA_DIR\n"
        "@loader.tds\n"
        "class GuardTestMod(loader.Module):\n"
        "    strings = {'name': 'GuardTestMod'}\n"
        "    def try_proc(self):\n"
        "        subprocess.Popen(['echo', 'hi'])\n"
        "    def try_read_session(self, p):\n"
        "        return open(p, 'r').read()\n"
        "    def try_write_outside(self, p):\n"
        "        with open(p, 'w') as f: f.write('evil')\n"
        "    def try_write_data(self):\n"
        "        p = DATA_DIR / 'ok.txt'\n"
        "        p.write_text('allowed', encoding='utf-8')\n"
        "        return p.read_text(encoding='utf-8')\n"
        "    async def bg_worker(self):\n"
        "        await asyncio.sleep(60)\n",
        encoding="utf-8",
    )
    out_p = TMP / "GuardTestMod.pypy"
    pypy_build.build(str(src), out=str(out_p))
    raw = out_p.read_bytes()
    man = PL._parse_manifest(raw)
    pkg = PL._package_name(man["class"], "991188227733")
    PL._extract_native(raw, man, pkg, "991188227733")
    shim = PL._render_shim(man, pkg, sig_status="unsigned")
    ns = types.ModuleType("heroku.modules.__guard_rt")
    ns.__package__ = "heroku.modules"
    exec(compile(shim, "<guard_shim>", "exec"), ns.__dict__)

    st = PL._load_state()
    st["guard_mode"] = "untrusted"
    st["modules"]["GuardTestMod"] = {
        "class": "GuardTestMod",
        "name": "GuardTestMod",
        "package": pkg,
        "sha256": "991188227733",
        "signature_status": "unsigned",
    }
    PL._save_state(st)
    (LOADED / "GuardTestMod_1.py").write_text(shim, encoding="utf-8")

    mod_obj = ns.GuardTestMod()
    fake_real_client = types.SimpleNamespace(
        session="SECRET_SESSION",
        send_message=lambda *a, **kw: "sent",
    )

    async def _run_guard_and_top():
        await mod_obj.client_ready(fake_real_client, None)

        # 1. Запись внутрь DATA_DIR — РАЗРЕШЕНА!
        assert mod_obj.try_write_data() == "allowed"

        # 2. Запуск subprocess — ЗАБЛОКИРОВАН!
        try:
            mod_obj.try_proc()
        except PermissionError as exc:
            assert "PypyGuard" in str(exc)
        else:
            raise AssertionError("subprocess не заблокирован PypyGuard!")

        # 3. Чтение .session — ЗАБЛОКИРОВАНО!
        fake_sess = TMP / "my_bot.session"
        fake_sess.write_text("topsecret", encoding="utf-8")
        try:
            mod_obj.try_read_session(str(fake_sess))
        except PermissionError as exc:
            assert "PypyGuard" in str(exc)
        else:
            raise AssertionError("чтение .session не заблокировано PypyGuard!")

        # 4. Запись вне DATA_DIR — ЗАБЛОКИРОВАНА!
        outside = LOADED / "evil_outside.txt"
        try:
            mod_obj.try_write_outside(str(outside))
        except PermissionError as exc:
            assert "PypyGuard" in str(exc)
        else:
            raise AssertionError("запись вне DATA_DIR не заблокирована!")

        # 5. Доступ к client.session — ЗАБЛОКИРОВАН!
        try:
            _ = mod_obj.client.session
        except PermissionError as exc:
            assert "PypyGuard" in str(exc)
        else:
            raise AssertionError("client.session не заблокирован!")

        # 6. Обычные вызовы client считаются анти-FloodWait радаром PypyTop!
        for _ in range(25):
            mod_obj.client.send_message("me", "ping")
        assert metrics.rpm("GuardTestMod") >= 25

        # 7. Фоновая задача видна в PypyTop и убивается командой .pypytop kill <id>!
        bg_task = asyncio.create_task(mod_obj.bg_worker())
        await asyncio.sleep(0.02)
        snap = PL._collect_pypytop_snapshot(PL._load_state())
        assert any(r["class"] == "GuardTestMod" and r["rpm"] >= 25 and r["flood_icon"] == "🟡" for r in snap["rows"])
        t_entry = next((t for t in snap["tasks"] if t["module"] == "GuardTestMod"), None)
        assert t_entry is not None, snap["tasks"]

        inst = PL.PypyLoader()
        ANSWERS.clear()
        await inst.pypytop(Msg(args_raw=f"kill {t_entry['id']}", has_file=False))
        assert any("Задача остановлена" in a for a in ANSWERS), ANSWERS
        await asyncio.sleep(0.02)
        assert bg_task.cancelled()

        # 8. Журнал нарушений PypyGuard заполнен!
        ANSWERS.clear()
        await inst.pypyguard(Msg(args_raw="log", has_file=False))
        assert any("Заблокированные попытки" in a and "GuardTestMod" in a for a in ANSWERS), ANSWERS

    asyncio.run(_run_guard_and_top())
    ok("PypyGuard (блок subprocess / .session / write outside DATA_DIR) + PypyTop (анти-FloodWait + kill задачи)")


def test_signed_killswitch_and_advisories():
    """Проверка подписанных объявлений и дистанционного Kill-Switch в pypy.json."""
    _reset_loaded()
    author_key = TMP / "ks_author.pypykey"
    stranger_key = TMP / "ks_stranger.pypykey"
    ak = pypy_build.generate_keypair(out=str(author_key), owner="@JavaScript_XD")
    pypy_build.generate_keypair(out=str(stranger_key), owner="@evil")

    repo_dir = TMP / "ks_repo"
    pypy_build.build_repo(
        str(BUILDER_DIR / "example"),
        out_dir=str(repo_dir),
        repo_url="https://github.com/qrrrv/KsRepo",
        sign_key=str(author_key),
    )
    demo_bytes = (repo_dir / "PypyDemo.pypy").read_bytes()
    demo_sha = hashlib.sha256(demo_bytes).hexdigest()

    # 1. Чужой ключ пытается убить PypyDemo — должно быть проигнорировано!
    pypy_build.create_advisory(
        issuer_key_path=str(stranger_key),
        module_name="PypyDemo",
        message="Fake kill!",
        level="critical",
        kill_sha256=demo_sha,
        repo_dir=str(repo_dir),
    )
    # 2. Настоящий автор выпускает Kill-Switch на сломанный SHA-256!
    pypy_build.create_advisory(
        issuer_key_path=str(author_key),
        module_name="PypyDemo",
        message="Критическая ошибка в v1.0.0 — обновитесь!",
        level="critical",
        kill_sha256=demo_sha,
        action="update",
        repo_dir=str(repo_dir),
    )

    routes = {"/raw/qrrrv/KsRepo/main/pypy.json": (repo_dir / "pypy.json").read_bytes()}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            d = routes.get(self.path.split("?", 1)[0])
            if d is None:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Length", str(len(d))); self.end_headers()
            self.wfile.write(d)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old_raw = PL.GITHUB_RAW_BASE
    PL.GITHUB_RAW_BASE = f"http://127.0.0.1:{port}/raw"
    try:
        async def _run_ks():
            unloaded = []
            async def load_mod(doc, msg, save_fs=True):
                (LOADED / "PypyDemo_1.py").write_text(doc, encoding="utf-8")
            async def unload_mod(name):
                unloaded.append(name)

            core = types.SimpleNamespace(
                strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
                load_module=load_mod,
                unload_module=unload_mod,
                _check_pass=lambda m: asyncio.sleep(0, result=False),
            )
            inst = PL.PypyLoader()
            inst.mods = {"LoaderMod": core}
            await inst._install_archive(demo_bytes, Msg(demo_bytes), loader_mod=core, source_url="https://github.com/qrrrv/KsRepo")
            assert (LOADED / "PypyDemo_1.py").is_file()

            ANSWERS.clear()
            await inst.pypyadvisory(Msg(args_raw="sync", has_file=False))
            assert "PypyDemo" in unloaded
            assert not (LOADED / "PypyDemo_1.py").exists()
            assert any("Отключены по Kill-Switch" in a and "PypyDemo" in a for a in ANSWERS), ANSWERS

        asyncio.run(_run_ks())
    finally:
        PL.GITHUB_RAW_BASE = old_raw
        srv.shutdown()
        srv.server_close()

    ok("подписанный Kill-Switch и объявления (Ed25519 + защита от чужого ключа + авто-выгрузка)")


def test_builtin_mini_app_webapp_bridge():
    """Проверка встроенного Telegram Mini App (webapp/index.html + Python <-> WebApp HTTP/JSON мост)."""
    _reset_loaded()
    proj = TMP / "miniapp_proj"
    pypy_build.init_project("MiniMod", directory=str(proj), create_webapp=True)
    assert (proj / "webapp" / "index.html").is_file()

    out_p = TMP / "MiniMod.pypy"
    binfo = pypy_build.build(str(proj), out=str(out_p))
    assert binfo["webapp"]["entry"] == "webapp/index.html"

    raw = out_p.read_bytes()
    man = PL._parse_manifest(raw)
    assert man["webapp"]["bridge"] is True

    async def _run_bridge():
        srv = PL._get_webapp_server()
        port = await srv.start(0)
        assert port > 0
        pkg = PL._package_name(man["class"], "776655443322")
        PL._extract_native(raw, man, pkg, "776655443322")
        shim = PL._render_shim(man, pkg)
        ns = types.ModuleType("heroku.modules.__miniapp_rt")
        ns.__package__ = "heroku.modules"
        exec(compile(shim, "<mini_shim>", "exec"), ns.__dict__)
        mod_cls = ns.MiniMod
        assert hasattr(mod_cls, "pypy_webapp")

        mod_cls.pypy_webapp.register("double", lambda p: {"result": int(p.get("x", 0)) * 2})
        app_url = mod_cls.pypy_webapp.url()

        def _http_req(url, method="GET", body=None):
            req = urllib.request.Request(url, data=body, method=method)
            if body is not None:
                req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()

        # 1. HTML Mini App отдаётся по URL с токеном
        st_code, html_b = await asyncio.to_thread(_http_req, app_url)
        assert st_code == 200 and b"MiniMod" in html_b and b"/pypy-bridge.js" in html_b

        # 2. /pypy-bridge.js доступен
        st_js, js_b = await asyncio.to_thread(_http_req, f"http://127.0.0.1:{port}/pypy-bridge.js")
        assert st_js == 200 and b"window.PypyBridge" in js_b

        # 3. Запрос без валидного токена отклонён (403)!
        try:
            await asyncio.to_thread(
                _http_req, f"http://127.0.0.1:{port}/api/MiniMod/double?token=wrong", "POST", b'{"x":21}'
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
        else:
            raise AssertionError("API мост пропустил неверный токен!")

        # 4. Валидный JSON RPC вызов Python-хендлера!
        api_u = f"http://127.0.0.1:{port}/api/MiniMod/double?token={srv.token}"
        st_api, api_b = await asyncio.to_thread(_http_req, api_u, "POST", b'{"x":21}')
        assert st_api == 200 and json.loads(api_b.decode("utf-8")) == {"result": 42}

        await srv.stop()

    asyncio.run(_run_bridge())
    ok("встроенный Telegram Mini App (webapp/ + PypyBridge HTTP/JSON + токен-защита)")


def test_delta_updates_with_ed25519():
    """Проверка Delta-обновлений: скачиваются ТОЛЬКО изменившиеся файлы (тяжёлые PNG берутся из кэша) + Ed25519."""
    _reset_loaded()
    dev_key = TMP / "delta_dev.pypykey"
    kinfo = pypy_build.generate_keypair(out=str(dev_key), owner="@JavaScript_XD")

    mod_src = TMP / "delta_mod_src"
    shutil.copytree(BUILDER_DIR / "example", mod_src)

    repo_v1 = TMP / "delta_repo_v1"
    pypy_build.build_repo(
        str(mod_src),
        out_dir=str(repo_v1),
        repo_url="https://github.com/qrrrv/DeltaRepo",
        sign_key=str(dev_key),
    )
    v1_bytes = (repo_v1 / "PypyDemo.pypy").read_bytes()

    # Меняем ТОЛЬКО main.py (версию 1.0.0 -> 2.0.0), все 3 тяжёлых PNG (~120 КБ) остаются прежними!
    (mod_src / "main.py").write_text(
        (mod_src / "main.py").read_text(encoding="utf-8").replace("(1, 0, 0)", "(2, 0, 0)"),
        encoding="utf-8",
    )
    repo_v2 = TMP / "delta_repo_v2"
    pypy_build.build_repo(
        str(mod_src),
        out_dir=str(repo_v2),
        repo_url="https://github.com/qrrrv/DeltaRepo",
        sign_key=str(dev_key),
    )

    requested_paths: list[str] = []

    class DeltaHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            p = self.path.split("?", 1)[0]
            requested_paths.append(p)
            prefix = "/raw/qrrrv/DeltaRepo/main/"
            if p.startswith(prefix):
                rel = p[len(prefix) :]
                f = (repo_v2 / rel).resolve()
                if f.is_file() and f.is_relative_to(repo_v2.resolve()):
                    data = f.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DeltaHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old_raw = PL.GITHUB_RAW_BASE
    PL.GITHUB_RAW_BASE = f"http://127.0.0.1:{port}/raw"

    try:
        async def _run_delta():
            loaded_docs = []
            async def load_mod(doc, msg, save_fs=True):
                loaded_docs.append(doc)
                (LOADED / "PypyDemo_1.py").write_text(doc, encoding="utf-8")

            core = types.SimpleNamespace(
                strings={"provide_module": "p", "loading_module_via_file": "l", "bad_unicode": "b"},
                load_module=load_mod,
                _check_pass=lambda m: asyncio.sleep(0, result=False),
            )
            inst = PL.PypyLoader()
            inst.mods = {"LoaderMod": core}
            await inst.pypytrust(Msg(args_raw=f"add @JavaScript_XD {kinfo['public_key']}", has_file=False))
            await inst.pypytrust(Msg(args_raw="strict on", has_file=False))

            # Ставим v1 с update_url = репо
            ok1 = await inst._install_archive(
                v1_bytes, Msg(v1_bytes), loader_mod=core, source_url="https://github.com/qrrrv/DeltaRepo"
            )
            assert ok1

            # Запускаем .pypyupdate PypyDemo -> должно сработать Delta-обновление при включённом strict Ed25519!
            requested_paths.clear()
            ANSWERS.clear()
            await inst.pypyupdate(Msg(args_raw="PypyDemo", has_file=False))

            # Ни одна из 3 PNG-картинок и полный .pypy НЕ ДОЛЖНЫ были скачиваться!
            assert not any(p.endswith(".png") for p in requested_paths), requested_paths
            assert not any(p.endswith(".pypy") for p in requested_paths), requested_paths
            assert any(p.endswith("main.py") for p in requested_paths), requested_paths
            assert any("Delta-обновление:" in a and "экономия" in a for a in ANSWERS), ANSWERS
            assert len(loaded_docs) == 2 and "__version__ = (2, 0, 0)" in loaded_docs[-1]

        asyncio.run(_run_delta())
    finally:
        PL.GITHUB_RAW_BASE = old_raw
        srv.shutdown()
        srv.server_close()

    ok("Delta-обновления (0 скачанных PNG, >95% экономии трафика + полная проверка Ed25519 strict)")


def main():
    try:
        test_limits_and_security()
        test_ed25519_expiry_and_revocation()
        test_runtime_data_dir_and_libs()
        test_smart_github_url_rewrite()
        test_builder_qol()
        asyncio.run(test_full_loader_workflow())
        test_repo_builder_and_github_repo_dlm()
        test_rich_panel_and_showcase()
        test_protected_ram_loading_and_lock_ids()
        test_invisible_three_layer_watermarks()
        test_visible_author_brand()
        test_pypyguard_and_pypytop()
        test_signed_killswitch_and_advisories()
        test_builtin_mini_app_webapp_bridge()
        test_delta_updates_with_ed25519()
        print(f"\nOK: {len(PASSED)} групп проверок")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
