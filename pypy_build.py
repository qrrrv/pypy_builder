#!/usr/bin/env python3
"""pypy_build.py — SDK для .pypy-модулей Heroku Userbot: сборка, подпись Ed25519, инспекция и распаковка.

Два формата сборки:

* native (по умолчанию) — настоящий zip-архив .pypy с исходниками, ассетами,
  опциональной папкой libs/ и манифестом (плюс опциональная Ed25519-подпись).
* wrapper — self-extracting Python-файл с base64(zip) внутри для стокового .lm.

Подкоманды CLI:
  pypy_build.py <source> [флаги]         # сборка (совместимость со старым вызовом)
  pypy_build.py build <source> ...       # сборка (--sign-key, --expires-in, --revoke-url, --optimize-assets, --version-from-git)
  pypy_build.py repo <source> ...        # собрать готовый GitHub-репо (<Mod>.pypy + <Mod>.py + pypy.json + full.txt + --zip)
  pypy_build.py init [Name] ...          # создать скелет модуля (без имени — интерактивный режим)
  pypy_build.py doctor <source>          # проверка проекта без исполнения
  pypy_build.py test <source> ...        # локальные команды и сценарии
  pypy_build.py dev <source> ...         # повтор сценария при изменениях
  pypy_build.py config [show|set|unset]  # глобальный конфиг ~/.config/pypy_builder/config.json
  pypy_build.py brand [show|set|init]    # видимый авторский бренд/бейдж (вшивается в подпись)
  pypy_build.py advisory -k <key> ...    # подписанные объявления и Kill-Switch для pypy.json
  pypy_build.py keygen [-o keyfile]      # сгенерировать Ed25519 ключ разработчика
  pypy_build.py sign <file.pypy> ...     # подписать нативный .pypy (со сроком жизни/revoke_url)
  pypy_build.py verify <file.pypy> ...   # проверить подпись, срок жизни и список отзыва
  pypy_build.py revoke ...               # создать/обновить подписанный список отозванных ключей
  pypy_build.py verify-revocations <f>   # проверить подписанный список отозванных ключей
  pypy_build.py inspect <file.pypy>      # инспекция архива (подпись, срок, файлы, команды, AST)
  pypy_build.py check-wm <target> ...    # проверить невидимые вотермарки (ZW / PNG LSB / AST)
  pypy_build.py unpack <file.pypy>       # безопасная распаковка .pypy (с --key для --protect)
"""

from __future__ import annotations

import argparse
import ast
import base64
import datetime
import fnmatch
import hashlib
import hmac
import struct
import zlib
import io
import json
import keyword
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import textwrap
import tokenize
import tempfile
import urllib.parse
import zipfile
from pathlib import Path, PurePosixPath

TOOL_VERSION = "0.10.2"

NATIVE_FORMAT = "heroku-pypy"
NATIVE_FORMAT_VERSION = 1
NATIVE_MANIFEST_NAME = "_pypy_manifest.json"
REPO_MANIFEST_FORMAT = "heroku-pypy-repo"
REPO_MANIFEST_VERSION = 1
REPO_MANIFEST_NAME = "pypy.json"
REPO_INDEX_NAME = "full.txt"
PROTECTED_PAYLOAD_NAME = "_pypy_protected.bin"
PROTECTED_MAGIC = b"PYPYPROT1\x00"
PROTECTED_VERSION = 1
WM_PREFIX = "PYWM1"
WM_SIG_DOMAIN = "pypy-wm-v1"
WM_PNG_MAGIC = b"PYWM1\x00"
ZW_ALPHABET = ("\u200b", "\u200c", "\u200d", "\u2060")
ZW_START = "\u2060\u200b\u200d\u200c\u2060"
ZW_END = "\u2060\u200c\u200d\u200b\u2060"
FP_FORMAT = "heroku-pypy-fingerprint"
FP_VERSION = 1
BRAND_FILE_NAME = "brand.json"
BRAND_FIELDS = ("name", "badge", "emoji_id", "tagline", "channel", "accent", "footer")
ADVISORY_FORMAT = "heroku-pypy-advisory"
ADVISORY_VERSION = 1
ADVISORY_DOMAIN = "heroku-pypy-advisory-v1"
WEBAPP_DIR_NAME = "webapp"
WEBAPP_ENTRY_NAME = "webapp/index.html"
DELTA_DIR_NAME = "delta"
PYPYIGNORE_NAME = ".pypyignore"
REQUIREMENTS_NAME = "requirements.txt"
SIG_DOMAIN = "heroku-pypy-sig-v1"
SIG_DOMAIN_V2 = "heroku-pypy-sig-v2"
REVOKE_FORMAT = "heroku-pypy-revocations"
REVOKE_FORMAT_VERSION = 1
REVOKE_DOMAIN = "heroku-pypy-revoke-v1"
MAX_REVOCATION_BYTES = 256 * 1024
EXPIRY_WARN_SECONDS = 14 * 86400
FUTURE_SKEW_TOLERANCE = 300
OPTIMIZE_MAX_DIM = 2048
OPTIMIZABLE_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
CONFIG_KEYS = {
    "sign_key": "PYPY_SIGN_KEY",
    "owner": "PYPY_OWNER",
    "revoke_url": "PYPY_REVOKE_URL",
    "out_dir": "PYPY_OUT_DIR",
    "expires_in": "PYPY_EXPIRES_IN",
    "optimize_assets": "PYPY_OPTIMIZE_ASSETS",
    "brand_name": "PYPY_BRAND_NAME",
    "brand_badge": "PYPY_BRAND_BADGE",
    "brand_emoji_id": "PYPY_BRAND_EMOJI_ID",
    "brand_tagline": "PYPY_BRAND_TAGLINE",
    "brand_channel": "PYPY_BRAND_CHANNEL",
    "brand_accent": "PYPY_BRAND_ACCENT",
    "brand_footer": "PYPY_BRAND_FOOTER",
}
KEY_TYPE_PRIVATE = "pypy-ed25519-private"

IGNORE_DIRS = {
    "__pycache__",
    "venv",
    "env",
    "node_modules",
}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".pypy", ".pyz", ".pypykey", ".pypypack"}

# Лимиты безопасности — держи в синхроне с PypyLoader.py: всё, что больше,
# загрузчик на Heroku всё равно отклонит, лучше узнать об этом при сборке.
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024  # сам .pypy-файл
MAX_FILES = 300  # файлов внутри архива
MAX_FILE_UNPACKED = 32 * 1024 * 1024  # один файл
MAX_TOTAL_UNPACKED = 64 * 1024 * 1024  # все файлы вместе
MAX_MANIFEST_BYTES = 256 * 1024  # _pypy_manifest.json
COPY_CHUNK = 64 * 1024

# Комментарии-метаданные, которые загрузчик Heroku читает из исходника модуля.
META_RE = re.compile(
    r"^#\s*(?:meta\s+\w+:|scope:|requires:|packages:|packurl:)",
    re.IGNORECASE,
)
REQUIRES_LINE_RE = re.compile(r"^#\s*requires:\s*(.*)$", re.IGNORECASE)
META_UPDATE_URL_RE = re.compile(
    r"^#\s*meta\s+update_url:\s*(\S+)\s*$", re.IGNORECASE
)
META_REVOKE_URL_RE = re.compile(
    r"^#\s*meta\s+revoke_url:\s*(\S+)\s*$", re.IGNORECASE
)
META_BANNER_RE = re.compile(
    r"^#\s*meta\s+banner:\s*(\S+)\s*$", re.IGNORECASE
)
META_BRAND_RE = re.compile(
    r"^#\s*meta\s+brand_(name|badge|emoji_id|tagline|channel|accent|footer):\s*(.+?)\s*$",
    re.IGNORECASE,
)

SUBCOMMANDS = {
    "skill",
    "self-update",
    "toolchains",
    "pack",
    "lib",
    "build",
    "doctor",
    "test",
    "dev",
    "repo",
    "init",
    "config",
    "inspect",
    "unpack",
    "keygen",
    "sign",
    "verify",
    "revoke",
    "verify-revocations",
    "check-wm",
    "brand",
    "advisory",
}


class BuildError(RuntimeError):
    """Ошибка сборки, подписи, инспекции или распаковки .pypy."""


# --- Pure-Python RFC 8032 Ed25519 (zero external dependencies) --------------
_ED_P = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_recover_x(y: int, sign: int) -> int | None:
    if y >= _ED_P:
        return None
    x2 = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P) % _ED_P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_ED_P + 3) // 8, _ED_P)
    if (x * x - x2) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    if (x * x - x2) % _ED_P != 0:
        return None
    if (x & 1) != sign:
        x = _ED_P - x
    return x


_ED_GY = (4 * pow(5, _ED_P - 2, _ED_P)) % _ED_P
_ED_GX = _ed_recover_x(_ED_GY, 0)
_ED_G = (_ED_GX, _ED_GY, 1, (_ED_GX * _ED_GY) % _ED_P)
_ED_ZERO = (0, 1, 1, 0)


def _ed_point_add(p_pt, q_pt):
    x1, y1, z1, t1 = p_pt
    x2, y2, z2, t2 = q_pt
    a = ((y1 - x1) * (y2 - x2)) % _ED_P
    b = ((y1 + x1) * (y2 + x2)) % _ED_P
    c = (2 * _ED_D * t1 * t2) % _ED_P
    d = (2 * z1 * z2) % _ED_P
    e = (b - a) % _ED_P
    f = (d - c) % _ED_P
    g = (d + c) % _ED_P
    h = (b + a) % _ED_P
    return (
        (e * f) % _ED_P,
        (g * h) % _ED_P,
        (f * g) % _ED_P,
        (e * h) % _ED_P,
    )


def _ed_point_mul(scalar: int, pt):
    acc = _ED_ZERO
    while scalar > 0:
        if scalar & 1:
            acc = _ed_point_add(acc, pt)
        pt = _ed_point_add(pt, pt)
        scalar >>= 1
    return acc


def _ed_point_encode(pt) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, _ED_P - 2, _ED_P)
    x = (x * zi) % _ED_P
    y = (y * zi) % _ED_P
    bits = y | ((x & 1) << 255)
    return bits.to_bytes(32, "little")


def _ed_point_decode(data: bytes):
    if len(data) != 32:
        return None
    bits = int.from_bytes(data, "little")
    y = bits & ((1 << 255) - 1)
    sign = bits >> 255
    x = _ed_recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _ED_P)


def _ed_point_equal(p_pt, q_pt) -> bool:
    return (
        (p_pt[0] * q_pt[2] - q_pt[0] * p_pt[2]) % _ED_P == 0
        and (p_pt[1] * q_pt[2] - q_pt[1] * p_pt[2]) % _ED_P == 0
    )


def ed25519_public_key(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 seed должен быть ровно 32 байта")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return _ed_point_encode(_ed_point_mul(a, _ED_G))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 seed должен быть ровно 32 байта")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = h[32:]
    pub = _ed_point_encode(_ed_point_mul(a, _ED_G))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ED_L
    r_enc = _ed_point_encode(_ed_point_mul(r, _ED_G))
    k = (
        int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little")
        % _ED_L
    )
    s = (r + k * a) % _ED_L
    return r_enc + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    pub_pt = _ed_point_decode(public_key)
    r_pt = _ed_point_decode(signature[:32])
    if pub_pt is None or r_pt is None:
        return False
    s_val = int.from_bytes(signature[32:], "little")
    if s_val >= _ED_L:
        return False
    k_val = (
        int.from_bytes(
            hashlib.sha512(signature[:32] + public_key + message).digest(),
            "little",
        )
        % _ED_L
    )
    lhs = _ed_point_mul(s_val, _ED_G)
    rhs = _ed_point_add(r_pt, _ed_point_mul(k_val, pub_pt))
    return _ed_point_equal(lhs, rhs)


def _decode_ed25519_pubkey(b64_text: str) -> tuple[bytes, str, str]:
    try:
        raw = base64.b64decode(b64_text.strip(), validate=True)
    except Exception as exc:
        raise BuildError(f"Некорректный base64 публичного ключа: {exc}") from exc
    if len(raw) != 32 or _ed_point_decode(raw) is None:
        raise BuildError("Невалидный публичный ключ Ed25519 (ожидалось 32 байта в base64)")
    return raw, base64.b64encode(raw).decode("ascii"), hashlib.sha256(raw).hexdigest()[:16]


def _config_path() -> Path:
    env = os.environ.get("PYPY_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "pypy_builder" / "config.json"


def load_config() -> dict:
    path = _config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(data: dict) -> Path:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _get_effective_setting(key: str, cli_value=None):
    if cli_value is not None:
        return cli_value
    env_name = CONFIG_KEYS.get(key)
    if env_name and os.environ.get(env_name) not in (None, ""):
        val = os.environ[env_name].strip()
        if key == "optimize_assets":
            return val.lower() in {"1", "true", "yes", "on"}
        return val
    cfg = load_config()
    if key in cfg and cfg[key] not in (None, ""):
        val = cfg[key]
        if key == "optimize_assets":
            if isinstance(val, bool):
                return val
            return str(val).strip().lower() in {"1", "true", "yes", "on"}
        return val
    return None


def _parse_version_tag(tag: str) -> tuple[int, ...] | str:
    cleaned = tag.strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", cleaned)
    if match:
        parts = [int(p) for p in match.groups() if p is not None]
        if len(parts) == 1:
            parts.append(0)
        return tuple(parts)
    return cleaned


def _get_version_from_git(root: Path) -> tuple[int, ...] | str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "describe", "--tags", "--abbrev=0"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return _parse_version_tag(res.stdout.strip())


def _optimize_assets_in_place(files: dict[str, bytes]) -> tuple[dict[str, bytes], int, list[str]]:
    warnings: list[str] = []
    try:
        from PIL import Image
    except ImportError:
        warnings.append("Pillow не установлен — --optimize-assets пропущен (pip install pillow)")
        return files, 0, warnings

    updated = dict(files)
    saved_total = 0
    for name, data in files.items():
        parts = PurePosixPath(name).parts
        if not parts or parts[0] != "assets":
            continue
        suffix = PurePosixPath(name).suffix.lower()
        if suffix not in OPTIMIZABLE_IMAGE_SUFFIXES:
            continue
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.load()
                if max(img.size) > OPTIMIZE_MAX_DIM:
                    img.thumbnail((OPTIMIZE_MAX_DIM, OPTIMIZE_MAX_DIM), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                if suffix == ".png":
                    img.save(buf, format="PNG", optimize=True)
                elif suffix in {".jpg", ".jpeg"}:
                    if img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    img.save(buf, format="JPEG", quality=85, optimize=True)
                elif suffix == ".webp":
                    img.save(buf, format="WEBP", quality=85, method=4)
                opt_bytes = buf.getvalue()
                if opt_bytes and len(opt_bytes) < len(data):
                    saved_total += len(data) - len(opt_bytes)
                    updated[name] = opt_bytes
        except Exception:
            continue
    return updated, saved_total, warnings


def _parse_iso_utc(value: str) -> datetime.datetime:
    if not isinstance(value, str):
        raise BuildError("Ожидалась строка даты ISO-8601")
    text = value.strip()
    if not text:
        raise BuildError("Пустая дата")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError as exc:
        raise BuildError(f"Некорректная дата ISO-8601: {value!r}") from exc
    if dt.tzinfo is None:
        raise BuildError(
            f"Дата {value!r} должна содержать часовой пояс (например, Z или +00:00)"
        )
    return dt.astimezone(datetime.timezone.utc)


def _format_iso_utc(dt: datetime.datetime | None = None) -> str:
    cur = datetime.datetime.now(datetime.timezone.utc) if dt is None else dt.astimezone(datetime.timezone.utc)
    return cur.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_duration_short(seconds: float) -> str:
    secs = max(0, int(seconds))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days >= 1:
        return f"{days} дн."
    if hours >= 1:
        return f"{hours} ч."
    return f"{max(1, mins)} мин."


def _parse_duration(spec: str) -> datetime.timedelta:
    match = re.fullmatch(r"\s*(\d+)\s*([mhdwy])\s*", spec.lower())
    if not match:
        raise BuildError(
            f"Неверный формат длительности {spec!r}. Примеры: 30m, 12h, 90d, 2w, 1y."
        )
    value = int(match.group(1))
    unit = match.group(2)
    if value <= 0:
        raise BuildError("Длительность срока жизни подписи должна быть > 0.")
    mult = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "y": 365 * 86400}[unit]
    return datetime.timedelta(seconds=value * mult)


def _resolve_expiry(
    *,
    signed_dt: datetime.datetime,
    expires_in: str | None = None,
    expires_at: str | None = None,
) -> str | None:
    if expires_in and expires_at:
        raise BuildError("Укажи либо --expires-in, либо --expires-at, не оба сразу.")
    if expires_in:
        return _format_iso_utc(signed_dt + _parse_duration(expires_in))
    if expires_at:
        raw = expires_at.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            exp_dt = datetime.datetime.strptime(raw, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=datetime.timezone.utc
            )
        else:
            exp_dt = _parse_iso_utc(raw)
        if exp_dt <= signed_dt:
            raise BuildError(
                f"Дата истечения {_format_iso_utc(exp_dt)} должна быть позже "
                f"времени подписания {_format_iso_utc(signed_dt)}."
            )
        return _format_iso_utc(exp_dt)
    return None


def _canonical_signing_payload(
    manifest: dict,
    file_hashes: dict[str, str],
    *,
    use_v2: bool = False,
    signed_at: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
) -> bytes:
    signed_manifest = {
        "format": manifest.get("format"),
        "format_version": manifest.get("format_version"),
        "entry": manifest.get("entry"),
        "class": manifest.get("class"),
        "name": manifest.get("name"),
        "version_repr": manifest.get("version_repr"),
        "metadata": manifest.get("metadata") or [],
        "update_url": manifest.get("update_url"),
    }
    if manifest.get("protected") is not None:
        signed_manifest["protected"] = manifest["protected"]
    if manifest.get("brand") is not None:
        signed_manifest["brand"] = manifest["brand"]
    if manifest.get("webapp") is not None:
        signed_manifest["webapp"] = manifest["webapp"]
    if use_v2 or signed_at is not None or expires_at is not None or revoke_url is not None:
        payload = {
            "domain": SIG_DOMAIN_V2,
            "manifest": signed_manifest,
            "signature_meta": {
                "signed_at": signed_at,
                "expires_at": expires_at,
                "revoke_url": revoke_url,
            },
            "files": {k: file_hashes[k] for k in sorted(file_hashes)},
        }
    else:
        payload = {
            "domain": SIG_DOMAIN,
            "manifest": signed_manifest,
            "files": {k: file_hashes[k] for k in sorted(file_hashes)},
        }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _canonical_revocation_payload(rev_doc: dict) -> bytes:
    entries = []
    for item in rev_doc.get("revoked") or []:
        entries.append(
            {
                "key_id": item.get("key_id"),
                "public_key": item.get("public_key"),
                "revoked_at": item.get("revoked_at"),
                "reason": item.get("reason") or "",
            }
        )
    entries.sort(key=lambda x: (str(x["key_id"] or ""), str(x["revoked_at"] or "")))
    payload = {
        "domain": REVOKE_DOMAIN,
        "format": rev_doc.get("format"),
        "version": rev_doc.get("version"),
        "issuer_owner": rev_doc.get("issuer_owner"),
        "issuer_key_id": rev_doc.get("issuer_key_id"),
        "issuer_public_key": rev_doc.get("issuer_public_key"),
        "updated_at": rev_doc.get("updated_at"),
        "revoked": entries,
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _load_private_key(key_path: str) -> dict:
    path = Path(key_path).expanduser().resolve()
    if not path.is_file():
        raise BuildError(f"Файл ключа не найден: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise BuildError(f"Не удалось прочитать файл ключа {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("type") != KEY_TYPE_PRIVATE:
        raise BuildError(f"Файл {path} не является ключом PypyBuilder ({KEY_TYPE_PRIVATE})")
    try:
        seed = base64.b64decode(str(data.get("private_seed") or ""), validate=True)
    except Exception as exc:
        raise BuildError(f"Повреждён private_seed в {path}: {exc}") from exc
    if len(seed) != 32:
        raise BuildError(f"Неверная длина private_seed в {path}")
    pub_bytes = ed25519_public_key(seed)
    pub_b64 = base64.b64encode(pub_bytes).decode("ascii")
    key_id = hashlib.sha256(pub_bytes).hexdigest()[:16]
    owner = str(data.get("owner") or "").strip() or "@developer"
    return {
        "seed": seed,
        "public_bytes": pub_bytes,
        "public_key": pub_b64,
        "key_id": key_id,
        "owner": owner,
    }


def generate_keypair(
    *,
    out: str = "pypy_dev.pypykey",
    owner: str = "@JavaScript_XD",
    force: bool = False,
) -> dict:
    """Генерирует новую пару ключей Ed25519 и сохраняет приватный ключ с правами 0600."""
    target = Path(out).expanduser().resolve()
    if target.exists() and not force:
        raise BuildError(
            f"Файл ключа {target} уже существует. Укажи другое имя (-o) или --force."
        )
    seed = secrets.token_bytes(32)
    pub_bytes = ed25519_public_key(seed)
    pub_b64 = base64.b64encode(pub_bytes).decode("ascii")
    seed_b64 = base64.b64encode(seed).decode("ascii")
    key_id = hashlib.sha256(pub_bytes).hexdigest()[:16]

    key_data = {
        "type": KEY_TYPE_PRIVATE,
        "version": 1,
        "owner": owner.strip() or "@developer",
        "key_id": key_id,
        "public_key": pub_b64,
        "private_seed": seed_b64,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(key_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return {
        "path": target,
        "owner": key_data["owner"],
        "key_id": key_id,
        "public_key": pub_b64,
    }


def _sign_manifest_and_files(
    manifest: dict,
    files: dict[str, bytes],
    key_info: dict,
    *,
    signed_at: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
    legacy_v1: bool = False,
) -> dict:
    file_hashes = {
        name: hashlib.sha256(data).hexdigest()
        for name, data in files.items()
        if name != NATIVE_MANIFEST_NAME
    }
    if legacy_v1:
        msg = _canonical_signing_payload(manifest, file_hashes)
        sig_block = {
            "alg": "ed25519",
            "owner": key_info["owner"],
            "key_id": key_info["key_id"],
            "public_key": key_info["public_key"],
            "sig": base64.b64encode(ed25519_sign(key_info["seed"], msg)).decode("ascii"),
        }
    else:
        signed_ts = _format_iso_utc() if signed_at is None else signed_at
        _parse_iso_utc(signed_ts)
        if expires_at is not None:
            exp_dt = _parse_iso_utc(expires_at)
            if exp_dt <= _parse_iso_utc(signed_ts):
                raise BuildError("expires_at должен быть позже signed_at.")
        norm_rev = _validate_http_url(revoke_url) if revoke_url else None
        msg = _canonical_signing_payload(
            manifest,
            file_hashes,
            use_v2=True,
            signed_at=signed_ts,
            expires_at=expires_at,
            revoke_url=norm_rev,
        )
        sig_block = {
            "alg": "ed25519",
            "sig_version": 2,
            "owner": key_info["owner"],
            "key_id": key_info["key_id"],
            "public_key": key_info["public_key"],
            "signed_at": signed_ts,
            "expires_at": expires_at,
            "revoke_url": norm_rev,
            "sig": base64.b64encode(ed25519_sign(key_info["seed"], msg)).decode("ascii"),
        }
    signed = dict(manifest)
    signed["signature"] = sig_block
    return signed


def verify_revocation_list(
    list_path: str,
    *,
    expected_pubkey_b64: str | None = None,
    key_path: str | None = None,
) -> dict:
    path = Path(list_path).expanduser().resolve()
    if not path.is_file():
        raise BuildError(f"Файл списка отзыва не найден: {path}")
    raw = path.read_bytes()
    if len(raw) > MAX_REVOCATION_BYTES:
        raise BuildError(f"Файл списка отзыва больше {MAX_REVOCATION_BYTES // 1024} КБ")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuildError(f"Некорректный JSON списка отзыва: {exc}") from exc
    if not isinstance(doc, dict):
        raise BuildError("Список отзыва не является JSON-объектом")
    if doc.get("format") != REVOKE_FORMAT or doc.get("version") != REVOKE_FORMAT_VERSION:
        raise BuildError("Неизвестный формат или версия списка отзыва")

    issuer_pub_b64 = doc.get("issuer_public_key")
    issuer_kid_claimed = doc.get("issuer_key_id")
    issuer_owner = str(doc.get("issuer_owner") or "").strip() or "unknown"
    updated_at = doc.get("updated_at")
    revoked_list = doc.get("revoked")
    sig_obj = doc.get("signature")
    if not isinstance(issuer_pub_b64, str) or not isinstance(sig_obj, dict):
        raise BuildError("В списке отзыва нет ключа или подписи издателя")
    if sig_obj.get("alg") != "ed25519" or not isinstance(sig_obj.get("sig"), str):
        raise BuildError("Неподдерживаемый алгоритм подписи списка отзыва")
    if not isinstance(updated_at, str):
        raise BuildError("В списке отзыва отсутствует поле updated_at")
    _parse_iso_utc(updated_at)
    if not isinstance(revoked_list, list):
        raise BuildError("Поле revoked должно быть списком")

    pub_bytes, canonical_pub, issuer_kid = _decode_ed25519_pubkey(issuer_pub_b64)
    if (
        isinstance(issuer_kid_claimed, str)
        and issuer_kid_claimed
        and issuer_kid_claimed != issuer_kid
    ):
        raise BuildError("issuer_key_id не совпадает с issuer_public_key")

    expected_pub = expected_pubkey_b64
    if key_path:
        expected_pub = _load_private_key(key_path)["public_key"]
    if expected_pub:
        _, exp_pub, exp_kid = _decode_ed25519_pubkey(expected_pub)
        if canonical_pub != exp_pub:
            raise BuildError(
                f"Список подписан ключом {issuer_kid}, а ожидался {exp_kid}"
            )
    try:
        sig_bytes = base64.b64decode(sig_obj["sig"].strip(), validate=True)
    except Exception as exc:
        raise BuildError(f"Повреждена подпись списка отзыва: {exc}") from exc
    if len(sig_bytes) != 64:
        raise BuildError("Неверная длина подписи Ed25519 в списке отзыва")

    normalized_entries: list[dict] = []
    for item in revoked_list:
        if not isinstance(item, dict):
            raise BuildError("Запись в revoked должна быть объектом")
        kid = item.get("key_id")
        if not isinstance(kid, str) or not re.fullmatch(r"[0-9a-f]{16}", kid.lower()):
            raise BuildError(f"Некорректный key_id в списке отзыва: {kid!r}")
        kid = kid.lower()
        canonical_r_pub = None
        if item.get("public_key") is not None:
            if not isinstance(item["public_key"], str):
                raise BuildError("public_key в записи отзыва должен быть строкой")
            _, canonical_r_pub, derived_kid = _decode_ed25519_pubkey(item["public_key"])
            if derived_kid != kid:
                raise BuildError(f"public_key не совпадает с key_id {kid}")
        revoked_at = item.get("revoked_at")
        if not isinstance(revoked_at, str):
            raise BuildError(f"Отсутствует revoked_at для {kid}")
        _parse_iso_utc(revoked_at)
        normalized_entries.append(
            {
                "key_id": kid,
                "public_key": canonical_r_pub,
                "revoked_at": revoked_at.strip(),
                "reason": str(item.get("reason") or "").strip(),
            }
        )

    if not ed25519_verify(pub_bytes, _canonical_revocation_payload(doc), sig_bytes):
        raise BuildError("Подпись списка отзыва НЕДЕЙСТВИТЕЛЬНА!")
    return {
        "path": path,
        "issuer_owner": issuer_owner,
        "issuer_key_id": issuer_kid,
        "issuer_public_key": canonical_pub,
        "updated_at": updated_at.strip(),
        "entries": normalized_entries,
    }


def create_revocation_list(
    *,
    issuer_key_path: str,
    out: str = "revocations.json",
    revoke_key_path: str | None = None,
    revoke_id: str | None = None,
    revoke_pubkey: str | None = None,
    reason: str = "key compromised or rotated",
    existing_list: str | None = None,
    append: bool = False,
) -> dict:
    issuer = _load_private_key(issuer_key_path)
    out_path = Path(out).expanduser().resolve()
    target_kid: str
    target_pub: str | None = None
    if revoke_key_path:
        rk = _load_private_key(revoke_key_path)
        target_kid = rk["key_id"]
        target_pub = rk["public_key"]
    elif revoke_pubkey:
        _rp, target_pub, target_kid = _decode_ed25519_pubkey(revoke_pubkey)
    elif revoke_id:
        cleaned = revoke_id.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{16}", cleaned):
            raise BuildError(
                f"Неверный формат key_id {revoke_id!r} (нужно 16 hex-символов)."
            )
        target_kid = cleaned
    else:
        target_kid = issuer["key_id"]
        target_pub = issuer["public_key"]

    entries_by_id: dict[str, dict] = {}
    merge_path = existing_list or (str(out_path) if append and out_path.is_file() else None)
    if merge_path:
        existing = verify_revocation_list(
            merge_path, expected_pubkey_b64=issuer["public_key"]
        )
        for item in existing["entries"]:
            entries_by_id[item["key_id"]] = item

    now_iso = _format_iso_utc()
    entries_by_id[target_kid] = {
        "key_id": target_kid,
        "public_key": target_pub,
        "revoked_at": now_iso,
        "reason": reason.strip() or "revoked",
    }
    sorted_entries = sorted(
        entries_by_id.values(), key=lambda x: (x["key_id"], x["revoked_at"])
    )
    doc = {
        "format": REVOKE_FORMAT,
        "version": REVOKE_FORMAT_VERSION,
        "issuer_owner": issuer["owner"],
        "issuer_key_id": issuer["key_id"],
        "issuer_public_key": issuer["public_key"],
        "updated_at": now_iso,
        "revoked": sorted_entries,
    }
    sig_bytes = ed25519_sign(issuer["seed"], _canonical_revocation_payload(doc))
    doc["signature"] = {
        "alg": "ed25519",
        "sig": base64.b64encode(sig_bytes).decode("ascii"),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "output": out_path,
        "issuer_owner": issuer["owner"],
        "issuer_key_id": issuer["key_id"],
        "issuer_public_key": issuer["public_key"],
        "revoked_key_id": target_kid,
        "total_entries": len(sorted_entries),
        "updated_at": now_iso,
    }


def _verify_native_zip_signature(
    zip_bytes: bytes,
    manifest: dict,
    expected_pubkey_b64: str | None = None,
    *,
    revoked_entries: list[dict] | None = None,
    now: float | None = None,
) -> dict:
    sig_obj = manifest.get("signature")
    if sig_obj is None:
        return {"status": "unsigned", "reason": "архив без цифровой подписи"}
    if not isinstance(sig_obj, dict) or sig_obj.get("alg") != "ed25519":
        return {"status": "invalid", "reason": "неизвестный алгоритм подписи"}

    pub_b64 = sig_obj.get("public_key")
    sig_b64 = sig_obj.get("sig")
    owner = str(sig_obj.get("owner") or "").strip() or "unknown"
    if not isinstance(pub_b64, str) or not isinstance(sig_b64, str):
        return {"status": "invalid", "reason": "неполный блок подписи"}

    try:
        pub_bytes, canonical_pub, key_id = _decode_ed25519_pubkey(pub_b64)
        sig_bytes = base64.b64decode(sig_b64.strip(), validate=True)
    except Exception as exc:
        return {"status": "invalid", "reason": f"повреждён ключ/подпись: {exc}"}
    if len(sig_bytes) != 64:
        return {"status": "invalid", "reason": "неверная длина подписи Ed25519"}
    claimed_kid = sig_obj.get("key_id")
    if isinstance(claimed_kid, str) and claimed_kid and claimed_kid != key_id:
        return {"status": "invalid", "reason": "key_id не совпадает с публичным ключом"}

    has_v2_fields = (
        sig_obj.get("sig_version") == 2
        or "signed_at" in sig_obj
        or "expires_at" in sig_obj
        or "revoke_url" in sig_obj
    )
    signed_at = sig_obj.get("signed_at")
    expires_at = sig_obj.get("expires_at")
    revoke_url = sig_obj.get("revoke_url")

    signed_dt = None
    expires_dt = None
    try:
        if signed_at is not None:
            if not isinstance(signed_at, str):
                raise BuildError("некорректный тип signed_at")
            signed_dt = _parse_iso_utc(signed_at)
        if expires_at is not None:
            if not isinstance(expires_at, str):
                raise BuildError("некорректный тип expires_at")
            expires_dt = _parse_iso_utc(expires_at)
        if signed_dt is not None and expires_dt is not None and expires_dt <= signed_dt:
            raise BuildError("expires_at должен быть позже signed_at")
        if revoke_url is not None:
            if not isinstance(revoke_url, str):
                raise BuildError("некорректный тип revoke_url")
            _validate_http_url(revoke_url)
    except BuildError as exc:
        return {"status": "invalid", "reason": str(exc)}

    file_hashes: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            if info.filename in file_hashes:
                return {"status": "invalid", "reason": f"дубликат файла {info.filename!r}"}
            buf = io.BytesIO()
            with archive.open(info, "r") as source:
                _copy_limited(source, buf, MAX_FILE_UNPACKED, info.filename)
            file_hashes[info.filename] = hashlib.sha256(buf.getvalue()).hexdigest()

    msg = _canonical_signing_payload(
        manifest,
        file_hashes,
        use_v2=has_v2_fields,
        signed_at=signed_at,
        expires_at=expires_at,
        revoke_url=revoke_url,
    )
    if not ed25519_verify(pub_bytes, msg, sig_bytes):
        return {
            "status": "invalid",
            "owner": owner,
            "key_id": key_id,
            "public_key": canonical_pub,
            "signed_at": signed_at,
            "expires_at": expires_at,
            "revoke_url": revoke_url,
            "reason": "подпись не совпадает с содержимым архива (файл или метаданные изменены!)",
        }

    now_ts = (
        datetime.datetime.now(datetime.timezone.utc).timestamp()
        if now is None
        else float(now)
    )
    common = {
        "owner": owner,
        "key_id": key_id,
        "public_key": canonical_pub,
        "signed_at": signed_at,
        "expires_at": expires_at,
        "revoke_url": revoke_url,
    }
    if signed_dt is not None and signed_dt.timestamp() > now_ts + FUTURE_SKEW_TOLERANCE:
        common["future_signed_at"] = True
    if expires_dt is not None:
        common["expires_in_seconds"] = expires_dt.timestamp() - now_ts

    if revoked_entries:
        for item in revoked_entries:
            if item.get("key_id") == key_id or (
                item.get("public_key") and item.get("public_key") == canonical_pub
            ):
                return {
                    **common,
                    "status": "revoked",
                    "revoked_at": item.get("revoked_at"),
                    "reason": str(item.get("reason") or "ключ отозван"),
                }
    if expires_dt is not None and now_ts > expires_dt.timestamp():
        return {
            **common,
            "status": "expired",
            "reason": f"срок действия подписи истёк {expires_at}",
        }
    if expected_pubkey_b64:
        _, exp_pub, exp_kid = _decode_ed25519_pubkey(expected_pubkey_b64)
        if canonical_pub != exp_pub:
            return {
                **common,
                "status": "key_mismatch",
                "reason": f"подпись верна, но ключ {key_id} не совпадает с ожидаемым {exp_kid}",
            }
    return {**common, "status": "valid"}


def sign_archive(
    archive_path: str,
    *,
    key_path: str,
    out: str | None = None,
    expires_in: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
) -> dict:
    fmt, _raw_file, zip_bytes, manifest = _load_pypy_zip(archive_path)
    if fmt != "native":
        raise BuildError("Подпись Ed25519 поддерживается только для нативных zip-архивов .pypy.")
    key_info = _load_private_key(key_path)
    signed_dt = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    signed_at_str = _format_iso_utc(signed_dt)
    resolved_exp = _resolve_expiry(
        signed_dt=signed_dt,
        expires_in=expires_in,
        expires_at=expires_at,
    )
    resolved_rev = (
        _validate_http_url(revoke_url)
        if revoke_url
        else _extract_meta_revoke_url(manifest.get("metadata") or [])
    )

    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            buf = io.BytesIO()
            with zf.open(info, "r") as source:
                _copy_limited(source, buf, MAX_FILE_UNPACKED, info.filename)
            files[info.filename] = buf.getvalue()

    signed_manifest = _sign_manifest_and_files(
        manifest,
        files,
        key_info,
        signed_at=signed_at_str,
        expires_at=resolved_exp,
        revoke_url=resolved_rev,
    )
    archive_files = dict(files)
    archive_files[NATIVE_MANIFEST_NAME] = json.dumps(
        signed_manifest, ensure_ascii=False, sort_keys=True, indent=2
    ).encode("utf-8")
    out_bytes = _make_zip(archive_files)
    _check_limits(archive_files, out_bytes)

    target = Path(out).expanduser().resolve() if out else Path(archive_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(out_bytes)
    return {
        "output": target,
        "class_name": signed_manifest.get("class"),
        "owner": key_info["owner"],
        "key_id": key_info["key_id"],
        "public_key": key_info["public_key"],
        "signed_at": signed_at_str,
        "expires_at": resolved_exp,
        "revoke_url": resolved_rev,
        "sha256": hashlib.sha256(out_bytes).hexdigest(),
    }


# --- Общие утилиты сборки ---------------------------------------------------
def _mb(size: int) -> str:
    return f"{size / 1048576:.1f}"


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / 1048576:.2f} МБ"


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise BuildError("update_url должен начинаться с http:// или https://")
    return cleaned


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BuildError(f"Файл {path} не в UTF-8: {exc}") from exc


def _is_module_base(base: ast.expr) -> bool:
    if isinstance(base, ast.Name):
        return base.id == "Module"
    if isinstance(base, ast.Attribute):
        return base.attr == "Module"
    return False


def _module_class_names(tree: ast.Module) -> list[str]:
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and any(
            _is_module_base(base) for base in node.bases
        ):
            names.append(node.name)
    return names


def _entry_has_module(entry: Path) -> bool:
    try:
        tree = ast.parse(_read_text(entry))
    except (BuildError, SyntaxError):
        return False
    return bool(_module_class_names(tree))


def _pick_entry(root: Path, entry_arg: str | None) -> Path:
    if entry_arg:
        entry = root / entry_arg
        if not entry.is_file():
            raise BuildError(f"Не найден входной файл: {entry}")
        if entry.parent.resolve() != root.resolve():
            raise BuildError(
                "--entry должен быть файлом в корне папки модуля "
                "(например, main.py), а не во вложенной папке."
            )
        if entry.suffix.lower() != ".py":
            raise BuildError("Входной файл должен иметь расширение .py")
        if entry.name == "__init__.py":
            raise BuildError(
                "Нельзя использовать __init__.py как входной файл: "
                "положи класс модуля в main.py."
            )
        return entry

    for name in ("main.py", "module.py"):
        candidate = root / name
        if candidate.is_file() and _entry_has_module(candidate):
            return candidate

    candidates = sorted(
        p
        for p in root.glob("*.py")
        if p.name != "__init__.py" and _entry_has_module(p)
    )
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        for path in (root / "main.py", root / "module.py"):
            if path.is_file():
                try:
                    ast.parse(_read_text(path), filename=path.name)
                except SyntaxError as exc:
                    raise BuildError(f"{path.name}:{exc.lineno}: {exc.msg}") from exc
        raise BuildError(
            "В корне папки не найден .py с классом-наследником loader.Module. "
            "Положи модуль в main.py или укажи --entry."
        )
    raise BuildError(
        "Найдено несколько файлов с классами модулей: "
        + ", ".join(p.name for p in candidates)
        + ". Укажи --entry."
    )


def _extract_meta(source: str, tree: ast.Module) -> list[str]:
    """Собирает # meta / # scope / # requires / # packages из шапки файла."""
    limit = 10**9
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            limit = node.lineno
            break

    result: list[str] = []
    seen: set[str] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT or tok.start[0] >= limit:
                continue
            line = tok.line.rstrip()
            if line[: tok.start[1]].strip():
                continue
            if not META_RE.match(tok.string.strip()):
                continue
            if line not in seen:
                seen.add(line)
                result.append(line)
    except (tokenize.TokenError, IndentationError):
        pass
    return result


def _extract_meta_update_url(meta_lines: list[str]) -> str | None:
    for line in meta_lines:
        match = META_UPDATE_URL_RE.match(line.strip())
        if match:
            return _validate_http_url(match.group(1))
    return None


def _extract_meta_revoke_url(meta_lines: list[str]) -> str | None:
    for line in meta_lines:
        match = META_REVOKE_URL_RE.match(line.strip())
        if match:
            return _validate_http_url(match.group(1))
    return None


def _read_requirements_txt(root: Path) -> tuple[list[str], list[str]]:
    """Читает requirements.txt из корня папки модуля, если он есть."""
    req_file = root / REQUIREMENTS_NAME
    if not req_file.is_file() or req_file.is_symlink():
        return [], []

    packages: list[str] = []
    warnings: list[str] = []
    text = _read_text(req_file)
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            warnings.append(
                f"{REQUIREMENTS_NAME}:{lineno}: опция {line!r} пропущена "
                "(в # requires: поддерживаются только имена/спецификации пакетов)"
            )
            continue
        if any(ch.isspace() for ch in line):
            warnings.append(
                f"{REQUIREMENTS_NAME}:{lineno}: пробелы в строке {line!r} — "
                "удали пробелы вокруг операторов версий, например pkg>=1.0"
            )
            line = re.sub(r"\s+", "", line)
        packages.append(line)
    return packages, warnings


def _merge_requires(meta_lines: list[str], extra_reqs: list[str]) -> list[str]:
    """Объединяет зависимости из # requires: и requirements.txt без дублей."""
    if not extra_reqs:
        return list(meta_lines)

    existing: list[str] = []
    seen_lower: set[str] = set()
    other_meta: list[str] = []
    insert_at: int | None = None

    for line in meta_lines:
        match = REQUIRES_LINE_RE.match(line.strip())
        if match:
            if insert_at is None:
                insert_at = len(other_meta)
            for token in match.group(1).split():
                key = token.lower()
                if key not in seen_lower:
                    seen_lower.add(key)
                    existing.append(token)
        else:
            other_meta.append(line)

    for token in extra_reqs:
        key = token.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            existing.append(token)

    req_line = "# requires: " + " ".join(existing)
    if insert_at is None:
        other_meta.append(req_line)
    else:
        other_meta.insert(insert_at, req_line)
    return other_meta


def _extract_version(tree: ast.Module) -> object | None:
    version: object | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "__version__" for t in targets):
            try:
                version = ast.literal_eval(value)
            except (ValueError, TypeError, SyntaxError):
                version = None
    return version


def _load_pypyignore(root: Path) -> list[str]:
    """Читает шаблоны исключений из .pypyignore (как .gitignore)."""
    ignore_file = root / PYPYIGNORE_NAME
    if not ignore_file.is_file() or ignore_file.is_symlink():
        return []
    patterns: list[str] = []
    for raw_line in _read_text(ignore_file).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _is_ignored(rel_posix: str, is_dir: bool, patterns: list[str]) -> bool:
    basename = PurePosixPath(rel_posix).name
    for raw_pat in patterns:
        dir_only = raw_pat.endswith("/")
        pat = raw_pat.rstrip("/")
        if not pat:
            continue
        if dir_only and not is_dir:
            if rel_posix.startswith(pat + "/") or fnmatch.fnmatch(
                PurePosixPath(rel_posix).parts[0], pat
            ):
                return True
            continue
        if "/" in pat:
            if fnmatch.fnmatch(rel_posix, pat) or (
                is_dir and fnmatch.fnmatch(rel_posix + "/", pat + "/")
            ):
                return True
        else:
            if fnmatch.fnmatch(basename, pat) or fnmatch.fnmatch(rel_posix, pat):
                return True
    return False


def _publication_check(name, data, *, check_literals=False):
    """Stop accidental inclusion of private files. Never show a matched value."""
    leaf = PurePosixPath(name).name.lower()
    if (leaf.endswith((".pypykey", ".session", ".session-journal", ".pem", ".key", ".p12", ".pfx"))
            or leaf in {"id_rsa", "id_ed25519", "credentials.json", "secrets.json", ".env"}
            or leaf.startswith(".env.")
            or re.search(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", data)
            or (b'"pypy-ed25519-private"' in data and b'"private_seed"' in data and leaf.endswith(".json"))):
        raise BuildError(f"Возможный приватный файл {name}. Исключи его через .pypyignore.")
    if not check_literals:
        return
    sensitive = {"api_key", "api_hash", "api_token", "bot_token", "access_token",
                 "secret_key", "private_key", "password", "private_seed"}

    def check(key, value):
        if (str(key).lower() in sensitive and isinstance(value, str) and len(value.strip()) >= 8
                and not value.startswith(("$", "<", "YOUR_"))):
            raise BuildError(f"В {name} найдено значение {key}. Перенеси его в настройки sdk.secrets.")

    if leaf.endswith(".py"):
        for node in ast.walk(ast.parse(data, name)):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Constant):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, (ast.Name, ast.Attribute)):
                        check(getattr(target, "id", None) or target.attr, node.value.value)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(value, ast.Constant):
                        check(key.value, value.value)
    elif leaf.endswith(".json") and len(data) <= 1024 * 1024:
        def inspect(obj):
            for key, value in obj.items():
                check(key, value)
            return obj
        try:
            json.loads(data, object_hook=inspect)
        except (ValueError, RecursionError):
            pass


def _check_protected_output(target, source, mod_class):
    if target == source or (source.is_dir() and target.is_relative_to(source)):
        raise BuildError("Для закрытой публикации укажи папку вне исходников")
    for path in target.rglob("*"):
        rel = path.relative_to(target)
        if rel.parts[0] == ".git":
            continue
        if path.is_symlink():
            raise BuildError(f"Ссылка в папке публикации: {rel}")
        if (rel.parts[0] == source.name or rel.parts[:2] == (DELTA_DIR_NAME, mod_class)
                or rel.name in {mod_class + ".py", mod_class + ".wrapper.pypy"}
                or path.suffix.lower() in {".zip", ".pypylib", ".pyc", ".pyo", ".bak"}
                or (path.suffix.lower() == ".py" and len(rel.parts) > 1 and mod_class in rel.parts)):
            raise BuildError(f"Остатки предыдущей сборки: {rel}. Выбери чистую папку для repo --protect.")
        if path.is_file():
            with path.open("rb") as stream:
                _publication_check(rel.as_posix(), stream.read(65536))


def _collect_files(
    root: Path,
    entry: Path,
    single_file: bool,
    output: Path,
) -> dict[str, bytes]:
    files: dict[str, bytes] = {}

    if single_file:
        files[entry.name] = entry.read_bytes()
    else:
        out_resolved = output.resolve()
        ignore_patterns = _load_pypyignore(root)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in IGNORE_DIRS or d.startswith(".") or (d == "target" and base == root and (root / "pypy.toml").is_file()):
                    continue
                rel_dir = (base / d).relative_to(root).as_posix()
                if ignore_patterns and _is_ignored(rel_dir, True, ignore_patterns):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for filename in sorted(filenames):
                if filename.startswith("."):
                    continue
                if Path(filename).suffix.lower() in IGNORE_SUFFIXES:
                    continue
                path = base / filename
                if path.is_symlink():
                    continue
                if path.resolve() == out_resolved:
                    continue
                rel_posix = path.relative_to(root).as_posix()
                if ignore_patterns and _is_ignored(rel_posix, False, ignore_patterns):
                    continue
                data = path.read_bytes()
                # Защита от случайной утечки приватного ключа разработчика в архив
                if (
                    len(data) < 4096
                    and b'"pypy-ed25519-private"' in data
                    and b'"private_seed"' in data
                ):
                    raise BuildError(
                        f"Обнаружен приватный ключ разработчика в {rel_posix!r}! "
                        "Убери его из папки модуля или добавь в .pypyignore."
                    )
                files[rel_posix] = data

    if "__init__.py" not in files:
        files["__init__.py"] = b""
    return files


def _check_sources(files: dict[str, bytes], *, single_file: bool) -> list[str]:
    """Проверка фактического содержимого пакета без импорта проекта."""
    errors, warnings = [], []
    trees = {}
    need_sdk = False
    for name, source in files.items():
        if not name.endswith(".py"):
            continue
        try:
            compile(source, name, "exec", dont_inherit=True)
            tree = ast.parse(source, filename=name)
        except (SyntaxError, ValueError) as exc:
            errors.append(f"{name}:{getattr(exc, 'lineno', None) or 1}: {getattr(exc, 'msg', str(exc))}")
            continue
        if name.startswith(("libs/", "_pypy_deps/")):
            continue
        trees[name] = tree
        depth = len(PurePosixPath(name).parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == depth:
                if node.module == "sdk" or (not node.module and any(a.name == "sdk" for a in node.names)):
                    need_sdk = True

    if need_sdk and not {"sdk.py", "sdk/__init__.py"}.intersection(files):
        sdk_path = Path(__file__).with_name("pypy_sdk.py")
        if not sdk_path.is_file():
            raise BuildError("Для импорта sdk положи pypy_sdk.py рядом с pypy_build.py.")
        helper = sdk_path.with_name("pypy_assets.py")
        if not helper.is_file() or "_pypy_assets.py" in files:
            raise BuildError("Нужен pypy_assets.py рядом с билдером. Имя _pypy_assets.py зарезервировано в модуле.")
        files["_pypy_assets.py"] = helper.read_bytes()
        files["sdk.py"] = sdk_path.read_bytes()
        try:
            compile(files["sdk.py"], "sdk.py", "exec", dont_inherit=True)
        except SyntaxError as exc:
            raise BuildError(f"pypy_sdk.py:{exc.lineno}: {exc.msg}") from exc

    commands = {}
    if need_sdk and "_pypy_assets.py" in files:
        import pypy_assets
        resources = [PurePosixPath(n[7:]) for n in files if n.startswith("assets/")]
        calls = {"sdk." + k: k for k in pypy_assets.TYPES}
        calls.update({"sdk.asset": None, "sdk.send_asset": None})
    else:
        calls = {}
    for name, tree in trees.items():
        parent = PurePosixPath(name).parent.parts
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            levels = len(parent) + 1 - node.level
            if levels < 0:
                continue  # Импорт из heroku
            base = parent[:levels]
            if node.module:
                modules = [node.module]
            else:
                init = trees.get("/".join((*base, "__init__.py")))
                # Не трактуем имена, экспортируемые __init__.py, как файлы.
                if init and any(not isinstance(stmt, (ast.Expr, ast.Pass)) for stmt in init.body):
                    continue
                names = {"*"}
                if not base:
                    names.update({"ASSETS_DIR", "DATA_DIR", "PACKAGE_DIR", "WEBAPP_DIR", "BRAND"})
                modules = [alias.name for alias in node.names if alias.name not in names]
            for mod in modules:
                target = "/".join((*base, *mod.split(".")))
                if target + ".py" not in files and not any(p.startswith(target + "/") for p in files):
                    errors.append(f"{name}:{node.lineno}: в архиве нет {target}.py или пакета {target}/")
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (call := _call_name(node.func)) in calls:
                idx = 1 if call == "sdk.send_asset" else 0
                if len(node.args) > idx and isinstance(node.args[idx], ast.Constant):
                    path = node.args[idx].value
                    if isinstance(path, str):
                        try:
                            pypy_assets.select(path, calls[call], resources)
                        except (FileNotFoundError, ValueError) as exc:
                            warnings.append(f"{name}:{node.lineno}: {exc}")
            if not isinstance(node, ast.ClassDef):
                continue
            for func in node.body:
                if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                cmd = _command_name(func)
                if not cmd:
                    continue
                loc = f"{name}:{func.lineno}"
                if cmd in commands:
                    warnings.append(f"{loc}: повтор команды .{cmd}, ранее {commands[cmd]}")
                commands[cmd] = loc

    if errors:
        if single_file:
            errors.append("Для многофайлового модуля укажи папку целиком вместо одного .py.")
        raise BuildError("\n".join(errors))
    return warnings


def _command_name(func) -> str | None:
    if func.name.endswith("cmd") and len(func.name) > 3:
        return func.name[:-3].lower()
    if any(_is_command_decorator(d) for d in func.decorator_list):
        return func.name.lower()
    return None


def _check_limits(files: dict[str, bytes], zip_bytes: bytes) -> None:
    """Те же лимиты, что и у PypyLoader — чтобы ошибка была при сборке."""
    if len(files) > MAX_FILES:
        raise BuildError(f"Слишком много файлов: {len(files)} (лимит {MAX_FILES}).")
    total = 0
    for name, data in files.items():
        if len(data) > MAX_FILE_UNPACKED:
            raise BuildError(
                f"Файл {name} слишком большой: {_mb(len(data))} МБ "
                f"(лимит {_mb(MAX_FILE_UNPACKED)} МБ)."
            )
        total += len(data)
    if total > MAX_TOTAL_UNPACKED:
        raise BuildError(
            f"Все файлы вместе {_mb(total)} МБ (лимит {_mb(MAX_TOTAL_UNPACKED)} МБ)."
        )
    if len(zip_bytes) > MAX_ARCHIVE_BYTES:
        raise BuildError(
            f"Архив получился {_mb(len(zip_bytes))} МБ (лимит {_mb(MAX_ARCHIVE_BYTES)} МБ)."
        )


def _check_zip_limits(raw_size: int, archive: zipfile.ZipFile) -> None:
    if raw_size > MAX_ARCHIVE_BYTES:
        raise BuildError(
            f"Архив слишком большой: {_mb(raw_size)} МБ "
            f"(лимит {_mb(MAX_ARCHIVE_BYTES)} МБ)."
        )
    files = [info for info in archive.infolist() if not info.is_dir()]
    if len(files) > MAX_FILES:
        raise BuildError(f"Слишком много файлов: {len(files)} (лимит {MAX_FILES}).")
    total = 0
    for info in files:
        if stat.S_ISLNK(info.external_attr >> 16):
            raise BuildError(f"Симлинки в архиве запрещены: {info.filename!r}")
        if info.file_size > MAX_FILE_UNPACKED:
            raise BuildError(
                f"Файл {info.filename!r} после распаковки {_mb(info.file_size)} МБ "
                f"(лимит {_mb(MAX_FILE_UNPACKED)} МБ)."
            )
        total += info.file_size
        if total > MAX_TOTAL_UNPACKED:
            raise BuildError(
                f"Архив после распаковки больше {_mb(MAX_TOTAL_UNPACKED)} МБ."
            )


def _copy_limited(source, output, limit: int, name: str) -> int:
    written = 0
    while True:
        chunk = source.read(COPY_CHUNK)
        if not chunk:
            return written
        written += len(chunk)
        if written > limit:
            raise BuildError(
                f"При чтении {name!r} превышен лимит размера "
                "(архив подделан или повреждён)."
            )
        output.write(chunk)


def _make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(
                info,
                files[name],
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )
    return buf.getvalue()


WRAPPER_TEMPLATE = '''# This file is generated by pypy_build.py. Do not edit it by hand.
# Source files and assets are embedded below as base64(zip).
__PYPY_META__
__PYPY_VERSION__
import base64 as _pypy_b64
import importlib as _pypy_importlib
import io as _pypy_io
import pathlib as _pypy_pathlib
import shutil as _pypy_shutil
import sys as _pypy_sys
import zipfile as _pypy_zipfile

from .. import loader as _pypy_loader

_PYPY_PACKAGE = "__PYPY_PACKAGE__"
_PYPY_ENTRY = "__PYPY_ENTRY__"
_PYPY_CLASS = "__PYPY_CLASS__"
_PYPY_SHA256 = "__PYPY_SHA256__"

_PYPY_PAYLOAD = """
__PYPY_PAYLOAD__
"""


def _pypy_unpack():
    base = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy"
    target = base / _PYPY_PACKAGE
    marker = target / ".pypy_payload"

    try:
        if (
            marker.is_file()
            and marker.read_text(encoding="utf-8").strip() == _PYPY_SHA256
            and (target / "__init__.py").is_file()
        ):
            return base
    except OSError:
        pass

    try:
        _pypy_shutil.rmtree(target)
    except FileNotFoundError:
        pass

    target.mkdir(parents=True, exist_ok=True)
    payload = _pypy_b64.b64decode(_PYPY_PAYLOAD)
    with _pypy_zipfile.ZipFile(_pypy_io.BytesIO(payload)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename
            parts = _pypy_pathlib.PurePosixPath(name).parts
            if not parts or ".." in parts or name.startswith(("/", "\\\\")):
                continue
            dest = target.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as source, open(dest, "wb") as output:
                _pypy_shutil.copyfileobj(source, output)

    marker.write_text(_PYPY_SHA256, encoding="utf-8")
    return base


_PYPY_BASE = _pypy_unpack()
_PYPY_PKG_DIR = _PYPY_BASE / _PYPY_PACKAGE
_PYPY_DATA_DIR = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy_data" / _PYPY_CLASS
_PYPY_DATA_DIR.mkdir(parents=True, exist_ok=True)
_PYPY_LIBS_DIR = _PYPY_PKG_DIR / "libs"
if _PYPY_LIBS_DIR.is_dir():
    _pypy_libs_str = str(_PYPY_LIBS_DIR)
    if _pypy_libs_str not in _pypy_sys.path:
        _pypy_sys.path.append(_pypy_libs_str)

import heroku as _pypy_heroku

_pypy_base_str = str(_PYPY_BASE)
if _pypy_base_str not in _pypy_heroku.__path__:
    _pypy_heroku.__path__.append(_pypy_base_str)
_pypy_importlib.invalidate_caches()

_pypy_pkg = _pypy_importlib.import_module("heroku.{}".format(_PYPY_PACKAGE))
_pypy_pkg.DATA_DIR = _PYPY_DATA_DIR
_pypy_pkg.PACKAGE_DIR = _PYPY_PKG_DIR
_pypy_pkg.ASSETS_DIR = _PYPY_PKG_DIR / "assets"

_pypy_module = _pypy_importlib.import_module(
    "heroku.{}.{}".format(_PYPY_PACKAGE, _PYPY_ENTRY)
)
__PYPY_EXPOSE__
if not hasattr(__PYPY_CLASS__, "pypy_data_dir"):
    __PYPY_CLASS__.pypy_data_dir = _PYPY_DATA_DIR

# The payload is no longer needed after extraction/import.
try:
    del _PYPY_PAYLOAD
    del _pypy_unpack
except NameError:
    pass
'''


def _render_wrapper(
    class_name: str,
    entry_stem: str,
    package: str,
    digest: str,
    meta_lines: list[str],
    version: object | None,
    payload: str,
) -> str:
    meta = "\n".join(meta_lines)
    if meta:
        meta += "\n"
    version_line = f"__version__ = {version!r}" if version is not None else ""
    expose = f"{class_name} = getattr(_pypy_module, _PYPY_CLASS)"
    wrapped = "\n".join(textwrap.wrap(payload, 100))
    return (
        WRAPPER_TEMPLATE.replace("__PYPY_META__", meta)
        .replace("__PYPY_VERSION__", version_line)
        .replace("__PYPY_PACKAGE__", package)
        .replace("__PYPY_ENTRY__", entry_stem)
        .replace("__PYPY_CLASS__", class_name)
        .replace("__PYPY_SHA256__", digest)
        .replace("__PYPY_PAYLOAD__", wrapped)
        .replace("__PYPY_EXPOSE__", expose)
    )




# --- Защита кода (--protect: AST-обфускация + RAM-only шифрование) ----------
def _xor_bytes(data: bytes, key: bytes) -> bytes:
    if len(data) != len(key):
        raise ValueError("Длины data и key для XOR должны совпадать")
    return bytes(a ^ b for a, b in zip(data, key))


def _sha256_ctr_xor(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    out = bytearray(len(data))
    mv = memoryview(data)
    blocks = (len(data) + 31) // 32
    for idx in range(blocks):
        ks = hashlib.sha256(enc_key + nonce + idx.to_bytes(4, "big")).digest()
        start = idx * 32
        chunk = mv[start : start + 32]
        for j, b in enumerate(chunk):
            out[start + j] = b ^ ks[j]
    return bytes(out)


def _parse_lock_ids(spec: str | list[int] | None) -> list[int]:
    if not spec:
        return []
    raw_items = spec if isinstance(spec, (list, tuple, set)) else re.split(r"[,\s;]+", str(spec).strip())
    result: list[int] = []
    seen: set[int] = set()
    for item in raw_items:
        s = str(item).strip()
        if not s:
            continue
        if not s.isdigit() or int(s) <= 0:
            raise BuildError(f"Некорректный Telegram ID в --lock-ids: {s!r}")
        uid = int(s)
        if uid not in seen:
            seen.add(uid)
            result.append(uid)
    return result


def _is_protected_docstring(node: ast.AST, parent: ast.AST | None) -> bool:
    """Оставляем docstrings у классов-модулей и команд (@loader.command / *cmd) для .help."""
    if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Constant):
        return False
    if not isinstance(node.value.value, str):
        return False
    if isinstance(parent, ast.ClassDef):
        return any(_is_module_base(b) for b in parent.bases)
    if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if any(_is_command_decorator(d) for d in parent.decorator_list):
            return True
        if parent.name.endswith("cmd") and len(parent.name) > 3:
            return True
    return False


def _obfuscate_python_source(source: str, filename: str = "<mod>") -> str:
    """Безопасная AST-обфускация (Python 3.10-3.14): убирает комменты, переименовывает локалы и кодирует строки."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise BuildError(f"Синтаксическая ошибка в {filename} при обфускации: {exc}") from exc

    preserved_doc_ids: set[int] = set()

    def _strip_docs(node: ast.AST) -> None:
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                if _is_protected_docstring(first, node):
                    preserved_doc_ids.add(id(first.value))
                else:
                    if len(body) > 1:
                        body.pop(0)
                    elif not isinstance(node, ast.Module):
                        body[0] = ast.Pass()
        for child in ast.iter_child_nodes(node):
            _strip_docs(child)

    _strip_docs(tree)

    obf_counter = [0]

    def _next_id() -> str:
        obf_counter[0] += 1
        h = hashlib.sha256(f"{filename}:{obf_counter[0]}".encode("utf-8")).hexdigest()[:6]
        return f"_0x{h}"

    unsafe_dynamic = {"locals", "vars", "eval", "exec", "dir"}

    class _LocalRenamer(ast.NodeTransformer):
        def _process_func(self, fn: ast.FunctionDef | ast.AsyncFunctionDef):
            has_nested_or_dyn = False
            globals_nonlocals: set[str] = set()
            imported_names: set[str] = set()
            comp_targets: set[str] = set()

            for sub in ast.walk(fn):
                if sub is fn:
                    continue
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    has_nested_or_dyn = True
                    break
                if isinstance(sub, ast.Call):
                    cn = _call_name(sub.func)
                    if cn in unsafe_dynamic:
                        has_nested_or_dyn = True
                        break
                elif isinstance(sub, (ast.Global, ast.Nonlocal)):
                    globals_nonlocals.update(sub.names)
                elif isinstance(sub, (ast.Import, ast.ImportFrom)):
                    for al in sub.names:
                        imported_names.add((al.asname or al.name.split(".")[0]))
                elif isinstance(sub, ast.comprehension):
                    for n in ast.walk(sub.target):
                        if isinstance(n, ast.Name):
                            comp_targets.add(n.id)

            if has_nested_or_dyn:
                return fn

            params: set[str] = {"self", "cls"}
            a = fn.args
            for arg in list(a.posonlyargs) + list(a.args) + list(a.kwonlyargs):
                params.add(arg.arg)
            if a.vararg:
                params.add(a.vararg.arg)
            if a.kwarg:
                params.add(a.kwarg.arg)

            blocked = params | globals_nonlocals | imported_names | comp_targets
            rename_map: dict[str, str] = {}
            for sub in ast.walk(fn):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    if (
                        sub.id not in blocked
                        and not sub.id.startswith("__")
                        and sub.id not in rename_map
                    ):
                        rename_map[sub.id] = _next_id()
                elif isinstance(sub, ast.ExceptHandler) and isinstance(sub.name, str):
                    if sub.name not in blocked and not sub.name.startswith("__"):
                        rename_map.setdefault(sub.name, _next_id())

            if not rename_map:
                return fn

            for sub in ast.walk(fn):
                if isinstance(sub, ast.Name) and sub.id in rename_map:
                    sub.id = rename_map[sub.id]
                elif isinstance(sub, ast.ExceptHandler) and isinstance(sub.name, str) and sub.name in rename_map:
                    sub.name = rename_map[sub.name]
            return fn

        def visit_FunctionDef(self, node: ast.FunctionDef):
            node = self._process_func(node)
            return self.generic_visit(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
            node = self._process_func(node)
            return self.generic_visit(node)

    tree = _LocalRenamer().visit(tree)

    helper_name = "_pypy_s"
    encoded_any = [False]
    str_seed = int.from_bytes(hashlib.sha256(filename.encode("utf-8")).digest()[:2], "big") % 251 + 3

    class _StrEncoder(ast.NodeTransformer):
        def visit_JoinedStr(self, node: ast.JoinedStr):
            return node

        def visit_AnnAssign(self, node: ast.AnnAssign):
            node.target = self.visit(node.target)
            if node.value is not None:
                node.value = self.visit(node.value)
            return node

        def visit_FunctionDef(self, node: ast.FunctionDef):
            node.decorator_list = [self.visit(d) for d in node.decorator_list]
            node.args.defaults = [self.visit(d) for d in node.args.defaults]
            node.args.kw_defaults = [
                self.visit(d) if d is not None else None for d in node.args.kw_defaults
            ]
            node.body = [self.visit(s) for s in node.body]
            return node

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
            node.decorator_list = [self.visit(d) for d in node.decorator_list]
            node.args.defaults = [self.visit(d) for d in node.args.defaults]
            node.args.kw_defaults = [
                self.visit(d) if d is not None else None for d in node.args.kw_defaults
            ]
            node.body = [self.visit(s) for s in node.body]
            return node

        def visit_Match(self, node):
            node.subject = self.visit(node.subject)
            for case in node.cases:
                if case.guard is not None:
                    case.guard = self.visit(case.guard)
                case.body = [self.visit(s) for s in case.body]
            return node

        def visit_Constant(self, node: ast.Constant):
            if (
                isinstance(node.value, str)
                and len(node.value) >= 3
                and id(node) not in preserved_doc_ids
            ):
                raw = node.value.encode("utf-8")
                k = (str_seed + len(raw) * 17) & 0xFF
                enc = bytes(b ^ ((k + i * 31) & 0xFF) for i, b in enumerate(raw))
                encoded_any[0] = True
                return ast.Call(
                    func=ast.Name(id=helper_name, ctx=ast.Load()),
                    args=[ast.Constant(value=enc), ast.Constant(value=k)],
                    keywords=[],
                )
            return node

    tree = _StrEncoder().visit(tree)

    if encoded_any[0]:
        helper_ast = ast.parse(
            f"def {helper_name}(_d,_k):\n"
            "    return bytes(_b^((_k+_i*31)&255) for _i,_b in enumerate(_d)).decode('utf-8')\n"
        ).body[0]
        insert_pos = 0
        while insert_pos < len(tree.body):
            stmt = tree.body[insert_pos]
            if (
                insert_pos == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                insert_pos += 1
                continue
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                insert_pos += 1
                continue
            break
        tree.body.insert(insert_pos, helper_ast)

    ast.fix_missing_locations(tree)
    result = ast.unparse(tree) + "\n"
    try:
        compile(result, filename, "exec")
    except SyntaxError as exc:
        raise BuildError(f"Внутренняя ошибка AST-обфускации {filename}: {exc}") from exc
    return result


def _protect_module_files(
    files: dict[str, bytes],
    *,
    class_name: str,
    entry_name: str,
    obfuscate: bool = True,
    lock_ids: list[int] | None = None,
    sign_key_info: dict | None = None,
) -> tuple[dict[str, bytes], dict]:
    """Шифрует все .py модуля (кроме libs/) в _pypy_protected.bin для RAM-only загрузки."""
    outer_files: dict[str, bytes] = {}
    inner_py: dict[str, bytes] = {}

    for rel, data in sorted(files.items()):
        parts = PurePosixPath(rel).parts
        is_libs = bool(parts and parts[0] == "libs")
        if rel.endswith(".py") and not is_libs:
            if obfuscate and not rel.startswith("_pypy_deps/") and rel != "__init__.py" and data.strip():
                text = data.decode("utf-8-sig")
                obf = _obfuscate_python_source(text, filename=rel)
                inner_py[rel] = obf.encode("utf-8")
            else:
                inner_py[rel] = data
        else:
            outer_files[rel] = data

    if "__init__.py" not in inner_py:
        inner_py["__init__.py"] = b""
    if entry_name not in inner_py:
        raise BuildError(f"Входной файл {entry_name!r} не попал в защищённый контейнер")

    plain_inner_zip = _make_zip(inner_py)
    master_key = secrets.token_bytes(32)
    salt = secrets.token_bytes(32)
    nonce = secrets.token_bytes(16)

    derived = hashlib.pbkdf2_hmac("sha256", master_key, salt, 20000, dklen=64)
    enc_key, mac_key = derived[:32], derived[32:]
    ciphertext = _sha256_ctr_xor(plain_inner_zip, enc_key, nonce)
    tag = hmac.new(mac_key, PROTECTED_MAGIC + salt + nonce + ciphertext, hashlib.sha256).digest()
    container = PROTECTED_MAGIC + salt + nonce + tag + ciphertext
    outer_files[PROTECTED_PAYLOAD_NAME] = container

    entry_stem = entry_name[:-3]
    uids = lock_ids or []
    prot_meta: dict = {
        "version": PROTECTED_VERSION,
        "cipher": "sha256-ctr-hmac",
        "payload": PROTECTED_PAYLOAD_NAME,
        "obfuscated": bool(obfuscate),
        "protected_count": len(inner_py),
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "tag": tag.hex(),
        "lock_mode": "tg_id" if uids else "open",
    }

    if uids:
        locked_entries = []
        for uid in uids:
            id_hash = hashlib.sha256(salt + str(uid).encode("ascii")).hexdigest()[:16]
            wrap_key = hashlib.pbkdf2_hmac(
                "sha256", f"pypy-tgid:{uid}".encode("ascii"), salt, 20000, dklen=32
            )
            wrapped = _xor_bytes(master_key, wrap_key)
            wmac = hmac.new(wrap_key, master_key, hashlib.sha256).hexdigest()[:16]
            locked_entries.append(
                {
                    "id_hash": id_hash,
                    "wrapped": base64.b64encode(wrapped).decode("ascii"),
                    "mac": wmac,
                }
            )
        prot_meta["locked_keys"] = locked_entries
    else:
        mask_key = hashlib.pbkdf2_hmac(
            "sha256",
            f"pypy-prot-v1:{class_name}:{entry_stem}".encode("utf-8"),
            salt,
            10000,
            dklen=32,
        )
        prot_meta["key_blob"] = base64.b64encode(_xor_bytes(master_key, mask_key)).decode("ascii")

    if sign_key_info:
        owner_key = hashlib.sha256(b"pypy-owner-unwrap:" + sign_key_info["seed"]).digest()
        prot_meta["owner_key_id"] = sign_key_info["key_id"]
        prot_meta["owner_wrapped"] = base64.b64encode(
            _xor_bytes(master_key, owner_key)
        ).decode("ascii")
        prot_meta["owner_mac"] = hmac.new(
            owner_key, master_key, hashlib.sha256
        ).hexdigest()[:16]

    return outer_files, prot_meta


def _decrypt_protected_container(
    container: bytes,
    prot_meta: dict,
    *,
    owner_key_info: dict | None = None,
    tg_id: int | None = None,
    class_name: str = "",
    entry_name: str = "main.py",
) -> bytes:
    """Расшифровывает _pypy_protected.bin и возвращает байты внутреннего zip."""
    if not container.startswith(PROTECTED_MAGIC):
        raise BuildError("Повреждён заголовок защищённого контейнера")
    hdr_len = len(PROTECTED_MAGIC) + 32 + 16 + 32
    if len(container) <= hdr_len:
        raise BuildError("Защищённый контейнер обрезан")
    pos = len(PROTECTED_MAGIC)
    salt = container[pos : pos + 32]
    nonce = container[pos + 32 : pos + 48]
    tag = container[pos + 48 : pos + 80]
    ciphertext = container[pos + 80 :]

    master_key: bytes | None = None
    if owner_key_info and prot_meta.get("owner_wrapped"):
        owner_key = hashlib.sha256(b"pypy-owner-unwrap:" + owner_key_info["seed"]).digest()
        cand = _xor_bytes(base64.b64decode(prot_meta["owner_wrapped"]), owner_key)
        expected_mac = hmac.new(owner_key, cand, hashlib.sha256).hexdigest()[:16]
        if hmac.compare_digest(expected_mac, str(prot_meta.get("owner_mac") or "")):
            master_key = cand
        else:
            raise BuildError("Переданный .pypykey не подходит для расшифровки этого защищённого архива")
    elif prot_meta.get("lock_mode") == "tg_id":
        if tg_id is None:
            raise BuildError("Архив привязан к Telegram ID — укажи --key (ключ владельца) для распаковки")
        id_hash = hashlib.sha256(salt + str(tg_id).encode("ascii")).hexdigest()[:16]
        for entry in prot_meta.get("locked_keys") or []:
            if entry.get("id_hash") == id_hash:
                wrap_key = hashlib.pbkdf2_hmac(
                    "sha256", f"pypy-tgid:{tg_id}".encode("ascii"), salt, 20000, dklen=32
                )
                cand = _xor_bytes(base64.b64decode(entry["wrapped"]), wrap_key)
                if hmac.compare_digest(
                    hmac.new(wrap_key, cand, hashlib.sha256).hexdigest()[:16],
                    str(entry.get("mac") or ""),
                ):
                    master_key = cand
                    break
        if master_key is None:
            raise BuildError(f"Telegram ID {tg_id} не авторизован для этого защищённого архива")
    elif prot_meta.get("lock_mode") == "open" and owner_key_info is None:
        raise BuildError(
            "Архив защищён (--protect): исходный код зашифрован. "
            "Для распаковки укажи приватный ключ владельца (--key dev.pypykey), которым собирался архив."
        )

    if master_key is None:
        raise BuildError("Не удалось получить ключ расшифровки защищённого архива")

    derived = hashlib.pbkdf2_hmac("sha256", master_key, salt, 20000, dklen=64)
    enc_key, mac_key = derived[:32], derived[32:]
    expected_tag = hmac.new(
        mac_key, PROTECTED_MAGIC + salt + nonce + ciphertext, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise BuildError("Нарушена целостность защищённого контейнера (неверный HMAC)")
    return _sha256_ctr_xor(ciphertext, enc_key, nonce)


# --- 3-слойные невидимые вотермарки (--watermark + check-wm) ----------------
def _build_wm_payload(
    author: str,
    module_name: str,
    *,
    sign_key_info: dict | None = None,
    date_str: str | None = None,
) -> bytes:
    d_str = date_str or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    clean_author = author.strip().replace("|", "_") or "@developer"
    clean_mod = module_name.strip().replace("|", "_") or "Module"
    if sign_key_info:
        kid = sign_key_info["key_id"]
        msg = f"{WM_SIG_DOMAIN}|{clean_author}|{clean_mod}|{d_str}|{kid}".encode("utf-8")
        sig = base64.b64encode(ed25519_sign(sign_key_info["seed"], msg)).decode("ascii")
        token = f"{WM_PREFIX}|{clean_author}|{clean_mod}|{d_str}|{kid}|{sig}"
    else:
        msg = f"{WM_SIG_DOMAIN}|{clean_author}|{clean_mod}|{d_str}|".encode("utf-8")
        h = hashlib.sha256(msg).hexdigest()[:16]
        token = f"{WM_PREFIX}|{clean_author}|{clean_mod}|{d_str}||{h}"
    comp = zlib.compress(token.encode("utf-8"), 9)
    crc = struct.pack(">I", zlib.crc32(comp) & 0xFFFFFFFF)
    return comp + crc


def _parse_wm_payload(
    blob: bytes,
    *,
    expected_pubkey_b64: str | None = None,
    key_info: dict | None = None,
) -> dict | None:
    if len(blob) < 6:
        return None
    comp, crc_raw = blob[:-4], blob[-4:]
    if struct.unpack(">I", crc_raw)[0] != (zlib.crc32(comp) & 0xFFFFFFFF):
        return None
    try:
        token = zlib.decompress(comp).decode("utf-8")
    except Exception:
        return None
    parts = token.split("|")
    if len(parts) != 6 or parts[0] != WM_PREFIX:
        return None
    _prefix, author, mod_name, date_str, kid, sig_or_hash = parts
    msg = f"{WM_SIG_DOMAIN}|{author}|{mod_name}|{date_str}|{kid}".encode("utf-8")

    verified: bool | None = None
    if kid:
        pub_b64 = expected_pubkey_b64 or (key_info["public_key"] if key_info else None)
        if pub_b64:
            try:
                pub_bytes, _cp, exp_kid = _decode_ed25519_pubkey(pub_b64)
                sig_bytes = base64.b64decode(sig_or_hash, validate=True)
                verified = (exp_kid == kid) and ed25519_verify(pub_bytes, msg, sig_bytes)
            except Exception:
                verified = False
    else:
        verified = hashlib.sha256(msg).hexdigest()[:16] == sig_or_hash

    return {
        "author": author,
        "module": mod_name,
        "date": date_str,
        "key_id": kid or None,
        "signed": bool(kid),
        "verified": verified,
    }


def _encode_zw(blob: bytes) -> str:
    chars = [ZW_START]
    for b in blob:
        chars.append(ZW_ALPHABET[(b >> 6) & 3])
        chars.append(ZW_ALPHABET[(b >> 4) & 3])
        chars.append(ZW_ALPHABET[(b >> 2) & 3])
        chars.append(ZW_ALPHABET[b & 3])
    chars.append(ZW_END)
    return "".join(chars)


_ZW_TO_BITS = {ch: idx for idx, ch in enumerate(ZW_ALPHABET)}
_ZW_FRAME_RE = re.compile(
    re.escape(ZW_START) + r"([\u200b\u200c\u200d\u2060]+)" + re.escape(ZW_END)
)


def _extract_zw_watermarks(
    text: str,
    *,
    expected_pubkey_b64: str | None = None,
    key_info: dict | None = None,
) -> list[dict]:
    found: list[dict] = []
    seen_keys: set[tuple] = set()
    for match in _ZW_FRAME_RE.finditer(text):
        body = match.group(1)
        if len(body) % 4 != 0:
            continue
        buf = bytearray()
        for i in range(0, len(body), 4):
            val = (
                (_ZW_TO_BITS[body[i]] << 6)
                | (_ZW_TO_BITS[body[i + 1]] << 4)
                | (_ZW_TO_BITS[body[i + 2]] << 2)
                | _ZW_TO_BITS[body[i + 3]]
            )
            buf.append(val)
        parsed = _parse_wm_payload(
            bytes(buf), expected_pubkey_b64=expected_pubkey_b64, key_info=key_info
        )
        if parsed:
            sig_k = (parsed["author"], parsed["module"], parsed["date"], parsed["key_id"])
            if sig_k not in seen_keys:
                seen_keys.add(sig_k)
                found.append(parsed)
    return found


def _inject_zw_into_python(source: str, wm_blob: bytes, filename: str = "<mod>") -> tuple[str, int]:
    """Встраивает невидимую Zero-Width вотермарку ТОЛЬКО в безопасные места (docstrings, не-name strings, комментарии)."""
    zw = _encode_zw(wm_blob)
    lines = source.splitlines(keepends=True)
    if not lines:
        return source, 0

    line_offsets = [0]
    for ln in lines:
        line_offsets.append(line_offsets[-1] + len(ln))

    doc_spans: set[tuple[int, int]] = set()
    ui_str_spans: set[tuple[int, int]] = set()
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return source, 0

    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
                and len(first.value.value) >= 6
            ):
                doc_spans.add((first.value.lineno, first.value.col_offset))
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            if any(
                isinstance(t, ast.Name) and t.id in {"strings", "strings_ru"}
                for t in node.targets
            ):
                for k_node, v_node in zip(node.value.keys, node.value.values):
                    if (
                        isinstance(k_node, ast.Constant)
                        and isinstance(k_node.value, str)
                        and k_node.value.lower() != "name"
                        and isinstance(v_node, ast.Constant)
                        and isinstance(v_node.value, str)
                        and len(v_node.value) >= 12
                    ):
                        ui_str_spans.add((v_node.lineno, v_node.col_offset))

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError):
        return source, 0

    triple_quotes = ('"' * 3, "'" * 3)
    single_quotes = ('"', "'")
    targets: list[tuple[int, int]] = []
    comment_targets: list[int] = []

    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            txt = tok.string.strip()
            if (
                len(txt) >= 12
                and not META_RE.match(txt)
                and not txt.startswith("#!")
                and "coding" not in txt.lower()
            ):
                end_row, end_col = tok.end
                comment_targets.append(line_offsets[end_row - 1] + end_col)
            continue
        if tok.type != tokenize.STRING:
            continue
        span = tok.start
        if span not in doc_spans and span not in ui_str_spans:
            continue
        raw_tok = tok.string
        m_pref = re.match(r"^([a-zA-Z]*)", raw_tok)
        pref = m_pref.group(1).lower() if m_pref else ""
        if any(ch in pref for ch in ("b", "r", "f")):
            continue
        body = raw_tok[len(pref) :]
        if body.startswith(triple_quotes):
            qlen = 3
        elif body.startswith(single_quotes):
            qlen = 1
        else:
            continue
        inner = body[qlen:-qlen]
        if len(inner) < 6 or inner.endswith("\\"):
            continue
        end_row, end_col = tok.end
        insert_at = line_offsets[end_row - 1] + end_col - qlen
        prio = 1 if span in doc_spans else 2
        targets.append((insert_at, prio))

    if targets:
        targets.sort(key=lambda x: (x[1], x[0]))
        chosen_offsets = sorted({pos for pos, _ in targets[:2]}, reverse=True)
    elif comment_targets:
        chosen_offsets = [comment_targets[0]]
    else:
        return source, 0

    out = source
    for pos in chosen_offsets:
        out = out[:pos] + zw + out[pos:]

    try:
        compile(out, filename, "exec")
    except SyntaxError:
        return source, 0
    return out, len(chosen_offsets)


def _embed_png_lsb_watermark(png_bytes: bytes, wm_blob: bytes) -> tuple[bytes, bool]:
    """Слой 2: стеганография в младшие биты RGB пикселей PNG (визуально неотличимо)."""
    try:
        from PIL import Image
    except ImportError:
        return png_bytes, False

    packet = WM_PNG_MAGIC + struct.pack(">H", len(wm_blob)) + wm_blob
    bits: list[int] = []
    for byte in packet:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)

    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            work = img.convert("RGBA" if has_alpha else "RGB")
            w, h = work.size
            if w * h * 3 < len(bits):
                return png_bytes, False
            px = list(work.getdata())
            bit_idx = 0
            new_px = []
            for pix in px:
                if bit_idx >= len(bits):
                    new_px.append(pix)
                    continue
                r, g, b = pix[0], pix[1], pix[2]
                if bit_idx < len(bits):
                    r = (r & 0xFE) | bits[bit_idx]
                    bit_idx += 1
                if bit_idx < len(bits):
                    g = (g & 0xFE) | bits[bit_idx]
                    bit_idx += 1
                if bit_idx < len(bits):
                    b = (b & 0xFE) | bits[bit_idx]
                    bit_idx += 1
                new_px.append((r, g, b, pix[3]) if has_alpha else (r, g, b))
            work.putdata(new_px)
            out = io.BytesIO()
            work.save(out, format="PNG", optimize=True)
            return out.getvalue(), True
    except Exception:
        return png_bytes, False


def _extract_png_lsb_watermark(
    png_bytes: bytes,
    *,
    expected_pubkey_b64: str | None = None,
    key_info: dict | None = None,
) -> dict | None:
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            work = img.convert("RGB")
            px = work.getdata()
            header_bits = (len(WM_PNG_MAGIC) + 2) * 8
            raw_bits: list[int] = []
            needed_bits: int | None = None
            for r, g, b in px:
                raw_bits.append(r & 1)
                raw_bits.append(g & 1)
                raw_bits.append(b & 1)
                if needed_bits is None and len(raw_bits) >= header_bits:
                    hdr = bytearray()
                    for i in range(0, header_bits, 8):
                        v = 0
                        for j in range(8):
                            v = (v << 1) | raw_bits[i + j]
                        hdr.append(v)
                    if bytes(hdr[: len(WM_PNG_MAGIC)]) != WM_PNG_MAGIC:
                        return None
                    plen = struct.unpack(">H", bytes(hdr[len(WM_PNG_MAGIC) :]))[0]
                    if plen < 6 or plen > 4096:
                        return None
                    needed_bits = header_bits + plen * 8
                if needed_bits is not None and len(raw_bits) >= needed_bits:
                    break
            if needed_bits is None or len(raw_bits) < needed_bits:
                return None
            payload = bytearray()
            for i in range(header_bits, needed_bits, 8):
                v = 0
                for j in range(8):
                    v = (v << 1) | raw_bits[i + j]
                payload.append(v)
            return _parse_wm_payload(
                bytes(payload), expected_pubkey_b64=expected_pubkey_b64, key_info=key_info
            )
    except Exception:
        return None


def _ast_struct_tokens(node: ast.AST) -> list[str]:
    """Извлекает последовательность структурных AST-токенов без имён переменных, комментов и констант."""
    tokens: list[str] = []

    def _walk(n: ast.AST):
        tname = type(n).__name__
        if isinstance(n, ast.BinOp):
            tokens.append(f"BinOp:{type(n.op).__name__}")
        elif isinstance(n, ast.UnaryOp):
            tokens.append(f"UnaryOp:{type(n.op).__name__}")
        elif isinstance(n, ast.BoolOp):
            tokens.append(f"BoolOp:{type(n.op).__name__}")
        elif isinstance(n, ast.Compare):
            ops = ",".join(type(o).__name__ for o in n.ops)
            tokens.append(f"Compare:{ops}")
        elif isinstance(n, ast.Constant):
            tokens.append(f"Const:{type(n.value).__name__}")
        elif isinstance(n, (ast.Load, ast.Store, ast.Del, ast.alias, ast.arg, ast.arguments)):
            pass
        else:
            tokens.append(tname)
        for child in ast.iter_child_nodes(n):
            if (
                isinstance(child, ast.Expr)
                and isinstance(child.value, ast.Constant)
                and isinstance(child.value.value, str)
            ):
                continue
            _walk(child)

    _walk(node)
    return tokens


def _shingles_from_tokens(tokens: list[str], k: int = 5) -> list[str]:
    if len(tokens) < k:
        return [hashlib.sha256(",".join(tokens).encode("ascii")).hexdigest()[:12]] if tokens else []
    hashes = {
        hashlib.sha256(",".join(tokens[i : i + k]).encode("ascii")).hexdigest()[:12]
        for i in range(len(tokens) - k + 1)
    }
    return sorted(hashes)


def compute_ast_fingerprint(
    py_sources: dict[str, str], *, module_name: str = "", author: str = ""
) -> dict:
    """Слой 3: структурный AST-отпечаток (переживает black/ruff и переименование всех переменных)."""
    all_shingles: set[str] = set()
    functions: dict[str, list[str]] = {}
    for rel, src in sorted(py_sources.items()):
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                toks = _ast_struct_tokens(node)
                if len(toks) >= 8:
                    sh = _shingles_from_tokens(toks, k=5)
                    key = f"{rel}:{node.name}"
                    functions[key] = sh
                    all_shingles.update(sh)
        mod_toks = _ast_struct_tokens(tree)
        all_shingles.update(_shingles_from_tokens(mod_toks, k=5))

    return {
        "format": FP_FORMAT,
        "version": FP_VERSION,
        "module": module_name,
        "author": author,
        "created_at": _format_iso_utc(),
        "shingles": sorted(all_shingles),
        "functions": functions,
    }


def compare_ast_fingerprints(ref_fp: dict, suspect_fp: dict) -> dict:
    ref_set = set(ref_fp.get("shingles") or [])
    sus_set = set(suspect_fp.get("shingles") or [])
    if not ref_set:
        return {"similarity": 0.0, "matched_shingles": 0, "total_ref": 0, "matched_functions": []}

    common = ref_set & sus_set
    overall = len(common) / len(ref_set)

    matched_funcs: list[tuple[str, str, float]] = []
    ref_funcs = ref_fp.get("functions") or {}
    sus_funcs = suspect_fp.get("functions") or {}
    for rname, rsh in ref_funcs.items():
        rset = set(rsh)
        if len(rset) < 4:
            continue
        best_score = 0.0
        best_sus = ""
        for sname, ssh in sus_funcs.items():
            sset = set(ssh)
            if not sset:
                continue
            sc = len(rset & sset) / len(rset)
            if sc > best_score:
                best_score = sc
                best_sus = sname
        if best_score >= 0.55:
            matched_funcs.append((rname, best_sus, best_score))
    matched_funcs.sort(key=lambda x: -x[2])

    return {
        "similarity": overall,
        "matched_shingles": len(common),
        "total_ref": len(ref_set),
        "matched_functions": matched_funcs[:12],
    }


def _apply_watermarks(
    files: dict[str, bytes],
    *,
    author: str,
    class_name: str,
    sign_key_info: dict | None = None,
) -> tuple[dict[str, bytes], dict, list[str]]:
    """Применяет все 3 слоя невидимой вотермарки к словарю файлов перед упаковкой."""
    wm_blob = _build_wm_payload(author, class_name, sign_key_info=sign_key_info)
    updated = dict(files)
    py_sources: dict[str, str] = {}
    zw_files = 0
    png_files = 0
    warnings: list[str] = []

    for rel, data in sorted(files.items()):
        parts = PurePosixPath(rel).parts
        if parts and parts[0] == "libs":
            continue
        if rel.endswith(".py") and data.strip():
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
            py_sources[rel] = text
            wm_text, count = _inject_zw_into_python(text, wm_blob, filename=rel)
            if count > 0:
                updated[rel] = wm_text.encode("utf-8")
                zw_files += 1
        elif rel.lower().endswith(".png"):
            new_png, ok_png = _embed_png_lsb_watermark(data, wm_blob)
            if ok_png:
                updated[rel] = new_png
                png_files += 1

    if any(r.lower().endswith(".png") for r in files) and png_files == 0:
        warnings.append("PNG LSB вотермарка не применена (установи Pillow: pip install pillow)")

    fp_doc = compute_ast_fingerprint(py_sources, module_name=class_name, author=author)
    wm_report = {
        "author": author,
        "module": class_name,
        "signed": bool(sign_key_info),
        "key_id": sign_key_info["key_id"] if sign_key_info else None,
        "zw_files": zw_files,
        "png_files": png_files,
        "fingerprint": fp_doc,
    }
    return updated, wm_report, warnings


def _collect_target_for_wm_check(target_path: str) -> tuple[dict[str, str], dict[str, bytes]]:
    """Собирает .py тексты и .png байты из одиночного файла, папки или .pypy-архива."""
    p = Path(target_path).expanduser().resolve()
    if not p.exists():
        raise BuildError(f"Путь не найден: {p}")
    py_map: dict[str, str] = {}
    png_map: dict[str, bytes] = {}

    if p.is_dir():
        for f in sorted(p.rglob("*")):
            if not f.is_file() or f.is_symlink() or "__pycache__" in f.parts:
                continue
            rel = f.relative_to(p).as_posix()
            if f.suffix.lower() == ".py":
                try:
                    py_map[rel] = f.read_text(encoding="utf-8-sig")
                except UnicodeDecodeError:
                    pass
            elif f.suffix.lower() == ".png":
                png_map[rel] = f.read_bytes()
        return py_map, png_map

    if p.suffix.lower() == ".png":
        png_map[p.name] = p.read_bytes()
        return py_map, png_map

    if p.suffix.lower() == ".py":
        raw = p.read_bytes()
        text = raw.decode("utf-8-sig", errors="replace")
        py_map[p.name] = text
        if "_PYPY_PAYLOAD" in text:
            try:
                _fmt, _rf, zb, _mf = _load_pypy_zip(str(p))
                with zipfile.ZipFile(io.BytesIO(zb)) as zf:
                    for info in zf.infolist():
                        if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                            continue
                        if info.filename.endswith(".py"):
                            py_map[info.filename] = zf.read(info.filename).decode("utf-8-sig", errors="replace")
                        elif info.filename.lower().endswith(".png"):
                            png_map[info.filename] = zf.read(info.filename)
            except Exception:
                pass
        return py_map, png_map

    _fmt, _rf, zb, _mf = _load_pypy_zip(str(p))
    with zipfile.ZipFile(io.BytesIO(zb)) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            if info.filename.endswith(".py"):
                py_map[info.filename] = zf.read(info.filename).decode("utf-8-sig", errors="replace")
            elif info.filename.lower().endswith(".png"):
                png_map[info.filename] = zf.read(info.filename)
    return py_map, png_map


def check_watermarks(
    target_path: str,
    *,
    ref_path: str | None = None,
    pubkey_b64: str | None = None,
    key_path: str | None = None,
) -> dict:
    """Проверяет файл, папку или .pypy по всем 3 слоям вотермарок (Zero-Width, PNG LSB, AST)."""
    key_info = _load_private_key(key_path) if key_path else None
    py_map, png_map = _collect_target_for_wm_check(target_path)

    zw_hits: list[dict] = []
    for rel, text in sorted(py_map.items()):
        for hit in _extract_zw_watermarks(
            text, expected_pubkey_b64=pubkey_b64, key_info=key_info
        ):
            zw_hits.append({"file": rel, **hit})

    png_hits: list[dict] = []
    for rel, data in sorted(png_map.items()):
        hit = _extract_png_lsb_watermark(
            data, expected_pubkey_b64=pubkey_b64, key_info=key_info
        )
        if hit:
            png_hits.append({"file": rel, **hit})

    ast_cmp = None
    if ref_path:
        rp = Path(ref_path).expanduser().resolve()
        if not rp.exists():
            raise BuildError(f"Эталон --ref не найден: {rp}")
        if rp.is_file() and rp.suffix.lower() == ".json":
            ref_fp = json.loads(rp.read_text(encoding="utf-8"))
            if not isinstance(ref_fp, dict) or ref_fp.get("format") != FP_FORMAT:
                raise BuildError(f"Файл {rp} не является отпечатком {FP_FORMAT}")
        else:
            ref_py, _ = _collect_target_for_wm_check(str(rp))
            ref_fp = compute_ast_fingerprint(ref_py)
        sus_fp = compute_ast_fingerprint(py_map)
        ast_cmp = compare_ast_fingerprints(ref_fp, sus_fp)

    return {
        "target": str(Path(target_path).expanduser().resolve()),
        "zw_hits": zw_hits,
        "png_hits": png_hits,
        "ast_comparison": ast_cmp,
        "scanned_py": len(py_map),
        "scanned_png": len(png_map),
    }




# --- Видимый авторский бренд (brand), Mini Apps (webapp/) и Advisory/Kill-Switch (v0.8.0) ---
def _sanitize_brand(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    name = str(raw.get("name") or "").strip()[:64]
    badge = str(raw.get("badge") or "").strip()[:24]
    emoji_id = str(raw.get("emoji_id") or "").strip()
    tagline = str(raw.get("tagline") or "").strip()[:120]
    channel = str(raw.get("channel") or "").strip()
    accent = str(raw.get("accent") or "").strip()
    footer = str(raw.get("footer") or "").strip()[:120]

    if name:
        out["name"] = name
    if badge:
        out["badge"] = badge
    if emoji_id and emoji_id.isdigit() and 10 <= len(emoji_id) <= 24:
        out["emoji_id"] = emoji_id
    if tagline:
        out["tagline"] = tagline
    if channel:
        out["channel"] = _validate_http_url(channel)
    if accent:
        if re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            out["accent"] = accent.upper()
        else:
            raise BuildError(f"Цвет бренда --brand-accent должен быть в формате #RRGGBB (получено {accent!r})")
    if footer:
        out["footer"] = footer
    return out or None


def _extract_meta_brand(meta_lines: list[str]) -> dict:
    res: dict[str, str] = {}
    for line in meta_lines:
        m = META_BRAND_RE.match(line.strip())
        if m:
            res[m.group(1).lower()] = m.group(2).strip()
    return res


def _resolve_brand(
    root: Path,
    meta_lines: list[str],
    *,
    single_file: bool = False,
    brand_file: str | None = None,
    cli_brand: dict | None = None,
) -> dict | None:
    merged: dict[str, str] = {}

    # 1. Глобальный конфиг / env (базовый профиль автора)
    for field in BRAND_FIELDS:
        val = _get_effective_setting(f"brand_{field}")
        if isinstance(val, str) and val.strip():
            merged[field] = val.strip()

    # 2. # meta brand_* из шапки main.py
    merged.update(_extract_meta_brand(meta_lines))

    # 3. Файл brand.json (в корне модуля или через --brand-file)
    bpath = Path(brand_file).expanduser().resolve() if brand_file else (None if single_file else root / BRAND_FILE_NAME)
    if bpath and bpath.is_file() and not bpath.is_symlink():
        try:
            bdoc = json.loads(bpath.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise BuildError(f"Не удалось прочитать {bpath}: {exc}") from exc
        if isinstance(bdoc, dict):
            for field in BRAND_FIELDS:
                v = bdoc.get(field)
                if isinstance(v, str) and v.strip():
                    merged[field] = v.strip()

    # 4. Явные CLI-флаги --brand-*
    if isinstance(cli_brand, dict):
        for field in BRAND_FIELDS:
            v = cli_brand.get(field)
            if isinstance(v, str) and v.strip():
                merged[field] = v.strip()

    if not merged:
        return None

    # Подставляем name из # meta developer, если задан хотя бы badge/channel/tagline
    if "name" not in merged:
        for line in meta_lines:
            if "meta developer:" in line.lower():
                dev = line.split(":", 1)[1].strip()
                if dev:
                    merged["name"] = dev
                    break
    return _sanitize_brand(merged)


def _detect_webapp(files: dict[str, bytes]) -> dict | None:
    """Обнаруживает встроенный Telegram Mini App (webapp/index.html) в файлах модуля."""
    web_files = sorted(
        rel
        for rel in files
        if PurePosixPath(rel).parts and PurePosixPath(rel).parts[0] == WEBAPP_DIR_NAME
    )
    if not web_files:
        return None
    if WEBAPP_ENTRY_NAME not in files:
        raise BuildError(
            f"Найдена папка {WEBAPP_DIR_NAME}/, но отсутствует входной файл {WEBAPP_ENTRY_NAME}"
        )
    total_bytes = sum(len(files[f]) for f in web_files)
    return {
        "entry": WEBAPP_ENTRY_NAME,
        "files_count": len(web_files),
        "total_bytes": total_bytes,
        "bridge": True,
    }


def _canonical_advisory_payload(adv: dict) -> bytes:
    payload = {
        "domain": ADVISORY_DOMAIN,
        "format": adv.get("format"),
        "version": adv.get("version"),
        "id": adv.get("id"),
        "module": adv.get("module"),
        "level": adv.get("level"),
        "message": adv.get("message"),
        "kill_sha256": adv.get("kill_sha256"),
        "kill_version": adv.get("kill_version"),
        "action": adv.get("action"),
        "created_at": adv.get("created_at"),
        "issuer_owner": adv.get("issuer_owner"),
        "issuer_key_id": adv.get("issuer_key_id"),
        "issuer_public_key": adv.get("issuer_public_key"),
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def verify_advisory(
    adv: dict,
    *,
    expected_pubkey_b64: str | None = None,
    key_path: str | None = None,
) -> dict:
    if not isinstance(adv, dict):
        raise BuildError("Advisory не является JSON-объектом")
    if adv.get("format") != ADVISORY_FORMAT or adv.get("version") != ADVISORY_VERSION:
        raise BuildError("Неизвестный формат или версия advisory")
    level = str(adv.get("level") or "").lower()
    if level not in {"info", "warn", "critical"}:
        raise BuildError(f"Неверный уровень advisory: {level!r}")
    sig_obj = adv.get("signature")
    if not isinstance(sig_obj, dict) or sig_obj.get("alg") != "ed25519" or not isinstance(sig_obj.get("sig"), str):
        raise BuildError("Отсутствует подпись Ed25519 у advisory")
    pub_b64 = adv.get("issuer_public_key")
    if not isinstance(pub_b64, str):
        raise BuildError("Отсутствует issuer_public_key у advisory")
    pub_bytes, canonical_pub, issuer_kid = _decode_ed25519_pubkey(pub_b64)
    if adv.get("issuer_key_id") and adv.get("issuer_key_id") != issuer_kid:
        raise BuildError("issuer_key_id не совпадает с issuer_public_key в advisory")

    exp_pub = expected_pubkey_b64
    if key_path:
        exp_pub = _load_private_key(key_path)["public_key"]
    if exp_pub:
        _, e_pub, e_kid = _decode_ed25519_pubkey(exp_pub)
        if canonical_pub != e_pub:
            raise BuildError(f"Advisory подписан ключом {issuer_kid}, а ожидался {e_kid}")

    sig_bytes = base64.b64decode(sig_obj["sig"].strip(), validate=True)
    if not ed25519_verify(pub_bytes, _canonical_advisory_payload(adv), sig_bytes):
        raise BuildError("Подпись Ed25519 у advisory НЕДЕЙСТВИТЕЛЬНА!")
    return {
        "id": adv.get("id"),
        "module": adv.get("module"),
        "level": level,
        "message": adv.get("message"),
        "kill_sha256": adv.get("kill_sha256"),
        "kill_version": adv.get("kill_version"),
        "action": adv.get("action"),
        "created_at": adv.get("created_at"),
        "issuer_owner": adv.get("issuer_owner"),
        "issuer_key_id": issuer_kid,
        "issuer_public_key": canonical_pub,
    }


def create_advisory(
    *,
    issuer_key_path: str,
    module_name: str,
    message: str,
    level: str = "warn",
    kill_sha256: str | None = None,
    kill_version: str | None = None,
    action: str | None = None,
    repo_dir: str | None = None,
    out_file: str | None = None,
) -> dict:
    """Создаёт Ed25519-подписанное объявление или Kill-Switch и встраивает в pypy.json."""
    lvl = level.strip().lower()
    if lvl not in {"info", "warn", "critical"}:
        raise BuildError("level должен быть info, warn или critical")
    if not module_name.strip():
        raise BuildError("Укажи --module <ИмяМодуля> (или * для всего репозитория)")
    if not message.strip():
        raise BuildError("Укажи текст объявления --message")
    act = (action or ("update" if (kill_sha256 or kill_version or lvl == "critical") else "info")).strip().lower()
    if act not in {"info", "update", "rollback", "disable"}:
        raise BuildError("action должен быть info, update, rollback или disable")

    issuer = _load_private_key(issuer_key_path)
    now_iso = _format_iso_utc()
    adv_id = hashlib.sha256(
        f"{module_name}:{now_iso}:{secrets.token_hex(6)}".encode("utf-8")
    ).hexdigest()[:12]

    adv: dict = {
        "format": ADVISORY_FORMAT,
        "version": ADVISORY_VERSION,
        "id": adv_id,
        "module": module_name.strip(),
        "level": lvl,
        "message": message.strip()[:300],
        "kill_sha256": kill_sha256.strip().lower() if kill_sha256 else None,
        "kill_version": kill_version.strip() if kill_version else None,
        "action": act,
        "created_at": now_iso,
        "issuer_owner": issuer["owner"],
        "issuer_key_id": issuer["key_id"],
        "issuer_public_key": issuer["public_key"],
    }
    sig_b = ed25519_sign(issuer["seed"], _canonical_advisory_payload(adv))
    adv["signature"] = {
        "alg": "ed25519",
        "sig": base64.b64encode(sig_b).decode("ascii"),
    }

    written_path: Path | None = None
    if repo_dir:
        rpath = Path(repo_dir).expanduser().resolve() / REPO_MANIFEST_NAME
        if not rpath.is_file():
            raise BuildError(f"В папке {repo_dir} нет {REPO_MANIFEST_NAME}")
        doc = json.loads(rpath.read_text(encoding="utf-8"))
        adv_list = doc.get("advisories")
        if not isinstance(adv_list, list):
            adv_list = []
        adv_list.append(adv)
        doc["advisories"] = adv_list[-20:]
        rpath.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written_path = rpath
    elif out_file:
        opath = Path(out_file).expanduser().resolve()
        opath.parent.mkdir(parents=True, exist_ok=True)
        opath.write_text(json.dumps(adv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written_path = opath

    return {"advisory": adv, "output": written_path}


def _make_native_manifest(
    entry: Path,
    class_name: str,
    meta_lines: list[str],
    version: object | None,
    update_url: str | None = None,
    brand: dict | None = None,
    webapp: dict | None = None,
) -> dict:
    """Манифест нативного .pypy-архива (читается PypyLoader)."""
    manifest = {
        "format": NATIVE_FORMAT,
        "format_version": NATIVE_FORMAT_VERSION,
        "entry": entry.name,
        "class": class_name,
        "name": class_name,
        "version_repr": repr(version) if version is not None else None,
        "metadata": list(meta_lines),
        "builder": {"name": "pypy_build", "version": TOOL_VERSION},
    }
    if update_url:
        manifest["update_url"] = update_url
    if brand:
        manifest["brand"] = brand
    if webapp:
        manifest["webapp"] = webapp
    return manifest


PACK_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp", ".ttf", ".otf", ".woff",
    ".woff2", ".mp3", ".ogg", ".opus", ".wav", ".m4a", ".aac", ".flac", ".mp4", ".webm",
    ".mov", ".mkv", ".tgs", ".txt", ".json", ".csv", ".md",
}


def build_pack(source, *, module, name, revision=1, key, out=None):
    """Build a signed, data-only archive for one module class."""
    if not (module.isidentifier() and name.isidentifier()) or max(len(name), len(module)) > 80:
        raise BuildError("Нужны имя класса и имя набора до 80 символов без пробелов")
    if type(revision) is not int or not 1 <= revision <= 999999999:
        raise BuildError("Номер версии набора от 1 до 999999999")
    root = Path(source).expanduser().resolve()
    output = Path(out or f"{name}.pypypack").expanduser().resolve()
    if not root.is_dir() or output.suffix != ".pypypack":
        raise BuildError("Укажи папку ресурсов и выходной файл .pypypack")
    files, seen = {}, set()
    patterns = _load_pypyignore(root)
    total = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if path == output or any(part.startswith(".") for part in rel.parts):
            continue
        if _is_ignored(rel.as_posix(), path.is_dir(), patterns):
            continue
        if path.is_symlink() or (not path.is_dir() and not path.is_file()):
            raise BuildError(f"Недопустимый файл набора {rel}")
        if path.is_dir():
            continue
        filename = "assets/" + rel.as_posix()
        if (path.suffix.lower() not in PACK_EXTENSIONS or "\\" in filename or ":" in filename
                or filename.casefold() in seen or len(filename.encode()) > 512):
            raise BuildError(f"Недопустимый ресурс или повтор имени {rel}")
        seen.add(filename.casefold())
        size = path.stat().st_size
        total += size
        if size > MAX_FILE_UNPACKED or total > MAX_TOTAL_UNPACKED or len(files) >= MAX_FILES - 1:
            raise BuildError("Набор превышает лимит .pypy")
        data = path.read_bytes()
        _publication_check(filename, data, check_literals=True)
        files[filename] = data
    if not files:
        raise BuildError("Папка ресурсов пуста")
    manifest = {"format": "heroku-pypypack", "format_version": 1, "class": module,
                "name": name, "version_repr": str(revision), "entry": None, "metadata": []}
    signed = _sign_manifest_and_files(manifest, files, _load_private_key(key))
    files[NATIVE_MANIFEST_NAME] = json.dumps(signed, ensure_ascii=False).encode()
    raw = _make_zip(files)
    _check_limits(files, raw)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(raw)
    return output


def _run_pack(argv):
    parser = argparse.ArgumentParser(prog="pypy_build.py pack")
    parser.add_argument("source")
    parser.add_argument("--module", required=True, help="Имя класса подписанного модуля")
    parser.add_argument("--name", required=True, help="Имя набора для sdk.pack")
    parser.add_argument("--revision", type=int, default=1)
    parser.add_argument("--sign-key", required=True)
    parser.add_argument("-o", "--out")
    args = parser.parse_args(argv)
    print("Готово", build_pack(args.source, module=args.module, name=args.name,
                              revision=args.revision, key=args.sign_key, out=args.out))
    return 0


LIB_META = "_pypy_library.json"


def _library_path(name):
    parts = PurePosixPath(name).parts
    if (not parts or str(PurePosixPath(name)) != name or "\\" in name or ":" in name
            or name.startswith("/") or any(p.startswith(".") for p in parts)
            or PurePosixPath(name).suffix.lower() not in {
                ".py", ".json", ".txt", ".md", ".css", ".js", ".html", ".csv", ".xml",
                ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ttf", ".woff",
                ".otf", ".woff2", ".mp3", ".ogg", ".mp4", ".tgs", ".webm", ".wav",
            }):
        raise BuildError(f"Недопустимый путь в .pypylib: {name!r}")


def build_library(source, *, out=None, name=None, exports=None, target="wasm"):
    import keyword
    path = Path(source).expanduser().resolve()
    name = name or path.stem
    if not name.isidentifier() or keyword.iskeyword(name) or name == "__init__":
        raise BuildError("Нужно имя библиотеки, допустимое для import")
    output = Path(out or f"{name}.pypylib").expanduser().resolve()
    if output.suffix != ".pypylib" or output == path:
        raise BuildError("Укажи новый файл с расширением .pypylib")
    if path.is_file() and path.suffix.lower() in {".rs", ".c", ".cpp", ".cc", ".cxx", ".wasm", ".ts"}:
        try:
            from pypy_components import make_library
            files = make_library(path, name, exports, target)
            if len(files[LIB_META]) > 16384:
                raise ValueError("Слишком большой заголовок .pypylib")
            raw = _make_zip(files)
            _check_limits(files, raw)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(raw)
            return output
        except (ValueError, RuntimeError, ImportError) as exc:
            raise BuildError(f"lib: {exc}") from exc
    if path.is_file() and path.suffix == ".py":
        files = {"__init__.py": path.read_bytes()}
    elif path.is_dir() and (path / "__init__.py").is_file() and not (path / "__init__.py").is_symlink():
        files = _collect_files(path, path / "__init__.py", False, output)
    else:
        raise BuildError("Для lib нужен файл .py или пакет с __init__.py")
    if LIB_META in files:
        raise BuildError(f"{LIB_META} зарезервирован")
    for rel, data in files.items():
        _library_path(rel)
        _publication_check(rel, data, check_literals=True)
        if rel.endswith(".py"):
            compile(data, rel, "exec", dont_inherit=True)
    files[LIB_META] = json.dumps({"format": "pypylib-1", "name": name}).encode()
    raw = _make_zip(files)
    _check_limits(files, raw)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(raw)
    return output


def _expand_libraries(files):
    import keyword
    seen = set()
    for path in list(files):
        if not path.startswith("libraries/") or not path.endswith(".pypylib"):
            continue
        raw = files.pop(path)
        if len(raw) > MAX_ARCHIVE_BYTES or path.count("/") != 1:
            raise BuildError(f"Проверь размер и расположение {path}")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                _check_zip_limits(len(raw), archive)
                entries = archive.infolist()
                names = {i.filename.casefold() for i in entries}
                if len(names) != len(entries) or len(entries) > MAX_FILES:
                    raise BuildError(f"Дубли или слишком много файлов в {path}")
                if archive.getinfo(LIB_META).file_size > 4096:
                    raise BuildError(f"Слишком большой манифест {path}")
                meta = json.loads(archive.read(LIB_META))
                name = meta.get("name") if isinstance(meta, dict) else None
                if (not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name)
                        or name == "__init__" or meta.get("format") != "pypylib-1"
                        or name.casefold() in seen or "__init__.py" not in archive.namelist()):
                    raise BuildError(f"Некорректная или повторная библиотека {path}")
                seen.add(name.casefold())
                prefix = "libraries/" + name
                if any(k.casefold().startswith(prefix.casefold() + "/")
                       or k.casefold() in {prefix.casefold() + ".py", "libraries.py"} for k in files):
                    raise BuildError(f"Имя {name} занято в проекте")
                files.setdefault("libraries/__init__.py", b"")
                for i in entries:
                    if i.filename == LIB_META:
                        continue
                    _library_path(i.filename)
                    if i.flag_bits & 1 or i.orig_filename != i.filename:
                        raise BuildError(f"Некорректная запись {path}")
                    files[prefix + "/" + i.filename] = archive.read(i)
                    _check_limits(files, b"")
        except (ValueError, KeyError, zipfile.BadZipFile, NotImplementedError) as exc:
            raise BuildError(f"Повреждена библиотека {path}: {exc}") from exc


def _run_lib(argv):
    parser = argparse.ArgumentParser(prog="pypy_build.py lib")
    parser.add_argument("source")
    parser.add_argument("--name", help="Имя для импорта внутри модуля")
    parser.add_argument("--export", action="append", default=[], help="Имя и сигнатура, например add=i32,i32->i32")
    parser.add_argument("--target", choices=("wasm", "native", "both"), default="wasm")
    parser.add_argument("-o", "--out")
    args = parser.parse_args(argv)
    exports = {}
    for item in args.export:
        key, sep, spec = item.partition("=")
        if not sep or key in exports:
            raise BuildError("Нужны уникальные --export 'имя=i32->i32'")
        exports[key] = spec
    print("Готово", build_library(args.source, out=args.out, name=args.name, exports=exports, target=args.target))
    return 0


def _component_project(root, entry=None):
    if not (root / "pypy.toml").exists():
        return None, None
    try:
        from pypy_components import project, synthetic_source
        doc = project(root)
        if doc["mode"] == "standalone":
            if entry:
                raise ValueError("В standalone точку входа формирует билдер")
            return doc, synthetic_source(doc)
        return doc, None
    except (ImportError, ValueError, TypeError, RecursionError) as exc:
        raise BuildError(f"pypy.toml: {exc}") from exc


def build(
    source: str,
    *,
    entry: str | None = None,
    out: str | None = None,
    class_name: str | None = None,
    fmt: str = "native",
    _media_cache: dict | None = None,
    sign_key: str | None = None,
    update_url: str | None = None,
    expires_in: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
    embed_assets: bool = False,
    bundle_deps: bool = False,
    optimize_assets: bool = False,
    version_from_git: bool = False,
    protect: bool = False,
    obfuscate: bool = True,
    lock_ids: list[int] | str | None = None,
    watermark: bool = False,
    wm_author: str | None = None,
    fp_out: str | None = None,
    brand: dict | None = None,
    brand_file: str | None = None,
):
    """Собирает .pypy. fmt: native (zip) или wrapper (self-extracting Python)."""
    if fmt not in {"native", "wrapper"}:
        raise BuildError("Формат должен быть native или wrapper")
    if (sign_key or expires_in or expires_at or revoke_url) and fmt != "native":
        raise BuildError(
            "Флаги подписи (--sign-key, --expires-in, --expires-at, --revoke-url) "
            "поддерживаются только для формата --format native."
        )
    parsed_lock_ids = _parse_lock_ids(lock_ids)
    if parsed_lock_ids and not protect:
        protect = True
    if protect and fmt != "native":
        raise BuildError(
            "Защита кода (--protect / --lock-ids) поддерживается только для --format native."
        )
    if (expires_in or expires_at or revoke_url) and not sign_key:
        raise BuildError(
            "Флаги --expires-in, --expires-at и --revoke-url требуют --sign-key."
        )
    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise BuildError(f"Нет такого пути: {source_path}")

    single_file = source_path.is_file()
    project_doc, generated = (None, None) if single_file else _component_project(source_path, entry)
    if project_doc and not generated:
        entry = entry or project_doc["module"].get("entry")
    if generated and (protect or watermark or bundle_deps or embed_assets):
        raise BuildError("В standalone используй подпись и готовые локальные ресурсы. Флаги обработки Python доступны в hybrid.")
    if single_file:
        if source_path.suffix.lower() != ".py":
            raise BuildError("Исходный файл должен быть .py")
        if source_path.name == "__init__.py":
            raise BuildError("Нельзя собирать __init__.py как отдельный модуль.")
        if entry and entry != source_path.name:
            raise BuildError("Для одиночного файла --entry не нужен.")
        root = source_path.parent
        entry_path = source_path
    else:
        root = source_path
        entry_path = root / "main.py" if generated else _pick_entry(root, entry)

    entry_stem = entry_path.stem
    if not entry_stem.isidentifier() or keyword.iskeyword(entry_stem):
        raise BuildError(
            f"Имя входного файла {entry_path.name!r} не годится для импорта: "
            "переименуй в main.py."
        )

    source_text = generated or _read_text(entry_path)
    try:
        tree = ast.parse(source_text, filename=str(entry_path))
    except SyntaxError as exc:
        raise BuildError(f"Синтаксическая ошибка в {entry_path}: {exc}") from exc

    classes = _module_class_names(tree)
    if class_name:
        if class_name not in classes:
            raise BuildError(
                f"Класс {class_name!r} не найден. Найдены: {', '.join(classes) or '—'}"
            )
        selected_class = class_name
    elif len(classes) == 1:
        selected_class = classes[0]
    elif not classes:
        raise BuildError(
            "В файле нет класса-наследника loader.Module. "
            "Нужен class MyMod(loader.Module)."
        )
    else:
        raise BuildError(
            "Найдено несколько классов-наследников loader.Module: "
            + ", ".join(classes)
            + ". Укажи --class-name."
        )

    meta_lines = _extract_meta(source_text, tree)
    warnings: list[str] = []
    if not single_file and not bundle_deps and not generated:
        extra_reqs, req_warnings = _read_requirements_txt(root)
        warnings.extend(req_warnings)
        if extra_reqs:
            meta_lines = _merge_requires(meta_lines, extra_reqs)

    resolved_update_url = (
        _validate_http_url(update_url)
        if update_url
        else _extract_meta_update_url(meta_lines)
    )
    version = _extract_version(tree)
    if version_from_git:
        git_ver = _get_version_from_git(root)
        if git_ver is not None:
            version = git_ver
        else:
            warnings.append("--version-from-git: git-теги не найдены, оставлена версия из main.py")

    output_path = (
        Path(out).expanduser().resolve()
        if out
        else Path.cwd().resolve()
        / (
            f"{selected_class}.pypy"
            if fmt == "native"
            else f"{selected_class}.wrapper.pypy"
        )
    )
    files = _collect_files(root, entry_path, single_file, output_path)
    if any(n in {"_pypy_components.json", "_pypy_runtime.py"} or n.startswith("_pypy_bin/") for n in files):
        raise BuildError("Пути _pypy_components.json, _pypy_runtime.py и _pypy_bin/ зарезервированы билдером")
    if generated:
        from pypy_engine import component_entry
        files["main.py"] = component_entry(selected_class, project_doc["commands"]).encode()
    components = None
    if project_doc or any(n.startswith("libraries/") and n.endswith(".pypylib") for n in files):
        try:
            from pypy_components import assemble
            components = assemble(project_doc, root, files, bool(generated), fmt == "native")
        except (ValueError, RuntimeError, RecursionError, ImportError, OSError, TypeError, KeyError, zipfile.BadZipFile) as exc:
            raise BuildError(f"Компоненты: {exc}") from exc
    if entry_path.name not in files:
        raise BuildError(f"Входной файл {entry_path.name} не попал в архив")
    if "permissions.json" in files:
        known = {"profiles", "messages", "storage", "network", "media", "secrets", "system"}
        try:
            if len(files["permissions.json"]) > 4096:
                raise ValueError
            permissions = json.loads(files["permissions.json"])
            if not isinstance(permissions, list) or not all(isinstance(v, str) and v in known for v in permissions):
                raise ValueError
        except (ValueError, RecursionError):
            raise BuildError("permissions.json — JSON-список до 4 КБ. Допустимы " + ", ".join(sorted(known)))
    _expand_libraries(files)
    for name, data in files.items():
        _publication_check(name, data, check_literals=protect)
    if protect and any(n.startswith("libs/") and n.endswith(".py") for n in files):
        warnings.append("Внимание: вручную добавленные libs/*.py доступны открыто. Для своего кода используй .pypylib.")
    if embed_assets:
        try:
            from pypy_embed import embed
            from http.client import HTTPException
            embed(files, {} if _media_cache is None else _media_cache)
        except (ValueError, SyntaxError, OSError, HTTPException) as exc:
            raise BuildError(f"--embed-assets: {exc}") from exc
    bundled = {}
    if bundle_deps:
        specs = [token for line in meta_lines if (match := REQUIRES_LINE_RE.match(line.strip()))
                 for token in match.group(1).split()]
        req_file = root / REQUIREMENTS_NAME
        if not single_file and req_file.is_file() and not req_file.is_symlink():
            specs.extend(line.split("#", 1)[0].strip() for line in _read_text(req_file).splitlines()
                         if line.split("#", 1)[0].strip())
        try:
            from pypy_deps import bundle
            bundled = bundle(files, specs, max_files=MAX_FILES, max_size=MAX_FILE_UNPACKED,
                             max_total=MAX_TOTAL_UNPACKED)
        except (ImportError, ValueError, OSError, SyntaxError) as exc:
            raise BuildError(f"--bundle-deps: {exc}") from exc
        meta_lines = [line for line in meta_lines if not REQUIRES_LINE_RE.match(line.strip())]
    warnings.extend(_check_sources(files, single_file=single_file))
    optimized_saved = 0
    if optimize_assets:
        files, optimized_saved, opt_warns = _optimize_assets_in_place(files)
        warnings.extend(opt_warns)

    loaded_sign_key = _load_private_key(sign_key) if sign_key else None
    watermark_info = None
    fp_written_path: Path | None = None
    if watermark:
        eff_wm_author = (wm_author or "").strip()
        if not eff_wm_author and loaded_sign_key:
            eff_wm_author = loaded_sign_key["owner"]
        if not eff_wm_author:
            for ml in meta_lines:
                if "meta developer:" in ml.lower():
                    eff_wm_author = ml.split(":", 1)[1].strip()
                    break
        eff_wm_author = eff_wm_author or "@developer"
        files, watermark_info, wm_warns = _apply_watermarks(
            files,
            author=eff_wm_author,
            class_name=selected_class,
            sign_key_info=loaded_sign_key,
        )
        warnings.extend(wm_warns)
        fp_target = (
            Path(fp_out).expanduser().resolve()
            if fp_out
            else output_path.with_suffix(".fp.json")
        )
        fp_target.parent.mkdir(parents=True, exist_ok=True)
        fp_target.write_text(
            json.dumps(watermark_info["fingerprint"], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        fp_written_path = fp_target

    resolved_brand = _resolve_brand(
        root,
        meta_lines,
        single_file=single_file,
        brand_file=brand_file,
        cli_brand=brand,
    )
    detected_webapp = _detect_webapp(files)
    signature_info = None
    protection_info = None

    if fmt == "native":
        if NATIVE_MANIFEST_NAME in files:
            raise BuildError(
                f"В корне модуля уже есть {NATIVE_MANIFEST_NAME!r}; это имя "
                "зарезервировано под манифест. Переименуй файл."
            )
        manifest = _make_native_manifest(
            entry_path,
            selected_class,
            meta_lines,
            version,
            update_url=resolved_update_url,
            brand=resolved_brand,
            webapp=detected_webapp,
        )
        if protect:
            files, prot_meta = _protect_module_files(
                files,
                class_name=selected_class,
                entry_name=entry_path.name,
                obfuscate=obfuscate,
                lock_ids=parsed_lock_ids,
                sign_key_info=loaded_sign_key,
            )
            manifest["protected"] = prot_meta
            protection_info = {
                "obfuscated": bool(obfuscate),
                "lock_mode": prot_meta["lock_mode"],
                "lock_count": len(parsed_lock_ids),
                "protected_count": prot_meta["protected_count"],
                "owner_unlock": bool(loaded_sign_key),
            }
        if sign_key:
            key_info = loaded_sign_key
            signed_dt = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            signed_at_str = _format_iso_utc(signed_dt)
            resolved_exp = _resolve_expiry(
                signed_dt=signed_dt, expires_in=expires_in, expires_at=expires_at
            )
            resolved_rev = (
                _validate_http_url(revoke_url)
                if revoke_url
                else _extract_meta_revoke_url(meta_lines)
            )
            manifest = _sign_manifest_and_files(
                manifest,
                files,
                key_info,
                signed_at=signed_at_str,
                expires_at=resolved_exp,
                revoke_url=resolved_rev,
            )
            signature_info = {
                "owner": key_info["owner"],
                "key_id": key_info["key_id"],
                "public_key": key_info["public_key"],
                "signed_at": signed_at_str,
                "expires_at": resolved_exp,
                "revoke_url": resolved_rev,
            }

        archive_files = dict(files)
        archive_files[NATIVE_MANIFEST_NAME] = json.dumps(
            manifest,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ).encode("utf-8")
        zip_bytes = _make_zip(archive_files)
        _check_limits(archive_files, zip_bytes)
        output_bytes = zip_bytes
        package = None
        payload_bytes = len(zip_bytes)

        try:
            with zipfile.ZipFile(io.BytesIO(output_bytes)) as check:
                if (
                    check.read(NATIVE_MANIFEST_NAME)
                    != archive_files[NATIVE_MANIFEST_NAME]
                ):
                    raise BuildError("Манифест не читается из собранного архива")
        except zipfile.BadZipFile as exc:
            raise BuildError(f"Не удалось проверить zip-архив: {exc}") from exc

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(output_bytes)
        final_size = len(output_bytes)
        result_files = sorted(archive_files)
        warnings.append(
            "нативный .pypy ставится через .lm/.pypydlm только при установленном "
            "PypyLoader; для стокового Heroku собирай с --format wrapper"
        )
    else:
        zip_bytes = _make_zip(files)
        _check_limits(files, zip_bytes)
        digest = hashlib.sha256(zip_bytes).hexdigest()
        safe_name = (
            re.sub(r"[^a-z0-9_]+", "_", selected_class.lower()).strip("_") or "module"
        )
        package = f"_pypy_{safe_name[:24]}_{digest[:12]}"
        payload = base64.b64encode(zip_bytes).decode("ascii")
        wrapper = _render_wrapper(
            selected_class,
            entry_stem,
            package,
            digest,
            meta_lines,
            version,
            payload,
        )

        try:
            compile(wrapper, str(output_path), "exec")
        except SyntaxError as exc:
            raise BuildError(f"Сгенерированный файл получился с ошибкой: {exc}") from exc

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(wrapper, encoding="utf-8")
        final_size = len(wrapper.encode("utf-8"))
        payload_bytes = len(payload)
        result_files = sorted(files)

    if components:
        warnings = [w.split(";")[0] if w.startswith("нативный .pypy ставится") else w for w in warnings]
    if not any("meta developer:" in line.lower() for line in meta_lines):
        warnings.append("нет строки '# meta developer: ...' — в .help не будет автора")
    if version is None:
        warnings.append("не найден __version__ — модуль будет без версии")

    return {
        "format": fmt,
        "output": output_path,
        "source": source_path,
        "entry": entry_path,
        "class_name": selected_class,
        "package": package,
        "files": result_files,
        "bundled": bundled,
        "components": components,
        "metadata": meta_lines,
        "update_url": resolved_update_url,
        "signature": signature_info,
        "brand": resolved_brand,
        "webapp": detected_webapp,
        "protection": protection_info,
        "watermark": watermark_info,
        "fingerprint_path": fp_written_path,
        "optimized_saved_bytes": optimized_saved,
        "version": version,
        "zip_bytes": zip_bytes,
        "payload_bytes": payload_bytes,
        "wrapper_bytes": final_size,
        "warnings": warnings,
    }


# --- Инспекция, распаковка и генерация скелета ------------------------------
def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _call_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _is_command_decorator(dec: ast.AST) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name):
        return target.id == "command"
    if isinstance(target, ast.Attribute):
        return target.attr == "command"
    return False


def _audit_python_source(filename: str, source: str) -> tuple[list[str], list[str]]:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return [], [f"{filename}: синтаксическая ошибка"]

    commands: list[str] = []
    seen_cmds: set[str] = set()
    findings: list[str] = []
    seen_findings: set[str] = set()

    def add_finding(label: str) -> None:
        item = f"{filename}: {label}"
        if item not in seen_findings:
            seen_findings.add(item)
            findings.append(item)

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for body_item in node.body:
                if not isinstance(
                    body_item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    continue
                cmd_name = _command_name(body_item)
                if cmd_name and cmd_name not in seen_cmds:
                    seen_cmds.add(cmd_name)
                    commands.append(cmd_name)

        elif isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod == "subprocess":
                    add_finding("импорт subprocess (запуск процессов)")
                elif root_mod == "ctypes":
                    add_finding("импорт ctypes (нативные вызовы)")
                elif root_mod == "socket":
                    add_finding("импорт socket (прямая сеть)")
                elif root_mod in {"urllib", "requests", "aiohttp", "httpx"}:
                    add_finding(f"сетевые запросы ({root_mod})")
                elif "sessions" in alias.name and root_mod in {
                    "telethon",
                    "herokutl",
                }:
                    add_finding("работа с сессией Telegram")

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root_mod = mod.split(".")[0]
            if root_mod == "subprocess":
                add_finding("импорт subprocess (запуск процессов)")
            elif root_mod == "ctypes":
                add_finding("импорт ctypes (нативные вызовы)")
            elif root_mod == "socket":
                add_finding("импорт socket (прямая сеть)")
            elif root_mod in {"urllib", "requests", "aiohttp", "httpx"}:
                add_finding(f"сетевые запросы ({root_mod})")
            elif "sessions" in mod and root_mod in {"telethon", "herokutl"}:
                add_finding("работа с сессией Telegram")
            for alias in node.names:
                if alias.name in {"system", "popen"} and root_mod == "os":
                    add_finding(f"вызов os.{alias.name} (команды ОС)")
                elif alias.name == "StringSession":
                    add_finding("доступ к StringSession")

        elif isinstance(node, ast.Call):
            cname = _call_name(node.func)
            if cname in {"eval", "exec", "compile", "__import__"}:
                add_finding(f"динамический код ({cname})")
            elif cname in {"os.system", "os.popen"} or (
                cname and (cname.startswith("os.spawn") or cname.startswith("os.exec"))
            ):
                add_finding(f"команды ОС ({cname})")
            elif cname in {"shutil.rmtree", "os.remove", "os.unlink"}:
                add_finding(f"удаление файлов ({cname})")
            elif cname and ("export_session" in cname or cname.endswith("StringSession")):
                add_finding("доступ к сессии Telegram")

        elif isinstance(node, ast.Attribute):
            if node.attr == "session":
                add_finding("обращение к .session")

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if ".session" in node.value.lower():
                add_finding("упоминание .session файла")

    return commands, findings


def _load_pypy_zip(archive_path: str) -> tuple[str, bytes, bytes, dict]:
    """Читает native или wrapper .pypy БЕЗ исполнения кода и возвращает zip-байты."""
    path = Path(archive_path).expanduser().resolve()
    if not path.is_file():
        raise BuildError(f"Файл не найден: {path}")
    file_size = path.stat().st_size
    if file_size > MAX_ARCHIVE_BYTES * 2:
        raise BuildError(f"Файл слишком большой: {_mb(file_size)} МБ")

    raw = path.read_bytes()
    if zipfile.is_zipfile(io.BytesIO(raw)):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                _check_zip_limits(len(raw), zf)
                if NATIVE_MANIFEST_NAME not in zf.namelist():
                    raise BuildError(f"В zip-архиве нет {NATIVE_MANIFEST_NAME}")
                with zf.open(NATIVE_MANIFEST_NAME) as handle:
                    mraw = handle.read(MAX_MANIFEST_BYTES + 1)
                if len(mraw) > MAX_MANIFEST_BYTES:
                    raise BuildError("Манифест превышает лимит 256 КБ")
                manifest = json.loads(mraw.decode("utf-8"))
        except (zipfile.BadZipFile, OSError, KeyError, RuntimeError, ValueError) as exc:
            raise BuildError(f"Не удалось прочитать нативный .pypy: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != NATIVE_FORMAT:
            raise BuildError("Неверный формат манифеста .pypy")
        return "native", raw, raw, manifest

    # Пробуем разобрать wrapper-.pypy через AST (без exec!).
    try:
        text = raw.decode("utf-8-sig")
        tree = ast.parse(text, filename=str(path))
    except (UnicodeDecodeError, SyntaxError) as exc:
        raise BuildError(
            f"Файл не является ни нативным zip .pypy, ни валидным wrapper-.pypy: {exc}"
        ) from exc

    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in {
                "_PYPY_PAYLOAD",
                "_PYPY_CLASS",
                "_PYPY_ENTRY",
                "_PYPY_PACKAGE",
                "_PYPY_SHA256",
            }:
                if isinstance(node.value, ast.Constant) and isinstance(
                    node.value.value, str
                ):
                    consts[target.id] = node.value.value

    if "_PYPY_PAYLOAD" not in consts:
        raise BuildError("В файле не найден _PYPY_PAYLOAD — это не wrapper-.pypy")

    try:
        zip_bytes = base64.b64decode(consts["_PYPY_PAYLOAD"], validate=False)
    except Exception as exc:
        raise BuildError(f"Не удалось декодировать _PYPY_PAYLOAD: {exc}") from exc

    if not zipfile.is_zipfile(io.BytesIO(zip_bytes)):
        raise BuildError("_PYPY_PAYLOAD внутри wrapper не является zip-архивом")

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        _check_zip_limits(len(zip_bytes), zf)

    meta_lines = _extract_meta(text, tree)
    version = _extract_version(tree)
    cls_name = consts.get("_PYPY_CLASS") or path.stem
    entry_stem = consts.get("_PYPY_ENTRY") or "main"
    manifest = {
        "format": "heroku-pypy-wrapper",
        "format_version": 1,
        "entry": f"{entry_stem}.py",
        "class": cls_name,
        "name": cls_name,
        "version_repr": repr(version) if version is not None else None,
        "metadata": meta_lines,
        "package": consts.get("_PYPY_PACKAGE"),
    }
    return "wrapper", raw, zip_bytes, manifest


def inspect_archive(archive_path: str) -> dict:
    """Инспектирует native или wrapper .pypy без распаковки на диск."""
    fmt, raw_file, zip_bytes, manifest = _load_pypy_zip(archive_path)
    sig_result = (
        _verify_native_zip_signature(zip_bytes, manifest)
        if fmt == "native"
        else {"status": "unsigned", "reason": "wrapper-формат не поддерживает подпись"}
    )
    digest = hashlib.sha256(raw_file).hexdigest()
    files: list[tuple[str, int]] = []
    commands: list[str] = []
    seen_cmds: set[str] = set()
    findings: list[str] = []
    total_unpacked = 0
    has_libs = False

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            name = info.filename
            parts = PurePosixPath(name).parts
            if not parts or ".." in parts or "\\" in name or name.startswith(("/", "\\")):
                raise BuildError(f"Опасный путь в архиве: {name!r}")
            if parts[0] == "libs":
                has_libs = True
            files.append((name, info.file_size))
            total_unpacked += info.file_size
            if name.endswith(".py") and parts[0] != "libs":
                buf = io.BytesIO()
                with archive.open(info, "r") as source:
                    _copy_limited(source, buf, MAX_FILE_UNPACKED, name)
                try:
                    text = buf.getvalue().decode("utf-8-sig")
                except UnicodeDecodeError:
                    findings.append(f"{name}: не UTF-8")
                    continue
                file_cmds, file_findings = _audit_python_source(name, text)
                for cmd in file_cmds:
                    if cmd not in seen_cmds:
                        seen_cmds.add(cmd)
                        commands.append(cmd)
                findings.extend(file_findings)

    return {
        "format": fmt,
        "manifest": manifest,
        "brand": manifest.get("brand") if isinstance(manifest.get("brand"), dict) else None,
        "webapp": manifest.get("webapp") if isinstance(manifest.get("webapp"), dict) else None,
        "protected": manifest.get("protected") if isinstance(manifest.get("protected"), dict) else None,
        "signature": sig_result,
        "sha256": digest,
        "archive_size": len(raw_file),
        "unpacked_size": total_unpacked,
        "files": sorted(files, key=lambda item: item[0]),
        "commands": commands,
        "findings": findings,
        "has_libs": has_libs,
    }


def verify_archive(
    archive_path: str,
    *,
    pubkey_b64: str | None = None,
    key_path: str | None = None,
    revocations_path: str | None = None,
    now: float | None = None,
) -> dict:
    fmt, _raw, zip_bytes, manifest = _load_pypy_zip(archive_path)
    if fmt != "native":
        raise BuildError("Проверка подписи поддерживается только для нативных .pypy.")
    expected_pub = pubkey_b64
    if key_path:
        expected_pub = _load_private_key(key_path)["public_key"]
    revoked_entries = None
    if revocations_path:
        revoked_entries = verify_revocation_list(revocations_path)["entries"]
    return _verify_native_zip_signature(
        zip_bytes,
        manifest,
        expected_pubkey_b64=expected_pub,
        revoked_entries=revoked_entries,
        now=now,
    )


def unpack_archive(
    archive_path: str,
    *,
    out_dir: str | None = None,
    force: bool = False,
    include_manifest: bool = False,
    key_path: str | None = None,
) -> dict:
    """Безопасно распаковывает native или wrapper .pypy обратно в папку исходников."""
    fmt, _raw_file, zip_bytes, manifest = _load_pypy_zip(archive_path)
    default_name = re.sub(
        r"[^A-Za-z0-9_.-]+", "_", str(manifest.get("class") or "unpacked")
    ).strip("_") or "unpacked"
    target = (
        Path(out_dir).expanduser().resolve()
        if out_dir
        else Path.cwd().resolve() / f"{default_name}_src"
    )

    if target.exists():
        if not target.is_dir():
            raise BuildError(f"Путь {target} уже существует и это не папка.")
        if any(target.iterdir()) and not force:
            raise BuildError(
                f"Папка {target} не пуста. Укажи другую папку (-o) или флаг --force."
            )
        if force:
            shutil.rmtree(target)

    target.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    total = 0

    prot_meta = manifest.get("protected") if isinstance(manifest.get("protected"), dict) else None
    inner_zip_bytes: bytes | None = None
    if prot_meta:
        owner_ki = _load_private_key(key_path) if key_path else None
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            pname = str(prot_meta.get("payload") or PROTECTED_PAYLOAD_NAME)
            if pname not in archive.namelist():
                raise BuildError(f"В защищённом архиве отсутствует {pname}")
            container = archive.read(pname)
        inner_zip_bytes = _decrypt_protected_container(
            container,
            prot_meta,
            owner_key_info=owner_ki,
            class_name=str(manifest.get("class") or ""),
            entry_name=str(manifest.get("entry") or "main.py"),
        )

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            for info in archive.infolist():
                if prot_meta and info.filename == str(prot_meta.get("payload") or PROTECTED_PAYLOAD_NAME):
                    continue
                if info.is_dir():
                    continue
                name = info.filename
                if name == NATIVE_MANIFEST_NAME and not include_manifest:
                    continue
                parts = PurePosixPath(name).parts
                if (
                    not parts
                    or ".." in parts
                    or "\\" in name
                    or name.startswith(("/", "\\"))
                ):
                    raise BuildError(f"Опасный путь в архиве: {name!r}")
                dest = target.joinpath(*parts)
                if not dest.resolve().is_relative_to(target.resolve()):
                    raise BuildError(f"Путь выходит за пределы папки: {name!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                budget = min(MAX_FILE_UNPACKED, MAX_TOTAL_UNPACKED - total)
                with archive.open(info, "r") as source, open(dest, "wb") as output:
                    total += _copy_limited(source, output, budget, name)
                extracted.append(name)
        if inner_zip_bytes is not None:
            with zipfile.ZipFile(io.BytesIO(inner_zip_bytes)) as inner_arc:
                for info in inner_arc.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename
                    parts = PurePosixPath(name).parts
                    if not parts or ".." in parts or "\\" in name or name.startswith(("/", "\\")):
                        raise BuildError(f"Опасный путь в защищённом контейнере: {name!r}")
                    dest = target.joinpath(*parts)
                    if not dest.resolve().is_relative_to(target.resolve()):
                        raise BuildError(f"Путь выходит за пределы папки: {name!r}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    budget = min(MAX_FILE_UNPACKED, MAX_TOTAL_UNPACKED - total)
                    with inner_arc.open(info, "r") as source, open(dest, "wb") as output:
                        total += _copy_limited(source, output, budget, name)
                    extracted.append(name)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise

    return {
        "format": fmt,
        "output": target,
        "manifest": manifest,
        "files": sorted(extracted),
        "total_bytes": total,
    }


def _add_sdk_demo(target: Path, cmd: str) -> None:
    with (target / "extra.py").open("a", encoding="utf-8") as file:
        file.write(f'''
    @loader.command(ru_doc="| Открыть счётчик с кнопками")
    @sdk.safe
    async def {cmd}count(self, message):
        """Show the counter"""
        await self._counter(message)

    async def _counter(self, message, delta=0):
        value = sdk.storage.increment("count", delta) if delta else sdk.storage.get("count", 0)
        await sdk.menu(message, "Счётчик", f"Значение {{value}}", [
            [sdk.button("−1", self._counter, -1), sdk.button("+1", self._counter, 1)],
            [sdk.button("Справка", self._help_pages)],
        ])

    async def _help_pages(self, call):
        await sdk.pages(call, "Справка", [
            "Нажми +1 или −1 для изменения счётчика.",
            "Значение сохраняется в DATA_DIR.",
            "Команда .{cmd}count снова откроет счётчик.",
        ], per_page=1)
''')
    tests = target / "tests"
    tests.mkdir()
    steps = [
        {"send": f".{cmd}count", "expect": "Значение 0"},
        {"tap": "+1", "expect": "Значение 1"},
        {"tap": "Справка", "expect": "1/3"},
        {"tap": "Далее ›", "expect": "DATA_DIR"},
        {"send": f".{cmd}count", "expect": "Значение 1"},
    ]
    (tests / "demo.json").write_text(json.dumps(steps, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def init_project(
    name: str,
    *,
    directory: str | None = None,
    developer: str = "@JavaScript_XD",
    update_url: str | None = None,
    create_libs: bool = False,
    create_webapp: bool = False,
    create_sdk: bool = False,
) -> Path:
    """Создаёт готовый скелет многофайлового модуля Heroku для сборки в .pypy."""
    if update_url:
        update_url = _validate_http_url(update_url)
    class_name = name.strip()
    if not class_name.isidentifier() or keyword.iskeyword(class_name):
        raise BuildError(
            f"Имя модуля {name!r} должно быть валидным Python-идентификатором "
            "(например, MyCoolMod)."
        )

    cmd_prefix = re.sub(r"[^a-z0-9]+", "", class_name.lower()) or "mymod"
    folder_name = re.sub(r"[^a-z0-9_]+", "_", class_name.lower()).strip("_") or "mymod"
    target = (
        Path(directory).expanduser().resolve()
        if directory
        else Path.cwd().resolve() / folder_name
    )
    if target.exists() and any(target.iterdir()):
        raise BuildError(f"Папка {target} уже существует и не пуста.")

    (target / "assets").mkdir(parents=True, exist_ok=True)
    if create_libs:
        (target / "libs").mkdir(parents=True, exist_ok=True)
        (target / "libs" / ".gitkeep").write_text("", encoding="utf-8")
    if create_webapp:
        (target / WEBAPP_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (target / WEBAPP_DIR_NAME / "index.html").write_text(
            f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{class_name} Mini App</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script src="/pypy-bridge.js"></script>
<style>
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,sans-serif; background:#0b0f19; color:#eef2ff; padding:18px; }}
  .card {{ background:rgba(255,255,255,.07); border:1px solid rgba(255,255,255,.14); border-radius:20px; padding:18px; backdrop-filter:blur(18px); }}
  button {{ width:100%; padding:12px 16px; border:0; border-radius:14px; background:#7c3aed; color:#fff; font-weight:600; font-size:15px; margin-top:12px; cursor:pointer; }}
  pre {{ background:rgba(0,0,0,.35); padding:10px; border-radius:10px; overflow:auto; }}
</style>
</head>
<body>
  <div class="card">
    <h2>✨ {class_name}</h2>
    <p>Встроенный Telegram Mini App внутри <code>.pypy</code> (мост PypyBridge).</p>
    <button onclick="runPing()">⚡ Проверить мост Python ↔ WebApp</button>
    <pre id="out">Готов к работе...</pre>
  </div>
<script>
  if (window.Telegram && Telegram.WebApp) Telegram.WebApp.ready();
  async function runPing() {{
    const res = await window.PypyBridge.call("ping", {{ from: "webapp" }});
    document.getElementById("out").textContent = JSON.stringify(res, null, 2);
  }}
</script>
</body>
</html>
""",
            encoding="utf-8",
        )
    (target / "__init__.py").write_text(
        f"# Пакет модуля {class_name}\n", encoding="utf-8"
    )
    (target / "assets" / ".gitkeep").write_text("", encoding="utf-8")

    (target / "extra.py").write_text(
        f'''from .. import loader, utils


class ExtraMixin:
    """Дополнительные команды в отдельном файле."""

    @loader.command(ru_doc="| Проверка команды из отдельного файла")
    async def {cmd_prefix}ping(self, message):
        """Check command from a separate file"""
        await utils.answer(message, self.strings["pong"])
''',
        encoding="utf-8",
    )

    if create_sdk:
        extra = target / "extra.py"
        extra.write_text("from . import sdk\n" + _read_text(extra), encoding="utf-8")
        _add_sdk_demo(target, cmd_prefix)
    update_line = f"# meta update_url: {update_url}\n" if update_url else ""
    (target / "main.py").write_text(
        f'''# meta developer: {developer}
# meta version: 1.0.0
{update_line}
__version__ = (1, 0, 0)

from pathlib import Path

from .. import loader, utils

from .extra import ExtraMixin

# Постоянная папка данных модуля (переживает обновления .pypy):
#   from . import DATA_DIR  (или self.pypy_data_dir внутри методов)
# Встроенные pure-Python библиотеки можно класть в папку libs/ рядом с main.py.
ASSETS = Path(__file__).parent / "assets"


@loader.tds
class {class_name}(ExtraMixin, loader.Module):
    """Многофайловый модуль {class_name}"""

    strings = {{
        "name": "{class_name}",
        "hello": "👋 Привет, {{name}}! Модуль {class_name} работает.",
        "pong": "🏓 Pong из extra.py!",
    }}
    strings_ru = {{
        "name": "{class_name}",
        "hello": "👋 Привет, {{name}}! Модуль {class_name} работает.",
        "pong": "🏓 Pong из extra.py!",
    }}

    @loader.command(ru_doc="[имя] | Базовая команда модуля")
    async def {cmd_prefix}(self, message):
        """[name] | Basic module command"""
        name = utils.get_args_raw(message).strip() or "мир"
        await utils.answer(
            message,
            self.strings["hello"].format(name=utils.escape_html(name)),
        )
''',
        encoding="utf-8",
    )

    (target / REQUIREMENTS_NAME).write_text(
        "# Укажи по одной pip-зависимости на строку — билдер сам добавит их в # requires:\n"
        "# Например:\n"
        "# pillow>=10.0\n",
        encoding="utf-8",
    )

    (target / PYPYIGNORE_NAME).write_text(
        "# Файлы и папки, которые не попадут в .pypy-архив:\n"
        "*.bak\n"
        "*.tmp\n"
        "*.pypykey\n"
        "notes.md\n"
        "tests/\n",
        encoding="utf-8",
    )

    return target




def _extract_class_docstring(tree: ast.Module, class_name: str) -> str:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            doc = ast.get_docstring(node) or ""
            cleaned = " ".join(doc.split())
            return cleaned[:220]
    return ""


def _extract_meta_banner(meta_lines: list[str]) -> str | None:
    for line in meta_lines:
        match = META_BANNER_RE.match(line.strip())
        if match:
            try:
                return _validate_http_url(match.group(1))
            except BuildError:
                return None
    return None


def _github_raw_prefix(repo_url: str | None, branch: str = "main") -> str | None:
    if not repo_url:
        return None
    parsed = urllib.parse.urlsplit(repo_url)
    segs = [s for s in parsed.path.split("/") if s]
    if parsed.netloc.lower() in {"github.com", "www.github.com"} and len(segs) >= 2:
        return f"https://raw.githubusercontent.com/{segs[0]}/{segs[1]}/{branch}"
    return None


def _normalize_repo_url(repo_url: str | None) -> str | None:
    if not repo_url:
        return None
    cleaned = repo_url.strip()
    if not cleaned:
        return None
    # Поддержка короткого формата owner/repo -> https://github.com/owner/repo
    if "://" not in cleaned and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cleaned):
        cleaned = f"https://github.com/{cleaned}"
    cleaned = _validate_http_url(cleaned).rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned


def _copy_clean_sources(root: Path, dest_dir: Path, skip_resolved: set[Path]) -> list[str]:
    copied: list[str] = []
    ignore_patterns = _load_pypyignore(root)
    dest_resolved = dest_dir.resolve()
    root_resolved = root.resolve()
    if dest_resolved == root_resolved or dest_resolved.is_relative_to(root_resolved):
        return copied
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in IGNORE_DIRS or d.startswith(".") or (d == "target" and base == root and (root / "pypy.toml").is_file()):
                continue
            rel_dir = (base / d).relative_to(root).as_posix()
            if ignore_patterns and _is_ignored(rel_dir, True, ignore_patterns):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            if filename.startswith(".") and filename != PYPYIGNORE_NAME:
                continue
            if Path(filename).suffix.lower() in IGNORE_SUFFIXES:
                continue
            src_file = base / filename
            if src_file.is_symlink() or src_file.resolve() in skip_resolved:
                continue
            rel_posix = src_file.relative_to(root).as_posix()
            if ignore_patterns and _is_ignored(rel_posix, False, ignore_patterns):
                continue
            data = src_file.read_bytes()
            if (
                len(data) < 4096
                and b'"pypy-ed25519-private"' in data
                and b'"private_seed"' in data
            ):
                raise BuildError(
                    f"Обнаружен приватный ключ разработчика в {rel_posix!r}!"
                )
            out_file = dest_dir / rel_posix
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(data)
            copied.append(rel_posix)
    return copied


def _render_repo_readme(
    class_name: str,
    version: object | None,
    developer: str,
    repo_url: str | None,
) -> str:
    ver_s = (
        ".".join(str(x) for x in version)
        if isinstance(version, (tuple, list))
        else (str(version) if version else "1.0.0")
    )
    url = repo_url or f"https://github.com/<owner>/{class_name}"
    raw_url = url
    parsed = urllib.parse.urlsplit(url)
    segs = [s for s in parsed.path.split("/") if s]
    if parsed.netloc.lower() in {"github.com", "www.github.com"} and len(segs) >= 2:
        raw_url = f"https://raw.githubusercontent.com/{segs[0]}/{segs[1]}/main/{class_name}.py"
    else:
        raw_url = f"{url}/{class_name}.py"

    return (
        f"# {class_name} v{ver_s}\n\n"
        f"Модуль для юзербота **Heroku**, собранный с помощью **PypyBuilder {TOOL_VERSION}**.\n\n"
        f"- **Разработчик:** `{developer}`\n"
        f"- **Версия:** `{ver_s}`\n\n"
        f"## Установка\n\n"
        f"### С установленным PypyLoader (прямо по ссылке на репозиторий)\n\n"
        f"```text\n"
        f".dlm {url}\n"
        f"```\n"
        f"*(или `.pypydlm {url}`)*\n\n"
        f"### На стоковом Heroku (без PypyLoader)\n\n"
        f"```text\n"
        f".dlm {raw_url}\n"
        f"```\n\n"
        f"Или через `.addrepo`:\n"
        f"```text\n"
        f".addrepo {url}\n"
        f".dlm {class_name}\n"
        f"```\n"
    )


def build_repo(
    source: str,
    *,
    out_dir: str | None = None,
    entry: str | None = None,
    class_name: str | None = None,
    sign_key: str | None = None,
    update_url: str | None = None,
    repo_url: str | None = None,
    expires_in: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
    embed_assets: bool = False,
    bundle_deps: bool = False,
    optimize_assets: bool = False,
    version_from_git: bool = False,
    description: str | None = None,
    banner: str | None = None,
    tags: list[str] | None = None,
    protect: bool = False,
    obfuscate: bool = True,
    lock_ids: list[int] | str | None = None,
    watermark: bool = False,
    wm_author: str | None = None,
    brand: dict | None = None,
    brand_file: str | None = None,
    generate_delta: bool = True,
    include_sources: bool = True,
    write_readme: bool = True,
    zip_out: str | None = None,
) -> dict:
    """Собирает готовую папку GitHub-репозитория (<Mod>.pypy + <Mod>.py + pypy.json + full.txt)."""
    norm_repo_url = _normalize_repo_url(repo_url)
    effective_update_url = _validate_http_url(update_url) if update_url else norm_repo_url

    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise BuildError(f"Нет такого пути: {source_path}")

    # Предварительно определяем имя класса, чтобы знать папку назначения по умолчанию
    doc, generated = (None, None) if source_path.is_file() else _component_project(source_path, entry)
    if source_path.is_file():
        entry_p = source_path
    elif generated:
        entry_p = source_path / "main.py"
    else:
        entry_p = _pick_entry(source_path, entry or (doc or {}).get("module", {}).get("entry"))
    tree = ast.parse(generated or _read_text(entry_p), filename=str(entry_p))
    classes = _module_class_names(tree)
    if class_name:
        if class_name not in classes:
            raise BuildError(f"Класс {class_name!r} не найден.")
        mod_class = class_name
    elif len(classes) == 1:
        mod_class = classes[0]
    else:
        raise BuildError(
            "Не удалось однозначно определить класс модуля — укажи --class-name."
        )

    target_dir = (
        Path(out_dir).expanduser().resolve()
        if out_dir
        else Path.cwd().resolve() / f"{mod_class}_repo"
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    native_out = target_dir / f"{mod_class}.pypy"
    wrapper_out = target_dir / f"{mod_class}.py"

    is_protected = bool(protect or _parse_lock_ids(lock_ids))
    if is_protected:
        _check_protected_output(target_dir, source_path, mod_class)
        include_sources = False

    media_cache = {}
    native_info = build(
        str(source_path),
        entry=entry,
        out=str(native_out),
        class_name=mod_class,
        fmt="native",
        sign_key=sign_key,
        update_url=effective_update_url,
        expires_in=expires_in,
        expires_at=expires_at,
        revoke_url=revoke_url,
        embed_assets=embed_assets, _media_cache=media_cache,
        bundle_deps=bundle_deps,
        optimize_assets=optimize_assets,
        version_from_git=version_from_git,
        protect=is_protected,
        obfuscate=obfuscate,
        lock_ids=lock_ids,
        watermark=watermark,
        wm_author=wm_author,
        brand=brand,
        brand_file=brand_file,
    )
    wrapper_info = None
    if not is_protected and not native_info["components"]:
        wrapper_info = build(
            str(source_path),
            entry=entry,
            out=str(wrapper_out),
            class_name=mod_class,
            fmt="wrapper",
            embed_assets=embed_assets, _media_cache=media_cache,
            bundle_deps=bundle_deps,
            optimize_assets=optimize_assets,
            version_from_git=version_from_git,
            watermark=watermark,
            wm_author=wm_author,
        )

    # Обновляем или создаём pypy.json (поддерживает несколько модулей в одном репо)
    manifest_path = target_dir / REPO_MANIFEST_NAME
    repo_doc: dict = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                repo_doc = loaded
        except (OSError, ValueError, json.JSONDecodeError):
            repo_doc = {}

    modules_map = repo_doc.get("modules")
    if not isinstance(modules_map, dict):
        modules_map = {}

    dev_str = "@developer"
    for line in native_info["metadata"]:
        if "meta developer:" in line.lower():
            dev_str = line.split(":", 1)[1].strip() or dev_str
            break

    native_sha = hashlib.sha256(native_out.read_bytes()).hexdigest()
    wrapper_sha = (
        hashlib.sha256(wrapper_out.read_bytes()).hexdigest()
        if wrapper_info is not None and wrapper_out.is_file()
        else None
    )
    resolved_desc = (description or "").strip() or _extract_class_docstring(tree, mod_class)
    if is_protected:
        src_cmds, _ = _audit_python_source(entry_p.name, _read_text(entry_p))
        cmd_list = list(src_cmds)[:12]
    else:
        inspected_native = inspect_archive(str(native_out))
        cmd_list = list(inspected_native.get("commands") or [])[:12]

    resolved_banner: str | None = None
    if banner:
        resolved_banner = _validate_http_url(banner)
    else:
        resolved_banner = _extract_meta_banner(native_info["metadata"])
        if not resolved_banner and include_sources and source_path.is_dir():
            raw_pref = _github_raw_prefix(norm_repo_url)
            if raw_pref:
                for cand in (
                    "assets/banner.png",
                    "assets/banner.jpg",
                    "assets/banner.webp",
                    "assets/icon.png",
                ):
                    if (source_path / cand).is_file():
                        resolved_banner = f"{raw_pref}/{source_path.name}/{cand}"
                        break

    clean_tags = [t.strip() for t in (tags or []) if t.strip()][:8]
    delta_info = None
    if generate_delta and not is_protected:
        delta_rel_base = f"{DELTA_DIR_NAME}/{mod_class}"
        delta_dir = target_dir / DELTA_DIR_NAME / mod_class
        if delta_dir.exists():
            shutil.rmtree(delta_dir)
        delta_dir.mkdir(parents=True, exist_ok=True)
        delta_files: dict[str, dict] = {}
        total_unpacked = 0
        with zipfile.ZipFile(native_out) as zf:
            for zinfo in zf.infolist():
                if zinfo.is_dir():
                    continue
                fdata = zf.read(zinfo.filename)
                dest = delta_dir.joinpath(*PurePosixPath(zinfo.filename).parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(fdata)
                if zinfo.filename != NATIVE_MANIFEST_NAME:
                    delta_files[zinfo.filename] = {
                        "sha256": hashlib.sha256(fdata).hexdigest(),
                        "size": len(fdata),
                    }
                    total_unpacked += len(fdata)
        delta_info = {
            "base": delta_rel_base,
            "manifest": f"{delta_rel_base}/{NATIVE_MANIFEST_NAME}",
            "archive_sha256": native_sha,
            "archive_size": native_out.stat().st_size,
            "total_unpacked": total_unpacked,
            "files": delta_files,
        }

    mod_entry: dict = {
        "native": native_out.name,
        "wrapper": wrapper_out.name if wrapper_info is not None else None,
        "protected": is_protected,
        "version": repr(native_info["version"]) if native_info["version"] is not None else None,
        "developer": dev_str,
        "brand": native_info.get("brand"),
        "webapp": native_info.get("webapp"),
        "delta": delta_info,
        "description": resolved_desc,
        "commands": cmd_list,
        "tags": clean_tags,
        "banner": resolved_banner,
        "sha256_native": native_sha,
        "sha256_wrapper": wrapper_sha,
        "updated_at": _format_iso_utc(),
    }
    if native_info.get("signature"):
        mod_entry["signature_key_id"] = native_info["signature"]["key_id"]
        mod_entry["signature_owner"] = native_info["signature"]["owner"]

    modules_map[mod_class] = mod_entry
    existing_advisories = repo_doc.get("advisories") if isinstance(repo_doc.get("advisories"), list) else []
    repo_doc = {
        "format": REPO_MANIFEST_FORMAT,
        "version": REPO_MANIFEST_VERSION,
        "builder": {"name": "pypy_build", "version": TOOL_VERSION},
        "default": repo_doc.get("default") or mod_class,
        "modules": modules_map,
    }
    if existing_advisories:
        repo_doc["advisories"] = existing_advisories
    if norm_repo_url:
        repo_doc["repo_url"] = norm_repo_url
    manifest_path.write_text(
        json.dumps(repo_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Обновляем или создаём full.txt (индекс для .addrepo и PypyLoader)
    index_path = target_dir / REPO_INDEX_NAME
    existing_names: list[str] = []
    if index_path.is_file():
        for ln in index_path.read_text(encoding="utf-8-sig").splitlines():
            clean = ln.strip()
            if clean and clean not in existing_names:
                existing_names.append(clean)
    if mod_class not in existing_names:
        existing_names.append(mod_class)
    index_path.write_text("\n".join(existing_names) + "\n", encoding="utf-8")

    # Копируем чистые исходники (если нужно и папка не совпадает с источником)
    copied_sources: list[str] = []
    if include_sources and source_path.is_dir():
        src_dest = target_dir / source_path.name
        copied_sources = _copy_clean_sources(
            source_path,
            src_dest,
            skip_resolved={native_out.resolve(), wrapper_out.resolve()},
        )

    readme_path = target_dir / "README.md"
    if write_readme and not readme_path.is_file():
        readme = _render_repo_readme(mod_class, native_info["version"], dev_str, norm_repo_url)
        if not wrapper_info:
            readme = readme.split("### На стоковом Heroku")[0].rstrip() + "\n"
        readme_path.write_text(
            readme,
            encoding="utf-8",
        )

    zip_path: Path | None = None
    if zip_out:
        zip_path = Path(zip_out).expanduser().resolve()
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        selected = []
        public = {native_out, manifest_path, index_path, readme_path, target_dir / "LICENSE"}
        if zip_path in public or zip_path == wrapper_out:
            raise BuildError("--zip не должен перезаписывать файлы репозитория")
        for p in sorted(target_dir.rglob("*")):
            rel = p.relative_to(target_dir)
            if (not p.is_file() or p.is_symlink() or p.resolve() == zip_path or
                    any(part.startswith(".") or part == "__pycache__" for part in rel.parts)):
                continue
            if is_protected and p not in public:
                continue
            with p.open("rb") as stream:
                _publication_check(rel.as_posix(), stream.read(65536))
            selected.append(p)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for p in selected:
                zf.write(p, (Path(target_dir.name) / p.relative_to(target_dir)).as_posix())

    return {
        "class_name": mod_class,
        "out_dir": target_dir,
        "native": native_out,
        "wrapper": wrapper_out if wrapper_info is not None else None,
        "manifest": manifest_path,
        "index": index_path,
        "readme": readme_path if readme_path.is_file() else None,
        "zip": zip_path,
        "repo_url": norm_repo_url,
        "copied_sources": copied_sources,
        "native_info": native_info,
        "wrapper_info": wrapper_info,
    }


# --- CLI --------------------------------------------------------------------
def _build_parser(prog: str = "pypy_build.py") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Собирает многофайловый модуль Heroku Userbot (main.py + helpers + assets + libs) "
            "в один .pypy. Поддерживает подпись Ed25519 (--sign-key) и URL автообновления (--update-url)."
        ),
        epilog=(
            "Другие подкоманды:\n"
            "  pypy_build.py pack <assets> --module CLASS --name NAME --sign-key FILE [--revision N]\n"
            "  pypy_build.py lib <package|file.py> [--name NAME] [-o FILE.pypylib]\n"
            "  pypy_build.py repo <source> [-o DIR] [--repo-url URL] [--zip FILE]\n"
            "  pypy_build.py skill [--format md|zip|skill] [-o FILE]\n"
            "  pypy_build.py self-update [ask|auto|off|check|install ВЕРСИЯ]\n"
            "  pypy_build.py toolchains\n"
            "  pypy_build.py init [Name] [--lang python|rust|c|cpp|assemblyscript|wasm] [-d DIR] [--developer @author] [--sdk] [-i]\n"
            "  pypy_build.py doctor <source> [--strict]\n"
            "  pypy_build.py test <source> [команды ...] [--scenario FILE] [--reply TEXT]\n"
            "  pypy_build.py dev <source> [команды ...] [--scenario FILE]  (повтор при сохранении)\n"
            "  pypy_build.py config [show | set <key> <val> | unset <key> | path]\n"
            "  pypy_build.py brand [show | set <field> <val> | init [dir] | unset <field>]\n"
            "  pypy_build.py advisory -k <key> --module <Name> --message <TXT> [--repo-dir DIR] [--kill-sha SHA]\n"
            "  pypy_build.py keygen [-o pypy_dev.pypykey] [--owner @author]\n"
            "  pypy_build.py sign <file.pypy> --key <key.pypykey> [--expires-in 90d] [--revoke-url URL]\n"
            "  pypy_build.py verify <file.pypy> [--pubkey B64 | --key FILE] [--revocations FILE]\n"
            "  pypy_build.py revoke --key <key.pypykey> [--revoke-key FILE | --revoke-id ID] [-o revocations.json]\n"
            "  pypy_build.py verify-revocations <revocations.json> [--pubkey B64 | --key FILE]\n"
            "  pypy_build.py inspect <file.pypy>\n"
            "  pypy_build.py check-wm <target> [--ref ORIG_OR_FP] [--pubkey B64 | --key FILE]\n"
            "  pypy_build.py unpack <file.pypy> [-o DIR] [--key FILE] [--force]"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--embed-assets", action="store_true", help="Скачать и встроить медиа из HTTPS-ссылок")
    parser.add_argument("--bundle-deps", action="store_true", help="Встроить установленные pure-Python зависимости")
    parser.add_argument(
        "source",
        help="Папка модуля (с main.py) или одиночный .py-файл",
    )
    parser.add_argument(
        "-o",
        "--out",
        help="Куда сохранить .pypy (по умолчанию: <ClassName>.pypy в текущей папке)",
    )
    parser.add_argument(
        "--entry",
        help="Входной файл в корне папки (по умолчанию main.py/module.py)",
    )
    parser.add_argument(
        "--class-name",
        help="Имя класса модуля, если в файле их несколько",
    )
    parser.add_argument(
        "--format",
        dest="fmt",
        choices=("native", "wrapper"),
        default="native",
        help=(
            "native — zip-архив .pypy (нужен PypyLoader на Heroku; по умолчанию); "
            "wrapper — self-extracting Python-файл для стокового .lm"
        ),
    )
    parser.add_argument(
        "--sign-key",
        help="Путь к приватному ключу .pypykey для подписи Ed25519 (только native)",
    )
    parser.add_argument(
        "--update-url",
        help="Прямая http/https ссылка на свежую сборку для .pypyupdate",
    )
    parser.add_argument(
        "--expires-in",
        help="Срок жизни подписи (например: 30m, 12h, 90d, 2w, 1y)",
    )
    parser.add_argument(
        "--expires-at",
        help="Дата истечения подписи (YYYY-MM-DD или ISO-8601 UTC)",
    )
    parser.add_argument(
        "--revoke-url",
        help="URL подписанного списка отзыва ключей (привязывается к подписи)",
    )
    parser.add_argument(
        "--optimize-assets",
        action="store_true",
        default=None,
        help="Оптимизировать изображения в assets/ (нужен Pillow; исходники не меняются)",
    )
    parser.add_argument(
        "--version-from-git",
        action="store_true",
        help="Подставить версию из последнего git-тега (например v1.2.3 -> (1, 2, 3))",
    )
    parser.add_argument(
        "--protect",
        action="store_true",
        help="Закрытый .pypy: AST-обфускация + шифрование + RAM-only загрузка (только native)",
    )
    parser.add_argument(
        "--no-obfuscate",
        action="store_true",
        help="При --protect отключить AST-обфускацию (оставить только шифрование и RAM-загрузку)",
    )
    parser.add_argument(
        "--lock-ids",
        help="Привязать защищённый .pypy к Telegram ID через запятую (например 123456,789012)",
    )
    parser.add_argument(
        "--watermark",
        action="store_true",
        help="Вшить 3-слойную невидимую вотермарку (Zero-Width + PNG LSB + AST .fp.json)",
    )
    parser.add_argument(
        "--wm-author",
        help="Автор для невидимой вотермарки (по умолчанию из --sign-key или # meta developer)",
    )
    parser.add_argument(
        "--fp-out",
        help="Куда сохранить AST-отпечаток .fp.json (по умолчанию рядом с выходным файлом)",
    )
    parser.add_argument("--brand-name", help="Видимое имя бренда/автора")
    parser.add_argument("--brand-badge", help="Короткий бейдж автора (например: '⚡ XD')")
    parser.add_argument("--brand-emoji-id", help="ID кастомного Telegram-эмодзи бренда")
    parser.add_argument("--brand-tagline", help="Слоган автора на карточке модуля")
    parser.add_argument("--brand-channel", help="Ссылка на канал/сайт автора (https://t.me/...)")
    parser.add_argument("--brand-accent", help="Акцентный цвет бренда (#RRGGBB)")
    parser.add_argument("--brand-footer", help="Видимая подпись автора в карточках")
    parser.add_argument("--brand-file", help="Путь к JSON-файлу бренда (по умолчанию brand.json в модуле)")
    parser.add_argument(
        "--version",
        action="version",
        version=f"pypy_build {TOOL_VERSION}",
    )
    return parser


def _run_build(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    eff_sign = _get_effective_setting("sign_key", args.sign_key) if args.fmt == "native" else args.sign_key
    eff_exp_in = args.expires_in if args.expires_in is not None else (
        _get_effective_setting("expires_in") if (eff_sign and not args.expires_at and args.fmt == "native") else None
    )
    eff_rev_url = _get_effective_setting("revoke_url", args.revoke_url) if (eff_sign and args.fmt == "native") else args.revoke_url
    eff_opt = bool(_get_effective_setting("optimize_assets", args.optimize_assets))
    eff_out = args.out
    if not eff_out:
        cfg_out_dir = _get_effective_setting("out_dir")
        if cfg_out_dir:
            ext = ".pypy" if args.fmt == "native" else ".wrapper.pypy"
            stem = Path(args.source).expanduser().resolve().stem
            if Path(args.source).expanduser().resolve().is_dir():
                try:
                    entry_p = _pick_entry(Path(args.source).expanduser().resolve(), args.entry)
                    cls_list = _module_class_names(ast.parse(_read_text(entry_p)))
                    if args.class_name:
                        stem = args.class_name
                    elif len(cls_list) == 1:
                        stem = cls_list[0]
                except Exception:
                    pass
            eff_out = str(Path(cfg_out_dir).expanduser() / f"{stem}{ext}")

    info = build(
        args.source,
        entry=args.entry,
        out=eff_out,
        class_name=args.class_name,
        fmt=args.fmt,
        sign_key=eff_sign,
        update_url=args.update_url,
        expires_in=eff_exp_in,
        expires_at=args.expires_at,
        revoke_url=eff_rev_url,
        embed_assets=args.embed_assets, bundle_deps=args.bundle_deps,
        optimize_assets=eff_opt,
        version_from_git=args.version_from_git,
        protect=args.protect,
        obfuscate=not args.no_obfuscate,
        lock_ids=args.lock_ids,
        watermark=args.watermark,
        wm_author=args.wm_author,
        fp_out=args.fp_out,
        brand={
            "name": args.brand_name,
            "badge": args.brand_badge,
            "emoji_id": args.brand_emoji_id,
            "tagline": args.brand_tagline,
            "channel": args.brand_channel,
            "accent": args.brand_accent,
            "footer": args.brand_footer,
        },
        brand_file=args.brand_file,
    )
    print(f"Модуль:   {info['class_name']}")
    print(f"Формат:   {info['format']}")
    print(f"Исходник: {info['source']}")
    print(f"Входной:  {info['entry'].name}")
    print(f"Файлов:   {len(info['files'])} ({', '.join(info['files'])})")
    if info["package"]:
        print(f"Пакет:    {info['package']}")
    if info["update_url"]:
        print(f"Update:   {info['update_url']}")
    if info.get("optimized_saved_bytes"):
        print(f"Ассеты:   сэкономлено {_human_size(info['optimized_saved_bytes'])}")
    if info.get("protection"):
        pr = info["protection"]
        lk = f", lock_ids={pr['lock_count']}" if pr["lock_mode"] == "tg_id" else ""
        ob = "AST+RAM" if pr["obfuscated"] else "RAM"
        print(f"Защита:   {ob} ({pr['protected_count']} .py зашифровано{lk})")
    if info.get("brand"):
        br = info["brand"]
        print(f"Бренд:    {br.get('badge') or ''} {br.get('name') or ''}".strip())
    if info.get("webapp"):
        wa = info["webapp"]
        print(f"Mini App: {wa['entry']} ({wa['files_count']} файлов)")
    if info.get("watermark"):
        wm = info["watermark"]
        fp_p = info.get("fingerprint_path")
        print(
            f"Вотермарк: ZW={wm['zw_files']} ф., PNG-LSB={wm['png_files']} ф., "
            f"отпечаток={fp_p.name if fp_p else '—'}"
        )
    if info["signature"]:
        sig = info["signature"]
        extra = ""
        if sig.get("expires_at"):
            extra += f", до {sig['expires_at']}"
        if sig.get("revoke_url"):
            extra += f", revoke_url={sig['revoke_url']}"
        print(f"Подпись:  Ed25519 ({sig['owner']}, key_id={sig['key_id']}{extra})")
    if info["format"] == "native":
        print(
            f"Размеры:  zip {len(info['zip_bytes'])} Б, "
            f"манифест: {NATIVE_MANIFEST_NAME}"
        )
    else:
        print(
            f"Размеры:  zip {len(info['zip_bytes'])} Б, "
            f"base64 {info['payload_bytes']} Б, итог {info['wrapper_bytes']} Б"
        )
    if info.get("components"):
        _print_components(info["components"])
    if info.get("bundled"):
        print("Встроены", ", ".join(f"{k}=={v}" for k, v in info["bundled"].items()))
    for warning in info["warnings"]:
        print(f"Предупреждение: {warning}", file=sys.stderr)
    print(f"Готово:   {info['output']}")
    return 0


def _print_components(cfg):
    print("Pypy ABI", cfg["abi"], "·", cfg["mode"], "·", cfg["limits"]["memory_mb"], "МиБ WASM",
          "·", cfg["limits"]["timeout_ms"], "мс на вызов")
    for name, spec in cfg["components"].items():
        print(f"  {name} [{', '.join(spec['hashes'])}] " + ", ".join(spec["exports"]))


def _run_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="pypy_build.py doctor", description="Проверить проект без запуска кода")
    parser.add_argument("--embed-assets", action="store_true", help="Скачать и встроить медиа из HTTPS-ссылок")
    parser.add_argument("--bundle-deps", action="store_true", help="Встроить установленные pure-Python зависимости")
    parser.add_argument("source")
    parser.add_argument("--entry")
    parser.add_argument("--class-name")
    parser.add_argument("--strict", action="store_true", help="Считать предупреждения ошибками")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="pypy_doctor_") as tmp:
        target = str(Path(tmp) / "check.pypy")
        info = build(args.source, out=target, entry=args.entry, class_name=args.class_name, embed_assets=args.embed_assets, bundle_deps=args.bundle_deps)
        report = inspect_archive(target)
    print(f"{info['class_name']} · {len(info['files'])} файлов · {_human_size(info['wrapper_bytes'])}")
    print("Команды", ", ".join("." + cmd for cmd in report["commands"]) or "не обнаружены")
    if "sdk.py" in info["files"]:
        print("sdk.py в комплекте")
    if info.get("components"):
        _print_components(info["components"])
    warnings = [w for w in info["warnings"] if not w.startswith("нативный .pypy ставится")]
    for item in warnings:
        print("⚠", item)
    print(f"Проверка завершена. Предупреждений {len(warnings)}")
    return int(bool(warnings) and args.strict)


def _run_init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py init",
        description="Создаёт скелет нового многофайлового модуля .pypy.",
    )
    parser.add_argument("name", nargs="?", help="Имя класса модуля (без аргумента — интерактивно)")
    parser.add_argument(
        "-d", "--dir", dest="directory", help="Папка проекта (по умолчанию ./<name>)"
    )
    parser.add_argument("--developer", default=None, help="Значение для '# meta developer:'")
    parser.add_argument("--update-url", default=None, help="Значение для '# meta update_url:'")
    parser.add_argument("--with-component", action="append", default=[],
                        choices=("rust", "c", "cpp", "c++", "assemblyscript", "wasm"),
                        help="Добавить компонент к Python-проекту. Можно повторять")
    parser.add_argument("--lang", choices=("python", "rust", "c", "cpp", "c++", "assemblyscript", "wasm"), default="python")
    parser.add_argument("--target", choices=("wasm", "native", "both"), default="wasm")
    parser.add_argument("--libs", action="store_true", help="Создать папку libs/")
    parser.add_argument("--sdk", action="store_true", help="Добавить SDK, интерактивный счётчик и тесты")
    parser.add_argument("--webapp", action="store_true", help="Создать заготовку Telegram Mini App (webapp/index.html)")
    parser.add_argument("-i", "--interactive", action="store_true", help="Интерактивный опрос")
    args = parser.parse_args(argv)
    default_dev = _get_effective_setting("owner") or "@JavaScript_XD"

    name = args.name
    developer = args.developer or default_dev
    update_url = args.update_url
    create_libs = args.libs

    if args.interactive or not name:
        if not name:
            name = input("Имя класса модуля (например, MyCoolMod): ").strip()
        dev_in = input(f"Автор / # meta developer [{developer}]: ").strip()
        if dev_in:
            developer = dev_in
        url_in = input("URL автообновлений update_url (Enter — пропустить): ").strip()
        if url_in:
            update_url = url_in
        libs_in = input("Создать папку libs/ для библиотек? [y/N]: ").strip().lower()
        create_libs = libs_in in {"y", "yes", "д", "да"}

    if len(args.with_component) > 32:
        raise BuildError("До 32 компонентов")
    if args.lang != "python":
        if args.with_component or args.webapp or args.libs or args.sdk or args.update_url:
            raise BuildError("Для standalone доступны --lang, --target, --developer и --dir")
        try:
            from pypy_components import init_component
            folder = Path(args.directory or name.lower()).expanduser().resolve()
            created = init_component(name, folder, "cpp" if args.lang == "c++" else args.lang, developer, args.target)
        except (ImportError, ValueError) as exc:
            raise BuildError(str(exc)) from exc
        print("Проект", created)
        extra = " --allow-native" if args.target == "native" else ""
        print(f'python3 pypy_build.py test "{created}" --scenario "{created}/tests/demo.json"{extra}')
        return 0
    created = init_project(
        name,
        directory=args.directory,
        developer=developer,
        update_url=update_url,
        create_libs=create_libs,
        create_webapp=args.webapp,
        create_sdk=args.sdk,
    )
    if args.with_component:
        from pypy_components import add_hybrid
        add_hybrid(created, ["cpp" if lang == "c++" else lang for lang in args.with_component], args.target)
        print(f'python3 pypy_build.py test "{created}" ".mix"')
    print(f"Создан скелет модуля {name}: {created}")
    print(f'Собрать: python3 pypy_build.py "{created}"')
    if args.sdk:
        print(f'Проверить: python3 pypy_build.py dev "{created}"')
    return 0


def _run_config(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py config",
        description="Управление глобальным конфигом ~/.config/pypy_builder/config.json.",
    )
    parser.add_argument("action", nargs="?", default="show", choices=("show", "set", "unset", "path"))
    parser.add_argument("key", nargs="?", help=f"Ключ: {', '.join(sorted(CONFIG_KEYS))}")
    parser.add_argument("value", nargs="?", help="Значение")
    args = parser.parse_args(argv)

    cfg_file = _config_path()
    if args.action == "path":
        print(cfg_file)
        return 0
    cfg = load_config()
    if args.action == "show":
        print(f"Конфиг: {cfg_file}")
        for k, env_name in sorted(CONFIG_KEYS.items()):
            eff = _get_effective_setting(k)
            src_tag = ""
            if os.environ.get(env_name) not in (None, ""):
                src_tag = f" (env {env_name})"
            elif k in cfg:
                src_tag = " (config.json)"
            print(f"  {k:16s} = {eff!r}{src_tag}")
        return 0
    if not args.key or args.key not in CONFIG_KEYS:
        raise BuildError(f"Неизвестный ключ {args.key!r}. Доступны: {', '.join(sorted(CONFIG_KEYS))}")
    if args.action == "set":
        if args.value is None:
            raise BuildError("Укажи значение: pypy_build.py config set <key> <value>")
        val = args.value
        if args.key == "optimize_assets":
            val = val.strip().lower() in {"1", "true", "yes", "on"}
        cfg[args.key] = val
        save_config(cfg)
        print(f"Сохранено: {args.key} = {val!r} -> {cfg_file}")
        return 0
    cfg.pop(args.key, None)
    save_config(cfg)
    print(f"Удалён ключ {args.key} из {cfg_file}")
    return 0


def _run_keygen(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py keygen",
        description="Генерирует пару ключей Ed25519 для криптографической подписи .pypy.",
    )
    parser.add_argument(
        "-o",
        "--out",
        default="pypy_dev.pypykey",
        help="Куда сохранить приватный ключ (по умолчанию pypy_dev.pypykey)",
    )
    parser.add_argument(
        "--owner",
        default=None,
        help="Ник/имя разработчика в метаданных подписи (или PYPY_OWNER)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать существующий файл ключа",
    )
    args = parser.parse_args(argv)
    eff_owner = args.owner or _get_effective_setting("owner") or "@JavaScript_XD"
    info = generate_keypair(out=args.out, owner=eff_owner, force=args.force)
    print(f"Ключ создан:    {info['path']} (НЕ публикуй и НЕ коммить этот файл!)")
    print(f"Разработчик:    {info['owner']}")
    print(f"Key ID:         {info['key_id']}")
    print(f"Публичный ключ: {info['public_key']}")
    print("\nКоманда для пользователей (добавить твой ключ в доверенные):")
    print(f"  .pypytrust add {info['owner']} {info['public_key']}")
    return 0


def _run_sign(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py sign",
        description="Подписывает готовый нативный .pypy ключом Ed25519.",
    )
    parser.add_argument("archive", help="Путь к нативному .pypy-файлу")
    parser.add_argument(
        "-k", "--key", required=True, help="Путь к приватному ключу .pypykey"
    )
    parser.add_argument("-o", "--out", help="Куда сохранить подписанный .pypy")
    parser.add_argument("--expires-in", help="Срок жизни подписи (30m, 12h, 90d, 2w, 1y)")
    parser.add_argument("--expires-at", help="Дата истечения (YYYY-MM-DD или ISO-8601 UTC)")
    parser.add_argument("--revoke-url", help="URL подписанного списка отзыва ключей")
    args = parser.parse_args(argv)
    eff_exp_in = args.expires_in if args.expires_in is not None else (
        _get_effective_setting("expires_in") if not args.expires_at else None
    )
    eff_rev = _get_effective_setting("revoke_url", args.revoke_url)
    info = sign_archive(
        args.archive,
        key_path=args.key,
        out=args.out,
        expires_in=eff_exp_in,
        expires_at=args.expires_at,
        revoke_url=eff_rev,
    )
    print(f"Подписан: {info['output']}")
    print(f"Модуль:   {info['class_name']}")
    print(f"Ключ:     {info['owner']} (key_id={info['key_id']})")
    print(f"Создана:  {info['signed_at']}")
    if info["expires_at"]:
        print(f"Истекает: {info['expires_at']}")
    if info["revoke_url"]:
        print(f"Отзыв:    {info['revoke_url']}")
    print(f"SHA-256:  {info['sha256']}")
    return 0


def _run_verify(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py verify",
        description="Проверяет Ed25519-подпись, срок жизни и список отзыва нативного .pypy.",
    )
    parser.add_argument("archive", help="Путь к нативному .pypy-файлу")
    parser.add_argument("--pubkey", help="Ожидаемый публичный ключ (base64)")
    parser.add_argument("-k", "--key", help="Ожидаемый ключ из файла .pypykey")
    parser.add_argument("--revocations", help="Путь к локальному revocations.json")
    args = parser.parse_args(argv)
    res = verify_archive(
        args.archive,
        pubkey_b64=args.pubkey,
        key_path=args.key,
        revocations_path=args.revocations,
    )
    status = res.get("status")
    if status == "valid":
        print(f"OK: подпись Ed25519 верна (автор: {res['owner']}, key_id: {res['key_id']})")
        print(f"Публичный ключ: {res['public_key']}")
        if res.get("signed_at"):
            print(f"Подписан:       {res['signed_at']}")
        if res.get("expires_at"):
            rem = res.get("expires_in_seconds")
            rem_s = f" (осталось {_format_duration_short(rem)})" if isinstance(rem, (int, float)) else ""
            print(f"Действует до:   {res['expires_at']}{rem_s}")
        if res.get("revoke_url"):
            print(f"Список отзыва:  {res['revoke_url']}")
        if res.get("future_signed_at"):
            print("Внимание: дата подписи находится в будущем (проверь часы устройства).", file=sys.stderr)
        return 0
    if status == "unsigned":
        print("Внимание: архив не подписан.", file=sys.stderr)
        return 1
    print(f"ОШИБКА ПРОВЕРКИ ({status}): {res.get('reason')}", file=sys.stderr)
    return 1


def _run_revoke(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py revoke",
        description="Создаёт или дополняет подписанный Ed25519 список отозванных ключей.",
    )
    parser.add_argument("-k", "--key", required=True, help="Приватный ключ издателя (.pypykey)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--revoke-key", help="Файл отзываемого ключа (.pypykey)")
    group.add_argument("--revoke-id", help="16-символьный key_id отзываемого ключа")
    group.add_argument("--revoke-pubkey", help="Публичный ключ отзываемого ключа (base64)")
    parser.add_argument("--reason", default="key compromised or rotated", help="Причина отзыва")
    parser.add_argument("-o", "--out", default="revocations.json", help="Путь к revocations.json")
    parser.add_argument("--list", dest="existing_list", help="Существующий revocations.json")
    parser.add_argument("--append", action="store_true", help="Дополнить существующий файл -o")
    args = parser.parse_args(argv)
    info = create_revocation_list(
        issuer_key_path=args.key,
        out=args.out,
        revoke_key_path=args.revoke_key,
        revoke_id=args.revoke_id,
        revoke_pubkey=args.revoke_pubkey,
        reason=args.reason,
        existing_list=args.existing_list,
        append=args.append,
    )
    print(f"Список отзыва сохранён: {info['output']}")
    print(f"Издатель:               {info['issuer_owner']} (key_id={info['issuer_key_id']})")
    print(f"Отозван key_id:         {info['revoked_key_id']}")
    print(f"Всего записей:          {info['total_entries']}")
    print(f"Обновлён:               {info['updated_at']}")
    print("\nКоманда для пользователей (подключить список отзыва):")
    print(f"  .pypytrust revoke-url add <https_url_на_файл> {info['issuer_public_key']}")
    return 0


def _run_verify_revocations(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py verify-revocations",
        description="Проверяет подпись Ed25519 файла revocations.json.",
    )
    parser.add_argument("list_file", help="Путь к файлу revocations.json")
    parser.add_argument("--pubkey", help="Ожидаемый публичный ключ издателя (base64)")
    parser.add_argument("-k", "--key", help="Ожидаемый ключ издателя (.pypykey)")
    args = parser.parse_args(argv)
    info = verify_revocation_list(
        args.list_file, expected_pubkey_b64=args.pubkey, key_path=args.key
    )
    print(f"OK: список отзыва корректен (издатель: {info['issuer_owner']}, key_id: {info['issuer_key_id']})")
    print(f"Обновлён: {info['updated_at']} | записей: {len(info['entries'])}")
    for entry in info["entries"]:
        print(f"  - {entry['key_id']} ({entry['revoked_at']}): {entry['reason'] or 'без причины'}")
    return 0


def _run_inspect(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py inspect",
        description="Инспектирует native или wrapper .pypy без распаковки.",
    )
    parser.add_argument("archive", help="Путь к .pypy-файлу")
    args = parser.parse_args(argv)
    info = inspect_archive(args.archive)
    m = info["manifest"]
    sig = info["signature"]

    print(f"Модуль:    {m.get('name')} (класс {m.get('class')})")
    print(f"Формат:    {info['format']}")
    print(f"Входной:   {m.get('entry')}")
    if m.get("version_repr"):
        print(f"Версия:    {m['version_repr']}")
    if isinstance(m.get("builder"), dict):
        print(f"Билдер:    {m['builder'].get('name')} {m['builder'].get('version')}")
    if m.get("update_url"):
        print(f"Update:    {m['update_url']}")
    if info["has_libs"]:
        print("Библиотеки: встроенная папка libs/")
    if info.get("brand"):
        br = info["brand"]
        b_lbl = f"{br.get('badge', '')} {br.get('name', '')}".strip()
        ch_s = f" ({br['channel']})" if br.get("channel") else ""
        print(f"Бренд:     🏷 {b_lbl}{ch_s}")
        if br.get("tagline"):
            print(f"Слоган:    {br['tagline']}")
    if info.get("webapp"):
        wa = info["webapp"]
        print(f"Mini App:  🌐 {wa.get('entry')} ({wa.get('files_count')} файлов)")
    if info.get("protected"):
        pr = info["protected"]
        lk = f", привязка к {len(pr.get('locked_keys') or [])} ID" if pr.get("lock_mode") == "tg_id" else ""
        ob = "AST + RAM-шифрование" if pr.get("obfuscated") else "RAM-шифрование"
        print(f"Защита:    🔒 {ob} ({pr.get('protected_count', '?')} .py скрыто{lk})")

    if sig["status"] == "valid":
        print(f"Подпись:   OK — Ed25519 ({sig['owner']}, key_id={sig['key_id']})")
    elif sig["status"] == "expired":
        print(f"Подпись:   ИСТЕКЛА — {sig.get('reason')}")
    elif sig["status"] == "revoked":
        print(f"Подпись:   ОТОЗВАНА — {sig.get('reason')}")
    elif sig["status"] == "unsigned":
        print("Подпись:   нет (архив не подписан)")
    else:
        print(f"Подпись:   НЕДЕЙСТВИТЕЛЬНА — {sig.get('reason')}")
    if sig.get("signed_at"):
        print(f"Подписан:  {sig['signed_at']}")
    if sig.get("expires_at"):
        rem = sig.get("expires_in_seconds")
        if sig["status"] == "expired":
            print(f"Истёк:     {sig['expires_at']}")
        elif isinstance(rem, (int, float)):
            warn_s = " (скоро истечёт!)" if rem <= EXPIRY_WARN_SECONDS else ""
            print(f"Истекает:  {sig['expires_at']} (осталось {_format_duration_short(rem)}){warn_s}")
        else:
            print(f"Истекает:  {sig['expires_at']}")
    if sig.get("revoke_url"):
        print(f"Отзыв URL: {sig['revoke_url']}")

    print(
        f"Размер:    {_human_size(info['archive_size'])} -> "
        f"{_human_size(info['unpacked_size'])} ({len(info['files'])} файлов)"
    )
    print(f"SHA-256:   {info['sha256']}")

    if m.get("metadata"):
        print("\nМетаданные:")
        for line in m["metadata"]:
            print(f"  {line}")

    if info["commands"]:
        print("\nКоманды (AST): " + ", ".join(f".{c}" for c in info["commands"]))

    print("\nФайлы:")
    for fname, fsize in info["files"]:
        print(f"  {fname} ({_human_size(fsize)})")

    if info["findings"]:
        print("\nОбрати внимание (базовый AST-чек):")
        for item in info["findings"]:
            print(f"  - {item}")
    else:
        print("\nБазовый AST-чек: явных опасных вызовов не найдено")
    return 0


def _run_unpack(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py unpack",
        description="Безопасно распаковывает native или wrapper .pypy обратно в папку.",
    )
    parser.add_argument("archive", help="Путь к .pypy-файлу")
    parser.add_argument(
        "-o", "--out", help="Папка назначения (по умолчанию ./<ClassName>_src)"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать папку назначения, если она не пуста",
    )
    parser.add_argument(
        "--include-manifest",
        action="store_true",
        help="Также извлечь _pypy_manifest.json (по умолчанию пропускается)",
    )
    parser.add_argument(
        "-k", "--key", help="Приватный ключ разработчика (.pypykey) для расшифровки --protect"
    )
    args = parser.parse_args(argv)
    info = unpack_archive(
        args.archive,
        out_dir=args.out,
        force=args.force,
        include_manifest=args.include_manifest,
        key_path=args.key,
    )
    print(f"Формат:    {info['format']}")
    print(f"Модуль:    {info['manifest'].get('class')}")
    print(f"Файлов:    {len(info['files'])} ({_human_size(info['total_bytes'])})")
    print(f"Распаковано в: {info['output']}")
    return 0




def _run_repo(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py repo",
        description=(
            "Собирает готовую папку GitHub-репозитория для установки модуля по ссылке "
            "(<ClassName>.pypy + <ClassName>.py + pypy.json + full.txt + README.md)."
        ),
    )
    parser.add_argument("--embed-assets", action="store_true", help="Скачать и встроить медиа из HTTPS-ссылок")
    parser.add_argument("--bundle-deps", action="store_true", help="Встроить установленные pure-Python зависимости")
    parser.add_argument("source", help="Папка модуля (с main.py) или одиночный .py-файл")
    parser.add_argument("-o", "--out", dest="out_dir", help="Папка репозитория (по умолчанию ./<ClassName>_repo)")
    parser.add_argument("--entry", help="Входной файл в корне папки")
    parser.add_argument("--class-name", help="Имя класса модуля, если их несколько")
    parser.add_argument("--repo-url", help="Ссылка на GitHub-репо (https://github.com/user/repo или user/repo)")
    parser.add_argument("--update-url", help="Явный update_url (по умолчанию берётся --repo-url)")
    parser.add_argument("--sign-key", help="Путь к приватному ключу .pypykey (подписывает .pypy)")
    parser.add_argument("--expires-in", help="Срок жизни подписи (например 90d)")
    parser.add_argument("--expires-at", help="Дата истечения подписи")
    parser.add_argument("--revoke-url", help="URL списка отзыва ключей")
    parser.add_argument("--optimize-assets", action="store_true", default=None, help="Сжать картинки в assets/")
    parser.add_argument("--version-from-git", action="store_true", help="Версия из git-тега")
    parser.add_argument("--description", help="Краткое описание модуля для витрины PypyHub")
    parser.add_argument("--banner", help="HTTPS URL баннера для карточки модуля на витрине")
    parser.add_argument("--tags", help="Теги через запятую (например: game,ui,glass)")
    parser.add_argument("--protect", action="store_true", help="Собрать закрытый защищённый .pypy (без копирования исходников)")
    parser.add_argument("--no-obfuscate", action="store_true", help="Отключить AST-обфускацию при --protect")
    parser.add_argument("--lock-ids", help="Привязать защищённый .pypy к Telegram ID (через запятую)")
    parser.add_argument("--watermark", action="store_true", help="Вшить 3-слойную невидимую вотермарку")
    parser.add_argument("--wm-author", help="Автор для невидимой вотермарки")
    parser.add_argument("--brand-name", help="Видимое имя бренда/автора")
    parser.add_argument("--brand-badge", help="Короткий бейдж автора (например: '⚡ XD')")
    parser.add_argument("--brand-channel", help="Ссылка на канал автора")
    parser.add_argument("--brand-tagline", help="Слоган автора")
    parser.add_argument("--brand-accent", help="Акцентный цвет (#RRGGBB)")
    parser.add_argument("--brand-footer", help="Подпись автора")
    parser.add_argument("--brand-file", help="Путь к brand.json")
    parser.add_argument("--no-delta", action="store_true", help="Не генерировать папку delta/ для delta-обновлений")
    parser.add_argument("--no-sources", action="store_true", help="Не копировать папку исходников в репо")
    parser.add_argument("--no-readme", action="store_true", help="Не создавать README.md")
    parser.add_argument("--zip", dest="zip_out", help="Дополнительно упаковать репо в ZIP-архив")
    args = parser.parse_args(argv)

    eff_sign = _get_effective_setting("sign_key", args.sign_key)
    eff_exp_in = args.expires_in if args.expires_in is not None else (
        _get_effective_setting("expires_in") if (eff_sign and not args.expires_at) else None
    )
    eff_rev = _get_effective_setting("revoke_url", args.revoke_url) if eff_sign else None
    eff_opt = bool(_get_effective_setting("optimize_assets", args.optimize_assets))

    res = build_repo(
        args.source,
        out_dir=args.out_dir,
        entry=args.entry,
        class_name=args.class_name,
        sign_key=eff_sign,
        update_url=args.update_url,
        repo_url=args.repo_url,
        expires_in=eff_exp_in,
        expires_at=args.expires_at,
        revoke_url=eff_rev,
        embed_assets=args.embed_assets, bundle_deps=args.bundle_deps,
        optimize_assets=eff_opt,
        version_from_git=args.version_from_git,
        description=args.description,
        banner=args.banner,
        tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
        protect=args.protect,
        obfuscate=not args.no_obfuscate,
        lock_ids=args.lock_ids,
        watermark=args.watermark,
        wm_author=args.wm_author,
        brand={
            "name": args.brand_name,
            "badge": args.brand_badge,
            "channel": args.brand_channel,
            "tagline": args.brand_tagline,
            "accent": args.brand_accent,
            "footer": args.brand_footer,
        },
        brand_file=args.brand_file,
        generate_delta=not args.no_delta,
        include_sources=not args.no_sources,
        write_readme=not args.no_readme,
        zip_out=args.zip_out,
    )
    print(f"Модуль:     {res['class_name']}")
    print(f"Репозиторий:{res['out_dir']}")
    print(f"Нативный:   {res['native'].name} ({_human_size(res['native'].stat().st_size)})")
    if res["wrapper"] is not None:
        print(f"Wrapper:    {res['wrapper'].name} ({_human_size(res['wrapper'].stat().st_size)})")
    else:
        print("Wrapper:    пропущен (нужен PypyLoader)")
    print(f"Манифест:   {res['manifest'].name} + {res['index'].name}")
    if res["zip"]:
        print(f"ZIP-архив:  {res['zip']} ({_human_size(res['zip'].stat().st_size)})")
    repo_u = res["repo_url"] or f"https://github.com/<user>/{res['class_name']}"
    print("\nПосле публикации на GitHub:")
    print(f"  С PypyLoader:    .dlm {repo_u}")
    print(f"                   .pypydlm {repo_u}")
    if res["wrapper"] is not None:
        print(f"  Стоковый Heroku: .addrepo {repo_u}  &&  .dlm {res['class_name']}")
    return 0




def _run_check_wm(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py check-wm",
        description="Проверяет файл, папку или .pypy на скрытые вотермарки (Zero-Width, PNG LSB, AST-отпечаток).",
    )
    parser.add_argument("target", help="Подозрительный файл (.py, .png, .pypy) или папка")
    parser.add_argument("--ref", help="Эталон (.fp.json, папка оригинала или оригинальный .pypy) для AST-сравнения")
    parser.add_argument("--pubkey", help="Публичный ключ разработчика (base64) для проверки Ed25519")
    parser.add_argument("-k", "--key", help="Файл ключа (.pypykey) для проверки Ed25519")
    args = parser.parse_args(argv)

    res = check_watermarks(
        args.target, ref_path=args.ref, pubkey_b64=args.pubkey, key_path=args.key
    )
    print(f"Цель:       {res['target']}")
    print(f"Проверено:  {res['scanned_py']} .py, {res['scanned_png']} .png")

    def _fmt_ver(v):
        if v is True:
            return "ПОДТВЕРЖДЕНА"
        if v is False:
            return "НЕ СОВПАДАЕТ"
        return "не проверялась (укажи --pubkey/--key)"

    if res["zw_hits"]:
        print(f"\n[Слой 1] Zero-Width Unicode вотермарки ({len(res['zw_hits'])}):")
        for h in res["zw_hits"]:
            print(
                f"  • {h['file']}: автор={h['author']}, модуль={h['module']}, "
                f"дата={h['date']}, Ed25519={_fmt_ver(h['verified'])}"
            )
    else:
        print("\n[Слой 1] Zero-Width Unicode вотермарки: не найдены")

    if res["png_hits"]:
        print(f"\n[Слой 2] PNG LSB стеганография ({len(res['png_hits'])}):")
        for h in res["png_hits"]:
            print(
                f"  • {h['file']}: автор={h['author']}, модуль={h['module']}, "
                f"дата={h['date']}, Ed25519={_fmt_ver(h['verified'])}"
            )
    else:
        print("\n[Слой 2] PNG LSB стеганография: не найдена")

    if res["ast_comparison"] is not None:
        ac = res["ast_comparison"]
        pct = ac["similarity"] * 100.0
        print(
            f"\n[Слой 3] AST-структурное совпадение: {pct:.1f}% "
            f"({ac['matched_shingles']}/{ac['total_ref']} 5-грамм)"
        )
        if ac["matched_functions"]:
            print("  Совпавшие функции (без учёта имён переменных):")
            for rfn, sfn, sc in ac["matched_functions"][:8]:
                print(f"    - {rfn}  <->  {sfn}  ({sc * 100:.0f}%)")

    found_any = bool(
        res["zw_hits"]
        or res["png_hits"]
        or (res["ast_comparison"] and res["ast_comparison"]["similarity"] >= 0.5)
    )
    return 0 if found_any else 1




def _run_brand(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py brand",
        description="Управление видимым авторским брендом (глобально в config.json или локально в brand.json).",
    )
    parser.add_argument("action", nargs="?", default="show", choices=("show", "set", "unset", "init"))
    parser.add_argument("arg1", nargs="?", help=f"Поле ({', '.join(BRAND_FIELDS)}) или папка для init")
    parser.add_argument("arg2", nargs="?", help="Значение для set")
    args = parser.parse_args(argv)

    if args.action == "show":
        cfg = load_config()
        print("Текущий глобальный бренд автора:")
        any_set = False
        for f in BRAND_FIELDS:
            v = _get_effective_setting(f"brand_{f}")
            if v:
                any_set = True
                print(f"  {f:10s} = {v}")
        if not any_set:
            print("  (не задан — используй: pypy_build.py brand set badge '⚡ XD')")
        return 0

    if args.action == "init":
        target_dir = Path(args.arg1).expanduser().resolve() if args.arg1 else Path.cwd().resolve()
        bfile = target_dir / BRAND_FILE_NAME
        sample = {
            "name": _get_effective_setting("brand_name") or _get_effective_setting("owner") or "@JavaScript_XD",
            "badge": _get_effective_setting("brand_badge") or "⚡ XD",
            "tagline": _get_effective_setting("brand_tagline") or "Авторские .pypy-модули для Heroku",
            "channel": _get_effective_setting("brand_channel") or "https://t.me/plugin_XD",
            "accent": _get_effective_setting("brand_accent") or "#7C3AED",
            "footer": _get_effective_setting("brand_footer") or "⚡ Built by @JavaScript_XD",
        }
        bfile.parent.mkdir(parents=True, exist_ok=True)
        bfile.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Создан файл бренда: {bfile}")
        return 0

    if not args.arg1 or args.arg1 not in BRAND_FIELDS:
        raise BuildError(f"Укажи поле бренда: {', '.join(BRAND_FIELDS)}")
    cfg = load_config()
    cfg_key = f"brand_{args.arg1}"
    if args.action == "set":
        if args.arg2 is None:
            raise BuildError(f"Укажи значение: pypy_build.py brand set {args.arg1} <value>")
        _sanitize_brand({args.arg1: args.arg2})
        cfg[cfg_key] = args.arg2.strip()
        save_config(cfg)
        print(f"Сохранено в бренд: {args.arg1} = {cfg[cfg_key]!r}")
        return 0
    cfg.pop(cfg_key, None)
    save_config(cfg)
    print(f"Удалено из бренда: {args.arg1}")
    return 0


def _run_advisory(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pypy_build.py advisory",
        description="Создаёт подписанное Ed25519 объявление или Kill-Switch для pypy.json.",
    )
    parser.add_argument("-k", "--key", required=True, help="Приватный ключ разработчика (.pypykey)")
    parser.add_argument("--module", required=True, help="Имя класса модуля (или * для всех)")
    parser.add_argument("--message", required=True, help="Текст предупреждения/объявления")
    parser.add_argument("--level", default="warn", choices=("info", "warn", "critical"), help="Уровень важности")
    parser.add_argument("--kill-sha", help="SHA-256 сломанной версии для дистанционного отключения (Kill-Switch)")
    parser.add_argument("--kill-version", help="Версия (например '(1, 0, 0)') для Kill-Switch")
    parser.add_argument("--action", choices=("info", "update", "rollback", "disable"), help="Рекомендуемое действие")
    parser.add_argument("--repo-dir", help="Папка репо с pypy.json (advisory добавится туда автоматически)")
    parser.add_argument("-o", "--out", help="Сохранить advisory в отдельный JSON-файл")
    args = parser.parse_args(argv)

    res = create_advisory(
        issuer_key_path=args.key,
        module_name=args.module,
        message=args.message,
        level=args.level,
        kill_sha256=args.kill_sha,
        kill_version=args.kill_version,
        action=args.action,
        repo_dir=args.repo_dir,
        out_file=args.out,
    )
    adv = res["advisory"]
    print(f"Advisory создан: id={adv['id']} | модуль={adv['module']} | уровень={adv['level']}")
    if adv.get("kill_sha256") or adv.get("kill_version"):
        print(f"Kill-Switch:     sha={adv.get('kill_sha256') or '—'} | ver={adv.get('kill_version') or '—'}")
    if res["output"]:
        print(f"Сохранено в:     {res['output']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    result = _dispatch_cli(argv)
    if (result == 0 and argv is None and sys.stdin.isatty() and sys.stdout.isatty()
            and len(sys.argv) > 1 and sys.argv[1] not in {"skill", "self-update", "--version", "-h", "--help"}
            and (Path(__file__).parent / "pypy_updates.py").is_file()):
        try:
            from pypy_updates import cli_updates
            cli_updates(Path(__file__).resolve().parent, TOOL_VERSION)
        except (KeyboardInterrupt, EOFError):
            print("Настройка обновлений прервана")
        except Exception as exc:
            print("Не удалось обновить PypyBuilder:", str(exc), file=sys.stderr)
    return result


def _dispatch_cli(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw_argv == ["--version"]:
            print("PypyBuilder", TOOL_VERSION)
            return 0
        if raw_argv and raw_argv[0] in SUBCOMMANDS:
            cmd, rest = raw_argv[0], raw_argv[1:]
            if cmd == "skill":
                try:
                    from pypy_skill import cli
                    return cli(rest, TOOL_VERSION)
                except (ImportError, ValueError, KeyError, TypeError) as exc:
                    raise BuildError(f"Не удалось сохранить навык: {exc}") from exc
            if cmd == "self-update":
                try:
                    from pypy_updates import cli_updates
                    return cli_updates(Path(__file__).resolve().parent, TOOL_VERSION, rest)
                except Exception as exc:
                    raise BuildError(f"Обновление не выполнено: {exc}") from exc
            if cmd == "toolchains":
                from pypy_components import toolchains
                return toolchains()
            if cmd == "pack":
                return _run_pack(rest)
            if cmd == "lib":
                return _run_lib(rest)
            if cmd == "build":
                return _run_build(rest or ["."])
            if cmd == "doctor":
                return _run_doctor(rest)
            if cmd in {"test", "dev"}:
                try:
                    from pypy_preview import preview
                except ImportError as exc:
                    raise BuildError(f"Нужен pypy_preview.py рядом с билдером ({exc})") from exc
                return preview(rest, build=build, build_error=BuildError, watch=cmd == "dev")
            if cmd == "repo":
                return _run_repo(rest)
            if cmd == "init":
                return _run_init(rest)
            if cmd == "config":
                return _run_config(rest)
            if cmd == "brand":
                return _run_brand(rest)
            if cmd == "advisory":
                return _run_advisory(rest)
            if cmd == "keygen":
                return _run_keygen(rest)
            if cmd == "sign":
                return _run_sign(rest)
            if cmd == "verify":
                return _run_verify(rest)
            if cmd == "revoke":
                return _run_revoke(rest)
            if cmd == "verify-revocations":
                return _run_verify_revocations(rest)
            if cmd == "inspect":
                return _run_inspect(rest)
            if cmd == "check-wm":
                return _run_check_wm(rest)
            if cmd == "unpack":
                return _run_unpack(rest)
        return _run_build(raw_argv)
    except (BuildError, OSError, SyntaxError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
