#!/usr/bin/env python3
"""Полные офлайн-тесты PypyBuilder v0.6.0 и PypyLoader v1.4.0 (Heroku НЕ нужен).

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
import time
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


def main():
    try:
        test_limits_and_security()
        test_ed25519_expiry_and_revocation()
        test_runtime_data_dir_and_libs()
        test_smart_github_url_rewrite()
        test_builder_qol()
        asyncio.run(test_full_loader_workflow())
        test_repo_builder_and_github_repo_dlm()
        print(f"\nOK: {len(PASSED)} групп проверок")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
