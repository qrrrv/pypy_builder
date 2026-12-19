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
  pypy_build.py config [show|set|unset]  # глобальный конфиг ~/.config/pypy_builder/config.json
  pypy_build.py keygen [-o keyfile]      # сгенерировать Ed25519 ключ разработчика
  pypy_build.py sign <file.pypy> ...     # подписать нативный .pypy (со сроком жизни/revoke_url)
  pypy_build.py verify <file.pypy> ...   # проверить подпись, срок жизни и список отзыва
  pypy_build.py revoke ...               # создать/обновить подписанный список отозванных ключей
  pypy_build.py verify-revocations <f>   # проверить подписанный список отозванных ключей
  pypy_build.py inspect <file.pypy>      # инспекция архива (подпись, срок, файлы, команды, AST)
  pypy_build.py unpack <file.pypy>       # безопасная распаковка .pypy обратно в папку
"""

from __future__ import annotations

import argparse
import ast
import base64
import datetime
import fnmatch
import hashlib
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
import urllib.parse
import zipfile
from pathlib import Path, PurePosixPath

TOOL_VERSION = "0.6.0"

NATIVE_FORMAT = "heroku-pypy"
NATIVE_FORMAT_VERSION = 1
NATIVE_MANIFEST_NAME = "_pypy_manifest.json"
REPO_MANIFEST_FORMAT = "heroku-pypy-repo"
REPO_MANIFEST_VERSION = 1
REPO_MANIFEST_NAME = "pypy.json"
REPO_INDEX_NAME = "full.txt"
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
}
KEY_TYPE_PRIVATE = "pypy-ed25519-private"

IGNORE_DIRS = {
    "__pycache__",
    "venv",
    "env",
    "node_modules",
}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".pypy", ".pyz", ".pypykey"}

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

SUBCOMMANDS = {
    "build",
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
                if d in IGNORE_DIRS or d.startswith("."):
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


def _make_native_manifest(
    entry: Path,
    class_name: str,
    meta_lines: list[str],
    version: object | None,
    update_url: str | None = None,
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
    return manifest


def build(
    source: str,
    *,
    entry: str | None = None,
    out: str | None = None,
    class_name: str | None = None,
    fmt: str = "native",
    sign_key: str | None = None,
    update_url: str | None = None,
    expires_in: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
    optimize_assets: bool = False,
    version_from_git: bool = False,
):
    """Собирает .pypy. fmt: native (zip) или wrapper (self-extracting Python)."""
    if fmt not in {"native", "wrapper"}:
        raise BuildError("Формат должен быть native или wrapper")
    if (sign_key or expires_in or expires_at or revoke_url) and fmt != "native":
        raise BuildError(
            "Флаги подписи (--sign-key, --expires-in, --expires-at, --revoke-url) "
            "поддерживаются только для формата --format native."
        )
    if (expires_in or expires_at or revoke_url) and not sign_key:
        raise BuildError(
            "Флаги --expires-in, --expires-at и --revoke-url требуют --sign-key."
        )
    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise BuildError(f"Нет такого пути: {source_path}")

    single_file = source_path.is_file()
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
        entry_path = _pick_entry(root, entry)

    entry_stem = entry_path.stem
    if not entry_stem.isidentifier() or keyword.iskeyword(entry_stem):
        raise BuildError(
            f"Имя входного файла {entry_path.name!r} не годится для импорта: "
            "переименуй в main.py."
        )

    source_text = _read_text(entry_path)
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
    if not single_file:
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
    optimized_saved = 0
    if optimize_assets:
        files, optimized_saved, opt_warns = _optimize_assets_in_place(files)
        warnings.extend(opt_warns)
    signature_info = None

    if fmt == "native":
        if NATIVE_MANIFEST_NAME in files:
            raise BuildError(
                f"В корне модуля уже есть {NATIVE_MANIFEST_NAME!r}; это имя "
                "зарезервировано под манифест. Переименуй файл."
            )
        if entry_path.name not in files:
            raise BuildError(f"Входной файл {entry_path.name} не попал в архив")

        manifest = _make_native_manifest(
            entry_path,
            selected_class,
            meta_lines,
            version,
            update_url=resolved_update_url,
        )
        if sign_key:
            key_info = _load_private_key(sign_key)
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
        "metadata": meta_lines,
        "update_url": resolved_update_url,
        "signature": signature_info,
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
                cmd_name: str | None = None
                if any(_is_command_decorator(d) for d in body_item.decorator_list):
                    cmd_name = body_item.name
                elif body_item.name.endswith("cmd") and len(body_item.name) > 3:
                    cmd_name = body_item.name[:-3]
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

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            for info in archive.infolist():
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


def init_project(
    name: str,
    *,
    directory: str | None = None,
    developer: str = "@JavaScript_XD",
    update_url: str | None = None,
    create_libs: bool = False,
) -> Path:
    """Создаёт готовый скелет многофайлового модуля Heroku для сборки в .pypy."""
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

    update_url_val = update_url or f"https://example.com/{class_name}.pypy"
    (target / "main.py").write_text(
        f'''# meta developer: {developer}
# meta version: 1.0.0
# meta update_url: {update_url_val}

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
            if d in IGNORE_DIRS or d.startswith("."):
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
    optimize_assets: bool = False,
    version_from_git: bool = False,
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
    if source_path.is_file():
        entry_p = source_path
    else:
        entry_p = _pick_entry(source_path, entry)
    tree = ast.parse(_read_text(entry_p), filename=str(entry_p))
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
        optimize_assets=optimize_assets,
        version_from_git=version_from_git,
    )
    wrapper_info = build(
        str(source_path),
        entry=entry,
        out=str(wrapper_out),
        class_name=mod_class,
        fmt="wrapper",
        optimize_assets=optimize_assets,
        version_from_git=version_from_git,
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
    wrapper_sha = hashlib.sha256(wrapper_out.read_bytes()).hexdigest()
    mod_entry: dict = {
        "native": native_out.name,
        "wrapper": wrapper_out.name,
        "version": repr(native_info["version"]) if native_info["version"] is not None else None,
        "developer": dev_str,
        "sha256_native": native_sha,
        "sha256_wrapper": wrapper_sha,
        "updated_at": _format_iso_utc(),
    }
    if native_info.get("signature"):
        mod_entry["signature_key_id"] = native_info["signature"]["key_id"]
        mod_entry["signature_owner"] = native_info["signature"]["owner"]

    modules_map[mod_class] = mod_entry
    repo_doc = {
        "format": REPO_MANIFEST_FORMAT,
        "version": REPO_MANIFEST_VERSION,
        "builder": {"name": "pypy_build", "version": TOOL_VERSION},
        "default": repo_doc.get("default") or mod_class,
        "modules": modules_map,
    }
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
        readme_path.write_text(
            _render_repo_readme(mod_class, native_info["version"], dev_str, norm_repo_url),
            encoding="utf-8",
        )

    zip_path: Path | None = None
    if zip_out:
        zip_path = Path(zip_out).expanduser().resolve()
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for p in sorted(target_dir.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts and p.resolve() != zip_path:
                    zf.write(p, (Path(target_dir.name) / p.relative_to(target_dir)).as_posix())

    return {
        "class_name": mod_class,
        "out_dir": target_dir,
        "native": native_out,
        "wrapper": wrapper_out,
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
            "  pypy_build.py repo <source> [-o DIR] [--repo-url URL] [--zip FILE]\n"
            "  pypy_build.py init [Name] [-d DIR] [--developer @author] [-i]\n"
            "  pypy_build.py config [show | set <key> <val> | unset <key> | path]\n"
            "  pypy_build.py keygen [-o pypy_dev.pypykey] [--owner @author]\n"
            "  pypy_build.py sign <file.pypy> --key <key.pypykey> [--expires-in 90d] [--revoke-url URL]\n"
            "  pypy_build.py verify <file.pypy> [--pubkey B64 | --key FILE] [--revocations FILE]\n"
            "  pypy_build.py revoke --key <key.pypykey> [--revoke-key FILE | --revoke-id ID] [-o revocations.json]\n"
            "  pypy_build.py verify-revocations <revocations.json> [--pubkey B64 | --key FILE]\n"
            "  pypy_build.py inspect <file.pypy>\n"
            "  pypy_build.py unpack <file.pypy> [-o DIR] [--force]"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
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
        optimize_assets=eff_opt,
        version_from_git=args.version_from_git,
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
    for warning in info["warnings"]:
        print(f"Предупреждение: {warning}", file=sys.stderr)
    print(f"Готово:   {info['output']}")
    return 0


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
    parser.add_argument("--libs", action="store_true", help="Создать папку libs/")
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

    created = init_project(
        name,
        directory=args.directory,
        developer=developer,
        update_url=update_url,
        create_libs=create_libs,
    )
    print(f"Создан скелет модуля {name}: {created}")
    print(f"Собрать: python3 pypy_build.py {created}")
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
    args = parser.parse_args(argv)
    info = unpack_archive(
        args.archive,
        out_dir=args.out,
        force=args.force,
        include_manifest=args.include_manifest,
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
        optimize_assets=eff_opt,
        version_from_git=args.version_from_git,
        include_sources=not args.no_sources,
        write_readme=not args.no_readme,
        zip_out=args.zip_out,
    )
    print(f"Модуль:     {res['class_name']}")
    print(f"Репозиторий:{res['out_dir']}")
    print(f"Нативный:   {res['native'].name} ({_human_size(res['native'].stat().st_size)})")
    print(f"Wrapper:    {res['wrapper'].name} ({_human_size(res['wrapper'].stat().st_size)})")
    print(f"Манифест:   {res['manifest'].name} + {res['index'].name}")
    if res["zip"]:
        print(f"ZIP-архив:  {res['zip']} ({_human_size(res['zip'].stat().st_size)})")
    repo_u = res["repo_url"] or f"https://github.com/<user>/{res['class_name']}"
    print("\nПосле публикации на GitHub:")
    print(f"  С PypyLoader:    .dlm {repo_u}")
    print(f"                   .pypydlm {repo_u}")
    print(f"  Стоковый Heroku: .addrepo {repo_u}  &&  .dlm {res['class_name']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw_argv and raw_argv[0] in SUBCOMMANDS:
            cmd, rest = raw_argv[0], raw_argv[1:]
            if cmd == "build":
                return _run_build(rest)
            if cmd == "repo":
                return _run_repo(rest)
            if cmd == "init":
                return _run_init(rest)
            if cmd == "config":
                return _run_config(rest)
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
            if cmd == "unpack":
                return _run_unpack(rest)
        return _run_build(raw_argv)
    except BuildError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
