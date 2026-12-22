# meta developer: @JavaScript_XD
# scope: heroku_min 2.2.0

"""PypyLoader — нативные .pypy-архивы для Heroku Userbot (v1.8.2 / PypyBuilder v0.10.2).

Модуль-расширение загрузчика. Перехватывает .lm и .dlm, обучая их ставить
настоящие zip-архивы .pypy (с исходниками, ассетами и libs/) из файлов, прямых URL
и обычных ссылок на GitHub-репозитории (https://github.com/user/repo).

Возможности v1.8.2:
  • .pypydoctor <путь> для диагностики и .pypybuild для сборки локального проекта.
  • интерактивная Rich Message панель и Витрина модулей PypyHub (.pypypanel / .pyp / .pypyhub / .pyhub):
  • постоянная папка данных loaded_modules/_pypy_data/<ClassName>/
    (доступна как `from . import DATA_DIR, ASSETS_DIR` и `self.pypy_data_dir`);
  • автоподключение папки libs/ внутри архива в sys.path;
  • криптографическая подпись Ed25519 (RFC 8032, без pip-зависимостей),
    срок жизни подписи (signed_at / expires_at) и отзыв ключей (revocations.json / revoke_url);
  • установка по ссылке на GitHub-репозиторий через .dlm и .pypydlm (.pydl):
    pypy.json -> full.txt -> Releases -> Contents API (поддержка /tree/<ветка> и #ИмяМодуля);
  • пакетная установка списком URL через .pypydlm;
  • короткие алиасы (.pyi, .pyu, .pyrb, .pydl) и подсказки при опечатках;
  • .pypyinfo [файл|url] (с автоприкреплением локального banner/icon из assets/);
  • .pypycat / .pypygrep — чтение и поиск по коду без распаковки;
  • .pypyupdate (с CHANGELOG.md и downgrade-защитой) / .pypyrollback;
  • .pypypin / .pypyunpin, .pypyrm [--purge], .pypylog, .pypynotify, .pypybuild;
  • .pypytrust (add, del, revoke, unrevoke, revoke-url, sync, strict on/off);
  • .pypystatus / .pypyclean [all].
"""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
from html import escape as _html_escape
import datetime
import difflib
import hashlib
import hmac
import struct
import zlib
import io
import json
import keyword
import logging
import os
import pathlib
import re
import mimetypes
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from herokutl.tl.types import Message

from .. import loader, utils

logger = logging.getLogger(__name__)

NATIVE_FORMAT = "heroku-pypy"
NATIVE_FORMAT_VERSION = 1
NATIVE_MANIFEST_NAME = "_pypy_manifest.json"
NATIVE_ROOT_NAME = "_pypy"
NATIVE_DATA_ROOT_NAME = "_pypy_data"
STATE_FILE_NAME = "_pypy_state.json"
MARKER_NAME = ".pypy_payload"
PACKAGE_PREFIX = "_pypy_"

SIG_DOMAIN = "heroku-pypy-sig-v1"
SIG_DOMAIN_V2 = "heroku-pypy-sig-v2"
REVOKE_FORMAT = "heroku-pypy-revocations"
REVOKE_FORMAT_VERSION = 1
REVOKE_DOMAIN = "heroku-pypy-revoke-v1"
PROTECTED_PAYLOAD_NAME = "_pypy_protected.bin"
PROTECTED_MAGIC = b"PYPYPROT1\x00"
PROTECTED_VERSION = 1
WM_PREFIX = "PYWM1"
WM_SIG_DOMAIN = "pypy-wm-v1"
WM_PNG_MAGIC = b"PYWM1\x00"
ZW_ALPHABET = ("\u200b", "\u200c", "\u200d", "\u2060")
ZW_START = "\u2060\u200b\u200d\u200c\u2060"
ZW_END = "\u2060\u200c\u200d\u200b\u2060"
ADVISORY_FORMAT = "heroku-pypy-advisory"
ADVISORY_VERSION = 1
ADVISORY_DOMAIN = "heroku-pypy-advisory-v1"
WEBAPP_DIR_NAME = "webapp"
WEBAPP_ENTRY_NAME = "webapp/index.html"
MAX_GUARD_EVENTS = 30
FLOOD_WARN_RPM = 20
FLOOD_CRIT_RPM = 45

# --- Лимиты безопасности (держи в синхроне с pypy_build.py) -----------------
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024  # сам .pypy-файл
MAX_FILES = 300  # файлов внутри архива
MAX_FILE_UNPACKED = 32 * 1024 * 1024  # один файл после распаковки
MAX_TOTAL_UNPACKED = 64 * 1024 * 1024  # весь архив после распаковки
MAX_MANIFEST_BYTES = 256 * 1024  # _pypy_manifest.json
MAX_REVOCATION_BYTES = 256 * 1024  # список отозванных ключей JSON
MAX_API_BYTES = 512 * 1024  # ответ GitHub API releases/contents
MAX_REPO_META_BYTES = 64 * 1024  # pypy.json / full.txt
REPO_MANIFEST_NAME = "pypy.json"
REPO_INDEX_NAME = "full.txt"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com"
GITHUB_API_BASE = "https://api.github.com"
IGNORED_REPO_PY = {"setup.py", "conftest.py", "pypy_build.py", "__init__.py"}

# --- Константы Rich-панели и Витрины PypyHub (v1.5.0) -----------------------
PANEL_TITLE = "PypyHub"
PANEL_AUTHOR = "@JavaScript_XD"
PANEL_CHANNEL = "https://t.me/plugin_XD"
PANEL_DEFAULT_BANNER = (
    "https://raw.githubusercontent.com/qrrrv/pypy_builder/main/assets/banner.png"
)
DEFAULT_CATALOG_REPOS: tuple[str, ...] = (
    "https://github.com/qrrrv/MOGGBattle",
    "https://github.com/qrrrv/pypy_builder",
)
CATALOG_CACHE_TTL = 600  # сек: кэш метаданных витрины
PANEL_PAGE_SIZE = 5
PANEL_FORM_LIFETIME = 24 * 60 * 60
PANEL_SETTLE_DELAY = 0.25
PANEL_HIDDEN_BTN = "\u00ad"
PANEL_QUERY_INSTALL = "pypyinstall"
PANEL_QUERY_REPO = "pypyrepo"

# Проверенные кастомные иконки (работают у инлайн-ботов без Telegram Premium)
PANEL_TG_EMOJI_MAP: dict[str, tuple[str, str]] = {
    "close": ("5778527486270770928", "❌"),
    "settings": ("5870982283724328568", "⚙️"),
    "history": ("5776213190387961618", "🕓"),
    "trash": ("6021413766669801212", "🗑"),
    "info": ("5258503720928288433", "ℹ️"),
    "link": ("6021344879689341042", "⛓️"),
    "tg": ("5296432770392791386", "✈️"),
}

MAX_TEXT_VIEW_BYTES = 256 * 1024  # .pypycat / .pypygrep / CHANGELOG
MAX_BANNER_BYTES = 5 * 1024 * 1024  # локальный баннер в .pypyinfo
MAX_BATCH_URLS = 20  # максимум URL за один вызов .pypydlm
MAX_HISTORY_EVENTS = 20  # событий в .pypylog
MAX_CAT_CHARS = 3400
MAX_GREP_MATCHES = 30

REVOCATION_SYNC_TTL = 3600  # сек: авто-обновление списков отзыва
REVOCATION_SYNC_TIMEOUT = 10
FUTURE_SKEW_TOLERANCE = 300  # сек: допуск рассинхрона часов для signed_at
EXPIRY_WARN_SECONDS = 14 * 86400  # предупреждение за 14 дней
AUTO_CLEAN_GRACE = 600  # сек: свежие папки автоочистка не трогает
COPY_CHUNK = 64 * 1024
DOWNLOAD_TIMEOUT = 30
MAX_INFO_FILES = 15

BANNER_CANDIDATES = (
    "assets/banner.png",
    "assets/banner.jpg",
    "assets/banner.jpeg",
    "assets/banner.webp",
    "assets/icon.png",
    "assets/icon.jpg",
    "assets/icon.webp",
)
TEXT_SEARCH_SUFFIXES = {
    ".py",
    ".md",
    ".txt",
    ".json",
    ".toml",
    ".yml",
    ".yaml",
    ".cfg",
    ".ini",
}

_PACKAGE_REF_RE = re.compile(
    r"^_PYPY_PACKAGE\s*=\s*[\"\']([A-Za-z0-9_]+)[\"\']", re.MULTILINE
)
_CLASS_REF_RE = re.compile(
    r"^_PYPY_CLASS\s*=\s*[\"\']([A-Za-z0-9_]+)[\"\']", re.MULTILINE
)
_META_UPDATE_URL_RE = re.compile(
    r"^#\s*meta\s+update_url:\s*(\S+)\s*$", re.IGNORECASE
)
_URL_FIND_RE = re.compile(r"https?://[^\s<>\"']+")

__version__ = (1, 8, 2)
_BU_CURRENT = "0.10.2"


class ArchiveRejected(ValueError):
    """Архив не прошёл проверки безопасности (лимиты, подпись, симлинки, пути)."""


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


def _ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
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
    cleaned = b64_text.strip()
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise ValueError(f"некорректный base64 ключа: {exc}") from exc
    if len(raw) != 32 or _ed_point_decode(raw) is None:
        raise ValueError("невалидный публичный ключ Ed25519 (нужно 32 байта в base64)")
    canonical = base64.b64encode(raw).decode("ascii")
    key_id = hashlib.sha256(raw).hexdigest()[:16]
    return raw, canonical, key_id


def _parse_iso_utc(value: str) -> datetime.datetime:
    """Разбирает ISO-8601 UTC/с offset (совместимо с Python 3.10+)."""
    if not isinstance(value, str):
        raise ValueError("ожидалась строка даты ISO-8601")
    text = value.strip()
    if not text:
        raise ValueError("пустая дата")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("дата должна содержать часовой пояс (например, Z или +00:00)")
    return dt.astimezone(datetime.timezone.utc)


def _format_iso_utc(ts: float | None = None) -> str:
    dt = (
        datetime.datetime.now(datetime.timezone.utc)
        if ts is None
        else datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    )
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _canonical_signing_payload(
    manifest_raw: dict,
    file_hashes: dict[str, str],
    *,
    use_v2: bool = False,
    signed_at: str | None = None,
    expires_at: str | None = None,
    revoke_url: str | None = None,
) -> bytes:
    """Детерминированный JSON-слепок манифеста и хэшей всех файлов архива."""
    signed_manifest = {
        "format": manifest_raw.get("format"),
        "format_version": manifest_raw.get("format_version"),
        "entry": manifest_raw.get("entry"),
        "class": manifest_raw.get("class"),
        "name": manifest_raw.get("name"),
        "version_repr": manifest_raw.get("version_repr"),
        "metadata": manifest_raw.get("metadata") or [],
        "update_url": manifest_raw.get("update_url"),
    }
    if manifest_raw.get("protected") is not None:
        signed_manifest["protected"] = manifest_raw["protected"]
    if manifest_raw.get("brand") is not None:
        signed_manifest["brand"] = manifest_raw["brand"]
    if manifest_raw.get("webapp") is not None:
        signed_manifest["webapp"] = manifest_raw["webapp"]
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


# --- Общие утилиты ----------------------------------------------------------
def _mb(size: int) -> str:
    return f"{size / 1048576:.1f}"


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / 1048576:.2f} МБ"


def _check_telegram_file_size(target, max_bytes: int | None = None) -> None:
    limit = MAX_ARCHIVE_BYTES if max_bytes is None else max_bytes
    file_obj = getattr(target, "file", None)
    declared_size = getattr(file_obj, "size", None)
    if (
        isinstance(declared_size, int)
        and not isinstance(declared_size, bool)
        and declared_size > limit
    ):
        raise ArchiveRejected(
            f"файл слишком большой: {_human_size(declared_size)} "
            f"(лимит {_human_size(limit)})"
        )


def _check_limits(raw_size: int, archive: zipfile.ZipFile) -> None:
    if raw_size > MAX_ARCHIVE_BYTES:
        raise ArchiveRejected(
            f"архив слишком большой: {_mb(raw_size)} МБ "
            f"(лимит {_mb(MAX_ARCHIVE_BYTES)} МБ)"
        )
    files = [info for info in archive.infolist() if not info.is_dir()]
    if len(files) > MAX_FILES:
        raise ArchiveRejected(
            f"слишком много файлов: {len(files)} (лимит {MAX_FILES})"
        )
    total = 0
    for info in files:
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ArchiveRejected(
                f"симлинки в архиве не поддерживаются: {info.filename!r}"
            )
        if info.file_size > MAX_FILE_UNPACKED:
            raise ArchiveRejected(
                f"файл {info.filename!r} после распаковки {_mb(info.file_size)} МБ "
                f"(лимит {_mb(MAX_FILE_UNPACKED)} МБ)"
            )
        total += info.file_size
        if total > MAX_TOTAL_UNPACKED:
            raise ArchiveRejected(
                f"архив после распаковки больше {_mb(MAX_TOTAL_UNPACKED)} МБ"
            )


def _copy_limited(source, output, limit: int, name: str) -> int:
    written = 0
    while True:
        chunk = source.read(COPY_CHUNK)
        if not chunk:
            return written
        written += len(chunk)
        if written > limit:
            raise ArchiveRejected(
                f"при распаковке {name!r} превышен лимит размера "
                "(архив подделан или повреждён)"
            )
        output.write(chunk)


def _hash_stream_limited(source, limit: int, name: str) -> tuple[str, int]:
    hasher = hashlib.sha256()
    read_total = 0
    while True:
        chunk = source.read(COPY_CHUNK)
        if not chunk:
            return hasher.hexdigest(), read_total
        read_total += len(chunk)
        if read_total > limit:
            raise ArchiveRejected(
                f"при проверке {name!r} превышен лимит размера "
                "(архив подделан или повреждён)"
            )
        hasher.update(chunk)


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        cleaned = cleaned[1:-1].strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("поддерживаются только http:// и https:// ссылки")
    return cleaned


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Запрещает редиректы с http/https на file:// и другие схемы."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
            raise urllib.error.URLError(
                f"редирект на небезопасную схему {parsed.scheme!r} запрещён"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_url_sync(
    url: str,
    timeout: float = DOWNLOAD_TIMEOUT,
    max_bytes: int | None = None,
    accept: str | None = None,
) -> bytes:
    limit = MAX_ARCHIVE_BYTES if max_bytes is None else max_bytes
    safe_url = _validate_http_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    version_str = ".".join(str(x) for x in __version__)
    headers = {"User-Agent": f"PypyLoader/{version_str}"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(safe_url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if final_url:
            _validate_http_url(final_url)
        content_length = resp.headers.get("Content-Length")
        if content_length and content_length.strip().isdigit():
            declared = int(content_length.strip())
            if declared > limit:
                raise ArchiveRejected(
                    f"файл по ссылке слишком большой: {_human_size(declared)} "
                    f"(лимит {_human_size(limit)})"
                )
        buf = bytearray()
        while True:
            chunk = resp.read(COPY_CHUNK)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > limit:
                raise ArchiveRejected(
                    f"файл по ссылке превышает лимит {_human_size(limit)}"
                )
        return bytes(buf)


def _url_exists_sync(url: str, timeout: float = 10.0) -> bool:
    """Быстрая проверка доступности URL через HEAD (с откатом на Range GET)."""
    safe_url = _validate_http_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    version_str = ".".join(str(x) for x in __version__)
    headers = {"User-Agent": f"PypyLoader/{version_str}"}
    for method, extra_headers in (
        ("HEAD", {}),
        ("GET", {"Range": "bytes=0-0"}),
    ):
        req = urllib.request.Request(
            safe_url, headers={**headers, **extra_headers}, method=method
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                code = getattr(resp, "status", 200)
                return 200 <= code < 300
        except urllib.error.HTTPError as exc:
            if exc.code == 405 and method == "HEAD":
                continue
            return False
        except (OSError, urllib.error.URLError):
            return False
    return False


def _rewrite_github_url_static(url: str) -> tuple[str | None, str | None]:
    """Преобразует github.com blob/raw/release ссылки без сети (совместимость v1.3)."""
    safe = _validate_http_url(url)
    parsed = urllib.parse.urlsplit(safe)
    host = parsed.netloc.lower()
    if host not in {"github.com", "www.github.com"}:
        return safe, None

    segs = [s for s in parsed.path.split("/") if s]
    if len(segs) >= 4 and segs[2] in {"blob", "raw"}:
        owner, repo, _kind = segs[0], segs[1], segs[2]
        rest = "/".join(segs[3:])
        return f"{GITHUB_RAW_BASE}/{owner}/{repo}/{rest}", None

    if (
        len(segs) == 2
        or (len(segs) == 3 and segs[2] == "releases")
        or (len(segs) >= 4 and segs[2] == "releases" and segs[3] == "latest")
    ):
        owner, repo = segs[0], segs[1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        return None, f"{GITHUB_API_BASE}/repos/{owner}/{repo}/releases/latest"

    if len(segs) >= 5 and segs[2] == "releases" and segs[3] == "tag":
        owner, repo, tag = segs[0], segs[1], segs[4]
        return None, f"{GITHUB_API_BASE}/repos/{owner}/{repo}/releases/tags/{tag}"

    return safe, None


def _parse_github_repo_target(url: str) -> dict:
    """Классифицирует URL: direct | release | repo (включая /tree/<branch>[/<subpath>])."""
    safe = _validate_http_url(url)
    parsed = urllib.parse.urlsplit(safe)
    preferred = (parsed.fragment or "").strip()
    clean_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
    )
    host = parsed.netloc.lower()
    if host not in {"github.com", "www.github.com"}:
        return {"kind": "direct", "url": clean_url, "preferred": preferred}

    segs = [s for s in parsed.path.split("/") if s]
    if len(segs) >= 4 and segs[2] in {"blob", "raw"}:
        owner, repo = segs[0], segs[1]
        rest = "/".join(segs[3:])
        return {
            "kind": "direct",
            "url": f"{GITHUB_RAW_BASE}/{owner}/{repo}/{rest}",
            "preferred": preferred,
        }

    if len(segs) >= 3 and segs[2] == "releases":
        owner, repo = segs[0], segs[1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        if len(segs) >= 5 and segs[3] == "tag":
            api_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/releases/tags/{segs[4]}"
        else:
            api_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/releases/latest"
        return {
            "kind": "release",
            "owner": owner,
            "repo": repo,
            "api_url": api_url,
            "preferred": preferred,
        }

    if len(segs) == 2:
        owner, repo = segs[0], segs[1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        return {
            "kind": "repo",
            "owner": owner,
            "repo": repo,
            "branch": None,
            "subpath": "",
            "preferred": preferred,
        }

    if len(segs) >= 4 and segs[2] == "tree":
        owner, repo, branch = segs[0], segs[1], segs[3]
        if repo.endswith(".git"):
            repo = repo[:-4]
        subpath = "/".join(segs[4:]).strip("/")
        return {
            "kind": "repo",
            "owner": owner,
            "repo": repo,
            "branch": branch,
            "subpath": subpath,
            "preferred": preferred,
        }

    return {"kind": "direct", "url": clean_url, "preferred": preferred}


def _is_dynamic_repo_url(url: str) -> bool:
    try:
        kind = _parse_github_repo_target(url).get("kind")
        return kind in {"repo", "release"}
    except ValueError:
        return False


def _pick_release_pypy_asset(
    assets: list, preferred_name: str = "", allow_py: bool = False
) -> str | None:
    """Выбирает лучший .pypy (или .py при allow_py=True) ассет из GitHub Release."""
    candidates: list[tuple[int, str, str]] = []
    pref = preferred_name.strip().lower()
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        dl_url = str(item.get("browser_download_url") or "")
        lname = name.lower()
        if not dl_url:
            continue
        if lname.endswith(".pypy"):
            score = 30 if not lname.endswith(".wrapper.pypy") else 20
        elif allow_py and lname.endswith(".py") and lname not in IGNORED_REPO_PY:
            score = 10
        else:
            continue
        if pref and pref in lname:
            score += 25
        candidates.append((score, name, dl_url))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1].lower()))
    return candidates[0][2]


def _safe_repo_rel_url(
    raw_base: str, owner: str, repo: str, branch: str, prefix: str, target_path: str
) -> str | None:
    cleaned = target_path.strip()
    if not cleaned:
        return None
    if cleaned.startswith(("http://", "https://")):
        try:
            return _validate_http_url(cleaned)
        except ValueError:
            return None
    rel = cleaned.lstrip("./").replace("\\", "/")
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or ".." in parts or rel.startswith("/"):
        return None
    return f"{raw_base}/{owner}/{repo}/{branch}/{prefix}{rel}"


def _parse_repo_manifest_json(
    raw: bytes,
    *,
    owner: str,
    repo: str,
    branch: str,
    prefix: str,
    preferred_name: str = "",
) -> str | None:
    """Разбирает pypy.json из репозитория и возвращает прямой URL модуля."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None

    def _pick_from_entry(entry: dict) -> str | None:
        for key in ("native", "pypy", "wrapper", "py", "file", "url"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                resolved = _safe_repo_rel_url(
                    GITHUB_RAW_BASE, owner, repo, branch, prefix, val
                )
                if resolved:
                    return resolved
        return None

    modules = doc.get("modules")
    if isinstance(modules, dict) and modules:
        pref = preferred_name.strip().lower()
        chosen_entry = None
        if pref:
            for mname, mval in modules.items():
                if isinstance(mval, dict) and mname.lower() == pref:
                    chosen_entry = mval
                    break
            if chosen_entry is None:
                for mname, mval in modules.items():
                    if isinstance(mval, dict) and pref in mname.lower():
                        chosen_entry = mval
                        break
        if chosen_entry is None:
            default_name = doc.get("default")
            if isinstance(default_name, str) and isinstance(modules.get(default_name), dict):
                chosen_entry = modules[default_name]
        if chosen_entry is None:
            for mval in modules.values():
                if isinstance(mval, dict):
                    chosen_entry = mval
                    break
        if isinstance(chosen_entry, dict):
            res = _pick_from_entry(chosen_entry)
            if res:
                return res

    return _pick_from_entry(doc)


def _parse_full_txt_names(raw: bytes) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for line in raw.decode("utf-8-sig", errors="ignore").splitlines():
        cleaned = line.split("#", 1)[0].strip()
        if not cleaned:
            continue
        for suffix in (".wrapper.pypy", ".pypy", ".py"):
            if cleaned.lower().endswith(suffix):
                cleaned = cleaned[: -len(suffix)]
                break
        cleaned = cleaned.strip().lstrip("./")
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            names.append(cleaned)
    return names


def _pick_contents_candidate(
    items: list, repo: str, preferred_name: str = ""
) -> str | None:
    """Выбирает лучший .pypy / .py файл из ответа GitHub Contents API."""
    candidates: list[tuple[int, str, str]] = []
    pref = preferred_name.strip().lower()
    repo_low = repo.strip().lower()

    for item in items:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        name = str(item.get("name") or "")
        dl_url = str(item.get("download_url") or "")
        if not name or not dl_url:
            continue
        lname = name.lower()
        if lname.endswith(".pypy"):
            score = 30 if not lname.endswith(".wrapper.pypy") else 18
            stem = (
                lname[: -len(".wrapper.pypy")]
                if lname.endswith(".wrapper.pypy")
                else lname[:-5]
            )
        elif lname.endswith(".py"):
            if lname in IGNORED_REPO_PY or lname.startswith("test_"):
                continue
            score = 10
            stem = lname[:-3]
        else:
            continue

        if pref:
            if stem == pref or lname == pref:
                score += 40
            elif pref in stem:
                score += 20
        if stem == repo_low:
            score += 15
        elif repo_low and (repo_low in stem or stem in repo_low):
            score += 6
        candidates.append((score, name, dl_url))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1].lower()))
    return candidates[0][2]


def _resolve_release_api_sync(
    api_url: str, preferred_name: str = "", allow_py: bool = True
) -> str | None:
    raw_api = _download_url_sync(
        api_url,
        timeout=DOWNLOAD_TIMEOUT,
        max_bytes=MAX_API_BYTES,
        accept="application/vnd.github+json",
    )
    try:
        data = json.loads(raw_api.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"не удалось разобрать ответ GitHub API: {exc}") from exc
    assets = data.get("assets") if isinstance(data, dict) else None
    if not isinstance(assets, list):
        return None
    chosen = _pick_release_pypy_asset(
        assets, preferred_name=preferred_name, allow_py=allow_py
    )
    return _validate_http_url(chosen) if chosen else None


def _resolve_github_repo_sync(
    owner: str,
    repo: str,
    *,
    branch: str | None = None,
    subpath: str = "",
    preferred_name: str = "",
) -> str:
    """Находит модуль в GitHub-репозитории: pypy.json -> full.txt -> Releases -> Contents -> raw."""
    branches = [branch] if branch else ["main", "master"]
    prefix = f"{subpath.strip('/')}/" if subpath.strip("/") else ""

    # 1. pypy.json (быстро, без лимитов GitHub API)
    for br in branches:
        manifest_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{REPO_MANIFEST_NAME}"
        try:
            raw_manifest = _download_url_sync(
                manifest_url, timeout=10.0, max_bytes=MAX_REPO_META_BYTES
            )
            chosen = _parse_repo_manifest_json(
                raw_manifest,
                owner=owner,
                repo=repo,
                branch=br,
                prefix=prefix,
                preferred_name=preferred_name,
            )
            if chosen:
                return _validate_http_url(chosen)
        except Exception:
            pass

    # 2. full.txt (стандартный индекс репо Heroku/Hikka, тоже без GitHub API)
    for br in branches:
        index_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{REPO_INDEX_NAME}"
        try:
            raw_idx = _download_url_sync(
                index_url, timeout=10.0, max_bytes=MAX_REPO_META_BYTES
            )
        except Exception:
            continue
        names = _parse_full_txt_names(raw_idx)
        if not names:
            continue
        ordered = list(names)
        if preferred_name:
            pref = preferred_name.strip().lower()
            ordered.sort(
                key=lambda n: (0 if n.lower() == pref else (1 if pref in n.lower() else 2))
            )
        for mod_name in ordered[:5]:
            for rel_cand in (
                f"{prefix}{mod_name}.pypy",
                f"{prefix}dist/{mod_name}.pypy",
                f"{prefix}{mod_name}.py",
                f"{prefix}{mod_name}.wrapper.pypy",
            ):
                cand_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{rel_cand}"
                if _url_exists_sync(cand_url, timeout=8.0):
                    return cand_url

    # 3. GitHub Releases API (если не указаны конкретная ветка/подпапка)
    if branch is None and not prefix:
        rel_api = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/releases/latest"
        try:
            chosen = _resolve_release_api_sync(
                rel_api, preferred_name=preferred_name, allow_py=True
            )
            if chosen:
                return chosen
        except Exception:
            pass

    # 4. GitHub Contents API (корень/подпапка + папка dist/)
    query = f"?ref={urllib.parse.quote(branch)}" if branch else ""
    base_contents = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{subpath.strip('/')}{query}"
    try:
        raw_contents = _download_url_sync(
            base_contents,
            timeout=DOWNLOAD_TIMEOUT,
            max_bytes=MAX_API_BYTES,
            accept="application/vnd.github+json",
        )
        root_items = json.loads(raw_contents.decode("utf-8"))
        if isinstance(root_items, list):
            all_items = list(root_items)
            has_dist = any(
                isinstance(i, dict)
                and i.get("type") == "dir"
                and str(i.get("name") or "").lower() == "dist"
                for i in root_items
            )
            if has_dist:
                dist_sub = f"{prefix}dist"
                dist_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{dist_sub}{query}"
                try:
                    raw_dist = _download_url_sync(
                        dist_url,
                        timeout=12.0,
                        max_bytes=MAX_API_BYTES,
                        accept="application/vnd.github+json",
                    )
                    dist_items = json.loads(raw_dist.decode("utf-8"))
                    if isinstance(dist_items, list):
                        all_items.extend(dist_items)
                except Exception:
                    pass
            chosen = _pick_contents_candidate(
                all_items, repo=repo, preferred_name=preferred_name
            )
            if chosen:
                return _validate_http_url(chosen)
    except Exception:
        pass

    # 5. Запасной прямой перебор по имени репо/#модуля (если GitHub API вернул 403 rate-limit)
    probe_name = preferred_name.strip() or repo
    for br in branches:
        for rel_cand in (
            f"{prefix}{probe_name}.pypy",
            f"{prefix}dist/{probe_name}.pypy",
            f"{prefix}{probe_name}.py",
            f"{prefix}{probe_name}.wrapper.pypy",
        ):
            cand_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{rel_cand}"
            if _url_exists_sync(cand_url, timeout=8.0):
                return cand_url

    raise ValueError(
        f"в репозитории {owner}/{repo} не найден модуль .pypy или .py "
        "(проверены pypy.json, full.txt, Releases и файлы репозитория)"
    )


def _resolve_smart_url_sync(url: str) -> str:
    """Раскрывает ссылки GitHub (blob -> raw, repo/tree -> pypy.json/full.txt/Contents, release -> ассет)."""
    target = _parse_github_repo_target(url)
    kind = target["kind"]
    if kind == "direct":
        return target["url"]
    if kind == "release":
        chosen = _resolve_release_api_sync(
            target["api_url"],
            preferred_name=target.get("preferred", ""),
            allow_py=True,
        )
        if not chosen:
            raise ValueError("в GitHub релизе нет .pypy или .py файла")
        return chosen
    if kind == "repo":
        return _resolve_github_repo_sync(
            target["owner"],
            target["repo"],
            branch=target.get("branch"),
            subpath=target.get("subpath", ""),
            preferred_name=target.get("preferred", ""),
        )
    return _validate_http_url(url)


def _extract_urls_from_text(text: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for match in _URL_FIND_RE.findall(text):
        cleaned = match.rstrip(".,;:)")
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _safe_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", value.lower()).strip("_") or "module"


def _package_name(class_name: str, digest: str) -> str:
    return f"_pypy_{_safe_slug(class_name)[:24]}_{digest[:12]}"


def _safe_metadata(meta_lines) -> list[str]:
    result: list[str] = []
    if not isinstance(meta_lines, list):
        return result
    for item in meta_lines:
        if not isinstance(item, str):
            continue
        for raw_line in item.splitlines():
            line = raw_line.strip()
            if line.startswith("#"):
                result.append(line)
    return result


def _safe_version_repr(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = ast.literal_eval(value.strip())
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    return repr(parsed)


def _extract_update_url(manifest_raw: dict, metadata: list[str]) -> str | None:
    raw_url = manifest_raw.get("update_url")
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            return _validate_http_url(raw_url)
        except ValueError:
            return None
    for line in metadata:
        match = _META_UPDATE_URL_RE.match(line)
        if match:
            try:
                return _validate_http_url(match.group(1))
            except ValueError:
                return None
    return None


def _extract_changelog_snippet(raw: bytes, max_chars: int = 550) -> str | None:
    """Достаёт первый блок из CHANGELOG.md / CHANGES.txt внутри .pypy (если есть)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names_map = {n.lower(): n for n in archive.namelist()}
            chosen = names_map.get("changelog.md") or names_map.get("changes.txt")
            if not chosen:
                return None
            buf = io.BytesIO()
            with archive.open(chosen, "r") as handle:
                _copy_limited(handle, buf, MAX_TEXT_VIEW_BYTES, chosen)
            text = buf.getvalue().decode("utf-8-sig", errors="replace").strip()
    except Exception:
        return None
    if not text:
        return None
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "..."
    return text


def _extract_local_banner(raw: bytes) -> tuple[str, bytes] | None:
    """Ищет assets/banner.* или assets/icon.* внутри нативного .pypy."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            by_lower = {
                info.filename.lower(): info
                for info in archive.infolist()
                if not info.is_dir()
            }
            for cand in BANNER_CANDIDATES:
                info = by_lower.get(cand)
                if info is None or info.file_size <= 0 or info.file_size > MAX_BANNER_BYTES:
                    continue
                buf = io.BytesIO()
                with archive.open(info, "r") as handle:
                    _copy_limited(handle, buf, MAX_BANNER_BYTES, info.filename)
                return pathlib.PurePosixPath(info.filename).name, buf.getvalue()
    except Exception:
        return None
    return None


# --- Состояние PypyLoader (_pypy_state.json) --------------------------------
def _state_path() -> pathlib.Path:
    return pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME / STATE_FILE_NAME


def _load_state() -> dict:
    path = _state_path()
    default = {
        "modules": {},
        "trusted_keys": {},
        "revoked_keys": {},
        "revocation_sources": {},
        "strict_signatures": False,
        "history": [],
        "notify_enabled": False,
        "notify_interval_hours": 24,
        "notify_last_check": 0,
        "notify_seen_hashes": {},
        "catalog_repos": list(DEFAULT_CATALOG_REPOS),
        "catalog_cache": {},
        "ui_use_tg_emoji": True,
        "ui_show_banners": True,
        "guard_mode": "untrusted",
        "guard_overrides": {},
        "guard_events": [],
        "advisories": [],
        "dismissed_advisories": [],
        "webapp_port": 0,
        "webapp_public_url": "",
    }
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return default
    if not isinstance(data, dict):
        return default
    if "catalog_repos" in data and isinstance(data["catalog_repos"], list):
        cat_repos = [
            str(u).strip()
            for u in data["catalog_repos"]
            if isinstance(u, str) and u.strip()
        ]
    else:
        cat_repos = list(DEFAULT_CATALOG_REPOS)
    return {
        "modules": data.get("modules") if isinstance(data.get("modules"), dict) else {},
        "trusted_keys": data.get("trusted_keys") if isinstance(data.get("trusted_keys"), dict) else {},
        "revoked_keys": data.get("revoked_keys") if isinstance(data.get("revoked_keys"), dict) else {},
        "revocation_sources": (
            data.get("revocation_sources")
            if isinstance(data.get("revocation_sources"), dict)
            else {}
        ),
        "strict_signatures": bool(data.get("strict_signatures")),
        "history": data.get("history") if isinstance(data.get("history"), list) else [],
        "notify_enabled": bool(data.get("notify_enabled")),
        "notify_interval_hours": max(
            1, int(data.get("notify_interval_hours") or 24)
        ),
        "notify_last_check": int(data.get("notify_last_check") or 0),
        "notify_seen_hashes": (
            data.get("notify_seen_hashes")
            if isinstance(data.get("notify_seen_hashes"), dict)
            else {}
        ),
        "catalog_repos": cat_repos,
        "catalog_cache": (
            data.get("catalog_cache")
            if isinstance(data.get("catalog_cache"), dict)
            else {}
        ),
        "ui_use_tg_emoji": bool(data.get("ui_use_tg_emoji", True)),
        "ui_show_banners": bool(data.get("ui_show_banners", True)),
        "guard_mode": (
            str(data.get("guard_mode"))
            if str(data.get("guard_mode")) in {"off", "untrusted", "all"}
            else "untrusted"
        ),
        "guard_overrides": (
            data.get("guard_overrides")
            if isinstance(data.get("guard_overrides"), dict)
            else {}
        ),
        "guard_events": (
            data.get("guard_events")
            if isinstance(data.get("guard_events"), list)
            else []
        ),
        "advisories": (
            data.get("advisories")
            if isinstance(data.get("advisories"), list)
            else []
        ),
        "dismissed_advisories": (
            data.get("dismissed_advisories")
            if isinstance(data.get("dismissed_advisories"), list)
            else []
        ),
        "webapp_port": max(0, min(65535, int(data.get("webapp_port") or 0))),
        "webapp_public_url": str(data.get("webapp_public_url") or "").strip(),
    }


def _save_state(state: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _append_history(state: dict, event: str, target: str, detail: str = "") -> None:
    history = state.setdefault("history", [])
    if not isinstance(history, list):
        history = []
        state["history"] = history
    history.append(
        {
            "ts": _format_iso_utc(),
            "event": event,
            "target": target,
            "detail": detail[:200],
        }
    )
    if len(history) > MAX_HISTORY_EVENTS:
        del history[:-MAX_HISTORY_EVENTS]


def _find_state_module(state: dict, query: str) -> tuple[str, dict] | tuple[None, None]:
    needle = query.strip().lower()
    if not needle:
        return None, None
    modules = state.get("modules", {})
    for key, rec in modules.items():
        if not isinstance(rec, dict):
            continue
        if (
            key.lower() == needle
            or str(rec.get("class") or "").lower() == needle
            or str(rec.get("name") or "").lower() == needle
        ):
            return key, rec
    return None, None


def _suggest_module_names(state: dict, query: str) -> list[str]:
    names = sorted(
        {
            str(rec.get("class") or k)
            for k, rec in state.get("modules", {}).items()
            if isinstance(rec, dict)
        }
    )
    if not names:
        return []
    return difflib.get_close_matches(query.strip(), names, n=3, cutoff=0.45)


def _not_found_with_hint(state: dict, query: str) -> str:
    msg = f"❌ <b>Модуль <code>{utils.escape_html(query)}</code> не найден.</b>"
    hints = _suggest_module_names(state, query)
    if hints:
        h_html = ", ".join(f"<code>{utils.escape_html(h)}</code>" for h in hints)
        msg += f"\n<i>Возможно, ты имел в виду:</i> {h_html}"
    return msg


def _record_installed_module(
    manifest: dict,
    package: str,
    digest: str,
    sig_result: dict,
    source_url: str | None = None,
    event_name: str = "install",
) -> None:
    state = _load_state()
    cls_name = manifest["class"]
    old_rec = state["modules"].get(cls_name)
    effective_url = source_url or manifest.get("update_url")
    if not effective_url and isinstance(old_rec, dict):
        effective_url = old_rec.get("update_url")
    pinned = bool(old_rec.get("pinned")) if isinstance(old_rec, dict) else False

    new_rec = {
        "class": cls_name,
        "name": manifest["name"],
        "package": package,
        "sha256": digest,
        "entry": manifest["entry"],
        "version_repr": manifest.get("version_repr"),
        "metadata": list(manifest.get("metadata") or []),
        "update_url": effective_url,
        "protected": manifest.get("protected"),
        "brand": manifest.get("brand"),
        "webapp": manifest.get("webapp"),
        "killed": False,
        "pinned": pinned,
        "installed_hashes": manifest.get("_installed_hashes"),
        "permissions": sig_result.get("permissions", []),
        "signature_status": sig_result.get("status", "unsigned"),
        "signature_owner": sig_result.get("owner"),
        "signature_key_id": sig_result.get("key_id"),
        "signature_pubkey": sig_result.get("public_key"),
        "signature_signed_at": sig_result.get("signed_at"),
        "signature_expires_at": sig_result.get("expires_at"),
        "signature_revoke_url": sig_result.get("revoke_url"),
        "installed_at": int(time.time()),
        "previous": None,
    }

    if isinstance(old_rec, dict) and old_rec.get("package"):
        if old_rec.get("package") != package:
            prev_copy = {k: v for k, v in old_rec.items() if k != "previous"}
            new_rec["previous"] = prev_copy
            if event_name == "install":
                event_name = "update"
        else:
            new_rec["previous"] = old_rec.get("previous")

    state["modules"][cls_name] = new_rec
    state.get("notify_seen_hashes", {})[cls_name] = digest
    ver = manifest.get("version_repr") or ""
    _append_history(state, event_name, cls_name, f"{ver} ({digest[:8]})".strip())
    _save_state(state)


def _protected_rollback_packages(active_refs: set[str]) -> set[str]:
    state = _load_state()
    protected: set[str] = set()
    for rec in state.get("modules", {}).values():
        if not isinstance(rec, dict):
            continue
        cur_pkg = rec.get("package")
        prev = rec.get("previous")
        if (
            isinstance(cur_pkg, str)
            and cur_pkg in active_refs
            and isinstance(prev, dict)
            and isinstance(prev.get("package"), str)
        ):
            protected.add(prev["package"])
    return protected


# --- Манифест, проверка подписи, срок жизни и отзыв ключей ------------------
def _parse_manifest(raw: bytes) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            _check_limits(len(raw), archive)
            names = archive.namelist()
            if NATIVE_MANIFEST_NAME not in names:
                raise ValueError("в архиве нет " + NATIVE_MANIFEST_NAME)
            with archive.open(NATIVE_MANIFEST_NAME) as handle:
                manifest_raw = handle.read(MAX_MANIFEST_BYTES + 1)
            if len(manifest_raw) > MAX_MANIFEST_BYTES:
                raise ArchiveRejected(
                    f"манифест больше {MAX_MANIFEST_BYTES // 1024} КБ"
                )
            manifest = json.loads(manifest_raw.decode("utf-8"))
    except (
        zipfile.BadZipFile,
        OSError,
        KeyError,
        RuntimeError,
        NotImplementedError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError(f"не читается манифест: {exc}") from exc

    if not isinstance(manifest, dict):
        raise ValueError("манифест не является JSON-объектом")
    if manifest.get("format") != NATIVE_FORMAT:
        raise ValueError("неизвестный формат архива")

    fmt_ver = manifest.get("format_version")
    if (
        isinstance(fmt_ver, int)
        and not isinstance(fmt_ver, bool)
        and fmt_ver > NATIVE_FORMAT_VERSION
    ):
        raise ValueError(
            f"архив собран новой версией PypyBuilder "
            f"(format_version={fmt_ver}, поддерживается {NATIVE_FORMAT_VERSION}) "
            "— обнови PypyLoader"
        )
    if fmt_ver != NATIVE_FORMAT_VERSION:
        raise ValueError("неподдерживаемая версия формата")

    entry = manifest.get("entry")
    if (
        not isinstance(entry, str)
        or entry == "__init__.py"
        or "/" in entry
        or "\\" in entry
        or not entry.endswith(".py")
        or not entry[:-3].isidentifier()
        or keyword.iskeyword(entry[:-3])
    ):
        raise ValueError("неверное имя входного файла в манифесте")
    prot_raw = manifest.get("protected")
    prot_meta: dict | None = None
    if prot_raw is not None:
        if not isinstance(prot_raw, dict):
            raise ValueError("некорректный блок protected в манифесте")
        if prot_raw.get("version") != PROTECTED_VERSION:
            raise ValueError(
                f"неподдерживаемая версия защиты (protected.version={prot_raw.get('version')}) — обнови PypyLoader"
            )
        p_name = prot_raw.get("payload")
        if not isinstance(p_name, str) or p_name != PROTECTED_PAYLOAD_NAME:
            raise ValueError("неверное имя защищённого контейнера в манифесте")
        if p_name not in names:
            raise ValueError(f"в защищённом архиве нет контейнера {p_name}")
        lock_mode = prot_raw.get("lock_mode")
        if lock_mode not in {"open", "tg_id"}:
            raise ValueError("неверный lock_mode в protected")
        if lock_mode == "open" and not isinstance(prot_raw.get("key_blob"), str):
            raise ValueError("отсутствует key_blob в protected")
        if lock_mode == "tg_id" and not isinstance(prot_raw.get("locked_keys"), list):
            raise ValueError("отсутствует locked_keys в protected")
        prot_meta = prot_raw
    else:
        if entry not in names:
            raise ValueError(f"в архиве нет входного файла {entry}")

    class_name = manifest.get("class")
    if (
        not isinstance(class_name, str)
        or not class_name.isidentifier()
        or keyword.iskeyword(class_name)
    ):
        raise ValueError("неверное имя класса в манифесте")

    name = manifest.get("name")
    if not isinstance(name, str) or not name.strip():
        name = class_name

    builder_raw = manifest.get("builder")
    builder_info = None
    if isinstance(builder_raw, dict):
        b_name = builder_raw.get("name")
        b_ver = builder_raw.get("version")
        if isinstance(b_name, str) and isinstance(b_ver, str):
            builder_info = f"{b_name} {b_ver}"

    safe_meta = _safe_metadata(manifest.get("metadata"))
    update_url = _extract_update_url(manifest, safe_meta)
    signature = manifest.get("signature")

    return {
        "entry": entry,
        "class": class_name,
        "name": name.strip(),
        "metadata": safe_meta,
        "version_repr": _safe_version_repr(manifest.get("version_repr")),
        "builder": builder_info,
        "update_url": update_url,
        "signature": signature if isinstance(signature, dict) else None,
        "protected": prot_meta,
        "brand": manifest.get("brand") if isinstance(manifest.get("brand"), dict) else None,
        "webapp": manifest.get("webapp") if isinstance(manifest.get("webapp"), dict) else None,
        "_raw": manifest,
    }




def _check_protected_tg_id(prot_meta: dict | None, tg_id: int | None) -> None:
    """Проверяет, разрешён ли текущий Telegram ID для установки --lock-ids архива."""
    if not isinstance(prot_meta, dict) or prot_meta.get("lock_mode") != "tg_id":
        return
    if tg_id is None:
        raise ArchiveRejected(
            "модуль привязан к конкретным Telegram ID (--lock-ids), но ID аккаунта не определён"
        )
    try:
        salt = base64.b64decode(str(prot_meta.get("salt") or ""), validate=True)
    except Exception as exc:
        raise ArchiveRejected(f"повреждён salt в protected: {exc}") from exc
    id_hash = hashlib.sha256(salt + str(int(tg_id)).encode("ascii")).hexdigest()[:16]
    for item in prot_meta.get("locked_keys") or []:
        if not isinstance(item, dict) or item.get("id_hash") != id_hash:
            continue
        try:
            wrapped = base64.b64decode(str(item.get("wrapped") or ""), validate=True)
            wrap_key = hashlib.pbkdf2_hmac(
                "sha256", f"pypy-tgid:{int(tg_id)}".encode("ascii"), salt, 20000, dklen=32
            )
            if len(wrapped) != 32:
                continue
            cand = bytes(a ^ b for a, b in zip(wrapped, wrap_key))
            expected_mac = hmac.new(wrap_key, cand, hashlib.sha256).hexdigest()[:16]
            if hmac.compare_digest(expected_mac, str(item.get("mac") or "")):
                return
        except Exception:
            continue
    raise ArchiveRejected(
        f"модуль привязан к другим Telegram ID (ваш ID {int(tg_id)} не в списке доступа)"
    )


def _parse_wm_payload_loader(blob: bytes, trusted_keys: dict) -> dict | None:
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
    _p, author, mod_name, date_str, kid, sig_or_hash = parts
    msg = f"{WM_SIG_DOMAIN}|{author}|{mod_name}|{date_str}|{kid}".encode("utf-8")
    verified: bool | None = None
    trusted_owner: str | None = None
    if kid:
        t_rec = trusted_keys.get(kid) if isinstance(trusted_keys, dict) else None
        if isinstance(t_rec, dict) and isinstance(t_rec.get("public_key"), str):
            try:
                pub_bytes, _cp, _k = _decode_ed25519_pubkey(t_rec["public_key"])
                sig_bytes = base64.b64decode(sig_or_hash, validate=True)
                verified = _ed25519_verify(pub_bytes, msg, sig_bytes)
                if verified:
                    trusted_owner = str(t_rec.get("owner") or author)
            except Exception:
                verified = False
    else:
        verified = hashlib.sha256(msg).hexdigest()[:16] == sig_or_hash
    return {
        "author": author,
        "trusted_owner": trusted_owner,
        "module": mod_name,
        "date": date_str,
        "key_id": kid or None,
        "signed": bool(kid),
        "verified": verified,
    }


_ZW_TO_BITS = {ch: idx for idx, ch in enumerate(ZW_ALPHABET)}
_ZW_FRAME_RE = re.compile(
    re.escape(ZW_START) + r"([\u200b\u200c\u200d\u2060]+)" + re.escape(ZW_END)
)


def _scan_zw_watermarks(text: str, trusted_keys: dict) -> list[dict]:
    hits: list[dict] = []
    seen: set[tuple] = set()
    for m in _ZW_FRAME_RE.finditer(text):
        body = m.group(1)
        if len(body) % 4 != 0:
            continue
        buf = bytearray()
        for i in range(0, len(body), 4):
            buf.append(
                (_ZW_TO_BITS[body[i]] << 6)
                | (_ZW_TO_BITS[body[i + 1]] << 4)
                | (_ZW_TO_BITS[body[i + 2]] << 2)
                | _ZW_TO_BITS[body[i + 3]]
            )
        parsed = _parse_wm_payload_loader(bytes(buf), trusted_keys)
        if parsed:
            k = (parsed["author"], parsed["module"], parsed["date"], parsed["key_id"])
            if k not in seen:
                seen.add(k)
                hits.append(parsed)
    return hits


def _scan_png_lsb_watermark(png_bytes: bytes, trusted_keys: dict) -> dict | None:
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            work = img.convert("RGB")
            header_bits = (len(WM_PNG_MAGIC) + 2) * 8
            raw_bits: list[int] = []
            needed_bits: int | None = None
            for r, g, b in work.getdata():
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
            return _parse_wm_payload_loader(bytes(payload), trusted_keys)
    except Exception:
        return None


def _lookup_revoked(
    state: dict, key_id: str, canonical_pub: str | None = None
) -> dict | None:
    revoked_map = state.get("revoked_keys", {})
    if not isinstance(revoked_map, dict):
        return None
    entry = revoked_map.get(key_id)
    if isinstance(entry, dict):
        return entry
    if canonical_pub:
        for item in revoked_map.values():
            if isinstance(item, dict) and item.get("public_key") == canonical_pub:
                return item
    return None


def _verify_revocation_list(
    raw: bytes,
    state: dict | None = None,
    *,
    expected_pubkey_b64: str | None = None,
) -> dict:
    if len(raw) > MAX_REVOCATION_BYTES:
        raise ArchiveRejected(
            f"список отзыва больше {MAX_REVOCATION_BYTES // 1024} КБ"
        )
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"не читается JSON списка отзыва: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("список отзыва не является JSON-объектом")
    if doc.get("format") != REVOKE_FORMAT or doc.get("version") != REVOKE_FORMAT_VERSION:
        raise ValueError("неизвестный формат или версия списка отзыва")

    issuer_pub_b64 = doc.get("issuer_public_key")
    issuer_kid_claimed = doc.get("issuer_key_id")
    issuer_owner = str(doc.get("issuer_owner") or "").strip() or "unknown"
    updated_at = doc.get("updated_at")
    revoked_list = doc.get("revoked")
    sig_obj = doc.get("signature")
    if not isinstance(issuer_pub_b64, str) or not isinstance(sig_obj, dict):
        raise ValueError("в списке отзыва нет ключа или подписи издателя")
    if sig_obj.get("alg") != "ed25519" or not isinstance(sig_obj.get("sig"), str):
        raise ValueError("неподдерживаемый алгоритм подписи списка отзыва")
    if not isinstance(updated_at, str):
        raise ValueError("в списке отзыва отсутствует поле updated_at")
    updated_dt = _parse_iso_utc(updated_at)
    if not isinstance(revoked_list, list):
        raise ValueError("поле revoked должно быть списком")

    pub_bytes, canonical_pub, issuer_kid = _decode_ed25519_pubkey(issuer_pub_b64)
    if (
        isinstance(issuer_kid_claimed, str)
        and issuer_kid_claimed
        and issuer_kid_claimed != issuer_kid
    ):
        raise ValueError("issuer_key_id не совпадает с issuer_public_key")
    if expected_pubkey_b64:
        _, exp_pub, exp_kid = _decode_ed25519_pubkey(expected_pubkey_b64)
        if canonical_pub != exp_pub:
            raise ArchiveRejected(
                f"список отзыва подписан ключом {issuer_kid}, а ожидался {exp_kid}"
            )
    try:
        sig_bytes = base64.b64decode(sig_obj["sig"].strip(), validate=True)
    except Exception as exc:
        raise ValueError(f"повреждена подпись списка отзыва: {exc}") from exc
    if len(sig_bytes) != 64:
        raise ValueError("неверная длина подписи Ed25519 в списке отзыва")

    normalized_entries: list[dict] = []
    for item in revoked_list:
        if not isinstance(item, dict):
            raise ValueError("запись в revoked должна быть объектом")
        kid = item.get("key_id")
        r_pub = item.get("public_key")
        revoked_at = item.get("revoked_at")
        if not isinstance(kid, str) or not re.fullmatch(r"[0-9a-f]{16}", kid.lower()):
            raise ValueError(f"некорректный key_id в списке отзыва: {kid!r}")
        kid = kid.lower()
        canonical_r_pub = None
        if r_pub is not None:
            if not isinstance(r_pub, str):
                raise ValueError("public_key в записи отзыва должен быть строкой")
            _, canonical_r_pub, derived_kid = _decode_ed25519_pubkey(r_pub)
            if derived_kid != kid:
                raise ValueError(f"public_key не совпадает с key_id {kid}")
        if not isinstance(revoked_at, str):
            raise ValueError(f"нет revoked_at для ключа {kid}")
        _parse_iso_utc(revoked_at)
        normalized_entries.append(
            {
                "key_id": kid,
                "public_key": canonical_r_pub,
                "revoked_at": revoked_at.strip(),
                "reason": str(item.get("reason") or "").strip(),
            }
        )

    if not _ed25519_verify(pub_bytes, _canonical_revocation_payload(doc), sig_bytes):
        raise ArchiveRejected("подпись списка отзыва НЕДЕЙСТВИТЕЛЬНА")

    st = _load_state() if state is None else state
    trusted_entry = st.get("trusted_keys", {}).get(issuer_kid)
    issuer_trusted = (
        isinstance(trusted_entry, dict)
        and trusted_entry.get("public_key") == canonical_pub
    )
    return {
        "issuer_key_id": issuer_kid,
        "issuer_public_key": canonical_pub,
        "issuer_owner": issuer_owner,
        "issuer_trusted": issuer_trusted,
        "updated_at": updated_at.strip(),
        "updated_ts": updated_dt.timestamp(),
        "entries": normalized_entries,
    }


def _apply_revocation_list(state: dict, verified: dict, source_url: str) -> tuple[int, int]:
    sources = state.setdefault("revocation_sources", {})
    src_rec = sources.get(source_url) or {}
    pinned_pub = src_rec.get("issuer_pubkey")
    issuer_kid = verified["issuer_key_id"]
    issuer_authorized = bool(verified["issuer_trusted"]) or (
        isinstance(pinned_pub, str) and pinned_pub == verified["issuer_public_key"]
    )
    prev_updated = src_rec.get("last_updated_at")
    if isinstance(prev_updated, str) and prev_updated:
        prev_ts = None
        try:
            prev_ts = _parse_iso_utc(prev_updated).timestamp()
        except ValueError:
            prev_ts = None
        if prev_ts is not None and verified["updated_ts"] < prev_ts:
            raise ArchiveRejected(
                f"откат списка отзыва отклонён ({verified['updated_at']} < {prev_updated})"
            )

    revoked_map = state.setdefault("revoked_keys", {})
    trusted_map = state.setdefault("trusted_keys", {})
    applied = 0
    skipped = 0
    for entry in verified["entries"]:
        kid = entry["key_id"]
        is_self = kid == issuer_kid
        if not (is_self or issuer_authorized):
            skipped += 1
            continue
        owner_hint = None
        if kid in trusted_map and isinstance(trusted_map[kid], dict):
            owner_hint = trusted_map[kid].get("owner")
        elif is_self:
            owner_hint = verified["issuer_owner"]
        revoked_map[kid] = {
            "key_id": kid,
            "public_key": entry["public_key"]
            or (verified["issuer_public_key"] if is_self else None),
            "owner": owner_hint,
            "revoked_at": entry["revoked_at"],
            "reason": entry["reason"],
            "source": source_url,
            "issuer_key_id": issuer_kid,
        }
        trusted_map.pop(kid, None)
        applied += 1

    src_rec.update(
        {
            "url": source_url,
            "last_sync": int(time.time()),
            "last_updated_at": verified["updated_at"],
            "last_issuer_key_id": issuer_kid,
            "last_error": None,
        }
    )
    sources[source_url] = src_rec
    return applied, skipped


def _sync_revocation_sources_sync(
    state: dict,
    *,
    force: bool = False,
    timeout: float = REVOCATION_SYNC_TIMEOUT,
) -> dict:
    sources = state.get("revocation_sources", {})
    now = time.time()
    report = {"checked": 0, "applied": 0, "skipped": 0, "errors": [], "changed": False}
    if not isinstance(sources, dict) or not sources:
        return report

    for url, src_rec in list(sources.items()):
        if not isinstance(src_rec, dict):
            continue
        last_sync = src_rec.get("last_sync") or 0
        if not force and (now - last_sync) < REVOCATION_SYNC_TTL:
            continue
        report["checked"] += 1
        try:
            resolved = _resolve_smart_url_sync(url)
            raw = _download_url_sync(
                resolved, timeout=timeout, max_bytes=MAX_REVOCATION_BYTES
            )
            verified = _verify_revocation_list(
                raw, state=state, expected_pubkey_b64=src_rec.get("issuer_pubkey")
            )
            applied, skipped = _apply_revocation_list(state, verified, url)
            report["applied"] += applied
            report["skipped"] += skipped
            report["changed"] = True
        except Exception as exc:
            src_rec["last_error"] = str(exc)
            src_rec["last_sync"] = int(now)
            sources[url] = src_rec
            report["errors"].append(f"{url}: {exc}")
            report["changed"] = True
    return report


def _verify_archive_signature(
    raw: bytes,
    manifest: dict,
    state: dict | None = None,
    *,
    now: float | None = None,
) -> dict:
    sig_obj = manifest.get("signature")
    if sig_obj is None:
        return {"status": "unsigned", "reason": "архив не подписан"}
    if not isinstance(sig_obj, dict) or sig_obj.get("alg") != "ed25519":
        return {"status": "invalid", "reason": "неизвестный алгоритм подписи"}

    pub_b64 = sig_obj.get("public_key")
    sig_b64 = sig_obj.get("sig")
    claimed_owner = str(sig_obj.get("owner") or "").strip() or "unknown"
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
    if signed_at is not None:
        if not isinstance(signed_at, str):
            return {"status": "invalid", "reason": "некорректный тип signed_at"}
        try:
            signed_dt = _parse_iso_utc(signed_at)
        except ValueError as exc:
            return {"status": "invalid", "reason": f"некорректный signed_at: {exc}"}
    if expires_at is not None:
        if not isinstance(expires_at, str):
            return {"status": "invalid", "reason": "некорректный тип expires_at"}
        try:
            expires_dt = _parse_iso_utc(expires_at)
        except ValueError as exc:
            return {"status": "invalid", "reason": f"некорректный expires_at: {exc}"}
    if signed_dt is not None and expires_dt is not None and expires_dt <= signed_dt:
        return {"status": "invalid", "reason": "expires_at должен быть позже signed_at"}
    if revoke_url is not None:
        if not isinstance(revoke_url, str):
            return {"status": "invalid", "reason": "некорректный тип revoke_url"}
        try:
            _validate_http_url(revoke_url)
        except ValueError as exc:
            return {"status": "invalid", "reason": f"некорректный revoke_url: {exc}"}

    file_hashes: dict[str, str] = {}
    total_read = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            fname = info.filename
            if fname in file_hashes:
                return {"status": "invalid", "reason": f"дубликат файла {fname!r} в zip"}
            budget = min(MAX_FILE_UNPACKED, MAX_TOTAL_UNPACKED - total_read)
            with archive.open(info, "r") as source:
                fhash, nbytes = _hash_stream_limited(source, budget, fname)
            total_read += nbytes
            file_hashes[fname] = fhash

    canonical_msg = _canonical_signing_payload(
        manifest["_raw"],
        file_hashes,
        use_v2=has_v2_fields,
        signed_at=signed_at,
        expires_at=expires_at,
        revoke_url=revoke_url,
    )
    if not _ed25519_verify(pub_bytes, canonical_msg, sig_bytes):
        return {
            "status": "invalid",
            "key_id": key_id,
            "public_key": canonical_pub,
            "owner": claimed_owner,
            "signed_at": signed_at,
            "expires_at": expires_at,
            "revoke_url": revoke_url,
            "reason": "подпись не совпадает с содержимым архива (файл или метаданные изменены!)",
        }

    st = _load_state() if state is None else state
    now_ts = time.time() if now is None else float(now)
    common = {
        "key_id": key_id,
        "public_key": canonical_pub,
        "owner": claimed_owner,
        "signed_at": signed_at,
        "expires_at": expires_at,
        "revoke_url": revoke_url,
    }
    if signed_dt is not None and signed_dt.timestamp() > now_ts + FUTURE_SKEW_TOLERANCE:
        common["future_signed_at"] = True
    if expires_dt is not None:
        common["expires_in_seconds"] = expires_dt.timestamp() - now_ts

    # 1. Отзыв ключа (приоритет выше срока)
    revoked_entry = _lookup_revoked(st, key_id, canonical_pub)
    if revoked_entry is not None:
        return {
            **common,
            "status": "revoked",
            "revoked_at": revoked_entry.get("revoked_at"),
            "revoked_source": revoked_entry.get("source"),
            "reason": str(revoked_entry.get("reason") or "без указания причины"),
        }

    # 2. Срок жизни подписи
    if expires_dt is not None and now_ts > expires_dt.timestamp():
        return {
            **common,
            "status": "expired",
            "reason": f"срок действия подписи истёк {expires_at}",
        }

    # 3. Доверие
    trusted_entry = st.get("trusted_keys", {}).get(key_id)
    if (
        isinstance(trusted_entry, dict)
        and trusted_entry.get("public_key") == canonical_pub
    ):
        return {
            **common,
            "status": "trusted",
            "owner": str(trusted_entry.get("owner") or claimed_owner),
            "claimed_owner": claimed_owner,
        }

    return {**common, "status": "valid_untrusted"}


def _enforce_signature_policy(sig_result: dict, state: dict) -> None:
    status = sig_result.get("status")
    if status == "invalid":
        raise ArchiveRejected(
            f"подпись недействительна: {sig_result.get('reason', 'архив изменён')}"
        )
    if status == "revoked":
        raise ArchiveRejected(
            f"ключ {sig_result.get('key_id')} ({sig_result.get('owner')}) ОТОЗВАН: "
            f"{sig_result.get('reason', 'компрометация ключа')}"
        )
    if status == "expired":
        raise ArchiveRejected(
            f"срок действия подписи истёк ({sig_result.get('expires_at')}) — "
            "попроси разработчика переподписать архив"
        )
    if state.get("strict_signatures") and status != "trusted":
        if status == "unsigned":
            raise ArchiveRejected(
                "включён строгий режим (.pypytrust strict on): неподписанные архивы запрещены"
            )
        raise ArchiveRejected(
            f"включён строгий режим (.pypytrust strict on): ключ "
            f"{sig_result.get('key_id')} ({sig_result.get('owner')}) не в доверенных"
        )


# --- AST-инспекция ----------------------------------------------------------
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
                if body_item.name.endswith("cmd") and len(body_item.name) > 3:
                    cmd_name = body_item.name[:-3].lower()
                elif any(_is_command_decorator(d) for d in body_item.decorator_list):
                    cmd_name = body_item.name.lower()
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
                elif "sessions" in alias.name and root_mod in {"telethon", "herokutl"}:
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


# BEGIN PYPY ENGINE
import threading

COMPONENT_INDEX = "_pypy_components.json"
COMPONENT_ABI = 1
COMPONENT_CAPS = {"storage", "buttons", "assets", "secrets", "settings", "background", "components"}
COMPONENT_TYPES = {"i32", "i64", "f32", "f64"}
COMPONENT_BUFFERS = {"bytes", "text", "json"}
_COMPONENT_SLOTS = threading.BoundedSemaphore(4)


def component_name(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", name)
            or keyword.iskeyword(name) or name in {"constructor", "prototype"}):
        raise ValueError(f"Недопустимое имя компонента, функции или команды {name!r}")
    return name


def component_signature(spec):
    if not isinstance(spec, str) or spec.count("->") != 1:
        raise ValueError("Ожидается сигнатура вида i32,i32->i32 или text->text")
    left, result = spec.replace(" ", "").split("->")
    args = left.split(",") if left else []
    if (len(args) > 16 or result not in COMPONENT_TYPES | COMPONENT_BUFFERS or
            not (set(args) <= COMPONENT_TYPES or (len(args) == 1 and left in COMPONENT_BUFFERS))):
        raise ValueError(f"Неподдерживаемая сигнатура {spec}")
    return args, result


def component_platform():
    import platform
    cpu = platform.machine().lower()
    cpu = {"arm64": "aarch64", "amd64": "x86_64"}.get(cpu, cpu)
    system = "android" if hasattr(sys, "getandroidapilevel") or sys.platform == "android" else sys.platform
    return f"{system}-{cpu}"


def component_limits(memory, timeout):
    if type(memory) is not int or not 2 <= memory <= 128:
        raise ValueError("memory_mb от 2 до 128")
    if type(timeout) is not int or not 100 <= timeout <= 10000:
        raise ValueError("timeout_ms от 100 до 10000")


def component_entry(name, commands):
    """The guest entry is fully determined by validated identifiers."""
    component_name(name)
    if name in {"loader", "sdk", "runtime"}:
        raise ValueError("Имя класса зарезервировано")
    body = (
        "from .. import loader\nfrom . import sdk\nfrom . import _pypy_runtime as runtime\n\n"
        f"@loader.tds\nclass {name}(loader.Module):\n"
        f"    strings = {{'name': {name!r}}}\n\n"
        "    def __init__(self):\n        runtime.configure(self, sdk)\n\n"
        "    async def client_ready(self, client=None, db=None):\n        runtime.start(self, sdk)\n\n"
        "    async def on_unload(self):\n        await sdk.scheduler.close()\n"
    )
    if not isinstance(commands, dict) or not 1 <= len(commands) <= 64:
        raise ValueError("Нужно от 1 до 64 команд")
    for cmd in sorted(commands):
        component_name(cmd)
        if cmd.lower() != cmd or cmd in {"client_ready", "on_unload", "config", "strings", "get", "set"}:
            raise ValueError(f"Занятое имя команды или неверный регистр {cmd}")
        body += (f"\n    @loader.command()\n    async def {cmd}(self, message):\n"
                 f"        return await runtime.dispatch(self, sdk, message, {cmd!r})\n")
    return body


def _wasm_abi(data, exports, memory):
    """Validate function types and memory ceilings. V8 also validates the complete module."""
    if len(data) > 8 * 1024 * 1024 or not data.startswith(b"\0asm\1\0\0\0"):
        raise ValueError("Нужен wasm v1 до 8 МиБ")
    pos, end = 8, len(data)
    types, funcs, public = [], [], {}
    memories = tables = 0

    def take(n):
        nonlocal pos
        if n < 0 or pos + n > end:
            raise ValueError("Повреждённая секция wasm")
        pos += n
        return data[pos - n:pos]

    def u32():
        value = 0
        for shift in range(0, 35, 7):
            b = take(1)[0]
            value |= (b & 127) << shift
            if b < 128 and value < 2**32:
                return value
        raise ValueError("Повреждённое число wasm")

    def count():
        n = u32()
        if n > 65536:
            raise ValueError("Слишком большая секция wasm")
        return range(n)

    def label():
        return take(u32()).decode("utf-8")

    def vec():
        return tuple(take(len(count())))

    while pos < len(data):
        end = len(data)
        section, size = take(1)[0], u32()
        if size > end - pos:
            raise ValueError("Неверная длина секции wasm")
        end = pos + size
        if section == 1:
            for _ in count():
                if take(1) != b"\x60":
                    raise ValueError("ABI 1 поддерживает обычные функции wasm")
                types.append((vec(), vec()))
        elif section == 2:
            for _ in count():
                if (label(), label(), take(1)) != ("env", "abort", b"\0"):
                    raise ValueError("Импорт wasm запрещён. Поддерживается только env.abort")
                funcs.append(u32())
        elif section == 3:
            funcs.extend(u32() for _ in count())
        elif section in (4, 5):
            for _ in count():
                is_mem = section == 5
                if is_mem:
                    memories += 1
                else:
                    tables += 1
                    take(1)
                flags = u32()
                if flags not in (0, 1) or memories > 1 or tables > 1:
                    raise ValueError("Несовместимая память или таблица wasm")
                limit = memory * 16 if is_mem else 65536
                initial = u32()
                if initial > limit or (flags and u32() < initial):
                    raise ValueError("Начальная память или таблица превышает лимит")
        elif section == 7:
            for _ in count():
                name = label()
                public[name] = (take(1)[0], u32())
        else:
            pos = end
        if pos != end:
            raise ValueError("Лишние данные в секции wasm")
    codes = {"i32": 127, "i64": 126, "f32": 125, "f64": 124}
    expected = {}
    for symbol, spec in exports.items():
        args, result = component_signature(spec)
        if result in COMPONENT_BUFFERS or set(args) & COMPONENT_BUFFERS:
            if public.get("memory") != (2, 0):
                raise ValueError("Для буфера нужен export memory")
            expected.update({"pypy_buffer": ((), (127,)), "pypy_capacity": ((), (127,))})
        expected[symbol] = tuple(codes.get(arg, 127) for arg in args), (codes.get(result, 127),)
    for symbol, signature in expected.items():
        kind, idx = public.get(component_name(symbol), (-1, 0))
        if (kind != 0 or idx >= len(funcs) or funcs[idx] >= len(types)
                or types[funcs[idx]] != signature):
            raise ValueError(f"Нет экспорта wasm с требуемой сигнатурой: {symbol}")


_WASM_WORKER = r"""
'use strict';
const p = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const mod = new WebAssembly.Module(Buffer.from(p.code,'base64'));
if (WebAssembly.Module.imports(mod).some(x =>
       x.module !== 'env' || x.name !== 'abort' || x.kind !== 'function')) throw Error('import');
if (p.check) process.exit(0);
const e = new WebAssembly.Instance(mod, {env:{abort(){throw Error('abort')}}}).exports;
function view(n) {
  const offset = e.pypy_buffer() >>> 0, cap = e.pypy_capacity() >>> 0;
  if (n < 0 || n > cap || n > 4194304 || offset+n > e.memory.buffer.byteLength)
    throw Error('buffer');
  return new Uint8Array(e.memory.buffer, offset, n);
}
const args = p.args.map((v,i)=>p.types[i] === 'i64' ? BigInt(v) : v);
if (p.input !== null) {
  const buf = Buffer.from(p.input,'base64');
  view(buf.length).set(buf);
  args.push(buf.length);
}
const result = e[p.symbol](...args);
let out = p.buffer ? Buffer.from(view(result)).toString('base64') : String(result);
process.stdout.write(JSON.stringify(out));
"""


def wasm_worker(data, exports, request, memory, timeout):
    component_limits(memory, timeout)
    _wasm_abi(data, exports, memory)
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Для WASM нужен Node.js 20+ в PATH")
    payload = dict(request)
    payload["code"] = base64.b64encode(data).decode("ascii")
    payload["check"] = not request
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "SYSTEMROOT", "LD_LIBRARY_PATH") if k in os.environ}
    cmd = [node, f"--wasm-max-mem-pages={memory * 16}", "--wasm-max-table-size=65536",
           "--max-old-space-size=96", "-e", _WASM_WORKER]
    if not _COMPONENT_SLOTS.acquire(blocking=False):
        raise RuntimeError("Все четыре слота WASM заняты")
    try:
        try:
            proc = subprocess.run(cmd, input=json.dumps(payload, allow_nan=False).encode(), env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout / 1000)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("Превышен лимит времени WASM") from exc
        if proc.returncode:
            raise RuntimeError("WASM: ошибка проверки, выполнения или размера буфера")
        return json.loads(proc.stdout) if request else None
    finally:
        _COMPONENT_SLOTS.release()

_GUEST_HASHES = {'sdk.py': '8d5910eeffd16c90ef32e64861ec8a847edf020d867677df08f2c6bae0a10941', '_pypy_runtime.py': '34b98dfffefd1774bb241a732d0c36f5dd4fc7f8479148135d370e3b43a73f6a', '_pypy_assets.py': '02feae6d36f8f6ffbbe44cd82c58cac3bc0a6a44443206f809d2c25275172dd1'}
loader._pypy_wasm_v1 = wasm_worker
# END PYPY ENGINE


def _check_components(z, manifest):
    if COMPONENT_INDEX not in z.namelist():
        return None
    if z.getinfo(COMPONENT_INDEX).file_size > 131072:
        raise ArchiveRejected("Слишком большой индекс компонентов")
    try:
        index = json.loads(z.read(COMPONENT_INDEX))
        if index["abi"] != COMPONENT_ABI or index["mode"] not in ("standalone", "hybrid"):
            raise ValueError("Ожидается Pypy ABI 1")
        memory, timeout = index["limits"]["memory_mb"], index["limits"]["timeout_ms"]
        component_limits(memory, timeout)
        caps = index["permissions"]
        if not isinstance(caps, list) or not set(caps) <= COMPONENT_CAPS:
            raise ValueError("Неизвестные разрешения")
        if not 1 <= len(index["components"]) <= 32:
            raise ValueError("Нужно от 1 до 32 компонентов")
        paths = set()
        for name, spec in index["components"].items():
            component_name(name)
            exports = spec["exports"]
            if not 1 <= len(exports) <= 64 or not spec["hashes"]:
                raise ValueError("Нет экспортов или файлов")
            for fn, sig in exports.items():
                component_name(fn)
                component_signature(sig)
            for variant, digest in spec["hashes"].items():
                if variant not in {"wasm", "linux-aarch64", "linux-x86_64", "android-aarch64", "android-x86_64"}:
                    raise ValueError("Неверная платформа")
                path = f"_pypy_bin/{name}/{variant}." + ("wasm" if variant == "wasm" else "so")
                if z.getinfo(path).file_size > 8 * 1024 * 1024:
                    raise ValueError("Компонент больше 8 МиБ")
                data = z.read(path)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("Контрольная сумма компонента не совпала")
                if variant == "wasm":
                    _wasm_abi(data, exports, memory)
                paths.add(path)
        names = [item.filename for item in z.infolist()]
        if len(set(n.casefold() for n in names)) != len(names):
            raise ValueError("Повтор имени в архиве")
        if index["mode"] == "standalone":
            if (manifest["entry"] != "main.py" or manifest.get("protected") or manifest.get("webapp")
                    or any(not s.lower().startswith("# meta developer:") for s in manifest["metadata"])):
                raise ValueError("Несовместимая точка входа standalone")
            expected = component_entry(manifest["class"], index["commands"]).encode()
            if z.read("main.py") != expected or z.read("__init__.py") != b"":
                raise ValueError("Изменена обёртка standalone")
            for name, digest in _GUEST_HASHES.items():
                if hashlib.sha256(z.read(name)).hexdigest() != digest:
                    raise ValueError("Неверная версия SDK. Обнови PypyLoader или пересобери модуль")
            allowed = paths | set(_GUEST_HASHES) | {
                NATIVE_MANIFEST_NAME, COMPONENT_INDEX, "__init__.py", "main.py", "permissions.json"}
            for name in names:
                if name in allowed:
                    continue
                path = pathlib.PurePosixPath(name)
                if (not name.startswith("assets/") or str(path) != name or ".." in path.parts
                        or "\\" in name or path.suffix.lower() in {".py", ".so", ".pyc", ".pyd"}):
                    raise ValueError(f"Недопустимый файл standalone: {name}")
            for key in ("commands", "tasks", "secrets", "settings"):
                if not isinstance(index[key], dict) or len(index[key]) > 64:
                    raise ValueError(f"Проверь {key}")
            for task in index["tasks"].values():
                if ("background" not in caps or type(task["seconds"]) is not int
                        or not 1 <= task["seconds"] <= 86400):
                    raise ValueError("Неверное расписание")
            for key in ("secrets", "settings"):
                for name, value in index[key].items():
                    component_name(name)
                    if key not in caps or not isinstance(value, str) or len(value) > 200:
                        raise ValueError("Неверная настройка")
            for ref in [*index["commands"].values(), *(job["call"] for job in index["tasks"].values())]:
                name, _, fn = ref.partition(".")
                if fn not in index["components"][name]["exports"]:
                    raise ValueError("Неизвестная функция команды")
        manifest["_components"] = index
        return index
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError) as exc:
        raise ArchiveRejected(f"Ошибка проверки компонентов: {exc}") from exc


def _component_policy(manifest, sig):
    index = manifest.get("_components")
    if not index:
        return
    host = component_platform()
    enabled = (sig["status"] == "trusted" and os.environ.get("PYPY_NATIVE") == "1"
               and not _get_guard_and_metrics()[0].should_guard(manifest.get("class", ""), "trusted"))
    for name, spec in index["components"].items():
        if enabled and host in spec["hashes"]:
            continue
        if "wasm" not in spec["hashes"]:
            raise ArchiveRejected(f"{name}: нужен вариант {host}, доверенная подпись и PYPY_NATIVE=1")
        if not shutil.which("node"):
            raise ArchiveRejected("Для компонентов WASM нужен Node.js 20+ в PATH")


def _component_trust(pub, class_name):
    if not pub or _get_guard_and_metrics()[0].should_guard(class_name, "trusted"):
        return False
    state = _load_state()
    _, canonical, kid = _decode_ed25519_pubkey(pub)
    trusted = state.get("trusted_keys", {}).get(kid) or {}
    return trusted.get("public_key") == canonical and _lookup_revoked(state, kid, canonical) is None


loader._pypy_component_trust = _component_trust


def _component_flags(manifest, status):
    pub = manifest.get("_verified_pubkey") if status == "trusted" else None
    return (f"_pypy_pkg.PYPY_COMPONENT_KEY = {pub!r}\n"
            f"_pypy_pkg.PYPY_COMPONENT_CLASS = {manifest['class']!r}\n")


_PERMISSION_NAMES = {
    "wasm": "WASM (Node.js)", "native_code": "машинный код без изоляции",
    "hybrid": "пользовательский Python", "buttons": "кнопки", "assets": "ресурсы",
    "background": "фоновые задачи", "components": "вызовы компонентов", "settings": "настройки",
    "profiles": "профили Telegram", "messages": "чтение сообщений",
    "storage": "хранение данных", "network": "сеть", "media": "загрузка медиа",
    "secrets": "настройки API", "system": "системные операции",
    "opaque": "закрытый или непроверенный код",
}


def _permission_report(raw, manifest):
    declared, observed = set(), set()
    if manifest.get("protected"):
        observed.add("opaque")
    if manifest.get("webapp"):
        observed.add("network")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            _check_limits(len(raw), z)
            index = _check_components(z, manifest)
            if index:
                declared.update(index["permissions"])
                if index["mode"] == "hybrid":
                    observed.add("hybrid")
                for spec in index["components"].values():
                    if "wasm" in spec["hashes"]:
                        observed.add("wasm")
                    if set(spec["hashes"]) - {"wasm"}:
                        observed.add("native_code")
            if "permissions.json" in z.namelist():
                if z.getinfo("permissions.json").file_size > 4096 or z.namelist().count("permissions.json") != 1:
                    raise ValueError
                items = json.loads(z.read("permissions.json"))
                if not isinstance(items, list) or not all(isinstance(k, str) and k in _PERMISSION_NAMES
                                                         and k != "opaque" for k in items):
                    raise ValueError
                declared.update(items)
            budget = 4 * 1024 * 1024
            for entry in z.infolist():
                if not entry.filename.endswith(".py"):
                    continue
                if index and index["mode"] == "standalone":
                    continue
                if entry.file_size > min(budget, 512 * 1024):
                    observed.add("opaque")
                    continue
                budget -= entry.file_size
                try:
                    tree = ast.parse(z.read(entry), filename=entry.filename)
                except (ValueError, SyntaxError, RecursionError):
                    observed.add("opaque")
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        mods = [node.module or ""] if isinstance(node, ast.ImportFrom) else [n.name for n in node.names]
                        roots = {mod.split(".")[0] for mod in mods}
                        if roots & {"requests", "aiohttp", "urllib", "httpx", "socket", "http", "websockets"}:
                            observed.add("network")
                        if roots & {"subprocess", "ctypes"}:
                            observed.add("system")
                    if not isinstance(node, ast.Call):
                        continue
                    call = _call_name(node.func) or ""
                    func = call.split(".")[-1]
                    if func in {"get_entity", "get_user", "get_permissions", "get_participants", "GetFullUserRequest"}:
                        observed.add("profiles")
                    if func in {"iter_messages", "get_messages", "get_reply_message", "iter_dialogs"}:
                        observed.add("messages")
                    if func in {"download_media", "download_profile_photo", "download_file"}:
                        observed.add("media")
                    if func in {"eval", "exec", "system", "popen", "Popen", "__import__"}:
                        observed.add("system")
                    if "secrets." in call or (func == "Hidden" and entry.filename != "sdk.py"):
                        observed.add("secrets")
                    if any(s in call for s in ("storage.", "sqlite3.", "db.")) or func in {"write_bytes", "write_text"}:
                        observed.add("storage")
                    if func in {"send_file", "respond", "reply", "send_message"} and any(
                        isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith(("http://", "https://"))
                        for n in ast.walk(node)
                    ):
                        observed.add("media")
    except (ValueError, RecursionError, RuntimeError, zipfile.BadZipFile, OSError) as exc:
        raise ArchiveRejected("не удалось прочитать паспорт или код архива") from exc
    return declared, observed


def _passport_text(manifest, sig, declared, observed, previous=None):
    def labels(items):
        return ", ".join(_PERMISSION_NAMES[k] for k in sorted(items)) or "нет"
    owner = sig.get("owner") or next((s.split(":", 1)[1] for s in manifest.get("metadata", [])
                                       if s.lower().startswith("# meta developer:")), "не указан")
    lines = [f"Паспорт {manifest['class']} · {str(manifest.get('version_repr') or '')[:60]}",
             f"Автор {str(owner).strip()[:80]} · подпись {sig.get('status', 'unsigned')}",
             "Заявлено — " + labels(declared), "Видно при проверке — " + labels(observed)]
    if manifest.get("_components"):
        cfg = manifest["_components"]
        lines.append(f"Pypy ABI 1 · {cfg['mode']} · {len(cfg['components'])} комп.")
        lines.append(f"Лимиты WASM — {cfg['limits']['memory_mb']} МиБ, {cfg['limits']['timeout_ms']} мс")
        if "native_code" in observed:
            lines.append("Native выполняется только для доверенного ключа при PYPY_NATIVE=1")
    if previous:
        lines.append("Новые права — " + labels((declared | observed) - set(previous.get("permissions") or [])))
    return "\n".join(lines + ["Статическая проверка может пропустить действия. Модуль выполняется в Heroku."])


def _inspect_archive(raw: bytes) -> dict:
    manifest = _parse_manifest(raw)
    sig_result = _verify_archive_signature(raw, manifest)
    digest = hashlib.sha256(raw).hexdigest()
    files: list[tuple[str, int]] = []
    commands: list[str] = []
    seen_cmds: set[str] = set()
    findings: list[str] = []
    total_unpacked = 0
    has_libs = False

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            name = info.filename
            parts = pathlib.PurePosixPath(name).parts
            if not parts or ".." in parts or "\\" in name or name.startswith(("/", "\\")):
                raise ArchiveRejected(f"опасный путь в архиве: {name!r}")
            if parts[0] == "libs":
                has_libs = True
            files.append((name, info.file_size))
            total_unpacked += info.file_size
            if name.endswith(".py") and parts[0] != "libs":
                budget = min(MAX_FILE_UNPACKED, MAX_TOTAL_UNPACKED)
                buf = io.BytesIO()
                with archive.open(info, "r") as source:
                    _copy_limited(source, buf, budget, name)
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
        "manifest": manifest,
        "brand": manifest.get("brand"),
        "webapp": manifest.get("webapp"),
        "protected": manifest.get("protected"),
        "signature": sig_result,
        "sha256": digest,
        "permissions": _permission_report(raw, manifest),
        "archive_size": len(raw),
        "unpacked_size": total_unpacked,
        "files": sorted(files, key=lambda item: item[0]),
        "commands": commands,
        "findings": findings,
        "has_libs": has_libs,
        "has_banner": any(f.lower() in BANNER_CANDIDATES for f, _ in files),
    }


# --- Распаковка, shim и сборка мусора ---------------------------------------


# ============================================================================
# v1.6.0: Author Brand, PypyGuard, PypyTop, Kill-Switch, Delta, Mini Apps
# ============================================================================
def _format_brand_badge_plain(brand: dict | None, sig_status: str = "unsigned") -> str:
    if not isinstance(brand, dict):
        return ""
    label = str(brand.get("badge") or brand.get("name") or "").strip()
    if not label:
        return ""
    if sig_status == "trusted":
        return f"✅ {label}"
    if sig_status == "valid_untrusted":
        return f"🔐 {label}"
    return f"🏷 {label}"


def _format_brand_badge_rich(
    brand: dict | None, sig_status: str = "unsigned", use_emoji: bool = True
) -> _Markup:
    if not isinstance(brand, dict):
        return _Markup("")
    label = str(brand.get("badge") or brand.get("name") or "").strip()
    if not label:
        return _Markup("")
    prefix = "✅ " if sig_status == "trusted" else ("🔐 " if sig_status == "valid_untrusted" else "🏷 ")
    eid = str(brand.get("emoji_id") or "").strip()
    if use_emoji and eid.isdigit():
        return _rich_format(
            "{p}<tg-emoji emoji-id={eid}>🏷</tg-emoji> {lbl}",
            p=prefix,
            eid=eid,
            lbl=label,
        )
    return _rich_format("{p}{lbl}", p=prefix, lbl=label)


def _brand_footer_html(brand: dict | None) -> str:
    if not isinstance(brand, dict):
        return ""
    footer = str(brand.get("footer") or "").strip()
    if not footer:
        badge = str(brand.get("badge") or "").strip()
        name = str(brand.get("name") or "").strip()
        footer = f"{badge} {name}".strip()
    if not footer:
        return ""
    ch = str(brand.get("channel") or "").strip()
    safe_f = _html_escape(footer)
    if ch.startswith(("http://", "https://")):
        return f'<a href="{_html_escape(ch, quote=True)}">{safe_f}</a>'
    return safe_f


# --- PypyTop API Rate Tracker + PypyGuard Runtime Sandbox -------------------
class _PypyMetrics:
    """Лёгкий счётчик API-вызовов в окне 60 сек для анти-FloodWait радара PypyTop."""

    def __init__(self):
        self._calls: dict[str, list[float]] = {}

    def record(self, mod_name: str, api_name: str = "") -> None:
        now = time.time()
        bucket = self._calls.setdefault(mod_name, [])
        bucket.append(now)
        cutoff = now - 60.0
        if len(bucket) > 200 or (bucket and bucket[0] < cutoff):
            self._calls[mod_name] = [t for t in bucket if t >= cutoff]

    def rpm(self, mod_name: str) -> int:
        now = time.time()
        cutoff = now - 60.0
        bucket = self._calls.get(mod_name)
        if not bucket:
            return 0
        recent = [t for t in bucket if t >= cutoff]
        self._calls[mod_name] = recent
        return len(recent)

    def all_rpm(self) -> dict[str, int]:
        return {k: self.rpm(k) for k in list(self._calls)}


class _GuardedClientProxy:
    """Обёртка над Telegram client: считает вызовы для PypyTop и блокирует .session при активном PypyGuard."""

    def __init__(self, real_client, mod_name: str, guarded: bool, guard_mgr, metrics: _PypyMetrics):
        object.__setattr__(self, "_real", real_client)
        object.__setattr__(self, "_mod", mod_name)
        object.__setattr__(self, "_guarded", guarded)
        object.__setattr__(self, "_guard", guard_mgr)
        object.__setattr__(self, "_metrics", metrics)

    def __getattr__(self, item: str):
        mod_name = object.__getattribute__(self, "_mod")
        guarded = object.__getattribute__(self, "_guarded")
        guard_mgr = object.__getattribute__(self, "_guard")
        metrics = object.__getattribute__(self, "_metrics")
        real = object.__getattribute__(self, "_real")

        if guarded and (item == "session" or "export_session" in item or item == "auth_key"):
            guard_mgr.log_violation(mod_name, f"client.{item}", "доступ к сессии Telegram заблокирован")
            raise PermissionError(f"PypyGuard: доступ модуля {mod_name} к client.{item} запрещён")

        attr = getattr(real, item)
        if callable(attr) and not item.startswith("_"):
            def _wrapped(*args, **kwargs):
                metrics.record(mod_name, item)
                return attr(*args, **kwargs)
            return _wrapped
        return attr

    def __call__(self, *args, **kwargs):
        mod_name = object.__getattribute__(self, "_mod")
        metrics = object.__getattribute__(self, "_metrics")
        real = object.__getattribute__(self, "_real")
        metrics.record(mod_name, "__call__")
        return real(*args, **kwargs)


class _PypyGuardManager:
    """Файрвол прав в рантайме через sys.addaudithook + _GuardedClientProxy."""

    _SENSITIVE_FILENAMES = (".session", ".session-journal", ".pypykey", "config.json")
    _BLOCKED_PROC_EVENTS = frozenset(
        {"os.system", "subprocess.Popen", "os.posix_spawn", "os.exec", "os.spawn"}
    )

    def __init__(self, metrics: _PypyMetrics):
        self.metrics = metrics
        self._packages: dict[str, dict] = {}  # pkg_name -> {class, data_dir, guarded}
        self._hook_installed = False

    def ensure_hook(self) -> None:
        if self._hook_installed:
            return
        if hasattr(sys, "addaudithook"):
            sys.addaudithook(self._audit_hook)
            self._hook_installed = True

    def should_guard(self, class_name: str, sig_status: str = "unsigned") -> bool:
        state = _load_state()
        ov = state.get("guard_overrides", {}).get(class_name)
        if ov == "allow":
            return False
        if ov == "deny":
            return True
        mode = state.get("guard_mode", "untrusted")
        if mode == "off":
            return False
        if mode == "all":
            return True
        return sig_status != "trusted"

    def register_package(self, package: str, class_name: str, data_dir: pathlib.Path, guarded: bool) -> None:
        self._packages[package] = {
            "class": class_name,
            "data_dir": str(pathlib.Path(data_dir).resolve()),
            "guarded": bool(guarded),
        }
        if guarded:
            self.ensure_hook()

    def set_module_guard(self, class_name: str, guarded: bool) -> None:
        for info in self._packages.values():
            if info["class"] == class_name:
                info["guarded"] = bool(guarded)
        if guarded:
            self.ensure_hook()

    def log_violation(self, class_name: str, event: str, detail: str) -> None:
        try:
            state = _load_state()
            evs = state.setdefault("guard_events", [])
            evs.append(
                {
                    "ts": _format_iso_utc(),
                    "module": class_name,
                    "event": event,
                    "detail": str(detail)[:160],
                }
            )
            if len(evs) > MAX_GUARD_EVENTS:
                del evs[:-MAX_GUARD_EVENTS]
            _append_history(state, "guard", class_name, f"{event}: {detail}"[:120])
            _save_state(state)
        except Exception:
            pass

    def _find_caller_guarded_pkg(self) -> dict | None:
        if not self._packages:
            return None
        try:
            frame = sys._getframe(2)
        except Exception:
            return None
        depth = 0
        while frame is not None and depth < 32:
            mod_name = frame.f_globals.get("__name__", "")
            if isinstance(mod_name, str) and mod_name.startswith("heroku._pypy_"):
                parts = mod_name.split(".")
                if len(parts) >= 2:
                    info = self._packages.get(parts[1])
                    if info and info.get("guarded"):
                        return info
            frame = frame.f_back
            depth += 1
        return None

    def _audit_hook(self, event: str, args) -> None:
        if event not in self._BLOCKED_PROC_EVENTS and event != "open":
            return
        info = self._find_caller_guarded_pkg()
        if info is None:
            return
        cls_name = info["class"]

        if event in self._BLOCKED_PROC_EVENTS:
            self.log_violation(cls_name, event, "запуск внешних процессов заблокирован")
            raise PermissionError(
                f"PypyGuard: модуль {cls_name} попытался выполнить {event} (заблокировано)"
            )

        if event == "open" and args:
            path_arg = args[0]
            mode_arg = str(args[1]) if len(args) > 1 and args[1] is not None else "r"
            if isinstance(path_arg, int):
                return
            try:
                p_str = os.fspath(path_arg)
                if isinstance(p_str, bytes):
                    p_str = p_str.decode("utf-8", errors="ignore")
                p_low = p_str.lower()
                for sens in self._SENSITIVE_FILENAMES:
                    if p_low.endswith(sens):
                        self.log_violation(cls_name, "open", f"доступ к {pathlib.Path(p_str).name}")
                        raise PermissionError(
                            f"PypyGuard: модулю {cls_name} запрещён доступ к {pathlib.Path(p_str).name}"
                        )
                if any(ch in mode_arg for ch in ("w", "a", "x", "+")):
                    resolved = pathlib.Path(p_str).expanduser().resolve()
                    allowed_data = pathlib.Path(info["data_dir"]).resolve()
                    loaded_root = pathlib.Path(loader.LOADED_MODULES_DIR).resolve()
                    allowed_tmp = pathlib.Path(tempfile.gettempdir()).resolve()
                    if not resolved.is_relative_to(allowed_data):
                        if resolved.is_relative_to(loaded_root) or not resolved.is_relative_to(allowed_tmp):
                            self.log_violation(cls_name, "open(write)", f"запись вне DATA_DIR: {resolved.name}")
                            raise PermissionError(
                                f"PypyGuard: запись вне DATA_DIR запрещена для {cls_name} ({resolved})"
                            )
            except PermissionError:
                raise
            except Exception:
                return

    def wrap_client(self, client, class_name: str, package: str, data_dir: pathlib.Path, sig_status: str = "unsigned"):
        guarded = self.should_guard(class_name, sig_status=sig_status)
        self.register_package(package, class_name, data_dir, guarded)
        if client is None:
            return None
        return _GuardedClientProxy(client, class_name, guarded, self, self.metrics)


def _get_guard_and_metrics() -> tuple[_PypyGuardManager, _PypyMetrics]:
    import heroku as _hk

    metrics = getattr(_hk, "_pypy_metrics", None)
    if not isinstance(metrics, _PypyMetrics):
        metrics = _PypyMetrics()
        _hk._pypy_metrics = metrics
    guard = getattr(_hk, "_pypy_guard", None)
    if not isinstance(guard, _PypyGuardManager):
        guard = _PypyGuardManager(metrics)
        _hk._pypy_guard = guard
    return guard, metrics


# --- PypyTop Snapshot (asyncio tasks + disk + RSS + Anti-FloodWait) ---------
def _dir_size_bytes(path: pathlib.Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file() and not p.is_symlink():
            with contextlib.suppress(OSError):
                total += p.stat().st_size
    return total


def _process_rss_mb() -> float:
    try:
        statm = pathlib.Path("/proc/self/statm").read_text(encoding="ascii").split()
        if len(statm) >= 2:
            return (int(statm[1]) * os.sysconf("SC_PAGE_SIZE")) / (1024 * 1024)
    except Exception:
        pass
    try:
        import resource
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return ru / 1024.0
    except Exception:
        return 0.0


def _collect_pypy_tasks(state: dict) -> list[dict]:
    pkg_to_cls: dict[str, str] = {}
    for cls_name, rec in (state.get("modules") or {}).items():
        if isinstance(rec, dict) and isinstance(rec.get("package"), str):
            pkg_to_cls[rec["package"]] = cls_name

    results: list[dict] = []
    try:
        tasks = list(asyncio.all_tasks())
    except RuntimeError:
        return results

    for t in tasks:
        if t.done():
            continue
        owner_mod = None
        coro = t.get_coro()
        coro_name = getattr(coro, "__qualname__", None) or getattr(coro, "__name__", None) or t.get_name()
        coro_mod = getattr(coro, "__module__", "") or ""
        if isinstance(coro_mod, str) and coro_mod.startswith("heroku._pypy_"):
            pkg = coro_mod.split(".")[1]
            owner_mod = pkg_to_cls.get(pkg, pkg)
        if owner_mod is None:
            with contextlib.suppress(Exception):
                for fr in t.get_stack(limit=12):
                    mn = fr.f_globals.get("__name__", "")
                    if isinstance(mn, str) and mn.startswith("heroku._pypy_"):
                        pkg = mn.split(".")[1]
                        owner_mod = pkg_to_cls.get(pkg, pkg)
                        break
        if owner_mod is not None:
            results.append(
                {
                    "id": str(id(t))[-6:],
                    "full_id": id(t),
                    "module": owner_mod,
                    "name": str(coro_name)[:32],
                    "task": t,
                }
            )
    return results


def _collect_pypytop_snapshot(state: dict) -> dict:
    guard, metrics = _get_guard_and_metrics()
    installed = _get_installed_panel_items(state)
    base_pkg = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
    base_data = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_DATA_ROOT_NAME
    tasks = _collect_pypy_tasks(state)

    task_counts: dict[str, int] = {}
    for t in tasks:
        task_counts[t["module"]] = task_counts.get(t["module"], 0) + 1

    rows: list[dict] = []
    total_disk = 0
    for it in installed:
        cls_name = it["class"]
        pkg = str(it["rec"].get("package") or "")
        pkg_sz = _dir_size_bytes(base_pkg / pkg) if pkg else 0
        data_sz = _dir_size_bytes(base_data / cls_name)
        total_disk += pkg_sz + data_sz
        rpm = metrics.rpm(cls_name)
        flood_icon = "🔴" if rpm >= FLOOD_CRIT_RPM else ("🟡" if rpm >= FLOOD_WARN_RPM else "🟢")
        rows.append(
            {
                "class": cls_name,
                "name": it["name"],
                "rpm": rpm,
                "flood_icon": flood_icon,
                "tasks": task_counts.get(cls_name, 0),
                "data_bytes": data_sz,
                "pkg_bytes": pkg_sz,
                "guarded": guard.should_guard(cls_name, str(it["rec"].get("signature_status") or "unsigned")),
            }
        )
    rows.sort(key=lambda r: (-r["rpm"], -r["tasks"], -r["data_bytes"], r["class"].lower()))
    return {
        "rss_mb": _process_rss_mb(),
        "total_disk": total_disk,
        "rows": rows,
        "tasks": tasks,
        "guard_events": len(state.get("guard_events") or []),
    }


# --- Signed Kill-Switch & Author Announcements ------------------------------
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


def _verify_advisory_item(adv: dict, state: dict) -> dict | None:
    if not isinstance(adv, dict):
        return None
    if adv.get("format") != ADVISORY_FORMAT or adv.get("version") != ADVISORY_VERSION:
        return None
    level = str(adv.get("level") or "").lower()
    if level not in {"info", "warn", "critical"}:
        return None
    sig_obj = adv.get("signature")
    pub_b64 = adv.get("issuer_public_key")
    if (
        not isinstance(sig_obj, dict)
        or sig_obj.get("alg") != "ed25519"
        or not isinstance(sig_obj.get("sig"), str)
        or not isinstance(pub_b64, str)
    ):
        return None
    try:
        pub_bytes, canonical_pub, issuer_kid = _decode_ed25519_pubkey(pub_b64)
        sig_bytes = base64.b64decode(sig_obj["sig"].strip(), validate=True)
    except Exception:
        return None
    if adv.get("issuer_key_id") and adv.get("issuer_key_id") != issuer_kid:
        return None
    if _lookup_revoked(state, issuer_kid, canonical_pub) is not None:
        return None
    if not _ed25519_verify(pub_bytes, _canonical_advisory_payload(adv), sig_bytes):
        return None

    trusted_rec = (state.get("trusted_keys") or {}).get(issuer_kid)
    issuer_trusted = (
        isinstance(trusted_rec, dict) and trusted_rec.get("public_key") == canonical_pub
    )
    return {
        "id": str(adv.get("id") or ""),
        "module": str(adv.get("module") or "*"),
        "level": level,
        "message": str(adv.get("message") or "")[:300],
        "kill_sha256": str(adv.get("kill_sha256")).lower() if adv.get("kill_sha256") else None,
        "kill_version": str(adv.get("kill_version")) if adv.get("kill_version") else None,
        "action": str(adv.get("action") or "info"),
        "created_at": str(adv.get("created_at") or ""),
        "issuer_owner": str(adv.get("issuer_owner") or "unknown"),
        "issuer_key_id": issuer_kid,
        "issuer_public_key": canonical_pub,
        "issuer_trusted": issuer_trusted,
    }


def _advisory_matches_installed(adv: dict, rec: dict) -> bool:
    mod_target = adv.get("module", "*")
    cls_name = str(rec.get("class") or "")
    if mod_target != "*" and mod_target.lower() != cls_name.lower():
        return False
    # Проверка авторизации: либо тот же ключ, что подписал модуль, либо доверенный ключ пользователя!
    same_signer = bool(
        rec.get("signature_key_id") and rec.get("signature_key_id") == adv.get("issuer_key_id")
    )
    if not (same_signer or adv.get("issuer_trusted")):
        return False
    k_sha = adv.get("kill_sha256")
    k_ver = adv.get("kill_version")
    if k_sha or k_ver:
        sha_hit = bool(k_sha and str(rec.get("sha256") or "").lower() == k_sha)
        ver_hit = bool(k_ver and str(rec.get("version_repr") or "").strip() == k_ver.strip())
        return sha_hit or ver_hit
    return True


def _fetch_repo_advisories_sync(state: dict) -> list[dict]:
    """Собирает и криптографически проверяет advisories из всех подключённых pypy.json."""
    repo_urls: set[str] = set(state.get("catalog_repos") or [])
    for rec in (state.get("modules") or {}).values():
        if isinstance(rec, dict) and isinstance(rec.get("update_url"), str):
            u = rec["update_url"]
            with contextlib.suppress(ValueError):
                t = _parse_github_repo_target(u)
                if t.get("kind") == "repo":
                    repo_urls.add(u)

    found: dict[str, dict] = {}
    for repo_url in sorted(repo_urls):
        with contextlib.suppress(ValueError):
            t = _parse_github_repo_target(repo_url)
            if t.get("kind") != "repo":
                continue
            branches = [t["branch"]] if t.get("branch") else ["main", "master"]
            prefix = f"{t['subpath'].strip('/')}/" if t.get("subpath", "").strip("/") else ""
            for br in branches:
                m_url = f"{GITHUB_RAW_BASE}/{t['owner']}/{t['repo']}/{br}/{prefix}{REPO_MANIFEST_NAME}"
                try:
                    raw = _download_url_sync(m_url, timeout=8.0, max_bytes=MAX_REPO_META_BYTES)
                    doc = json.loads(raw.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(doc, dict) or not isinstance(doc.get("advisories"), list):
                    break
                for raw_adv in doc["advisories"]:
                    ver = _verify_advisory_item(raw_adv, state)
                    if ver and ver["id"]:
                        ver["repo_url"] = repo_url
                        found[ver["id"]] = ver
                break

    verified_list = sorted(found.values(), key=lambda x: x.get("created_at", ""), reverse=True)[:20]
    state["advisories"] = verified_list
    _save_state(state)
    return verified_list


# --- Delta-Updates (докачка только изменившихся файлов из pypy.json) --------
def _try_delta_update_sync(
    repo_url: str, mod_key: str, rec: dict
) -> tuple[str, bytes | None, dict | None]:
    """Пытается выполнить delta-обновление по pypy.json:
    Возвращает ('uptodate'|'delta'|'fallback', zip_bytes_or_None, stats_or_None).
    """
    if rec.get("protected"):
        return "fallback", None, None
    try:
        target = _parse_github_repo_target(repo_url)
    except ValueError:
        return "fallback", None, None
    if target.get("kind") != "repo":
        return "fallback", None, None

    old_pkg = rec.get("package")
    if not isinstance(old_pkg, str):
        return "fallback", None, None
    old_pkg_dir = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME / old_pkg
    if not old_pkg_dir.is_dir():
        return "fallback", None, None

    owner, repo = target["owner"], target["repo"]
    branches = [target["branch"]] if target.get("branch") else ["main", "master"]
    prefix = f"{target['subpath'].strip('/')}/" if target.get("subpath", "").strip("/") else ""

    for br in branches:
        m_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{REPO_MANIFEST_NAME}"
        try:
            raw_meta = _download_url_sync(m_url, timeout=10.0, max_bytes=MAX_REPO_META_BYTES)
            doc = json.loads(raw_meta.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        mods = doc.get("modules")
        if not isinstance(mods, dict):
            return "fallback", None, None
        entry = mods.get(mod_key)
        if not isinstance(entry, dict):
            for k, v in mods.items():
                if k.lower() == mod_key.lower() and isinstance(v, dict):
                    entry = v
                    break
        if not isinstance(entry, dict):
            return "fallback", None, None
        delta = entry.get("delta")
        if not isinstance(delta, dict) or not isinstance(delta.get("files"), dict):
            return "fallback", None, None

        if delta.get("archive_sha256") and delta["archive_sha256"] == rec.get("sha256"):
            return "uptodate", None, None

        delta_base = str(delta.get("base") or "").strip().strip("/")
        manifest_rel = str(delta.get("manifest") or "").strip().lstrip("/")
        if not delta_base or not manifest_rel or ".." in delta_base or ".." in manifest_rel:
            return "fallback", None, None

        # Скачиваем подписанный _pypy_manifest.json
        man_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{manifest_rel}"
        try:
            man_bytes = _download_url_sync(man_url, timeout=10.0, max_bytes=MAX_MANIFEST_BYTES)
        except Exception:
            return "fallback", None, None

        rebuilt_files: dict[str, bytes] = {NATIVE_MANIFEST_NAME: man_bytes}
        downloaded_bytes = len(man_bytes)
        reused_bytes = 0
        changed_files = 0
        reused_files = 0

        for rel_path, fmeta in sorted(delta["files"].items()):
            if not isinstance(fmeta, dict):
                return "fallback", None, None
            want_sha = str(fmeta.get("sha256") or "").lower()
            parts = pathlib.PurePosixPath(rel_path).parts
            if not parts or ".." in parts or rel_path.startswith(("/", "\\")):
                return "fallback", None, None

            local_file = old_pkg_dir.joinpath(*parts)
            reused_ok = False
            if local_file.is_file() and not local_file.is_symlink():
                try:
                    ldata = local_file.read_bytes()
                    if hashlib.sha256(ldata).hexdigest().lower() == want_sha:
                        rebuilt_files[rel_path] = ldata
                        reused_bytes += len(ldata)
                        reused_files += 1
                        reused_ok = True
                except OSError:
                    pass

            if not reused_ok:
                f_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{delta_base}/{rel_path}"
                try:
                    rdata = _download_url_sync(f_url, timeout=DOWNLOAD_TIMEOUT, max_bytes=MAX_FILE_UNPACKED)
                except Exception:
                    return "fallback", None, None
                if want_sha and hashlib.sha256(rdata).hexdigest().lower() != want_sha:
                    return "fallback", None, None
                rebuilt_files[rel_path] = rdata
                downloaded_bytes += len(rdata)
                changed_files += 1

        # Пересобираем детерминированный zip в памяти (Ed25519 подпись проверяет хэши файлов, а не байты zip!)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name in sorted(rebuilt_files):
                zi = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o100644 << 16
                zf.writestr(zi, rebuilt_files[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)

        full_archive_size = int(delta.get("archive_size") or (downloaded_bytes + reused_bytes))
        return (
            "delta",
            buf.getvalue(),
            {
                "downloaded": downloaded_bytes,
                "reused": reused_bytes,
                "full_size": full_archive_size,
                "changed_files": changed_files,
                "reused_files": reused_files,
            },
        )
    return "fallback", None, None


# --- Built-in Telegram Mini Apps Bridge (webapp/ + pure-Python HTTP/JSON) ---
_PYPY_BRIDGE_JS = r"""(function(){
  const params = new URLSearchParams(window.location.search);
  const token = params.get("token") || "";
  const parts = window.location.pathname.split("/").filter(Boolean);
  const mod = parts[0] === "app" && parts[1] ? decodeURIComponent(parts[1]) : "";
  window.PypyBridge = {
    module: mod,
    async call(action, payload) {
      const url = "/api/" + encodeURIComponent(mod) + "/" + encodeURIComponent(action) + "?token=" + encodeURIComponent(token);
      const resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Pypy-Token": token },
        body: JSON.stringify(payload || {})
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      return data;
    }
  };
})();
"""


class _PypyWebAppHandle:
    """Объект self.pypy_webapp, передаваемый в модуль с папкой webapp/."""

    def __init__(self, server, class_name: str, webapp_dir: pathlib.Path):
        self._server = server
        self.class_name = class_name
        self.dir = webapp_dir

    def register(self, action: str, func) -> None:
        self._server.register_handler(self.class_name, action, func)

    def handler(self, action: str):
        def _deco(func):
            self.register(action, func)
            return func
        return _deco

    def url(self, public_base: str | None = None) -> str:
        return self._server.app_url(self.class_name, public_base=public_base)


class _PypyWebAppServer:
    """Встроенный pure-Python asyncio HTTP-сервер и JSON-мост для Mini Apps внутри .pypy."""

    def __init__(self):
        self.token = secrets.token_urlsafe(18)
        self._apps: dict[str, pathlib.Path] = {}
        self._handlers: dict[tuple[str, str], object] = {}
        self._server = None
        self.port: int = 0

    @property
    def running(self) -> bool:
        return self._server is not None and self.port > 0

    def register_app(self, class_name: str, webapp_dir: pathlib.Path) -> _PypyWebAppHandle:
        self._apps[class_name] = pathlib.Path(webapp_dir).resolve()
        if (class_name, "ping") not in self._handlers:
            self._handlers[(class_name, "ping")] = lambda payload: {
                "ok": True,
                "module": class_name,
                "echo": payload,
                "ts": _format_iso_utc(),
            }
        return _PypyWebAppHandle(self, class_name, self._apps[class_name])

    def register_handler(self, class_name: str, action: str, func) -> None:
        self._handlers[(class_name, action.strip())] = func

    def app_url(self, class_name: str, public_base: str | None = None) -> str:
        state = _load_state()
        base = (public_base or state.get("webapp_public_url") or "").strip().rstrip("/")
        if not base:
            base = f"http://127.0.0.1:{self.port}"
        return f"{base}/app/{urllib.parse.quote(class_name)}/index.html?token={urllib.parse.quote(self.token)}"

    async def start(self, port: int = 0) -> int:
        if self.running:
            return self.port
        self._server = await asyncio.start_server(self._handle_conn, "127.0.0.1", port)
        sockets = self._server.sockets
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        self._server = None
        self.port = 0

    async def _send_resp(
        self, writer: asyncio.StreamWriter, status: int, body: bytes, ctype: str = "application/json; charset=utf-8"
    ) -> None:
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 500: "Error"}.get(status, "OK")
        hdr = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {ctype}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(hdr + body)
        await writer.drain()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            lines = raw_hdr.decode("utf-8", errors="replace").split("\r\n")
            req_parts = lines[0].split(" ")
            if len(req_parts) < 2:
                await self._send_resp(writer, 400, b'{"error":"bad request"}')
                return
            method, full_target = req_parts[0].upper(), req_parts[1]
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            clen = int(headers.get("content-length") or "0")
            body = b""
            if 0 < clen <= 256 * 1024:
                body = await asyncio.wait_for(reader.readexactly(clen), timeout=5.0)

            parsed = urllib.parse.urlsplit(full_target)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            req_token = headers.get("x-pypy-token") or (qs.get("token") or [""])[0]

            if path == "/pypy-bridge.js":
                await self._send_resp(
                    writer, 200, _PYPY_BRIDGE_JS.encode("utf-8"), "application/javascript; charset=utf-8"
                )
                return

            if path.startswith("/api/"):
                if not hmac.compare_digest(req_token, self.token):
                    await self._send_resp(writer, 403, b'{"error":"invalid bridge token"}')
                    return
                segs = [urllib.parse.unquote(s) for s in path.split("/") if s]
                if len(segs) != 3:
                    await self._send_resp(writer, 404, b'{"error":"bad api path"}')
                    return
                _api, mod_name, action = segs
                fn = self._handlers.get((mod_name, action))
                if not callable(fn):
                    await self._send_resp(writer, 404, b'{"error":"handler not found"}')
                    return
                payload = json.loads(body.decode("utf-8")) if body else {}
                res = fn(payload)
                if asyncio.iscoroutine(res):
                    res = await res
                await self._send_resp(writer, 200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
                return

            if path.startswith("/app/"):
                if not hmac.compare_digest(req_token, self.token):
                    await self._send_resp(writer, 403, b'{"error":"invalid app token"}')
                    return
                segs = [urllib.parse.unquote(s) for s in path.split("/") if s]
                if len(segs) < 2:
                    await self._send_resp(writer, 404, b"Not Found", "text/plain")
                    return
                mod_name = segs[1]
                rel_parts = segs[2:] or ["index.html"]
                root_dir = self._apps.get(mod_name)
                if root_dir is None or ".." in rel_parts:
                    await self._send_resp(writer, 404, b"App Not Found", "text/plain")
                    return
                target_file = root_dir.joinpath(*rel_parts).resolve()
                if not target_file.is_relative_to(root_dir) or not target_file.is_file():
                    await self._send_resp(writer, 404, b"File Not Found", "text/plain")
                    return
                ctype = mimetypes.guess_type(target_file.name)[0] or "application/octet-stream"
                await self._send_resp(writer, 200, target_file.read_bytes(), ctype)
                return

            await self._send_resp(writer, 404, b'{"error":"not found"}')
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._send_resp(writer, 500, json.dumps({"error": str(exc)}).encode("utf-8"))
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


def _get_webapp_server() -> _PypyWebAppServer:
    import heroku as _hk

    srv = getattr(_hk, "_pypy_webapp_server", None)
    if not isinstance(srv, _PypyWebAppServer):
        srv = _PypyWebAppServer()
        _hk._pypy_webapp_server = srv
    return srv


def _marker_matches(
    marker: pathlib.Path,
    digest: str,
    target: pathlib.Path,
    entry: str,
    *,
    is_protected: bool = False,
) -> bool:
    try:
        if not marker.is_file():
            return False
        data = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("sha256") != digest:
            return False
        if is_protected or data.get("protected"):
            return (target / PROTECTED_PAYLOAD_NAME).is_file()
        return (target / entry).is_file() and (target / "__init__.py").is_file()
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _extract_native(
    raw: bytes, manifest: dict, package: str, digest: str
) -> pathlib.Path:
    base = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
    target = base / package
    marker = target / MARKER_NAME
    entry = manifest["entry"]
    prot_meta = manifest.get("protected") if isinstance(manifest.get("protected"), dict) else None
    is_prot = prot_meta is not None
    if is_prot or manifest.get("_components"):
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            _check_limits(len(raw), z)
            manifest["_installed_hashes"] = {
                entry.filename: hashlib.sha256(z.read(entry)).hexdigest()
                for entry in z.infolist() if not entry.is_dir() and entry.filename != NATIVE_MANIFEST_NAME
            }

    if _marker_matches(marker, digest, target, entry, is_protected=is_prot):
        return target

    base.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.mkdir(parents=True, exist_ok=True)

    try:
        total = 0
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if name == NATIVE_MANIFEST_NAME:
                    continue
                parts = pathlib.PurePosixPath(name).parts
                if (
                    not parts
                    or ".." in parts
                    or "\\" in name
                    or name.startswith(("/", "\\"))
                ):
                    raise ValueError(f"опасный путь в архиве: {name!r}")
                dest = target.joinpath(*parts)
                if not dest.resolve().is_relative_to(target.resolve()):
                    raise ValueError(f"путь выходит за пределы пакета: {name!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                budget = min(MAX_FILE_UNPACKED, MAX_TOTAL_UNPACKED - total)
                with archive.open(info, "r") as source, open(dest, "wb") as output:
                    total += _copy_limited(source, output, budget, name)

        if is_prot:
            if not (target / PROTECTED_PAYLOAD_NAME).is_file():
                raise ValueError(f"после распаковки нет {PROTECTED_PAYLOAD_NAME}")
        else:
            if not (target / entry).is_file():
                raise ValueError(f"после распаковки нет {entry}")
            if not (target / "__init__.py").is_file():
                (target / "__init__.py").write_bytes(b"")

        marker.write_text(
            json.dumps(
                {
                    "sha256": digest,
                    "class": manifest["class"],
                    "name": manifest["name"],
                    "entry": entry,
                    "version_repr": manifest.get("version_repr"),
                    "update_url": manifest.get("update_url"),
                    "protected": is_prot,
                    "lock_mode": prot_meta.get("lock_mode") if prot_meta else None,
                    "brand": manifest.get("brand"),
                    "webapp": manifest.get("webapp"),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        raise

    return target


PACK_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp", ".ttf", ".otf", ".woff",
    ".woff2", ".mp3", ".ogg", ".opus", ".wav", ".m4a", ".aac", ".flac", ".mp4", ".webm",
    ".mov", ".mkv", ".tgs", ".txt", ".json", ".csv", ".md",
}


def _pack_root(module, public_key, *, create=False):
    if not isinstance(module, str) or not module.isidentifier() or not public_key:
        raise ArchiveRejected("Нужен установленный подписанный модуль")
    root = pathlib.Path(loader.LOADED_MODULES_DIR)
    publisher = hashlib.sha256(public_key.strip().encode("ascii")).hexdigest()
    for part in (NATIVE_DATA_ROOT_NAME, module, "_packs", publisher):
        root = root / part
        if root.is_symlink():
            raise ArchiveRejected("Недопустимый путь к наборам")
        if create:
            root.mkdir(exist_ok=True)
    return root


def _pack_runtime(manifest):
    key = manifest.get("_verified_pubkey")
    if not key:
        return "_pypy_pkg.PACKS_DIR = None\n"
    publisher = hashlib.sha256(key.encode("ascii")).hexdigest()
    return f'_pypy_pkg.PACKS_DIR = _PYPY_DATA_DIR / "_packs" / {publisher!r}\n'


def _install_pack(raw):
    """Validate all paths and the module publisher before writing anything."""
    if not raw or len(raw) > MAX_ARCHIVE_BYTES:
        raise ArchiveRejected("Проверь размер .pypypack")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        _check_limits(len(raw), archive)
        entries = archive.infolist()
        if (not 2 <= len(entries) <= MAX_FILES or NATIVE_MANIFEST_NAME not in archive.namelist()
                or archive.getinfo(NATIVE_MANIFEST_NAME).file_size > MAX_MANIFEST_BYTES):
            raise ArchiveRejected("Пустой набор или неверный манифест")
        seen = set()
        for item in entries:
            filename = item.filename
            if (item.is_dir() or item.flag_bits & 1 or item.orig_filename != filename
                    or filename.casefold() in seen or len(filename.encode()) > 512):
                raise ArchiveRejected("Повтор или недопустимая запись набора")
            seen.add(filename.casefold())
            if filename == NATIVE_MANIFEST_NAME:
                continue
            path = pathlib.PurePosixPath(filename)
            if (len(path.parts) < 2 or path.parts[0] != "assets" or str(path) != filename
                    or any(p.startswith(".") for p in path.parts) or "\\" in filename
                    or ":" in filename or path.suffix.lower() not in PACK_EXTENSIONS):
                raise ArchiveRejected("Набор может содержать только файлы ресурсов внутри assets/")
        meta = json.loads(archive.read(NATIVE_MANIFEST_NAME))
        if (not isinstance(meta, dict) or meta.get("format") != "heroku-pypypack"
                or meta.get("format_version") != 1 or meta.get("entry") is not None):
            raise ArchiveRejected("Нужен .pypypack версии 1")
        module, name, revision = (meta.get(k) for k in ("class", "name", "version_repr"))
        if (not all(isinstance(s, str) and s.isidentifier() and len(s) <= 80 for s in (module, name))
                or not isinstance(revision, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", revision)):
            raise ArchiveRejected("Неверное имя или версия набора")
        state = _load_state()
        record = state["modules"].get(module) or {}
        signature = _verify_archive_signature(raw, {"_raw": meta, "signature": meta.get("signature")}, state)
        _enforce_signature_policy(signature, state)
        pub = signature.get("public_key")
        if (not pub or record.get("signature_pubkey") != pub or record.get("killed")
                or signature.get("status") not in {"trusted", "valid_untrusted"}
                or signature.get("future_signed_at")):
            raise ArchiveRejected("Сначала установи модуль, подписанный тем же ключом")
        root = _pack_root(module, pub, create=True) / name
        if root.is_symlink():
            raise ArchiveRejected("Недопустимый путь к набору")
        root.mkdir(exist_ok=True)
        version = int(revision)
        last = max((int(p.name[1:]) for p in root.iterdir()
                    if re.fullmatch(r"r[0-9]{9}", p.name) and p.is_dir()), default=0)
        if version <= last:
            raise ArchiveRejected(f"Уже установлена версия {last}. Нужна более новая версия набора.")
        temp = pathlib.Path(tempfile.mkdtemp(dir=root, prefix=".staging-"))
        try:
            total = 0
            for item in entries:
                if item.filename == NATIVE_MANIFEST_NAME:
                    continue
                dest = temp.joinpath(*pathlib.PurePosixPath(item.filename).parts[1:])
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as src, dest.open("xb") as dst:
                    total += _copy_limited(src, dst, min(MAX_FILE_UNPACKED, MAX_TOTAL_UNPACKED - total),
                                           item.filename)
            temp.rename(root / f"r{version:09d}")
        except BaseException:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        return f"{module} · {name} v{version} · файлов {len(entries) - 1}"


def _integrity_checks(manifest):
    if not manifest.get("_installed_hashes"):
        return ""
    return (
        "import hashlib as _pypy_hl\n"
        + f"_PYPY_EXPECTED_FILES = {manifest.get('_installed_hashes') or {}!r}\n"
        + "for _pypy_name, _pypy_hash in _PYPY_EXPECTED_FILES.items():\n"
        + "    _pypy_file = _PYPY_PKG_DIR / _pypy_name\n"
        + "    if (_pypy_file.is_symlink() or not _pypy_file.is_file()\n"
        + "            or not _pypy_file.resolve().is_relative_to(_PYPY_PKG_DIR.resolve())\n"
        + f"            or _pypy_file.stat().st_size > {MAX_FILE_UNPACKED}\n"
        + "            or _pypy_hl.sha256(_pypy_file.read_bytes()).hexdigest() != _pypy_hash):\n"
        + '        raise RuntimeError("Нарушена целостность файла " + _pypy_name)\n'
    )


def _render_protected_shim(manifest: dict, package: str, prot_meta: dict, sig_status: str = "unsigned") -> str:
    """Генерирует RAM-only shim: расшифровывает _pypy_protected.bin только в памяти через MetaPathFinder."""
    meta = "\n".join(manifest["metadata"])
    if meta:
        meta += "\n"
    version_repr = manifest.get("version_repr")
    version_line = f"__version__ = {version_repr}\n" if version_repr else ""
    class_name = manifest["class"]
    entry_stem = manifest["entry"][:-3]
    runtime_prot = {
        "lock_mode": prot_meta.get("lock_mode"),
        "key_blob": prot_meta.get("key_blob"),
        "locked_keys": prot_meta.get("locked_keys"),
    }

    return (
        "# This file is generated by PypyLoader (protected RAM-only). Do not edit it manually.\n"
        + meta
        + version_line
        + "import base64 as _pypy_b64\n"
        + "import hashlib as _pypy_hl\n"
        + "import hmac as _pypy_hmac\n"
        + "import importlib as _pypy_importlib\n"
        + "import importlib.abc as _pypy_iabc\n"
        + "import importlib.machinery as _pypy_imach\n"
        + "import io as _pypy_io\n"
        + "import os as _pypy_os\n"
        + "import pathlib as _pypy_pathlib\n"
        + "import re as _pypy_re\n"
        + "import sys as _pypy_sys\n"
        + "import zipfile as _pypy_zf\n"
        + "import heroku as _pypy_heroku\n"
        + "from .. import loader as _pypy_loader\n"
        + f"_PYPY_PACKAGE = {package!r}\n"
        + f"_PYPY_ENTRY = {entry_stem!r}\n"
        + f"_PYPY_CLASS = {class_name!r}\n"
        + f"_PYPY_PROT = {runtime_prot!r}\n"
        + '_PYPY_BASE = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy"\n'
        + "_PYPY_PKG_DIR = _PYPY_BASE / _PYPY_PACKAGE\n"
        + _integrity_checks(manifest)
        + '_PYPY_DATA_DIR = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy_data" / _PYPY_CLASS\n'
        + "_PYPY_DATA_DIR.mkdir(parents=True, exist_ok=True)\n"
        + '_PYPY_LIBS_DIR = _PYPY_PKG_DIR / "libs"\n'
        + "if _PYPY_LIBS_DIR.is_dir():\n"
        + "    _pypy_libs_str = str(_PYPY_LIBS_DIR)\n"
        + "    if _pypy_libs_str not in _pypy_sys.path:\n"
        + "        _pypy_sys.path.append(_pypy_libs_str)\n"
        + "\n"
        + "def _pypy_detect_tg_id():\n"
        + '    tid = getattr(_pypy_loader, "_PYPY_ACTIVE_TG_ID", None)\n'
        + "    if isinstance(tid, int) and tid > 0:\n"
        + "        return tid\n"
        + '    env_t = _pypy_os.environ.get("PYPY_TG_ID", "").strip()\n'
        + "    if env_t.isdigit():\n"
        + "        return int(env_t)\n"
        + '    m = _pypy_re.search(r"_(\\d+)\\.py$", str(globals().get("__file__", "")))\n'
        + "    if m:\n"
        + "        return int(m.group(1))\n"
        + "    return None\n"
        + "\n"
        + "def _pypy_load_ram_codes():\n"
        + '    raw = (_PYPY_PKG_DIR / "_pypy_protected.bin").read_bytes()\n'
        + '    magic = b"PYPYPROT1\\x00"\n'
        + "    if not raw.startswith(magic) or len(raw) <= len(magic) + 80:\n"
        + '        raise RuntimeError("Повреждён _pypy_protected.bin")\n'
        + "    p = len(magic)\n"
        + "    salt, nonce, tag, ct = raw[p:p+32], raw[p+32:p+48], raw[p+48:p+80], raw[p+80:]\n"
        + "    mk = None\n"
        + '    if _PYPY_PROT.get("lock_mode") == "tg_id":\n'
        + "        uid = _pypy_detect_tg_id()\n"
        + "        if uid is None:\n"
        + '            raise PermissionError("Модуль привязан к Telegram ID")\n'
        + '        ih = _pypy_hl.sha256(salt + str(uid).encode("ascii")).hexdigest()[:16]\n'
        + '        for ent in (_PYPY_PROT.get("locked_keys") or []):\n'
        + '            if ent.get("id_hash") != ih:\n'
        + "                continue\n"
        + '            wk = _pypy_hl.pbkdf2_hmac("sha256", f"pypy-tgid:{uid}".encode("ascii"), salt, 20000, dklen=32)\n'
        + '            wr = _pypy_b64.b64decode(ent["wrapped"])\n'
        + "            cand = bytes(a ^ b for a, b in zip(wr, wk))\n"
        + '            if _pypy_hmac.compare_digest(_pypy_hmac.new(wk, cand, _pypy_hl.sha256).hexdigest()[:16], str(ent.get("mac") or "")):\n'
        + "                mk = cand\n"
        + "                break\n"
        + "        if mk is None:\n"
        + '            raise PermissionError(f"Telegram ID {uid} не авторизован для этого модуля")\n'
        + "    else:\n"
        + '        msk = _pypy_hl.pbkdf2_hmac("sha256", f"pypy-prot-v1:{_PYPY_CLASS}:{_PYPY_ENTRY}".encode("utf-8"), salt, 10000, dklen=32)\n'
        + '        mk = bytes(a ^ b for a, b in zip(_pypy_b64.b64decode(_PYPY_PROT["key_blob"]), msk))\n'
        + '    der = _pypy_hl.pbkdf2_hmac("sha256", mk, salt, 20000, dklen=64)\n'
        + "    ek, ak = der[:32], der[32:]\n"
        + "    if not _pypy_hmac.compare_digest(tag, _pypy_hmac.new(ak, magic + salt + nonce + ct, _pypy_hl.sha256).digest()):\n"
        + '        raise RuntimeError("Нарушена целостность _pypy_protected.bin")\n'
        + "    out = bytearray(len(ct))\n"
        + "    mv = memoryview(ct)\n"
        + "    for idx in range((len(ct) + 31) // 32):\n"
        + '        ks = _pypy_hl.sha256(ek + nonce + idx.to_bytes(4, "big")).digest()\n'
        + "        st = idx * 32\n"
        + "        for j, b in enumerate(mv[st:st+32]):\n"
        + "            out[st + j] = b ^ ks[j]\n"
        + "    codes = {}\n"
        + '    root_mod = "heroku." + _PYPY_PACKAGE\n'
        + "    with _pypy_zf.ZipFile(_pypy_io.BytesIO(bytes(out))) as zf:\n"
        + "        for info in zf.infolist():\n"
        + '            if info.is_dir() or not info.filename.endswith(".py"):\n'
        + "                continue\n"
        + '            rel = info.filename.lstrip("./")\n'
        + '            parts = rel[:-3].split("/")\n'
        + '            is_pkg = parts[-1] == "__init__"\n'
        + "            if is_pkg:\n"
        + "                parts = parts[:-1]\n"
        + '            fqn = root_mod if not parts else (root_mod + "." + ".".join(parts))\n'
        + "            vfile = str(_PYPY_PKG_DIR.joinpath(*rel.split('/')))\n"
        + "            src_b = zf.read(info.filename)\n"
        + '            co = compile(src_b.decode("utf-8-sig"), vfile, "exec")\n'
        + "            codes[fqn] = (co, vfile, is_pkg, str(_PYPY_PKG_DIR.joinpath(*parts)))\n"
        + "            del src_b\n"
        + "    del out\n"
        + "    return codes, salt\n"
        + "\n"
        + "class _PypyMemLoader(_pypy_iabc.Loader):\n"
        + "    def __init__(self, entry):\n"
        + "        self._entry = entry\n"
        + "    def create_module(self, spec):\n"
        + "        return None\n"
        + "    def exec_module(self, module):\n"
        + "        co, vfile, is_pkg, pkg_p = self._entry\n"
        + "        module.__file__ = vfile\n"
        + "        if is_pkg:\n"
        + "            module.__path__ = [pkg_p]\n"
        + "        exec(co, module.__dict__)\n"
        + "\n"
        + "class _PypyMemFinder(_pypy_iabc.MetaPathFinder):\n"
        + "    def __init__(self, root_name, codes):\n"
        + "        self._root = root_name\n"
        + "        self._codes = codes\n"
        + "    def find_spec(self, fullname, path=None, target=None):\n"
        + "        ent = self._codes.get(fullname)\n"
        + "        if ent is None:\n"
        + "            return None\n"
        + "        _co, vfile, is_pkg, pkg_p = ent\n"
        + "        spec = _pypy_imach.ModuleSpec(fullname, _PypyMemLoader(ent), origin=vfile, is_package=is_pkg)\n"
        + "        if is_pkg:\n"
        + "            spec.submodule_search_locations = [pkg_p]\n"
        + "        return spec\n"
        + "\n"
        + "_pypy_codes, _pypy_salt = _pypy_load_ram_codes()\n"
        + '_pypy_root = "heroku." + _PYPY_PACKAGE\n'
        + '_pypy_sys.meta_path[:] = [f for f in _pypy_sys.meta_path if getattr(f, "_root", None) != _pypy_root]\n'
        + "_pypy_sys.meta_path.insert(0, _PypyMemFinder(_pypy_root, _pypy_codes))\n"
        + "_pypy_importlib.invalidate_caches()\n"
        + 'for _k in [k for k in list(_pypy_sys.modules) if k == _pypy_root or k.startswith(_pypy_root + ".")]:\n'
        + "    _m = _pypy_sys.modules.get(_k)\n"
        + '    if _m is not None and not str(getattr(_m, "__file__", "")).startswith(str(_PYPY_PKG_DIR)):\n'
        + "        _pypy_sys.modules.pop(_k, None)\n"
        + "_pypy_pkg = _pypy_importlib.import_module(_pypy_root)\n"
        + "_pypy_pkg.DATA_DIR = _PYPY_DATA_DIR\n"
        + _pack_runtime(manifest)
        + _component_flags(manifest, sig_status)
        + "_pypy_pkg.PACKAGE_DIR = _PYPY_PKG_DIR\n"
        + '_pypy_pkg.ASSETS_DIR = _PYPY_PKG_DIR / "assets"\n'
        + f"_pypy_brand = {manifest.get('brand')!r}\n"
        + "_pypy_pkg.BRAND = _pypy_brand\n"
        + '_pypy_pkg.WEBAPP_DIR = _PYPY_PKG_DIR / "webapp"\n'
        + '_pypy_module = _pypy_importlib.import_module("{}.{}".format(_pypy_root, _PYPY_ENTRY))\n'
        + f"{class_name} = getattr(_pypy_module, _PYPY_CLASS)\n"
        + f'if not hasattr({class_name}, "pypy_data_dir"):\n'
        + f"    {class_name}.pypy_data_dir = _PYPY_DATA_DIR\n"
        + 'if _PYPY_PROT.get("lock_mode") == "tg_id":\n'
        + '    _pypy_allowed_h = {e.get("id_hash") for e in (_PYPY_PROT.get("locked_keys") or [])}\n'
        + f'    _pypy_orig_ready = getattr({class_name}, "client_ready", None)\n'
        + "    async def _pypy_guard_ready(self, client=None, db=None):\n"
        + '        cid = getattr(client, "tg_id", None) if client is not None else None\n'
        + "        if cid is not None:\n"
        + '            ih = _pypy_hl.sha256(_pypy_salt + str(int(cid)).encode("ascii")).hexdigest()[:16]\n'
        + "            if ih not in _pypy_allowed_h:\n"
        + '                raise PermissionError("Telegram ID не авторизован для этого модуля")\n'
        + "        if callable(_pypy_orig_ready):\n"
        + "            return await _pypy_orig_ready(self, client, db)\n"
        + f"    {class_name}.client_ready = _pypy_guard_ready\n"
        + f'if not hasattr({class_name}, "pypy_brand"):\n'
        + f"    {class_name}.pypy_brand = _pypy_brand\n"
        + f'if not hasattr({class_name}, "pypy_brand_html"):\n'
        + f'    {class_name}.pypy_brand_html = lambda self: (_pypy_brand.get("footer") or _pypy_brand.get("badge") or _pypy_brand.get("name") or "") if isinstance(_pypy_brand, dict) else ""\n'
        + '_pypy_wa_srv = getattr(_pypy_heroku, "_pypy_webapp_server", None)\n'
        + 'if _pypy_wa_srv is not None and (_PYPY_PKG_DIR / "webapp" / "index.html").is_file():\n'
        + f'    {class_name}.pypy_webapp = _pypy_wa_srv.register_app(_PYPY_CLASS, _PYPY_PKG_DIR / "webapp")\n'
        + '_pypy_gm = getattr(_pypy_heroku, "_pypy_guard", None)\n'
        + "if _pypy_gm is not None:\n"
        + f'    _pypy_orig_cr2 = getattr({class_name}, "client_ready", None)\n'
        + "    async def _pypy_guarded_cr2(self, client=None, db=None):\n"
        + f"        _wrapped_c = _pypy_gm.wrap_client(client, _PYPY_CLASS, _PYPY_PACKAGE, _PYPY_DATA_DIR, {sig_status!r})\n"
        + "        if _wrapped_c is not None:\n"
        + "            self.client = _wrapped_c\n"
        + "        if callable(_pypy_orig_cr2):\n"
        + "            return await _pypy_orig_cr2(self, _wrapped_c, db)\n"
        + f"    {class_name}.client_ready = _pypy_guarded_cr2\n"
        + "del _pypy_load_ram_codes, _pypy_codes\n"
    )


def _render_shim(manifest: dict, package: str, sig_status: str = "unsigned") -> str:
    prot_meta = manifest.get("protected")
    if isinstance(prot_meta, dict):
        return _render_protected_shim(manifest, package, prot_meta, sig_status=sig_status)

    meta = "\n".join(manifest["metadata"])
    if meta:
        meta += "\n"
    version_repr = manifest.get("version_repr")
    version_line = f"__version__ = {version_repr}\n" if version_repr else ""
    class_name = manifest["class"]
    entry_stem = manifest["entry"][:-3]

    return (
        "# This file is generated by PypyLoader. Do not edit it manually.\n"
        + meta
        + version_line
        + "import importlib as _pypy_importlib\n"
        + "import pathlib as _pypy_pathlib\n"
        + "import sys as _pypy_sys\n"
        + "import heroku as _pypy_heroku\n"
        + "from .. import loader as _pypy_loader\n"
        + f"_PYPY_PACKAGE = {package!r}\n"
        + f"_PYPY_ENTRY = {entry_stem!r}\n"
        + f"_PYPY_CLASS = {class_name!r}\n"
        + '_PYPY_BASE = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy"\n'
        + "_PYPY_PKG_DIR = _PYPY_BASE / _PYPY_PACKAGE\n"
        + _integrity_checks(manifest)
        + '_PYPY_DATA_DIR = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy_data" / _PYPY_CLASS\n'
        + "_PYPY_DATA_DIR.mkdir(parents=True, exist_ok=True)\n"
        + '_PYPY_LIBS_DIR = _PYPY_PKG_DIR / "libs"\n'
        + "if _PYPY_LIBS_DIR.is_dir():\n"
        + "    _pypy_libs_str = str(_PYPY_LIBS_DIR)\n"
        + "    if _pypy_libs_str not in _pypy_sys.path:\n"
        + "        _pypy_sys.path.append(_pypy_libs_str)\n"
        + "_pypy_base_str = str(_PYPY_BASE)\n"
        + "if _pypy_base_str not in _pypy_heroku.__path__:\n"
        + "    _pypy_heroku.__path__.append(_pypy_base_str)\n"
        + "_pypy_importlib.invalidate_caches()\n"
        + '_pypy_pkg = _pypy_importlib.import_module("heroku.{}".format(_PYPY_PACKAGE))\n'
        + "_pypy_pkg.DATA_DIR = _PYPY_DATA_DIR\n"
        + _pack_runtime(manifest)
        + _component_flags(manifest, sig_status)
        + "_pypy_pkg.PACKAGE_DIR = _PYPY_PKG_DIR\n"
        + '_pypy_pkg.ASSETS_DIR = _PYPY_PKG_DIR / "assets"\n'
        + f"_pypy_brand = {manifest.get('brand')!r}\n"
        + "_pypy_pkg.BRAND = _pypy_brand\n"
        + '_pypy_pkg.WEBAPP_DIR = _PYPY_PKG_DIR / "webapp"\n'
        + "_pypy_module = _pypy_importlib.import_module(\n"
        + '    "heroku.{}.{}".format(_PYPY_PACKAGE, _PYPY_ENTRY)\n'
        + ")\n"
        + f"{class_name} = getattr(_pypy_module, _PYPY_CLASS)\n"
        + f'if not hasattr({class_name}, "pypy_data_dir"):\n'
        + f"    {class_name}.pypy_data_dir = _PYPY_DATA_DIR\n"
        + f'if not hasattr({class_name}, "pypy_brand"):\n'
        + f"    {class_name}.pypy_brand = _pypy_brand\n"
        + f'if not hasattr({class_name}, "pypy_brand_html"):\n'
        + f'    {class_name}.pypy_brand_html = lambda self: (_pypy_brand.get("footer") or _pypy_brand.get("badge") or _pypy_brand.get("name") or "") if isinstance(_pypy_brand, dict) else ""\n'
        + '_pypy_wa_srv = getattr(_pypy_heroku, "_pypy_webapp_server", None)\n'
        + 'if _pypy_wa_srv is not None and (_PYPY_PKG_DIR / "webapp" / "index.html").is_file():\n'
        + f'    {class_name}.pypy_webapp = _pypy_wa_srv.register_app(_PYPY_CLASS, _PYPY_PKG_DIR / "webapp")\n'
        + '_pypy_gm = getattr(_pypy_heroku, "_pypy_guard", None)\n'
        + "if _pypy_gm is not None:\n"
        + f'    _pypy_orig_cr = getattr({class_name}, "client_ready", None)\n'
        + "    async def _pypy_guarded_cr(self, client=None, db=None):\n"
        + f"        _wrapped_c = _pypy_gm.wrap_client(client, _PYPY_CLASS, _PYPY_PACKAGE, _PYPY_DATA_DIR, {sig_status!r})\n"
        + "        if _wrapped_c is not None:\n"
        + "            self.client = _wrapped_c\n"
        + "        if callable(_pypy_orig_cr):\n"
        + "            return await _pypy_orig_cr(self, _wrapped_c, db)\n"
        + f"    {class_name}.client_ready = _pypy_guarded_cr\n"
    )


def _referenced_packages() -> set[str] | None:
    modules_dir = pathlib.Path(loader.LOADED_MODULES_DIR)
    refs: set[str] = set()
    seen_any = False
    try:
        paths = sorted(modules_dir.glob("*.py"))
    except OSError:
        return None
    for path in paths:
        seen_any = True
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        refs.update(_PACKAGE_REF_RE.findall(text))
    return refs if seen_any else None


def _find_orphans(
    keep=(), grace: float = 0.0, include_rollbacks: bool = False
) -> list[pathlib.Path] | None:
    base = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
    if not base.is_dir():
        return []
    refs = _referenced_packages()
    if refs is None:
        return None
    protected = set(refs) | set(keep)
    if not include_rollbacks:
        protected |= _protected_rollback_packages(refs)

    now = time.time()
    result: list[pathlib.Path] = []
    for child in sorted(base.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if not child.name.startswith(PACKAGE_PREFIX) or child.name in protected:
            continue
        try:
            age = now - child.stat().st_mtime
        except OSError:
            continue
        if age < grace:
            continue
        result.append(child)
    return result


def _cleanup_orphans(
    keep=(), grace: float = 0.0, include_rollbacks: bool = False
) -> list[str] | None:
    orphans = _find_orphans(keep, grace, include_rollbacks=include_rollbacks)
    if orphans is None:
        return None
    removed: list[str] = []
    for path in orphans:
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            removed.append(path.name)
    if include_rollbacks:
        state = _load_state()
        changed = False
        for rec in state.get("modules", {}).values():
            if isinstance(rec, dict) and rec.get("previous") is not None:
                prev_pkg = rec["previous"].get("package")
                if prev_pkg in removed:
                    rec["previous"] = None
                    changed = True
        if changed:
            _save_state(state)
    return removed


def _format_sig_line(sig_result: dict) -> str:
    status = sig_result.get("status")
    extras: list[str] = []
    if sig_result.get("signed_at"):
        extras.append(f"подписан <code>{utils.escape_html(sig_result['signed_at'])}</code>")
    if sig_result.get("expires_at"):
        rem = sig_result.get("expires_in_seconds")
        if status == "expired":
            extras.append(
                f"истёк <code>{utils.escape_html(sig_result['expires_at'])}</code>"
            )
        elif isinstance(rem, (int, float)) and rem <= EXPIRY_WARN_SECONDS:
            extras.append(
                f"⚠️ до <code>{utils.escape_html(sig_result['expires_at'])}</code> "
                f"({_format_duration_short(rem)})"
            )
        elif isinstance(rem, (int, float)):
            extras.append(
                f"до <code>{utils.escape_html(sig_result['expires_at'])}</code> "
                f"({_format_duration_short(rem)})"
            )
        else:
            extras.append(f"до <code>{utils.escape_html(sig_result['expires_at'])}</code>")
    if sig_result.get("future_signed_at"):
        extras.append("⚠️ дата в будущем")

    extra_line = ("\n  " + " | ".join(extras)) if extras else ""
    rev_hint = ""
    if sig_result.get("revoke_url"):
        rev_hint = f"\n  <i>Список отзыва:</i> <code>{utils.escape_html(sig_result['revoke_url'])}</code>"

    if status == "trusted":
        return (
            f"✅ <b>Подпись:</b> подтверждена "
            f"(<code>{utils.escape_html(sig_result['owner'])}</code>, "
            f"ключ <code>{utils.escape_html(sig_result['key_id'])}</code>)"
            + extra_line
            + rev_hint
        )
    if status == "valid_untrusted":
        return (
            f"🔐 <b>Подпись:</b> валидна, но ключ не в доверенных "
            f"(заявлен <code>{utils.escape_html(sig_result['owner'])}</code>, "
            f"ключ <code>{utils.escape_html(sig_result['key_id'])}</code>)"
            + extra_line
            + rev_hint
            + f"\n<i>Добавить в доверенные:</i> "
            f"<code>.pypytrust add {utils.escape_html(sig_result['owner'])} "
            f"{utils.escape_html(sig_result['public_key'])}</code>"
        )
    if status == "revoked":
        return (
            f"⛔ <b>Подпись: КЛЮЧ ОТОЗВАН</b> "
            f"(<code>{utils.escape_html(sig_result.get('owner', '?'))}</code>, "
            f"ключ <code>{utils.escape_html(sig_result.get('key_id', '?'))}</code>): "
            f"<code>{utils.escape_html(sig_result.get('reason', 'ключ отозван'))}</code>"
            + extra_line
        )
    if status == "expired":
        return (
            f"⌛ <b>Подпись ИСТЕКЛА</b> "
            f"(<code>{utils.escape_html(sig_result.get('owner', '?'))}</code>, "
            f"ключ <code>{utils.escape_html(sig_result.get('key_id', '?'))}</code>)"
            + extra_line
            + rev_hint
        )
    if status == "invalid":
        return (
            f"❌ <b>Подпись НЕДЕЙСТВИТЕЛЬНА:</b> "
            f"<code>{utils.escape_html(sig_result.get('reason', 'архив изменён'))}</code>"
        )
    return "⚪ <b>Подпись:</b> архив без цифровой подписи"


# BEGIN SHARED UPDATES
_BU_REPO = "qrrrv/pypy_builder"
_BU_API = "https://api.github.com/repos/" + _BU_REPO + "/releases/"
_BU_SITE = "https://github.com/" + _BU_REPO + "/releases/"
_BU_INTERVAL = 24 * 3600
_BU_MODES = {"ask": "Спрашивать перед установкой", "auto": "Обновлять автоматически", "off": "Отключить"}
_BU_LIMIT = 20 * 1024 * 1024


def _bu_version(text):
    if not isinstance(text, str) or not re.fullmatch(r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", text, re.ASCII):
        raise ValueError("Нужна версия вида 0.10.1")
    return tuple(map(int, text.split(".")))


def _bu_validate_url(url, host):
    parsed = urllib.parse.urlsplit(url)
    allowed = {host}
    if host == "github.com":
        allowed.update({"release-assets.githubusercontent.com", "objects.githubusercontent.com",
                        "github-releases.githubusercontent.com"})
    if parsed.scheme != "https" or parsed.netloc not in allowed:
        raise ValueError("Недопустимый адрес загрузки обновления")


def _bu_fetch(url, limit, host):
    class Redirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _bu_validate_url(newurl, host)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    _bu_validate_url(url, host)
    request = urllib.request.Request(url, headers={"User-Agent": "PypyBuilder-Updates"})
    with urllib.request.build_opener(Redirect()).open(request, timeout=15) as result:
        _bu_validate_url(result.geturl(), host)
        raw = result.read(limit + 1)
        if result.status != 200 or not raw or len(raw) > limit:
            raise ValueError("Неверный размер ответа GitHub")
        return raw


def _bu_release(version=None):
    if version is not None:
        _bu_version(version)
    url = _BU_API + ("tags/v" + version if version else "latest")
    doc = json.loads(_bu_fetch(url, 512 * 1024, "api.github.com"))
    if not isinstance(doc, dict) or doc.get("draft") is not False or doc.get("prerelease") is not False:
        raise ValueError("Ожидается опубликованный стабильный релиз")
    tag = doc.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v") or (version and tag != "v" + version):
        raise ValueError("Неверный тег GitHub")
    _bu_version(tag[1:])
    if doc.get("html_url") != _BU_SITE + "tag/" + tag:
        raise ValueError("Другой источник обновления")
    filename = "pypy_builder_" + tag + ".zip"
    assets = [a for a in doc.get("assets", []) if isinstance(a, dict) and a.get("name") == filename]
    if len(assets) != 1:
        raise ValueError("В релизе отсутствует однозначный ZIP билдера")
    item = assets[0]
    target = _BU_SITE + "download/" + tag + "/" + filename
    digest, size = item.get("digest"), item.get("size")
    if (item.get("browser_download_url") != target or item.get("state") != "uploaded"
            or not isinstance(digest, str) or not re.fullmatch("sha256:[0-9a-f]{64}", digest)
            or type(size) is not int or not 0 < size <= _BU_LIMIT):
        raise ValueError("Не удалось подтвердить адрес, размер и SHA-256 релиза")
    notes = str(doc.get("body") or doc.get("name") or "").strip()
    return dict(version=tag[1:], url=target, sha=digest[7:], size=size,
                notes=notes[:1900] + ("…" if len(notes) > 1900 else ""))


def _bu_files(release):
    raw = _bu_fetch(release["url"], release["size"], "github.com")
    if len(raw) != release["size"] or hashlib.sha256(raw).hexdigest() != release["sha"]:
        raise ValueError("SHA-256 архива не совпадает с GitHub")
    files, seen = {}, set()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 500 or sum(e.file_size for e in entries) > 64 * 1024 * 1024:
            raise ValueError("Превышен лимит распаковки")
        for entry in entries:
            name = entry.filename.rstrip("/")
            parts = name.split("/")
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if (parts[0] != "pypy_builder" or any(part in {"", ".", "..", ".git"} for part in parts)
                    or "\\" in name or ":" in name or name.casefold() in seen or entry.flag_bits & 1
                    or kind not in {0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG}
                    or entry.file_size > 16 * 1024 * 1024):
                raise ValueError("Небезопасный путь или запись ZIP")
            seen.add(name.casefold())
            if entry.is_dir():
                continue
            if len(parts) < 2:
                raise ValueError("Нет имени файла")
            rel = "/".join(parts[1:])
            files[rel] = archive.read(entry)
    required = {"pypy_build.py", "pypy_sdk.py", "pypy_preview.py", "PypyLoader.py"}
    if not required.issubset(files):
        raise ValueError("Неполная сборка PypyBuilder")
    if _bu_script_version(files["pypy_build.py"]) != release["version"]:
        raise ValueError("Версия архива расходится с тегом")
    for rel, data in files.items():
        if "/" not in rel and rel.endswith(".py"):
            compile(data, rel, "exec", dont_inherit=True)
    return files


def _bu_script_version(src):
    match = re.search(rb"""^TOOL_VERSION\s*=\s*['"]([0-9.]+)['"]""", src[:8192], re.M)
    if not match:
        raise ValueError("Не определена версия pypy_build.py")
    version = match[1].decode()
    _bu_version(version)
    return version


def _bu_read(path):
    if not path.exists():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("Повреждены настройки обновления")
    return doc


def _bu_write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = pathlib.Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.chmod(temp, mode)
            handle.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _bu_save(path, state):
    _bu_write(path, json.dumps(state, ensure_ascii=False, indent=2).encode())


def _bu_cli_config(root):
    override = os.environ.get("PYPY_CONFIG")
    folder = (pathlib.Path(override).expanduser().resolve().parent if override else
              pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config") / "pypy_builder")
    key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:20]
    return folder / ("updates-" + key + ".json")


def _bu_managed(name):
    if "/" in name:
        return name.split("/")[0] in {"tools", "dist", "example", "example_sdk", "example_components", "tests"}
    return (re.fullmatch(r"pypy_[a-z0-9_]+\.py", name) or name in {
        "pypy", "PypyLoader.py", "PypyLoader.wrapper.pypy", "README.md", "CHANGES.txt",
        "FEATURES.md", "COMPONENTS.md", "SDK.md", "ИНСТРУКЦИЯ.md", "LICENSE"})


def _bu_plan(root, current, release, files):
    if root != root.resolve() or (root / ".git").exists() or root in {pathlib.Path.home(), root.parent}:
        raise ValueError("Для автоматического обновления нужна отдельная папка распакованного билдера без .git")
    if _bu_version(current) >= _bu_version(release["version"]):
        raise ValueError("Понижение версии запрещено")
    # Keep local projects, edited samples, and unknown files. Identify edits against
    # the previous official ZIP, not against a locally writable file list.
    previous = _bu_files(_bu_release(current))
    changes, kept = [], []
    for name in sorted(files, key=lambda n: (n == "pypy_build.py", n)):
        if not _bu_managed(name):
            continue
        path = root / name
        if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Необычный путь в папке билдера")
        old = path.read_bytes() if path.exists() else None
        if old == files[name]:
            continue
        if old is not None and old != previous.get(name):
            if "/" in name and not name.startswith("tools/"):
                kept.append(name)
                continue
            raise ValueError("Локальные правки в " + name + ". Сохрани их и обнови вручную")
        mode = stat.S_IMODE(path.stat().st_mode) & 0o777 if old is not None else (
            0o755 if name in {"pypy", "pypy_build.py"} else 0o644)
        changes.append((path, old, mode, files[name]))
    return changes, kept


class _BuilderPatch:
    """Hold only a short file transaction. Backups are outside the project."""

    def __init__(self, root, changes):
        self.root, self.changes = root, changes
        self.backup = None
        self.written = []

    def apply(self):
        if not self.changes:
            return
        self.backup = pathlib.Path(tempfile.mkdtemp(prefix=self.root.name + "_backup_", dir=self.root.parent))
        try:
            for path, old, mode, new in self.changes:
                if path.resolve() != path or path.is_symlink() or (path.read_bytes() if path.exists() else None) != old:
                    raise ValueError("Файлы изменились во время обновления")
                if old is not None:
                    _bu_write(self.backup / path.relative_to(self.root), old, mode)
                _bu_write(path, new, mode)
                self.written.append((path, old, mode, new))
        except BaseException:
            self.rollback()
            raise

    def rollback(self):
        while self.written:
            path, old, mode, new = self.written.pop()
            if path.resolve() != path or path.read_bytes() != new:
                raise ValueError("Файл изменился после обновления. Используй резервную копию")
            if old is None:
                path.unlink()
            else:
                _bu_write(path, old, mode)


def _bu_newer(version, current):
    return _bu_version(version) > _bu_version(current)


def _bu_due(state):
    return (state.get("mode") in ("ask", "auto")
            and not 0 <= time.time() - state.get("checked", 0) < _BU_INTERVAL)
# END SHARED UPDATES


def _find_builder_script() -> pathlib.Path | None:
    env_path = os.environ.get("PYPY_BUILDER_PATH")
    candidates: list[pathlib.Path] = []
    if env_path:
        configured = pathlib.Path(env_path).expanduser()
        return configured.resolve() if configured.is_file() else None
    here = pathlib.Path(globals().get("__file__") or "PypyLoader.py").resolve().parent
    candidates.extend(
        [
            here / "pypy_build.py",
            pathlib.Path.cwd() / "pypy_build.py",
            pathlib.Path.home() / "pypy_builder" / "pypy_build.py",
        ]
    )
    existing = [p for p in candidates if p.is_file()]
    # Не запускаем кандидатов для определения версии.
    return max(existing, key=_builder_version).resolve() if existing else None


def _builder_version(path: pathlib.Path) -> tuple[int, ...]:
    try:
        with path.open(encoding="utf-8-sig") as src:
            match = re.search(r"""^TOOL_VERSION\s*=\s*["'](\d+\.\d+\.\d+)["']""", src.read(8192), re.M)
        if match:
            return tuple(map(int, match[1].split(".")))
    except (OSError, UnicodeError):
        pass
    return (0, 0, 0)


def _build_args(raw: str, *, doctor: bool = False) -> tuple[pathlib.Path, set[str]]:
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ValueError("Проверь кавычки вокруг пути") from exc
    allowed = {"--bundle-deps", "--embed-assets"} if doctor else {"--bundle-deps", "--embed-assets", "--install", "--optimize", "--protect", "--watermark"}
    flags = {t for t in tokens if t.startswith("--")}
    if flags - allowed:
        raise ValueError("Неизвестный параметр " + sorted(flags - allowed)[0])
    path = " ".join(t for t in tokens if t not in flags).strip()
    if not path:
        raise ValueError("Укажи папку модуля или .py")
    return pathlib.Path(path).expanduser().resolve(), flags



# --- Каталог (Витрина) и нативный Rich Message рендерер PypyHub (v1.5.0) ----
class _Markup(str):
    """Помечает уже экранированный HTML/Rich-фрагмент."""


def _rich_format(template: str, **values) -> _Markup:
    safe = {
        name: value if isinstance(value, _Markup) else _html_escape(str(value), quote=True)
        for name, value in values.items()
    }
    return _Markup(template.format(**safe))


def _panel_icon(key: str, use_emoji: bool = True) -> _Markup:
    entry = PANEL_TG_EMOJI_MAP.get(key)
    if not entry:
        return _Markup("")
    emoji_id, fallback = entry
    if use_emoji:
        return _Markup(f"<tg-emoji emoji-id={emoji_id}>{fallback}</tg-emoji>")
    return _Markup(fallback)


def _short_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def _normalize_catalog_repo_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        cleaned = cleaned[1:-1].strip()
    if "://" not in cleaned and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cleaned):
        cleaned = f"https://github.com/{cleaned}"
    safe = _validate_http_url(cleaned).rstrip("/")
    if safe.endswith(".git"):
        safe = safe[:-4]
    target = _parse_github_repo_target(safe)
    if target.get("kind") != "repo":
        raise ValueError("укажи ссылку на GitHub-репозиторий (например, https://github.com/user/repo)")
    return safe


def _format_ver_short(version_repr: str | None) -> str:
    if not version_repr:
        return "—"
    s = str(version_repr).strip()
    try:
        parsed = ast.literal_eval(s)
        if isinstance(parsed, (tuple, list)):
            return "v" + ".".join(str(x) for x in parsed)
        if isinstance(parsed, str):
            return parsed if parsed.startswith("v") else f"v{parsed}"
    except Exception:
        pass
    return s if s.startswith("v") else f"v{s}"


def _fetch_catalog_repo_sync(repo_url: str) -> tuple[list[dict], str | None]:
    """Сканирует GitHub-репозиторий для витрины: pypy.json -> full.txt -> Contents API."""
    try:
        target = _parse_github_repo_target(repo_url)
    except ValueError as exc:
        return [], str(exc)
    if target.get("kind") != "repo":
        return [], "не ссылка на GitHub-репозиторий"

    owner = target["owner"]
    repo = target["repo"]
    branch = target.get("branch")
    subpath = target.get("subpath", "")
    prefix = f"{subpath.strip('/')}/" if subpath.strip("/") else ""
    branches = [branch] if branch else ["main", "master"]
    repo_label = f"{owner}/{repo}"

    def _make_item(
        mod_name: str,
        *,
        download_url: str,
        install_url: str,
        version: str | None = None,
        developer: str = "",
        description: str = "",
        banner: str | None = None,
        commands: list[str] | None = None,
        tags: list[str] | None = None,
        has_native: bool = False,
        brand: dict | None = None,
        webapp: dict | None = None,
    ) -> dict:
        return {
            "id": _short_id(f"{repo_url}::{mod_name}"),
            "name": mod_name,
            "class": mod_name,
            "repo_url": repo_url,
            "repo_label": repo_label,
            "install_url": install_url,
            "download_url": download_url,
            "version": version,
            "developer": developer or f"@{owner}",
            "description": (description or "").strip()[:220],
            "banner": banner if (isinstance(banner, str) and banner.startswith("https://")) else "",
            "commands": [str(c) for c in (commands or []) if str(c).strip()][:10],
            "tags": [str(t) for t in (tags or []) if str(t).strip()][:6],
            "has_native": bool(has_native),
            "brand": brand if isinstance(brand, dict) else None,
            "webapp": webapp if isinstance(webapp, dict) else None,
        }

    # 1. pypy.json (быстро, богатое описание для витрины)
    for br in branches:
        m_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{REPO_MANIFEST_NAME}"
        try:
            raw = _download_url_sync(m_url, timeout=8.0, max_bytes=MAX_REPO_META_BYTES)
            doc = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        modules_map = doc.get("modules")
        items: list[dict] = []
        if isinstance(modules_map, dict) and modules_map:
            for mname, entry in modules_map.items():
                if not isinstance(entry, dict):
                    continue
                chosen = None
                is_native = False
                for key in ("native", "pypy", "wrapper", "py", "file", "url"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        chosen = _safe_repo_rel_url(
                            GITHUB_RAW_BASE, owner, repo, br, prefix, val
                        )
                        is_native = key in {"native", "pypy"} or (
                            chosen is not None and chosen.lower().endswith(".pypy")
                        )
                        if chosen:
                            break
                if not chosen:
                    continue
                banner_val = entry.get("banner")
                banner_url = (
                    _safe_repo_rel_url(GITHUB_RAW_BASE, owner, repo, br, prefix, banner_val)
                    if isinstance(banner_val, str) and banner_val.strip()
                    else ""
                )
                inst_u = f"{repo_url}#{mname}" if len(modules_map) > 1 else repo_url
                items.append(
                    _make_item(
                        str(mname),
                        download_url=chosen,
                        install_url=inst_u,
                        version=entry.get("version"),
                        developer=str(entry.get("developer") or f"@{owner}"),
                        description=str(entry.get("description") or ""),
                        banner=banner_url,
                        commands=entry.get("commands") if isinstance(entry.get("commands"), list) else [],
                        tags=entry.get("tags") if isinstance(entry.get("tags"), list) else [],
                        has_native=is_native,
                        brand=entry.get("brand") if isinstance(entry.get("brand"), dict) else None,
                        webapp=entry.get("webapp") if isinstance(entry.get("webapp"), dict) else None,
                    )
                )
        else:
            chosen = _parse_repo_manifest_json(
                raw, owner=owner, repo=repo, branch=br, prefix=prefix
            )
            if chosen:
                mname = str(doc.get("name") or doc.get("class") or repo)
                banner_val = doc.get("banner")
                banner_url = (
                    _safe_repo_rel_url(GITHUB_RAW_BASE, owner, repo, br, prefix, banner_val)
                    if isinstance(banner_val, str) and banner_val.strip()
                    else ""
                )
                items.append(
                    _make_item(
                        mname,
                        download_url=chosen,
                        install_url=repo_url,
                        version=doc.get("version"),
                        developer=str(doc.get("developer") or f"@{owner}"),
                        description=str(doc.get("description") or ""),
                        banner=banner_url,
                        commands=doc.get("commands") if isinstance(doc.get("commands"), list) else [],
                        tags=doc.get("tags") if isinstance(doc.get("tags"), list) else [],
                        has_native=chosen.lower().endswith(".pypy") and not chosen.lower().endswith(".wrapper.pypy"),
                    )
                )
        if items:
            return items, None

    # 2. full.txt (работает сразу для репо вроде qrrrv/MOGGBattle!)
    for br in branches:
        idx_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{prefix}{REPO_INDEX_NAME}"
        try:
            raw_idx = _download_url_sync(idx_url, timeout=8.0, max_bytes=MAX_REPO_META_BYTES)
        except Exception:
            continue
        names = _parse_full_txt_names(raw_idx)
        if not names:
            continue
        items = []
        for mod_name in names[:12]:
            chosen = None
            is_native = False
            for rel_cand in (
                f"{prefix}{mod_name}.pypy",
                f"{prefix}dist/{mod_name}.pypy",
                f"{prefix}{mod_name}.py",
                f"{prefix}{mod_name}.wrapper.pypy",
            ):
                cand_url = f"{GITHUB_RAW_BASE}/{owner}/{repo}/{br}/{rel_cand}"
                if _url_exists_sync(cand_url, timeout=6.0):
                    chosen = cand_url
                    is_native = rel_cand.endswith(".pypy") and not rel_cand.endswith(".wrapper.pypy")
                    break
            if not chosen:
                continue
            inst_u = f"{repo_url}#{mod_name}" if len(names) > 1 else repo_url
            items.append(
                _make_item(
                    mod_name,
                    download_url=chosen,
                    install_url=inst_u,
                    description=f"Модуль из репозитория {repo_label}",
                    has_native=is_native,
                )
            )
        if items:
            return items, None

    # 3. GitHub Contents API (корень + dist/) — подхватит, например, pypy_builder/dist/PypyDemo.pypy
    query = f"?ref={urllib.parse.quote(branch)}" if branch else ""
    base_contents = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{subpath.strip('/')}{query}"
    try:
        raw_contents = _download_url_sync(
            base_contents,
            timeout=10.0,
            max_bytes=MAX_API_BYTES,
            accept="application/vnd.github+json",
        )
        root_items = json.loads(raw_contents.decode("utf-8"))
        if isinstance(root_items, list):
            all_items = list(root_items)
            has_dist = any(
                isinstance(i, dict)
                and i.get("type") == "dir"
                and str(i.get("name") or "").lower() == "dist"
                for i in root_items
            )
            if has_dist:
                dist_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{prefix}dist{query}"
                try:
                    raw_dist = _download_url_sync(
                        dist_url,
                        timeout=8.0,
                        max_bytes=MAX_API_BYTES,
                        accept="application/vnd.github+json",
                    )
                    dist_items = json.loads(raw_dist.decode("utf-8"))
                    if isinstance(dist_items, list):
                        all_items.extend(dist_items)
                except Exception:
                    pass

            by_stem: dict[str, tuple[int, str, str, bool]] = {}
            for item in all_items:
                if not isinstance(item, dict) or item.get("type") != "file":
                    continue
                fname = str(item.get("name") or "")
                dl = str(item.get("download_url") or "")
                lname = fname.lower()
                if not fname or not dl:
                    continue
                if lname.endswith(".pypy") and not lname.endswith(".wrapper.pypy"):
                    stem = fname[:-5]
                    prio, is_nat = 30, True
                elif lname.endswith(".wrapper.pypy"):
                    stem = fname[: -len(".wrapper.pypy")]
                    prio, is_nat = 15, False
                elif lname.endswith(".py") and lname not in IGNORED_REPO_PY and not lname.startswith("test_"):
                    stem = fname[:-3]
                    prio, is_nat = 10, False
                else:
                    continue
                if stem.lower() == "pypyloader":
                    continue
                prev = by_stem.get(stem.lower())
                if prev is None or prio > prev[0]:
                    by_stem[stem.lower()] = (prio, stem, dl, is_nat)

            if by_stem:
                items = [
                    _make_item(
                        stem,
                        download_url=dl,
                        install_url=dl if len(by_stem) > 1 else repo_url,
                        description=f"Пакет из {repo_label}",
                        has_native=is_nat,
                    )
                    for _, stem, dl, is_nat in sorted(by_stem.values(), key=lambda x: (-x[0], x[1].lower()))[:10]
                ]
                return items, None
    except Exception:
        pass

    return [], "не найдены pypy.json, full.txt или .pypy/.py файлы"


def _refresh_catalog_sync(state: dict, *, force: bool = False) -> tuple[list[dict], list[str]]:
    """Обновляет кэш витрины по всем подключённым GitHub-репозиториям."""
    repos = state.get("catalog_repos") or []
    cache = state.setdefault("catalog_cache", {})
    now = int(time.time())
    changed = False
    all_items: list[dict] = []
    errors: list[str] = []

    for repo_url in repos:
        rec = cache.get(repo_url)
        fresh = (
            not force
            and isinstance(rec, dict)
            and isinstance(rec.get("items"), list)
            and (now - int(rec.get("fetched_at") or 0)) < CATALOG_CACHE_TTL
        )
        if fresh:
            items = rec["items"]
            err = rec.get("error")
        else:
            items, err = _fetch_catalog_repo_sync(repo_url)
            cache[repo_url] = {
                "fetched_at": now,
                "items": items,
                "error": err,
            }
            changed = True
        all_items.extend(items)
        if err:
            errors.append(f"{repo_url}: {err}")

    if changed:
        _save_state(state)
    return all_items, errors


def _get_installed_panel_items(state: dict) -> list[dict]:
    """Собирает список активных нативных .pypy для отображения в Rich-панели."""
    base = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
    refs = _referenced_packages()
    modules_state = state.get("modules", {})
    result: list[dict] = []

    if base.is_dir():
        for child in sorted(base.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            if refs is not None and child.name not in refs:
                continue
            marker = child / MARKER_NAME
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict) or not data.get("sha256"):
                continue
            cls_name = str(data.get("class") or "?")
            mod_name = str(data.get("name") or cls_name)
            rec = modules_state.get(cls_name)
            if not isinstance(rec, dict) or rec.get("package") != child.name:
                rec = {
                    "class": cls_name,
                    "name": mod_name,
                    "package": child.name,
                    "sha256": str(data.get("sha256") or ""),
                    "entry": str(data.get("entry") or "main.py"),
                    "version_repr": data.get("version_repr"),
                    "update_url": data.get("update_url"),
                    "pinned": False,
                    "signature_status": "unsigned",
                    "previous": None,
                }
            badges: list[str] = []
            sig_kid = rec.get("signature_key_id")
            sig_pub = rec.get("signature_pubkey")
            if isinstance(sig_kid, str) and sig_kid and _lookup_revoked(state, sig_kid, sig_pub):
                badges.append("⛔")
            elif rec.get("signature_status") == "trusted":
                badges.append("✅")
            elif rec.get("signature_status") == "valid_untrusted":
                badges.append("🔐")
            sig_exp = rec.get("signature_expires_at")
            if isinstance(sig_exp, str) and sig_exp:
                try:
                    if time.time() > _parse_iso_utc(sig_exp).timestamp():
                        badges.append("⌛")
                except ValueError:
                    pass
            if rec.get("protected") or data.get("protected"):
                badges.append("🔒")
            if rec.get("pinned"):
                badges.append("📌")
            if rec.get("update_url"):
                badges.append("🔄")
            if isinstance(rec.get("previous"), dict):
                badges.append("⏪")

            result.append(
                {
                    "id": _short_id(cls_name),
                    "class": cls_name,
                    "name": mod_name,
                    "version": _format_ver_short(rec.get("version_repr")),
                    "badges": "".join(badges),
                    "rec": rec,
                }
            )
    return result


def _panel_header(close_action: str, subtitle: str, use_emoji: bool) -> _Markup:
    return _rich_format(
        '<tg-button-row align="right">'
        '<tg-button type="callback_data" data="pypyui_{act}">{x}</tg-button>'
        "</tg-button-row>\n"
        "<aside><b>{title}</b><cite>{sub}</cite></aside>",
        act=close_action,
        x=_panel_icon("close", use_emoji),
        title=PANEL_TITLE,
        sub=subtitle,
    )


def _panel_nav(active: str, mod_cnt: int, cat_cnt: int, use_emoji: bool) -> _Markup:
    m_lbl = f"• Модули ({mod_cnt})" if active == "modules" else f"Модули ({mod_cnt})"
    c_lbl = f"• Витрина ({cat_cnt})" if active == "catalog" else f"Витрина ({cat_cnt})"
    t_lbl = "• 📊 Топ" if active == "top" else "📊 Топ"
    l_lbl = "• Лог" if active == "log" else "Лог"
    return _rich_format(
        '<tg-button-row align="center">'
        '<tg-button type="callback_data" data="pypyui_tab_modules">{m_lbl}</tg-button>'
        '<tg-button type="callback_data" data="pypyui_tab_catalog">{c_lbl}</tg-button>'
        '<tg-button type="callback_data" data="pypyui_tab_top">{t_lbl}</tg-button>'
        '<tg-button type="callback_data" data="pypyui_tab_log">{hist} {l_lbl}</tg-button>'
        '<tg-button type="callback_data" data="pypyui_tab_settings">{gear}</tg-button>'
        "</tg-button-row>",
        m_lbl=m_lbl,
        c_lbl=c_lbl,
        t_lbl=t_lbl,
        l_lbl=l_lbl,
        hist=_panel_icon("history", use_emoji),
        gear=_panel_icon("settings", use_emoji),
    )


def _render_panel_top(state: dict, installed_cnt: int, catalog_cnt: int, *, status_text: str = "") -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    snap = _collect_pypytop_snapshot(state)
    wa_srv = _get_webapp_server()
    header = _panel_header(
        "tab_modules",
        f"PypyTop • RAM {snap['rss_mb']:.1f} МБ • Диск {_human_size(snap['total_disk'])}",
        use_emoji,
    )
    parts: list[_Markup] = [header]

    guard_mode = state.get("guard_mode", "untrusted")
    wa_s = f"порт {wa_srv.port}" if wa_srv.running else "выкл"
    parts.append(
        _rich_format(
            "<aside>"
            "🛡 <b>PypyGuard:</b> <code>{gm}</code> (блоков: <b>{ge}</b>) • "
            "🌐 <b>Mini Apps:</b> <code>{wa}</code> • "
            "⚙️ Задач: <b>{tc}</b>"
            "{st}</aside>",
            gm=guard_mode,
            ge=snap["guard_events"],
            wa=wa_s,
            tc=len(snap["tasks"]),
            st=(_rich_format("<br/><i>{s}</i>", s=status_text) if status_text else _Markup("")),
        )
    )

    if snap["rows"]:
        rows = [
            _Markup(
                '<tr><th align="left">Модуль</th>'
                '<th align="center">API/мин</th>'
                '<th align="center">Задачи</th>'
                '<th align="right">DATA</th></tr>'
            )
        ]
        for r in snap["rows"][:8]:
            g_mark = " 🛡" if r["guarded"] else ""
            rows.append(
                _rich_format(
                    "<tr>"
                    "<td><b>{name}</b>{gm}</td>"
                    '<td align="center">{fi} <code>{rpm}</code></td>'
                    '<td align="center"><code>{t}</code></td>'
                    '<td align="right"><code>{ds}</code></td>'
                    "</tr>",
                    name=r["name"],
                    gm=g_mark,
                    fi=r["flood_icon"],
                    rpm=r["rpm"],
                    t=r["tasks"],
                    ds=_human_size(r["data_bytes"]),
                )
            )
        parts.append(_Markup("<table bordered compact>\n" + "\n".join(rows) + "\n</table>"))
    else:
        parts.append(_Markup("<aside><i>Активных .pypy-модулей пока нет.</i></aside>"))

    if snap["tasks"]:
        t_rows = [
            _Markup(
                '<tr><th align="left">Фоновая задача</th>'
                '<th align="left">Модуль</th>'
                '<th align="right">Действие</th></tr>'
            )
        ]
        for tk in snap["tasks"][:6]:
            t_rows.append(
                _rich_format(
                    "<tr>"
                    "<td><code>{nm}</code></td>"
                    "<td><b>{md}</b></td>"
                    '<td align="right"><tg-button type="callback_data" data="pypyui_killt_{tid}" style="danger">🛑 Убить</tg-button></td>'
                    "</tr>",
                    nm=tk["name"],
                    md=tk["module"],
                    tid=tk["id"],
                )
            )
        parts.append(_Markup("<table bordered compact>\n" + "\n".join(t_rows) + "\n</table>"))

    parts.append(
        _Markup(
            '<tg-button-row align="center">'
            '<tg-button type="callback_data" data="pypyui_tab_top">🔄 Обновить</tg-button>'
            '<tg-button type="callback_data" data="pypyui_sync_adv">📢 Объявления</tg-button>'
            "</tg-button-row>"
        )
    )
    parts.append(_panel_nav("top", installed_cnt, catalog_cnt, use_emoji))
    return _Markup("\n".join(parts))


def _render_panel_modules(
    state: dict,
    installed: list[dict],
    catalog_cnt: int,
    *,
    page: int = 0,
    status_text: str = "",
    busy: bool = False,
) -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    show_banners = bool(state.get("ui_show_banners", True))
    ver = ".".join(str(x) for x in __version__)
    header = _panel_header("close", f"PypyLoader v{ver} • Модули: {len(installed)}", use_emoji)
    parts: list[_Markup] = [header]

    if show_banners and PANEL_DEFAULT_BANNER.startswith("https://"):
        parts.append(
            _rich_format('<blockquote><img src="{url}"/></blockquote>', url=PANEL_DEFAULT_BANNER)
        )

    # Подписанные объявления / Kill-Switch от авторов
    dismissed = set(state.get("dismissed_advisories") or [])
    active_advs = [
        a for a in (state.get("advisories") or [])
        if isinstance(a, dict) and a.get("id") not in dismissed
    ]
    for adv in active_advs[:2]:
        icon_lv = "🚨" if adv.get("level") == "critical" else ("⚠️" if adv.get("level") == "warn" else "📢")
        parts.append(
            _rich_format(
                "<aside>{ic} <b>[{mod}]</b> {msg}<br/><i>Подпись: {own}</i></aside>",
                ic=icon_lv,
                mod=adv.get("module", "*"),
                msg=adv.get("message", ""),
                own=adv.get("issuer_owner", "?"),
            )
        )

    orphans = _find_orphans() or []
    strict_s = "ВКЛ" if state.get("strict_signatures") else "ВЫКЛ"
    parts.append(
        _rich_format(
            "<aside>"
            "📦 Активных: <b>{cnt}</b> • 🔐 Ключей: <b>{tk}</b> (отзыв: <b>{rk}</b>) • Strict: <b>{st}</b>"
            "{status_line}"
            "</aside>",
            cnt=len(installed),
            tk=len(state.get("trusted_keys", {})),
            rk=len(state.get("revoked_keys", {})),
            st=strict_s,
            status_line=(
                _rich_format("<br/><i>{s}</i>", s=status_text) if status_text else _Markup("")
            ),
        )
    )

    total_pages = max(1, (len(installed) + PANEL_PAGE_SIZE - 1) // PANEL_PAGE_SIZE)
    cur_page = max(0, min(page, total_pages - 1))
    slice_items = installed[cur_page * PANEL_PAGE_SIZE : (cur_page + 1) * PANEL_PAGE_SIZE]

    if slice_items:
        rows = [
            _Markup(
                '<tr><th align="left">Модуль</th>'
                '<th align="center">Версия</th>'
                '<th align="right">Управление</th></tr>'
            )
        ]
        for item in slice_items:
            badge_s = f" {item['badges']}" if item["badges"] else ""
            rows.append(
                _rich_format(
                    '<tr>'
                    '<td valign="middle"><b>{name}</b>{badges}</td>'
                    '<td align="center" valign="middle"><code>{ver}</code></td>'
                    '<td align="right" valign="middle">'
                    '<tg-button type="callback_data" data="pypyui_m_{mid}">Открыть</tg-button>'
                    "</td></tr>",
                    name=item["name"],
                    badges=badge_s,
                    ver=item["version"],
                    mid=item["id"],
                )
            )
        parts.append(_Markup("<table bordered striped>\n" + "\n".join(rows) + "\n</table>"))
        if total_pages > 1:
            p_btns: list[_Markup] = []
            if cur_page > 0:
                p_btns.append(
                    _rich_format(
                        '<tg-button type="callback_data" data="pypyui_mp_{p}">◀</tg-button>',
                        p=cur_page - 1,
                    )
                )
            p_btns.append(
                _rich_format(
                    '<tg-button type="callback_data" data="pypyui_noop">{a}/{b}</tg-button>',
                    a=cur_page + 1,
                    b=total_pages,
                )
            )
            if cur_page + 1 < total_pages:
                p_btns.append(
                    _rich_format(
                        '<tg-button type="callback_data" data="pypyui_mp_{p}">▶</tg-button>',
                        p=cur_page + 1,
                    )
                )
            parts.append(_Markup('<tg-button-row align="center">' + "".join(p_btns) + "</tg-button-row>"))
    else:
        parts.append(
            _Markup(
                "<aside><i>Пока нет установленных нативных .pypy-модулей.<br/>"
                "Открой <b>Витрину</b> или нажми <b>Установить URL</b> ниже.</i></aside>"
            )
        )

    if not busy:
        act_btns = [
            _rich_format(
                '<tg-button type="switch_inline_query_current_chat" query="{q} ">{lnk} Установить URL</tg-button>',
                q=PANEL_QUERY_INSTALL,
                lnk=_panel_icon("link", use_emoji),
            ),
            _Markup('<tg-button type="callback_data" data="pypyui_updall">🔄 Обновить все</tg-button>'),
        ]
        if orphans:
            act_btns.append(
                _rich_format(
                    '<tg-button type="callback_data" data="pypyui_clean">🧹 ({n})</tg-button>',
                    n=len(orphans),
                )
            )
        parts.append(_Markup('<tg-button-row align="center">' + "".join(act_btns) + "</tg-button-row>"))

    parts.append(_panel_nav("modules", len(installed), catalog_cnt, use_emoji))
    return _Markup("\n".join(parts))


def _render_panel_mod_detail(
    state: dict,
    item: dict,
    *,
    status_text: str = "",
    confirm_purge: bool = False,
) -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    rec = item["rec"]
    cls_name = item["class"]
    header = _panel_header("tab_modules", f"Модуль • {cls_name}", use_emoji)

    sig_st = str(rec.get("signature_status") or "unsigned")
    sig_owner = rec.get("signature_owner") or "—"
    sig_kid = rec.get("signature_key_id") or ""
    if isinstance(sig_kid, str) and sig_kid and _lookup_revoked(state, sig_kid, rec.get("signature_pubkey")):
        sig_text = f"⛔ ОТОЗВАН ({sig_owner})"
    elif sig_st == "trusted":
        sig_text = f"✅ Подтверждена ({sig_owner})"
    elif sig_st == "valid_untrusted":
        sig_text = f"🔐 Не в доверенных ({sig_owner})"
    else:
        sig_text = "⚪ Без подписи"

    upd_url = str(rec.get("update_url") or "")
    has_prev = isinstance(rec.get("previous"), dict)
    pinned = bool(rec.get("pinned"))
    data_dir = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_DATA_ROOT_NAME / cls_name
    sha_short = str(rec.get("sha256") or "")[:14] or "—"

    rows = [
        _rich_format('<tr><th align="left">Класс</th><td align="right"><code>{v}</code></td></tr>', v=cls_name),
        _rich_format('<tr><th align="left">Версия</th><td align="right"><code>{v}</code></td></tr>', v=item["version"]),
        _rich_format('<tr><th align="left">Подпись</th><td align="right">{v}</td></tr>', v=sig_text),
        _rich_format('<tr><th align="left">SHA-256</th><td align="right"><code>{v}</code></td></tr>', v=sha_short),
        _rich_format(
            '<tr><th align="left">Заморозка (pin)</th><td align="right"><b>{v}</b></td></tr>',
            v="Да 📌" if pinned else "Нет",
        ),
        _rich_format(
            '<tr><th align="left">Откат</th><td align="right">{v}</td></tr>',
            v="Доступен ⏪" if has_prev else "Нет снимка",
        ),
    ]
    brand = rec.get("brand") if isinstance(rec.get("brand"), dict) else None
    if brand:
        b_badge = _format_brand_badge_rich(brand, sig_st, use_emoji=use_emoji)
        rows.append(
            _rich_format('<tr><th align="left">Бренд автора</th><td align="right">{v}</td></tr>', v=b_badge)
        )
    if isinstance(rec.get("webapp"), dict):
        rows.append(
            _Markup('<tr><th align="left">Mini App</th><td align="right">🌐 Встроен (<code>webapp/</code>)</td></tr>')
        )
    if upd_url:
        short_u = upd_url if len(upd_url) <= 44 else (upd_url[:41] + "...")
        rows.append(
            _rich_format('<tr><th align="left">Источник</th><td align="right"><code>{v}</code></td></tr>', v=short_u)
        )

    parts: list[_Markup] = [header]
    if status_text:
        parts.append(_rich_format("<aside><i>{s}</i></aside>", s=status_text))

    parts.append(_Markup("<table bordered compact>\n" + "\n".join(rows) + "\n</table>"))
    parts.append(
        _rich_format(
            "<aside><b>DATA_DIR:</b> <code>{dd}</code></aside>",
            dd=str(data_dir),
        )
    )

    mid = item["id"]
    row1: list[_Markup] = []
    if upd_url:
        row1.append(
            _rich_format('<tg-button type="callback_data" data="pypyui_mu_{id}">🔄 Обновить</tg-button>', id=mid)
        )
    if has_prev:
        row1.append(
            _rich_format('<tg-button type="callback_data" data="pypyui_mrb_{id}">⏪ Откатить</tg-button>', id=mid)
        )
    pin_lbl = "📍 Разморозить" if pinned else "📌 Заморозить"
    row1.append(
        _rich_format('<tg-button type="callback_data" data="pypyui_mpin_{id}">{lbl}</tg-button>', id=mid, lbl=pin_lbl)
    )
    parts.append(_Markup('<tg-button-row align="center">' + "".join(row1) + "</tg-button-row>"))

    if confirm_purge:
        parts.append(
            _rich_format(
                '<tg-button-row align="center">'
                '<tg-button type="callback_data" data="pypyui_mrm_{id}" style="danger">{tr} Удалить (сохранить DATA)</tg-button>'
                '<tg-button type="callback_data" data="pypyui_mpurge_{id}" style="danger">💥 Удалить + DATA</tg-button>'
                "</tg-button-row>",
                id=mid,
                tr=_panel_icon("trash", use_emoji),
            )
        )
    else:
        parts.append(
            _rich_format(
                '<tg-button-row align="center">'
                '<tg-button type="callback_data" data="pypyui_tab_modules">◀ Назад</tg-button>'
                '<tg-button type="callback_data" data="pypyui_maskrm_{id}" style="danger">{tr} Удалить</tg-button>'
                "</tg-button-row>",
                id=mid,
                tr=_panel_icon("trash", use_emoji),
            )
        )
    return _Markup("\n".join(parts))


def _render_panel_catalog(
    state: dict,
    catalog_items: list[dict],
    installed: list[dict],
    *,
    page: int = 0,
    status_text: str = "",
    busy: bool = False,
) -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    show_banners = bool(state.get("ui_show_banners", True))
    repos = state.get("catalog_repos") or []
    installed_names = {i["class"].lower() for i in installed}

    header = _panel_header(
        "close",
        f"Витрина • Репо: {len(repos)} • Модулей: {len(catalog_items)}",
        use_emoji,
    )
    parts: list[_Markup] = [header]

    if show_banners and PANEL_DEFAULT_BANNER.startswith("https://"):
        parts.append(
            _rich_format('<blockquote><img src="{url}"/></blockquote>', url=PANEL_DEFAULT_BANNER)
        )

    parts.append(
        _rich_format(
            "<aside><b>🛍 Витрина модулей PypyHub</b><br/>"
            "Ставь модули из подключённых GitHub-репозиториев в один тап."
            "{st}</aside>",
            st=(_rich_format("<br/><i>{s}</i>", s=status_text) if status_text else _Markup("")),
        )
    )

    total_pages = max(1, (len(catalog_items) + PANEL_PAGE_SIZE - 1) // PANEL_PAGE_SIZE)
    cur_page = max(0, min(page, total_pages - 1))
    slice_items = catalog_items[cur_page * PANEL_PAGE_SIZE : (cur_page + 1) * PANEL_PAGE_SIZE]

    if slice_items:
        rows = [
            _Markup(
                '<tr><th align="left">Модуль</th>'
                '<th align="left">Репо</th>'
                '<th align="right">Витрина</th></tr>'
            )
        ]
        for item in slice_items:
            mark = "✅ " if item["class"].lower() in installed_names else ""
            ver_s = _format_ver_short(item.get("version"))
            ver_sub = f" ({ver_s})" if ver_s != "—" else ""
            rows.append(
                _rich_format(
                    '<tr>'
                    '<td valign="middle">{mark}<b>{name}</b>{ver}</td>'
                    '<td valign="middle"><code>{repo}</code></td>'
                    '<td align="right" valign="middle">'
                    '<tg-button type="callback_data" data="pypyui_c_{cid}">Открыть</tg-button>'
                    "</td></tr>",
                    mark=mark,
                    name=item["name"],
                    ver=ver_sub,
                    repo=item["repo_label"],
                    cid=item["id"],
                )
            )
        parts.append(_Markup("<table bordered striped>\n" + "\n".join(rows) + "\n</table>"))
        if total_pages > 1:
            p_btns: list[_Markup] = []
            if cur_page > 0:
                p_btns.append(
                    _rich_format('<tg-button type="callback_data" data="pypyui_cp_{p}">◀</tg-button>', p=cur_page - 1)
                )
            p_btns.append(
                _rich_format(
                    '<tg-button type="callback_data" data="pypyui_noop">{a}/{b}</tg-button>',
                    a=cur_page + 1,
                    b=total_pages,
                )
            )
            if cur_page + 1 < total_pages:
                p_btns.append(
                    _rich_format('<tg-button type="callback_data" data="pypyui_cp_{p}">▶</tg-button>', p=cur_page + 1)
                )
            parts.append(_Markup('<tg-button-row align="center">' + "".join(p_btns) + "</tg-button-row>"))
    else:
        parts.append(
            _Markup(
                "<aside><i>Витрина пока пуста. Нажми <b>🔄 Обновить</b> или добавь свой GitHub-репозиторий.</i></aside>"
            )
        )

    if not busy:
        parts.append(
            _rich_format(
                '<tg-button-row align="center">'
                '<tg-button type="callback_data" data="pypyui_catrefresh">🔄 Обновить</tg-button>'
                '<tg-button type="switch_inline_query_current_chat" query="{q} ">➕ Добавить репо</tg-button>'
                '<tg-button type="callback_data" data="pypyui_tab_repos">📚 Источники ({rc})</tg-button>'
                "</tg-button-row>",
                q=PANEL_QUERY_REPO,
                rc=len(repos),
            )
        )

    parts.append(_panel_nav("catalog", len(installed), len(catalog_items), use_emoji))
    return _Markup("\n".join(parts))


def _render_panel_cat_detail(
    state: dict,
    item: dict,
    is_installed: bool,
    *,
    status_text: str = "",
    audit_text: str = "",
    busy: bool = False,
) -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    show_banners = bool(state.get("ui_show_banners", True))
    header = _panel_header("tab_catalog", f"Витрина • {item['repo_label']}", use_emoji)
    parts: list[_Markup] = [header]

    banner_url = item.get("banner") or ""
    if show_banners and banner_url.startswith("https://"):
        parts.append(_rich_format('<blockquote><img src="{url}"/></blockquote>', url=banner_url))

    ver_s = _format_ver_short(item.get("version"))
    desc = item.get("description") or f"Модуль из репозитория {item['repo_label']}."
    fmt_lbl = "Нативный .pypy" if item.get("has_native") else "Python-модуль (.py)"
    inst_lbl = "✅ Уже установлен" if is_installed else "Не установлен"

    meta_lines = [
        _rich_format("<b>{name}</b> • <code>{ver}</code>", name=item["name"], ver=ver_s),
        _rich_format("<i>{desc}</i>", desc=desc),
        _rich_format("Автор: <code>{dev}</code> • Формат: <b>{fmt}</b>", dev=item["developer"], fmt=fmt_lbl),
        _rich_format("Статус: <b>{st}</b>", st=inst_lbl),
    ]
    if item.get("commands"):
        cmds_s = ", ".join(f".{c}" for c in item["commands"][:8])
        meta_lines.append(_rich_format("Команды: <code>{c}</code>", c=cmds_s))
    c_brand = item.get("brand") if isinstance(item.get("brand"), dict) else None
    if c_brand:
        b_tag = _format_brand_badge_rich(c_brand, "unsigned", use_emoji=use_emoji)
        meta_lines.append(_rich_format("Бренд: <b>{b}</b>", b=b_tag))
        if c_brand.get("tagline"):
            meta_lines.append(_rich_format("<i>{tl}</i>", tl=c_brand["tagline"]))
    if isinstance(item.get("webapp"), dict):
        meta_lines.append(_Markup("Mini App: <b>🌐 Встроен (webapp/)</b>"))
    if item.get("tags"):
        tags_s = " ".join(f"#{t}" for t in item["tags"][:6])
        meta_lines.append(_rich_format("Теги: <code>{t}</code>", t=tags_s))

    parts.append(_Markup("<aside>" + "<br/>".join(meta_lines) + "</aside>"))

    if status_text:
        parts.append(_rich_format("<aside><i>{s}</i></aside>", s=status_text))
    if audit_text:
        parts.append(_rich_format("<aside>{a}</aside>", a=_Markup(audit_text)))

    cid = item["id"]
    if not busy:
        inst_btn = "🔄 Обновить / Переустановить" if is_installed else "⬇️ Установить"
        parts.append(
            _rich_format(
                '<tg-button-row align="center">'
                '<tg-button type="callback_data" data="pypyui_ci_{cid}">{ib}</tg-button>'
                '<tg-button type="callback_data" data="pypyui_ca_{cid}">🔎 Проверить</tg-button>'
                "</tg-button-row>\n"
                '<tg-button-row align="center">'
                '<tg-button type="callback_data" data="pypyui_tab_catalog">◀ К витрине</tg-button>'
                '<tg-button type="url" url="{rurl}">{lnk} GitHub</tg-button>'
                "</tg-button-row>",
                cid=cid,
                ib=inst_btn,
                rurl=item["repo_url"],
                lnk=_panel_icon("link", use_emoji),
            )
        )
    return _Markup("\n".join(parts))


def _render_panel_repos(state: dict, *, status_text: str = "") -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    repos = state.get("catalog_repos") or []
    cache = state.get("catalog_cache") or {}
    header = _panel_header("tab_catalog", f"Источники витрины ({len(repos)})", use_emoji)
    parts: list[_Markup] = [header]

    if status_text:
        parts.append(_rich_format("<aside><i>{s}</i></aside>", s=status_text))

    if repos:
        rows = [
            _Markup(
                '<tr><th align="left">GitHub-репозиторий</th>'
                '<th align="center">Мод.</th>'
                '<th align="right">Убрать</th></tr>'
            )
        ]
        for rurl in repos:
            rec = cache.get(rurl) if isinstance(cache, dict) else None
            cnt = len(rec.get("items") or []) if isinstance(rec, dict) else 0
            parsed = urllib.parse.urlsplit(rurl)
            short = parsed.path.strip("/") or rurl
            rid = _short_id(rurl)
            rows.append(
                _rich_format(
                    '<tr>'
                    '<td valign="middle"><code>{short}</code></td>'
                    '<td align="center" valign="middle"><b>{cnt}</b></td>'
                    '<td align="right" valign="middle">'
                    '<tg-button type="callback_data" data="pypyui_rdel_{rid}" style="danger">{tr}</tg-button>'
                    "</td></tr>",
                    short=short,
                    cnt=cnt,
                    rid=rid,
                    tr=_panel_icon("trash", use_emoji),
                )
            )
        parts.append(_Markup("<table bordered compact>\n" + "\n".join(rows) + "\n</table>"))
    else:
        parts.append(_Markup("<aside><i>Нет подключённых репозиториев.</i></aside>"))

    parts.append(
        _rich_format(
            '<tg-button-row align="center">'
            '<tg-button type="callback_data" data="pypyui_tab_catalog">◀ К витрине</tg-button>'
            '<tg-button type="switch_inline_query_current_chat" query="{q} ">➕ Добавить репо</tg-button>'
            '<tg-button type="callback_data" data="pypyui_rreset">↺ Стандартные</tg-button>'
            "</tg-button-row>",
            q=PANEL_QUERY_REPO,
        )
    )
    return _Markup("\n".join(parts))


def _render_panel_log(state: dict, installed_cnt: int, catalog_cnt: int) -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    history = state.get("history") or []
    header = _panel_header("tab_modules", f"Журнал событий ({len(history)})", use_emoji)
    parts: list[_Markup] = [header]

    if history:
        rows = [
            _Markup(
                '<tr><th align="left">Время</th>'
                '<th align="left">Событие</th>'
                '<th align="left">Объект</th></tr>'
            )
        ]
        for ev in reversed(history[-10:]):
            ts = str(ev.get("ts") or "")[5:16].replace("T", " ")
            act = str(ev.get("event") or "?")
            tgt = str(ev.get("target") or "?")
            det = str(ev.get("detail") or "")
            tgt_s = f"{tgt} ({det})" if det else tgt
            if len(tgt_s) > 28:
                tgt_s = tgt_s[:25] + "..."
            rows.append(
                _rich_format(
                    '<tr><td><code>{ts}</code></td><td><b>{act}</b></td><td><code>{tgt}</code></td></tr>',
                    ts=ts,
                    act=act,
                    tgt=tgt_s,
                )
            )
        parts.append(_Markup("<table bordered compact>\n" + "\n".join(rows) + "\n</table>"))
    else:
        parts.append(_Markup("<aside><i>Журнал событий пока пуст.</i></aside>"))

    parts.append(_panel_nav("log", installed_cnt, catalog_cnt, use_emoji))
    return _Markup("\n".join(parts))


def _render_panel_settings(
    state: dict, installed_cnt: int, catalog_cnt: int, *, status_text: str = ""
) -> _Markup:
    use_emoji = bool(state.get("ui_use_tg_emoji", True))
    show_banners = bool(state.get("ui_show_banners", True))
    strict_on = bool(state.get("strict_signatures"))
    notify_on = bool(state.get("notify_enabled"))
    orphans = _find_orphans() or []
    rev_sources = state.get("revocation_sources") or {}

    header = _panel_header("tab_modules", "Настройки и безопасность", use_emoji)
    parts: list[_Markup] = [header]
    if status_text:
        parts.append(_rich_format("<aside><i>{s}</i></aside>", s=status_text))

    parts.append(
        _rich_format(
            "<table bordered>"
            '<tr><th valign="middle">🔐 Строгий режим (Ed25519)</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_t_strict">{st}</tg-button></th></tr>'
            '<tr><th valign="middle">🛡 PypyGuard (песочница)</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_t_guard">{gm}</tg-button></th></tr>'
            '<tr><th valign="middle">🔔 Уведомления об обновах</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_t_notify">{nt}</tg-button></th></tr>'
            '<tr><th valign="middle">🖼 Баннеры в панели</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_t_banners">{bn}</tg-button></th></tr>'
            '<tr><th valign="middle">✨ TG-эмодзи</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_t_emoji">{em}</tg-button></th></tr>'
            '<tr><th valign="middle">🧹 Осиротевшие папки</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_clean">Очистить ({orp})</tg-button></th></tr>'
            '<tr><th valign="middle">⛔ Списки отзыва ключей</th>'
            '<th align="right" valign="middle"><tg-button type="callback_data" data="pypyui_sync_rev">Синхр. ({rs})</tg-button></th></tr>'
            "</table>",
            st="Вкл" if strict_on else "Выкл",
            gm=str(state.get("guard_mode", "untrusted")),
            nt="Вкл" if notify_on else "Выкл",
            bn="Вкл" if show_banners else "Выкл",
            em="Вкл" if use_emoji else "Выкл",
            orp=len(orphans),
            rs=len(rev_sources),
        )
    )
    parts.append(
        _rich_format(
            "<aside>"
            "<b>PypyLoader v{ver}</b> • Разработчик: {author}<br/>"
            "Доверенных ключей: <b>{tk}</b> • Отозванных: <b>{rk}</b>"
            "</aside>\n"
            '<tg-button-row align="center">'
            '<tg-button type="url" url="{ch}">{tg} {author}</tg-button>'
            "</tg-button-row>",
            ver=".".join(str(x) for x in __version__),
            author=PANEL_AUTHOR,
            tk=len(state.get("trusted_keys", {})),
            rk=len(state.get("revoked_keys", {})),
            ch=PANEL_CHANNEL,
            tg=_panel_icon("tg", use_emoji),
        )
    )
    parts.append(_panel_nav("settings", installed_cnt, catalog_cnt, use_emoji))
    return _Markup("\n".join(parts))


def _panel_callback_decorator():
    deco = getattr(loader, "callback_handler", None)
    if callable(deco):
        return deco()
    return lambda func: func


@loader.tds
class PypyLoader(loader.Module):
    """Установщик нативных .pypy + PypyHub, PypyGuard, PypyTop, Mini Apps, Delta, Kill-Switch и Бренд автора (v1.8.2)"""

    strings = {
        "name": "PypyLoader",
        "bad_archive": (
            "❌ <b>Это zip, но не .pypy-архив:</b>\n<code>{}</code>\n"
            "<i>Собери архив билдером pypy_build.py.</i>"
        ),
        "not_zip": (
            "ℹ️ <b>Это не нативный zip-архив .pypy</b> "
            "(обычный .py или wrapper-файл можно открыть и прочитать как текст)."
        ),
        "extract_failed": (
            "❌ <b>Не удалось установить .pypy:</b>\n<code>{}</code>"
        ),
        "empty_file": "❌ <b>Файл пустой</b>",
        "no_loader": "❌ <b>Не нашёл LoaderMod</b>",
        "provide_url": (
            "❌ <b>Укажи ссылку (или список ссылок / ответь на .txt):</b>\n"
            "<code>.dlm https://github.com/user/repo</code> или <code>.pypydlm https://github.com/user/repo</code>\n"
            "<i>Алиас:</i> <code>.pydl</code>"
        ),
        "provide_info": (
            "❌ <b>Ответь командой <code>.pypyinfo</code> (<code>.pyi</code>) на .pypy-файл "
            "или передай ссылку:</b>\n"
            "<code>.pyi https://github.com/user/repo</code>"
        ),
        "downloading_url": "⏳ <b>Скачиваю по ссылке...</b>",
        "download_failed": (
            "❌ <b>Не удалось скачать по ссылке:</b>\n<code>{}</code>"
        ),
        "status_title": (
            "🧩 <b>PypyLoader активен</b> (v{})\n"
            "Активных нативных .pypy-пакетов: <b>{}</b>"
        ),
        "status_none": "<i>Пока ни одного активного нативного .pypy нет.</i>",
        "status_item": "• <code>{}</code> — {}{}",
        "status_orphans": (
            "🧹 Осиротевших папок: <b>{}</b> — убрать: <code>.pypyclean</code>"
        ),
        "status_trust": (
            "🔐 Доверенных: <b>{}</b> | отозванных: <b>{}</b> "
            "| списков отзыва: <b>{}</b> | strict: <b>{}</b>"
        ),
        "rejected": (
            "❌ <b>Архив отклонён проверкой безопасности:</b>\n<code>{}</code>"
        ),
        "check_missing": (
            "❌ <b>В этой версии Heroku нет проверки установки модулей "
            "(_check_pass).</b>\nPypyLoader не станет обходить защиту: обнови "
            "PypyLoader или выгрузи его: <code>.ulm PypyLoader</code>"
        ),
        "cleanup_done": "🧹 <b>Удалено осиротевших пакетов:</b> {}",
        "cleanup_none": "✨ <b>Чистить нечего</b> — осиротевших папок нет",
        "cleanup_skipped": (
            "⚠️ <b>Чистку пропустил:</b> в loaded_modules нет читаемых .py. "
            "Похоже, бот запущен не из ~/Heroku — удалять небезопасно."
        ),
        "rollback_usage": (
            "❌ <b>Укажи имя модуля для отката:</b>\n"
            "<code>.pypyrollback PypyDemo</code> (алиас: <code>.pyrb</code>)"
        ),
        "rollback_missing": (
            "❌ <b>Нет сохранённой предыдущей версии для <code>{}</code>.</b>"
        ),
        "rollback_gone": (
            "❌ <b>Папка предыдущей версии для <code>{}</code> уже удалена с диска.</b>"
        ),
        "rollback_done": (
            "⏪ <b>Откатил <code>{}</code> на предыдущую версию</b> "
            "(пакет <code>{}</code>)."
        ),
        "update_no_url": (
            "❌ <b>У модуля <code>{}</code> нет сохранённого URL обновления.</b>\n"
            "<i>Установи через <code>.pypydlm &lt;url&gt;</code> или добавь "
            "<code># meta update_url: ...</code>.</i>"
        ),
        "update_none": (
            "ℹ️ <b>Нет активных .pypy-модулей с настроенным URL обновления.</b>"
        ),
        "update_uptodate": (
            "✅ <b><code>{}</code> уже актуальной версии</b> (SHA-256 совпадает)."
        ),
    }

    def _new_panel_win(self) -> dict:
        return {
            "form": None,
            "origin_msg": None,
            "view": "modules",
            "mod_page": 0,
            "cat_page": 0,
            "selected_mod_id": "",
            "selected_cat_id": "",
            "confirm_purge": False,
            "status": "",
            "audit": "",
            "busy": False,
            "catalog_items": [],
        }

    def _get_win(self) -> dict:
        win = getattr(self, "_panel_win", None)
        if not isinstance(win, dict):
            win = self._new_panel_win()
            self._panel_win = win
        return win

    async def _release_panel_form(self):
        win = self._get_win()
        form = win.get("form")
        win["form"] = None
        if form is not None:
            with contextlib.suppress(Exception):
                await form.unload()

    async def client_ready(self, client=None, db=None):
        self._panel_win = self._new_panel_win()
        self._notify_task = None
        self._updates_wake = asyncio.Event()
        if self._release_owner():
            self._updates_task = asyncio.create_task(self._release_loop())
        _get_guard_and_metrics()
        _get_webapp_server()
        try:
            state = _load_state()
            if state.get("notify_enabled"):
                self._notify_task = asyncio.create_task(self._notify_loop())
        except Exception:
            logger.exception("PypyLoader: не удалось запустить фоновую проверку обнов")

    async def on_unload(self):
        task = getattr(self, "_updates_task", None)
        if task and not task.done() and task is not getattr(self, "_updates_applying", None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._release_panel_form()
        with contextlib.suppress(Exception):
            await _get_webapp_server().stop()
        task = getattr(self, "_notify_task", None)
        if task is not None and not task.done():
            task.cancel()

    async def _require_loader_and_pass(self, message: Message):
        loader_mod = self.lookup("LoaderMod")
        if not loader_mod:
            await utils.answer(message, self.strings["no_loader"])
            return None
        check_pass = getattr(loader_mod, "_check_pass", None)
        if check_pass is None:
            await utils.answer(message, self.strings["check_missing"])
            return None
        if await check_pass(message):
            return None
        return loader_mod

    @loader.command(ru_doc="Ответ на .pypypack | Установить подписанные ресурсы модуля")
    async def pypypack(self, message: Message):
        """Install a data-only resource pack from a reply."""
        if not await self._require_loader_and_pass(message):
            return
        target = message if message.file else await message.get_reply_message()
        if target is None or not target.media:
            return await utils.answer(message, "Ответь командой на файл .pypypack")
        try:
            _check_telegram_file_size(target)
            raw = await target.download_media(bytes)
            report = await asyncio.to_thread(_install_pack, raw)
        except (ValueError, KeyError, zipfile.BadZipFile, RuntimeError, OSError, RecursionError) as exc:
            return await utils.answer(message, "❌ Набор отклонён. " + _html_escape(str(exc)[:280]))
        await utils.answer(message, "✅ Набор установлен. " + _html_escape(report))

    @loader.command(ru_doc="[файл] | Установить модуль .py или нативный .pypy-архив")
    async def lm(self, message: Message):
        """[file] | Install a .py module or a native .pypy archive"""
        loader_mod = await self._require_loader_and_pass(message)
        if not loader_mod:
            return
        target = message if message.file else (await message.get_reply_message())
        if target is None or target.media is None:
            await utils.answer(message, loader_mod.strings["provide_module"])
            return
        try:
            _check_telegram_file_size(target)
        except ArchiveRejected as exc:
            await utils.answer(
                message,
                self.strings["rejected"].format(utils.escape_html(str(exc))),
            )
            return
        await utils.answer(message, loader_mod.strings["loading_module_via_file"])
        raw = await target.download_media(bytes)
        if not raw:
            await utils.answer(message, self.strings["empty_file"])
            return
        await self._install_bytes(raw, message, loader_mod)

    @loader.command(
        ru_doc="<url | имя> | Скачать и установить .py/.pypy (по прямой ссылке, ссылке на GitHub-репо или из .addrepo)"
    )
    async def dlm(self, message: Message):
        """<url | name> | Download .py/.pypy from direct URL, GitHub repo link, or .addrepo name"""
        raw_args = utils.get_args_raw(message).strip()
        urls = _extract_urls_from_text(raw_args) if raw_args else []

        # Если передано короткое имя модуля из .addrepo или пусто — отдаём штатному LoaderMod.dlmod
        if not urls:
            loader_mod = self.lookup("LoaderMod")
            if loader_mod is not None:
                core_dlm = getattr(loader_mod, "dlmod", None) or getattr(
                    loader_mod, "dlmcmd", None
                )
                if callable(core_dlm):
                    await core_dlm(message)
                    return
            await utils.answer(message, self.strings["provide_url"])
            return

        loader_mod = await self._require_loader_and_pass(message)
        if not loader_mod:
            return
        await self._install_from_urls(message, loader_mod, urls)

    @loader.command(
        alias="pydl",
        ru_doc="<url...> | Скачать .pypy/.py по ссылке (GitHub репо/blob/releases или пачкой из .txt)",
    )
    async def pypydlm(self, message: Message):
        """<url...> | Download and install .pypy/.py from URL(s), GitHub repo/blob/release or .txt list"""
        loader_mod = await self._require_loader_and_pass(message)
        if not loader_mod:
            return

        raw_args = utils.get_args_raw(message).strip()
        urls = _extract_urls_from_text(raw_args) if raw_args else []

        if not urls and not raw_args:
            reply = await message.get_reply_message()
            if reply is not None:
                if getattr(reply, "file", None):
                    try:
                        _check_telegram_file_size(reply, max_bytes=64 * 1024)
                        data = await reply.download_media(bytes)
                        if data:
                            urls = _extract_urls_from_text(
                                data.decode("utf-8", errors="ignore")
                            )
                    except ArchiveRejected as exc:
                        await utils.answer(
                            message,
                            self.strings["rejected"].format(
                                utils.escape_html(str(exc))
                            ),
                        )
                        return
                elif getattr(reply, "text", None) or getattr(reply, "raw_text", None):
                    text_src = getattr(reply, "raw_text", None) or getattr(reply, "text", "")
                    urls = _extract_urls_from_text(text_src)

        if not urls:
            if raw_args:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(
                        utils.escape_html("поддерживаются только http:// и https:// ссылки")
                    ),
                )
            else:
                await utils.answer(message, self.strings["provide_url"])
            return

        await self._install_from_urls(message, loader_mod, urls)

    async def _install_from_urls(
        self, message: Message, loader_mod, urls: list[str]
    ) -> None:
        if len(urls) > MAX_BATCH_URLS:
            await utils.answer(
                message,
                f"❌ <b>Слишком много ссылок за раз:</b> {len(urls)} (лимит {MAX_BATCH_URLS}).",
            )
            return

        if len(urls) == 1:
            url = urls[0]
            try:
                _validate_http_url(url)
            except ValueError as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
            await utils.answer(message, self.strings["downloading_url"])
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
                raw = await asyncio.to_thread(_download_url_sync, resolved)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return
            except (ValueError, OSError, urllib.error.URLError) as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
            if not raw:
                await utils.answer(message, self.strings["empty_file"])
                return
            saved_source = url if _is_dynamic_repo_url(url) else resolved
            await self._install_bytes(raw, message, loader_mod, source_url=saved_source)
            return

        await utils.answer(
            message, f"⏳ <b>Пакетная установка:</b> {len(urls)} ссылок..."
        )
        installed: list[str] = []
        failed: list[str] = []
        for url in urls:
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
                raw = await asyncio.to_thread(_download_url_sync, resolved)
                if not raw:
                    failed.append(f"{url}: пустой файл")
                    continue
                saved_source = url if _is_dynamic_repo_url(url) else resolved
                ok = await self._install_bytes(
                    raw, message, loader_mod, source_url=saved_source
                )
                if ok:
                    installed.append(resolved.rsplit("/", 1)[-1] or resolved)
                else:
                    failed.append(f"{url}: не установлен. Проверь .pypypass")
            except Exception as exc:
                failed.append(f"{url}: {exc}")

        lines = [f"📦 <b>Итоги пакетной установки ({len(urls)}):</b>"]
        if installed:
            lines.append(
                "• Установлены: "
                + ", ".join(f"<code>{utils.escape_html(x)}</code>" for x in installed)
            )
        if failed:
            lines.append(
                "• Ошибки:\n"
                + "\n".join(f"  - <code>{utils.escape_html(x)}</code>" for x in failed)
            )
        await utils.answer(message, "\n".join(lines))

    async def _install_bytes(
        self, raw: bytes, message: Message, loader_mod, source_url: str | None = None
    ) -> bool:
        if zipfile.is_zipfile(io.BytesIO(raw)):
            return await self._install_archive(
                raw, message, loader_mod=loader_mod, source_url=source_url
            )
        try:
            doc = raw.decode("utf-8")
        except UnicodeDecodeError:
            await utils.answer(message, loader_mod.strings["bad_unicode"])
            return False
        result = await loader_mod.load_module(doc, message, save_fs=True)
        if result is False:
            await utils.answer(message, "❌ Heroku отклонил Python-модуль.")
            return False
        return True  # Старые загрузчики могут возвращать None.

    def _pending_passports(self):
        items = self.__dict__.setdefault("_passports", {})
        for key in list(items):
            if time.monotonic() >= items[key]["until"]:
                items.pop(key)
        return items

    async def _review_install(self, raw, manifest, sig, state, source_url, event, approved=None):
        declared, observed = await asyncio.to_thread(_permission_report, raw, manifest)
        _component_policy(manifest, sig)
        permissions = declared | observed
        manifest["_verified_pubkey"] = sig.get("public_key")
        sig["permissions"] = sorted(permissions)
        old = state["modules"].get(manifest["class"]) or {}
        digest = hashlib.sha256(raw).hexdigest()
        report = _passport_text(manifest, sig, declared, observed, old)
        changes = permissions - set(old.get("permissions") or [])
        changed_author = old and old.get("signature_key_id") != sig.get("key_id")
        if old.get("signature_status") == "trusted" and sig.get("status") != "trusted":
            raise ArchiveRejected("Установлен доверенный модуль. Новая подпись не доверена.")
        ask = (declared or permissions - {"storage"} or changed_author or (old and changes))
        if approved is not None:
            if approved != (digest, old.get("sha256")):
                raise ArchiveRejected("Версия изменилась. Повтори установку и проверь паспорт.")
            return report, None
        if not ask or old.get("sha256") == digest:
            return report, None
        queue = self._pending_passports()
        while len(queue) >= 8 or sum(len(i["raw"]) for i in queue.values()) + len(raw) > 48 * 1024 * 1024:
            queue.pop(next(iter(queue)))
        key = secrets.token_hex(5)
        prefix = self.get_prefix() if hasattr(self, "get_prefix") else "."
        prompt = (report + f"\nSHA-256 {digest}\nНа решение 5 минут.\n"
                  f"{prefix}pypypass install {key}\n{prefix}pypypass cancel {key}")
        queue[key] = dict(raw=raw, source=source_url, event=event, prompt=prompt,
                          approval=(digest, old.get("sha256")), until=time.monotonic() + 300)
        return prompt, key

    async def _show_passport(self, message, prompt, key):
        if getattr(getattr(self, "inline", None), "init_complete", False):
            rows = [[{"text": text, "callback": self._passport_click, "args": (action, key)}
                     for text, action in (("Установить", "install"), ("Отмена", "cancel"))]]
            try:
                return await utils.answer(message, _html_escape(prompt), reply_markup=rows)
            except Exception:
                logger.debug("PypyLoader: inline passport unavailable", exc_info=True)
        return await utils.answer(message, _html_escape(prompt))

    async def _passport_click(self, call, action, key):
        owner = getattr(getattr(self, "client", None), "tg_id", None)
        if not owner or getattr(getattr(call, "from_user", None), "id", None) != owner:
            return await call.answer("Только владелец")
        await call.answer()
        await self._passport_action(call, [action, key])

    @loader.command(ru_doc="[код | install код | cancel код] | Паспорта ожидающих установок")
    async def pypypass(self, message: Message):
        """Review, approve or cancel a pending native installation."""
        owner = getattr(getattr(self, "client", None), "tg_id", None)
        if owner and getattr(message, "sender_id", owner) != owner:
            return
        return await self._passport_action(message, utils.get_args_raw(message).split())

    async def _passport_action(self, message, args):
        queue = self._pending_passports()
        if not args:
            text = "\n".join(f"{key} · {item['prompt'].splitlines()[0]}" for key, item in queue.items())
            return await utils.answer(message, _html_escape(text or "Нет ожидающих установок"))
        key = args[-1]
        item = queue.get(key)
        if not item:
            return await utils.answer(message, "Заявка отсутствует или истекла. Повтори установку.")
        if args == [key]:
            return await self._show_passport(message, item["prompt"], key)
        if args == ["cancel", key]:
            queue.pop(key)
            return await utils.answer(message, "Установка отменена.")
        if args != ["install", key]:
            return await utils.answer(message, "Укажи install или cancel и код заявки.")
        queue.pop(key)
        ok = await self._install_archive(item["raw"], message, source_url=item["source"],
                                         event_name=item["event"], _approved=item["approval"])
        if ok:
            await utils.answer(message, "✅ Модуль установлен.")

    async def _install_archive(
        self,
        raw: bytes,
        message: Message,
        loader_mod=None,
        source_url: str | None = None,
        require_trusted_downgrade_check: bool = False,
        prev_trusted_key: str | None = None,
        event_name: str = "install",
        _approved=None,
    ) -> bool:
        if loader_mod is None:
            loader_mod = self.lookup("LoaderMod")
        if not loader_mod:
            await utils.answer(message, self.strings["no_loader"])
            return False

        state = _load_state()
        if source_url and state.get("revocation_sources"):
            sync_rep = await asyncio.to_thread(_sync_revocation_sources_sync, state)
            if sync_rep.get("changed"):
                _save_state(state)

        try:
            manifest = _parse_manifest(raw)
            sig_result = _verify_archive_signature(raw, manifest, state=state)
            _enforce_signature_policy(sig_result, state)
            cur_tg_id = getattr(getattr(self, "client", None), "tg_id", None)
            if cur_tg_id is None and os.environ.get("PYPY_TG_ID", "").strip().isdigit():
                cur_tg_id = int(os.environ["PYPY_TG_ID"].strip())
            _check_protected_tg_id(manifest.get("protected"), cur_tg_id)
            if (
                require_trusted_downgrade_check
                and prev_trusted_key
                and sig_result.get("status") != "trusted"
            ):
                raise ArchiveRejected(
                    "защита от подмены обновления: ранее модуль был подписан "
                    f"доверенным ключом {prev_trusted_key}, а новый архив не доверенный"
                )
        except ArchiveRejected as exc:
            await utils.answer(
                message,
                self.strings["rejected"].format(utils.escape_html(str(exc))),
            )
            return False
        except ValueError as exc:
            await utils.answer(
                message,
                self.strings["bad_archive"].format(utils.escape_html(str(exc))),
            )
            return False

        digest = hashlib.sha256(raw).hexdigest()
        package = _package_name(manifest["class"], digest)

        try:
            report, pending = await self._review_install(
                raw, manifest, sig_result, state, source_url, event_name, _approved)
            if pending:
                await self._show_passport(message, report, pending)
                return False
            if _approved is None:
                await utils.answer(message, _html_escape(report))
            _extract_native(raw, manifest, package, digest)
            shim = _render_shim(manifest, package, sig_status=str(sig_result.get("status") or "unsigned"))
        except ArchiveRejected as exc:
            await utils.answer(
                message,
                self.strings["rejected"].format(utils.escape_html(str(exc))),
            )
            return False
        except Exception as exc:
            logger.exception("PypyLoader: не удалось распаковать .pypy")
            await utils.answer(
                message,
                self.strings["extract_failed"].format(utils.escape_html(str(exc))),
            )
            return False

        if cur_tg_id is not None:
            setattr(loader, "_PYPY_ACTIVE_TG_ID", int(cur_tg_id))
        try:
            if await loader_mod.load_module(shim, message, save_fs=True) is False:
                await utils.answer(message, "❌ Heroku отклонил модуль. История не изменена.")
                return False
        finally:
            if hasattr(loader, "_PYPY_ACTIVE_TG_ID"):
                delattr(loader, "_PYPY_ACTIVE_TG_ID")

        try:
            _record_installed_module(
                manifest,
                package,
                digest,
                sig_result,
                source_url=source_url,
                event_name=event_name,
            )
        except Exception:
            logger.exception("PypyLoader: не удалось обновить _pypy_state.json")

        try:
            _cleanup_orphans(keep={package}, grace=AUTO_CLEAN_GRACE)
        except Exception:
            logger.exception("PypyLoader: автоочистка не удалась")
        return True

    @loader.command(
        alias="pyu",
        ru_doc="[имя] [--force] | Обновить .pypy (или все незамороженные модули с update_url)",
    )
    async def pypyupdate(self, message: Message):
        """[name] [--force] | Update an installed .pypy module (or all unpinned with update_url)"""
        loader_mod = await self._require_loader_and_pass(message)
        if not loader_mod:
            return

        state = _load_state()
        active_refs = _referenced_packages()
        tokens = utils.get_args_raw(message).strip().split()
        force = "--force" in tokens
        names = [t for t in tokens if t != "--force"]
        arg = names[0] if names else ""

        if arg:
            mod_key, rec = _find_state_module(state, arg)
            if not rec:
                await utils.answer(message, _not_found_with_hint(state, arg))
                return
            if rec.get("pinned") and not force:
                await utils.answer(
                    message,
                    f"📌 <b>Модуль <code>{utils.escape_html(mod_key)}</code> заморожен (pin).</b>\n"
                    f"<i>Разморозить:</i> <code>.pypyunpin {utils.escape_html(mod_key)}</code> "
                    f"или обнови с <code>--force</code>.",
                )
                return
            if not rec.get("update_url"):
                await utils.answer(
                    message,
                    self.strings["update_no_url"].format(utils.escape_html(mod_key)),
                )
                return
            url = rec["update_url"]
            await utils.answer(message, self.strings["downloading_url"])
            delta_stats = None
            raw = None
            try:
                d_mode, d_raw, d_stats = await asyncio.to_thread(
                    _try_delta_update_sync, url, mod_key, rec
                )
                if d_mode == "uptodate":
                    await utils.answer(
                        message,
                        self.strings["update_uptodate"].format(utils.escape_html(mod_key)),
                    )
                    return
                if d_mode == "delta" and d_raw:
                    raw = d_raw
                    delta_stats = d_stats
                else:
                    resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
                    raw = await asyncio.to_thread(_download_url_sync, resolved)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return
            except (ValueError, OSError, urllib.error.URLError) as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
            if not raw:
                await utils.answer(message, self.strings["empty_file"])
                return
            new_sha = hashlib.sha256(raw).hexdigest()
            if new_sha == rec.get("sha256"):
                await utils.answer(
                    message,
                    self.strings["update_uptodate"].format(utils.escape_html(mod_key)),
                )
                return
            prev_trusted = (
                rec.get("signature_key_id")
                if rec.get("signature_status") == "trusted"
                else None
            )
            changelog = _extract_changelog_snippet(raw)
            ok = await self._install_archive(
                raw,
                message,
                loader_mod=loader_mod,
                source_url=url,
                require_trusted_downgrade_check=bool(prev_trusted),
                prev_trusted_key=prev_trusted,
                event_name="update",
            )
            if ok and (changelog or delta_stats):
                delta_line = ""
                if delta_stats:
                    saved_pct = (
                        max(0, int((1.0 - delta_stats["downloaded"] / max(1, delta_stats["full_size"])) * 100))
                    )
                    delta_line = (
                        f"\n⚡ <b>Delta-обновление:</b> скачано {_human_size(delta_stats['downloaded'])} "
                        f"из {_human_size(delta_stats['full_size'])} (экономия {saved_pct}%, "
                        f"изменено {delta_stats['changed_files']} ф., из кэша {delta_stats['reused_files']} ф.)"
                    )
                ch_block = (
                    f"\n\n📝 <b>Что нового:</b>\n<pre>{utils.escape_html(changelog)}</pre>"
                    if changelog
                    else ""
                )
                await utils.answer(
                    message,
                    f"🔄 <b>Обновлён <code>{utils.escape_html(mod_key)}</code></b>"
                    + delta_line
                    + ch_block,
                )
            return

        candidates: list[tuple[str, dict]] = []
        pinned_skipped: list[str] = []
        for mod_key, rec in sorted(state.get("modules", {}).items()):
            if not isinstance(rec, dict) or not rec.get("update_url"):
                continue
            if active_refs is not None and rec.get("package") not in active_refs:
                continue
            if rec.get("pinned") and not force:
                pinned_skipped.append(mod_key)
                continue
            candidates.append((mod_key, rec))

        if not candidates and not pinned_skipped:
            await utils.answer(message, self.strings["update_none"])
            return

        await utils.answer(
            message,
            f"⏳ <b>Проверяю обновления для {len(candidates)} модулей...</b>",
        )
        updated: list[str] = []
        uptodate: list[str] = []
        failed: list[str] = []
        notes: list[str] = []

        for mod_key, rec in candidates:
            url = rec["update_url"]
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
                raw = await asyncio.to_thread(_download_url_sync, resolved)
                if not raw:
                    failed.append(f"{mod_key}: пустой ответ")
                    continue
                new_sha = hashlib.sha256(raw).hexdigest()
                if new_sha == rec.get("sha256"):
                    uptodate.append(mod_key)
                    continue
                if not zipfile.is_zipfile(io.BytesIO(raw)):
                    failed.append(f"{mod_key}: не zip-архив")
                    continue
                prev_trusted = (
                    rec.get("signature_key_id")
                    if rec.get("signature_status") == "trusted"
                    else None
                )
                changelog = _extract_changelog_snippet(raw, max_chars=260)
                ok = await self._install_archive(
                    raw,
                    message,
                    loader_mod=loader_mod,
                    source_url=url,
                    require_trusted_downgrade_check=bool(prev_trusted),
                    prev_trusted_key=prev_trusted,
                    event_name="update",
                )
                if ok:
                    updated.append(mod_key)
                    if changelog:
                        notes.append(
                            f"<b>{utils.escape_html(mod_key)}:</b>\n"
                            f"<pre>{utils.escape_html(changelog)}</pre>"
                        )
                else:
                    failed.append(f"{mod_key}: не обновлён. Проверь .pypypass")
            except Exception as exc:
                failed.append(f"{mod_key}: {exc}")

        lines = ["🔄 <b>Итоги обновления .pypy:</b>"]
        if updated:
            lines.append(
                "• Обновлены: "
                + ", ".join(f"<code>{utils.escape_html(x)}</code>" for x in updated)
            )
        if uptodate:
            lines.append(
                "• Актуальны: "
                + ", ".join(f"<code>{utils.escape_html(x)}</code>" for x in uptodate)
            )
        if pinned_skipped:
            lines.append(
                "• Заморожены (pin): "
                + ", ".join(
                    f"<code>{utils.escape_html(x)}</code>" for x in pinned_skipped
                )
            )
        if failed:
            lines.append(
                "• Ошибки:\n"
                + "\n".join(f"  - <code>{utils.escape_html(x)}</code>" for x in failed)
            )
        if notes:
            lines.append("\n📝 <b>Изменения:</b>\n" + "\n".join(notes[:3]))
        await utils.answer(message, "\n".join(lines))

    @loader.command(
        alias="pyrb",
        ru_doc="<имя> | Откатить нативный .pypy на предыдущую установленную версию",
    )
    async def pypyrollback(self, message: Message):
        """<name> | Roll back a native .pypy module to its previous version"""
        loader_mod = await self._require_loader_and_pass(message)
        if not loader_mod:
            return
        arg = utils.get_args_raw(message).strip()
        if not arg:
            await utils.answer(message, self.strings["rollback_usage"])
            return
        state = _load_state()
        mod_key, rec = _find_state_module(state, arg)
        if not rec:
            await utils.answer(message, _not_found_with_hint(state, arg))
            return
        if not isinstance(rec.get("previous"), dict):
            await utils.answer(
                message,
                self.strings["rollback_missing"].format(utils.escape_html(mod_key)),
            )
            return
        prev = rec["previous"]
        prev_kid = prev.get("signature_key_id")
        prev_pub = prev.get("signature_pubkey")
        if isinstance(prev_kid, str) and prev_kid:
            rev_entry = _lookup_revoked(state, prev_kid, prev_pub)
            if rev_entry is not None:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(
                        utils.escape_html(
                            f"откат заблокирован: ключ {prev_kid} отозван "
                            f"({rev_entry.get('reason') or 'компрометация'})"
                        )
                    ),
                )
                return
        prev_pkg = prev.get("package")
        prev_entry = prev.get("entry") or "main.py"
        prev_sha = prev.get("sha256") or ""
        if not isinstance(prev_pkg, str):
            await utils.answer(
                message,
                self.strings["rollback_missing"].format(utils.escape_html(mod_key)),
            )
            return
        target = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME / prev_pkg
        if not _marker_matches(target / MARKER_NAME, prev_sha, target, prev_entry):
            await utils.answer(
                message,
                self.strings["rollback_gone"].format(utils.escape_html(mod_key)),
            )
            return

        manifest = {
            "class": prev.get("class") or mod_key,
            "name": prev.get("name") or mod_key,
            "entry": prev_entry,
            "metadata": list(prev.get("metadata") or []),
            "version_repr": prev.get("version_repr"),
            "protected": prev.get("protected"),
            "_installed_hashes": prev.get("installed_hashes"),
            "_verified_pubkey": prev.get("signature_pubkey"),
        }
        shim = _render_shim(manifest, prev_pkg, sig_status=prev.get("signature_status", "unsigned"))
        if await loader_mod.load_module(shim, message, save_fs=True) is False:
            await utils.answer(message, "❌ Heroku отклонил откат. История не изменена.")
            return

        old_cur = {k: v for k, v in rec.items() if k != "previous"}
        swapped = dict(prev)
        swapped["installed_at"] = int(time.time())
        swapped["pinned"] = bool(rec.get("pinned"))
        swapped["previous"] = old_cur
        state["modules"][mod_key] = swapped
        _append_history(state, "rollback", mod_key, prev_pkg)
        _save_state(state)

        await utils.answer(
            message,
            self.strings["rollback_done"].format(
                utils.escape_html(mod_key), utils.escape_html(prev_pkg)
            ),
        )

    @loader.command(ru_doc="<имя> | Заморозить версию (пропускать при массовом .pypyupdate)")
    async def pypypin(self, message: Message):
        """<name> | Pin module version to skip bulk updates"""
        arg = utils.get_args_raw(message).strip()
        state = _load_state()
        if not arg:
            await utils.answer(message, "❌ Укажи имя модуля: <code>.pypypin PypyDemo</code>")
            return
        mod_key, rec = _find_state_module(state, arg)
        if not rec:
            await utils.answer(message, _not_found_with_hint(state, arg))
            return
        rec["pinned"] = True
        _append_history(state, "pin", mod_key, "заморожен")
        _save_state(state)
        await utils.answer(
            message,
            f"📌 <b>Модуль <code>{utils.escape_html(mod_key)}</code> заморожен</b> — "
            "массовый <code>.pypyupdate</code> будет его пропускать.",
        )

    @loader.command(ru_doc="<имя> | Разморозить версию модуля для обновлений")
    async def pypyunpin(self, message: Message):
        """<name> | Unpin module version so bulk updates include it"""
        arg = utils.get_args_raw(message).strip()
        state = _load_state()
        if not arg:
            await utils.answer(message, "❌ Укажи имя модуля: <code>.pypyunpin PypyDemo</code>")
            return
        mod_key, rec = _find_state_module(state, arg)
        if not rec:
            await utils.answer(message, _not_found_with_hint(state, arg))
            return
        rec["pinned"] = False
        _append_history(state, "unpin", mod_key, "разморожен")
        _save_state(state)
        await utils.answer(
            message,
            f"📍 <b>Модуль <code>{utils.escape_html(mod_key)}</code> разморожен</b> — "
            "теперь он снова участвует в массовом <code>.pypyupdate</code>.",
        )

    @loader.command(
        ru_doc="<имя> [--purge] | Полностью удалить .pypy-модуль (с --purge — и _pypy_data)"
    )
    async def pypyrm(self, message: Message):
        """<name> [--purge] | Unload and remove a .pypy module (use --purge to wipe DATA_DIR)"""
        tokens = utils.get_args_raw(message).strip().split()
        purge = "--purge" in tokens
        names = [t for t in tokens if t != "--purge"]
        if not names:
            await utils.answer(
                message,
                "❌ Формат: <code>.pypyrm &lt;имя&gt; [--purge]</code>",
            )
            return
        query = names[0]
        state = _load_state()
        mod_key, rec = _find_state_module(state, query)
        if not rec:
            await utils.answer(message, _not_found_with_hint(state, query))
            return

        cls_name = str(rec.get("class") or mod_key)
        pkg_names: set[str] = set()
        if isinstance(rec.get("package"), str):
            pkg_names.add(rec["package"])
        if isinstance(rec.get("previous"), dict) and isinstance(
            rec["previous"].get("package"), str
        ):
            pkg_names.add(rec["previous"]["package"])

        loader_mod = self.lookup("LoaderMod")
        if loader_mod is not None:
            unload = getattr(loader_mod, "unload_module", None)
            if callable(unload):
                try:
                    res = unload(cls_name)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    logger.exception("PypyLoader: unload_module failed for %s", cls_name)

        modules_dir = pathlib.Path(loader.LOADED_MODULES_DIR)
        removed_shims = 0
        if modules_dir.is_dir():
            for shim_path in modules_dir.glob("*.py"):
                try:
                    text = shim_path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                classes = _CLASS_REF_RE.findall(text)
                pkgs = _PACKAGE_REF_RE.findall(text)
                if (cls_name in classes and pkgs) or any(p in pkg_names for p in pkgs):
                    try:
                        shim_path.unlink()
                        removed_shims += 1
                    except OSError:
                        pass

        native_root = modules_dir / NATIVE_ROOT_NAME
        removed_pkgs = 0
        for pkg in pkg_names:
            pkg_dir = native_root / pkg
            if pkg_dir.is_dir() and not pkg_dir.is_symlink():
                shutil.rmtree(pkg_dir, ignore_errors=True)
                removed_pkgs += 1

        data_note = ""
        if purge:
            data_dir = modules_dir / NATIVE_DATA_ROOT_NAME / cls_name
            if data_dir.is_dir() and not data_dir.is_symlink():
                shutil.rmtree(data_dir, ignore_errors=True)
                data_note = "\n• Данные <code>_pypy_data</code> удалены (--purge)"
        else:
            data_dir = modules_dir / NATIVE_DATA_ROOT_NAME / cls_name
            if data_dir.is_dir():
                data_note = (
                    "\n• Данные <code>_pypy_data</code> сохранены "
                    "(удалить: добавь <code>--purge</code>)"
                )

        state["modules"].pop(mod_key, None)
        state.get("notify_seen_hashes", {}).pop(mod_key, None)
        _append_history(state, "remove", cls_name, "purge" if purge else "keep data")
        _save_state(state)

        await utils.answer(
            message,
            f"🗑 <b>Модуль <code>{utils.escape_html(cls_name)}</code> удалён</b>\n"
            f"• Shim-файлов удалено: <b>{removed_shims}</b> | папок пакетов: <b>{removed_pkgs}</b>"
            + data_note,
        )

    @loader.command(ru_doc="[N] | История операций PypyLoader (последние 20 событий)")
    async def pypylog(self, message: Message):
        """[N] | Show recent PypyLoader events"""
        raw = utils.get_args_raw(message).strip()
        limit = MAX_HISTORY_EVENTS
        if raw.isdigit():
            limit = max(1, min(MAX_HISTORY_EVENTS, int(raw)))
        state = _load_state()
        history = state.get("history", [])
        if not history:
            await utils.answer(message, "📜 <b>Журнал событий пуст.</b>")
            return
        lines = [f"📜 <b>Последние события PypyLoader ({min(limit, len(history))}):</b>"]
        for item in reversed(history[-limit:]):
            ts = str(item.get("ts") or "")
            ev = str(item.get("event") or "?")
            tgt = str(item.get("target") or "?")
            det = str(item.get("detail") or "")
            det_s = f" — <code>{utils.escape_html(det)}</code>" if det else ""
            lines.append(
                f"• <code>{utils.escape_html(ts[5:16].replace('T', ' '))}</code> "
                f"<b>{utils.escape_html(ev)}</b>: "
                f"<code>{utils.escape_html(tgt)}</code>{det_s}"
            )
        await utils.answer(message, "\n".join(lines))

    async def _resolve_code_source(
        self, message: Message, args: list[str]
    ) -> tuple[str, dict[str, bytes], list[str]] | tuple[None, None, list[str]]:
        reply = await message.get_reply_message()

        if (
            reply is not None
            and getattr(reply, "media", None) is not None
            and (not args or args[0] == "-" or len(args) == 1)
        ):
            target_args = args[1:] if (args and args[0] == "-") else args
            try:
                _check_telegram_file_size(reply)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return None, None, []
            raw = await reply.download_media(bytes)
            if not raw or not zipfile.is_zipfile(io.BytesIO(raw)):
                await utils.answer(message, self.strings["not_zip"])
                return None, None, []
            try:
                man_chk = _parse_manifest(raw)
                if man_chk.get("protected"):
                    await utils.answer(
                        message,
                        "🔒 <b>Архив защищён (--protect):</b> исходный код зашифрован и загружается только в RAM.",
                    )
                    return None, None, []
            except Exception:
                pass
            files = self._read_zip_text_map(raw)
            return "reply.pypy", files, target_args

        if not args:
            return None, None, []

        head = args[0]
        rest = args[1:]

        if head.startswith(("http://", "https://")):
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, head)
                raw = await asyncio.to_thread(_download_url_sync, resolved)
            except Exception as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return None, None, []
            if not raw or not zipfile.is_zipfile(io.BytesIO(raw)):
                await utils.answer(message, self.strings["not_zip"])
                return None, None, []
            try:
                man_chk = _parse_manifest(raw)
                if man_chk.get("protected"):
                    await utils.answer(
                        message,
                        "🔒 <b>Архив защищён (--protect):</b> исходный код зашифрован и загружается только в RAM.",
                    )
                    return None, None, []
            except Exception:
                pass
            files = self._read_zip_text_map(raw)
            return resolved.rsplit("/", 1)[-1] or "archive.pypy", files, rest

        state = _load_state()
        mod_key, rec = _find_state_module(state, head)
        if not rec or not isinstance(rec.get("package"), str):
            await utils.answer(message, _not_found_with_hint(state, head))
            return None, None, []
        pkg_dir = (
            pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME / rec["package"]
        )
        if not pkg_dir.is_dir():
            await utils.answer(
                message,
                f"❌ <b>Папка пакета <code>{utils.escape_html(mod_key)}</code> не найдена.</b>",
            )
            return None, None, []
        if rec.get("protected") or (pkg_dir / PROTECTED_PAYLOAD_NAME).is_file():
            await utils.answer(
                message,
                f"🔒 <b>Модуль <code>{utils.escape_html(mod_key)}</code> защищён (--protect):</b> "
                "исходный код зашифрован и загружается только в RAM.",
            )
            return None, None, []
        files: dict[str, bytes] = {}
        for p in sorted(pkg_dir.rglob("*")):
            if not p.is_file() or p.is_symlink():
                continue
            rel = p.relative_to(pkg_dir).as_posix()
            if rel == MARKER_NAME or p.stat().st_size > MAX_TEXT_VIEW_BYTES:
                continue
            try:
                files[rel] = p.read_bytes()
            except OSError:
                continue
        return mod_key, files, rest

    @staticmethod
    def _read_zip_text_map(raw: bytes) -> dict[str, bytes]:
        files: dict[str, bytes] = {}
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for info in archive.infolist():
                if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                    continue
                if info.file_size > MAX_TEXT_VIEW_BYTES:
                    continue
                parts = pathlib.PurePosixPath(info.filename).parts
                if not parts or ".." in parts or "\\" in info.filename:
                    continue
                buf = io.BytesIO()
                with archive.open(info, "r") as handle:
                    _copy_limited(handle, buf, MAX_TEXT_VIEW_BYTES, info.filename)
                files[info.filename] = buf.getvalue()
        return files

    @loader.command(
        ru_doc="<модуль|url|реплай> <файл> | Посмотреть файл внутри .pypy без распаковки"
    )
    async def pypycat(self, message: Message):
        """<module|url|reply> <file> | View a text file inside a .pypy package"""
        args = utils.get_args_raw(message).strip().split()
        label, files, rest = await self._resolve_code_source(message, args)
        if files is None:
            if not args:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypycat &lt;модуль|url&gt; &lt;файл&gt;</code> "
                    "или реплай на .pypy: <code>.pypycat main.py</code>",
                )
            return
        if not rest:
            flist = "\n".join(f"• <code>{utils.escape_html(k)}</code>" for k in sorted(files)[:25])
            await utils.answer(
                message,
                f"📁 <b>Файлы в <code>{utils.escape_html(label)}</code>:</b>\n{flist}\n\n"
                "<i>Укажи путь файла вторым аргументом.</i>",
            )
            return
        rel = rest[0].lstrip("./").replace("\\", "/")
        if ".." in pathlib.PurePosixPath(rel).parts:
            await utils.answer(message, "❌ Недопустимый путь файла.")
            return
        data = files.get(rel)
        if data is None:
            matches = difflib.get_close_matches(rel, sorted(files), n=3, cutoff=0.4)
            hint = (
                "\n<i>Похожие файлы:</i> "
                + ", ".join(f"<code>{utils.escape_html(m)}</code>" for m in matches)
                if matches
                else ""
            )
            await utils.answer(
                message,
                f"❌ Файл <code>{utils.escape_html(rel)}</code> не найден в "
                f"<code>{utils.escape_html(label)}</code>.{hint}",
            )
            return
        if b"\x00" in data[:1024]:
            await utils.answer(
                message,
                f"ℹ️ <code>{utils.escape_html(rel)}</code> — бинарный файл ({_human_size(len(data))}).",
            )
            return
        text = data.decode("utf-8-sig", errors="replace")
        numbered = "\n".join(f"{i:3d} | {ln}" for i, ln in enumerate(text.splitlines(), 1))
        truncated = ""
        if len(numbered) > MAX_CAT_CHARS:
            numbered = numbered[:MAX_CAT_CHARS]
            truncated = "\n<i>... (обрезано для Telegram)</i>"
        await utils.answer(
            message,
            f"📄 <b>{utils.escape_html(label)} / <code>{utils.escape_html(rel)}</code></b>\n"
            f"<pre>{utils.escape_html(numbered)}</pre>{truncated}",
        )

    @loader.command(
        ru_doc="<модуль|url|реплай> <текст> | Поиск строки внутри кода .pypy"
    )
    async def pypygrep(self, message: Message):
        """<module|url|reply> <text> | Search text across files inside a .pypy package"""
        args = utils.get_args_raw(message).strip().split()
        label, files, rest = await self._resolve_code_source(message, args)
        if files is None:
            if not args:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypygrep &lt;модуль|url&gt; &lt;текст&gt;</code> "
                    "или реплай на .pypy: <code>.pypygrep requests</code>",
                )
            return
        needle = " ".join(rest).strip()
        if not needle:
            await utils.answer(message, "❌ Укажи строку для поиска.")
            return
        needle_low = needle.lower()
        hits: list[str] = []
        for rel in sorted(files):
            if pathlib.PurePosixPath(rel).suffix.lower() not in TEXT_SEARCH_SUFFIXES:
                continue
            data = files[rel]
            if b"\x00" in data[:1024]:
                continue
            text = data.decode("utf-8-sig", errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                if needle_low in line.lower():
                    snippet = line.strip()[:100]
                    hits.append(
                        f"• <code>{utils.escape_html(rel)}:{lineno}</code> — "
                        f"<code>{utils.escape_html(snippet)}</code>"
                    )
                    if len(hits) >= MAX_GREP_MATCHES:
                        break
            if len(hits) >= MAX_GREP_MATCHES:
                break

        if not hits:
            await utils.answer(
                message,
                f"🔍 В <code>{utils.escape_html(label)}</code> ничего не найдено по запросу "
                f"<code>{utils.escape_html(needle)}</code>.",
            )
            return
        more = (
            f"\n<i>(показаны первые {MAX_GREP_MATCHES} совпадений)</i>"
            if len(hits) >= MAX_GREP_MATCHES
            else ""
        )
        await utils.answer(
            message,
            f"🔍 <b>Совпадения в <code>{utils.escape_html(label)}</code> "
            f"({len(hits)}):</b>\n" + "\n".join(hits) + more,
        )

    @loader.command(
        ru_doc="[on | off | check | <часы>] | Тихие уведомления об обновах в Избранное"
    )
    async def pypynotify(self, message: Message):
        """[on|off|check|<hours>] | Quiet background update notifications to Saved Messages"""
        arg = utils.get_args_raw(message).strip().lower()
        state = _load_state()

        if not arg:
            st_lbl = "ВКЛ" if state.get("notify_enabled") else "ВЫКЛ"
            await utils.answer(
                message,
                f"🔔 <b>Уведомления об обновлениях .pypy:</b> <b>{st_lbl}</b>\n"
                f"• Интервал проверки: <b>{state.get('notify_interval_hours', 24)} ч.</b>\n"
                "<i>Команды:</i> <code>.pypynotify on</code>, <code>off</code>, "
                "<code>check</code>, <code>.pypynotify 12</code>",
            )
            return

        if arg == "on":
            state["notify_enabled"] = True
            _save_state(state)
            task = getattr(self, "_notify_task", None)
            if task is None or task.done():
                self._notify_task = asyncio.create_task(self._notify_loop())
            await utils.answer(
                message,
                f"🔔 <b>Уведомления ВКЛЮЧЕНЫ</b> (раз в {state['notify_interval_hours']} ч., "
                "без автоустановки — только сообщение в Избранное).",
            )
            return

        if arg == "off":
            state["notify_enabled"] = False
            _save_state(state)
            task = getattr(self, "_notify_task", None)
            if task is not None and not task.done():
                task.cancel()
            await utils.answer(message, "🔕 <b>Уведомления об обновлениях ВЫКЛЮЧЕНЫ.</b>")
            return

        if arg.isdigit():
            hours = max(1, min(168, int(arg)))
            state["notify_interval_hours"] = hours
            _save_state(state)
            await utils.answer(
                message, f"⏱ <b>Интервал проверки обнов установлен:</b> {hours} ч."
            )
            return

        if arg == "check":
            updates = await asyncio.to_thread(self._check_updates_quiet_sync)
            if not updates:
                await utils.answer(message, "✅ <b>Новых обновлений не найдено.</b>")
            else:
                lines = ["🆕 <b>Доступны обновления .pypy:</b>"]
                for mod_key, new_sha in updates:
                    lines.append(
                        f"• <code>{utils.escape_html(mod_key)}</code> "
                        f"(SHA-256: <code>{new_sha[:12]}</code>) — "
                        f"<code>.pypyupdate {utils.escape_html(mod_key)}</code>"
                    )
                await utils.answer(message, "\n".join(lines))
            return

        await utils.answer(
            message,
            "❌ Используй: <code>.pypynotify [on|off|check|часы]</code>",
        )

    def _check_updates_quiet_sync(self) -> list[tuple[str, str]]:
        state = _load_state()
        active_refs = _referenced_packages()
        seen = state.setdefault("notify_seen_hashes", {})
        found: list[tuple[str, str]] = []
        for mod_key, rec in sorted(state.get("modules", {}).items()):
            if not isinstance(rec, dict) or rec.get("pinned") or not rec.get("update_url"):
                continue
            if active_refs is not None and rec.get("package") not in active_refs:
                continue
            try:
                resolved = _resolve_smart_url_sync(rec["update_url"])
                raw = _download_url_sync(resolved, timeout=15)
                if not raw:
                    continue
                sha = hashlib.sha256(raw).hexdigest()
                if sha != rec.get("sha256") and seen.get(mod_key) != sha:
                    seen[mod_key] = sha
                    found.append((mod_key, sha))
            except Exception:
                continue
        state["notify_last_check"] = int(time.time())
        _save_state(state)
        return found

    async def _notify_loop(self):
        while True:
            try:
                state = _load_state()
                if not state.get("notify_enabled"):
                    return
                interval = max(1, int(state.get("notify_interval_hours") or 24)) * 3600
                await asyncio.sleep(interval)
                updates = await asyncio.to_thread(self._check_updates_quiet_sync)
                if updates and hasattr(self, "client") and self.client is not None:
                    lines = ["🆕 <b>Доступны обновления .pypy-модулей:</b>"]
                    for mod_key, new_sha in updates:
                        lines.append(
                            f"• <code>{utils.escape_html(mod_key)}</code> "
                            f"(<code>{new_sha[:12]}</code>) — "
                            f"<code>.pypyupdate {utils.escape_html(mod_key)}</code>"
                        )
                    await self.client.send_message("me", "\n".join(lines), parse_mode="html")
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("PypyLoader: ошибка в _notify_loop")
                await asyncio.sleep(300)

    def _release_owner(self):
        client = getattr(self, "_client", None) or getattr(self, "client", None)
        return getattr(client, "tg_id", None) or getattr(self, "tg_id", None)

    def _release_path(self):
        owner = self._release_owner()
        if type(owner) is not int or owner <= 0:
            raise ValueError("Аккаунт Heroku ещё не готов")
        return _state_path().parent / f"builder-updates-{owner}.json"

    def _release_lock(self):
        return self.__dict__.setdefault("_updates_lock", asyncio.Lock())

    def _release_prefix(self):
        return _html_escape(self.get_prefix() if hasattr(self, "get_prefix") else ".")

    def _release_local(self):
        path = _find_builder_script()
        if not path or path.name != "pypy_build.py" or _builder_version(path) == (0, 0, 0):
            return None
        return path.parent

    async def _release_message(self, text, rows=None):
        inline = getattr(self, "inline", None)
        if getattr(inline, "init_complete", False):
            try:
                opts = {"disable_web_page_preview": True}
                if rows:
                    opts["reply_markup"] = inline.generate_markup(rows)
                await inline.bot.send_message(self._release_owner(), text, **opts)
                return
            except Exception:
                logger.debug("PypyBuilder: использую Избранное для уведомления")
        client = getattr(self, "_client", None) or getattr(self, "client", None)
        await client.send_message("me", text, parse_mode="html", link_preview=False)

    async def _release_setup(self, state):
        root = self._release_local()
        prefix = self._release_prefix()
        token = secrets.token_hex(8)
        target = "PypyLoader " + ".".join(map(str, __version__))
        if root:
            version = ".".join(map(str, _builder_version(root / "pypy_build.py")))
            target += f" и PypyBuilder {version} в <code>{_html_escape(str(root))}</code>"
        else:
            target += ". Локальный PypyBuilder не найден"
        target += "\nТекущий режим — " + _BU_MODES.get(state.get("mode"), "не выбран")
        text = (
            "🧩 <b>Как обновлять PypyBuilder?</b>\n\n" + target + ".\n"
            "Раз в сутки можно проверять стабильные релизы "
            '<a href="https://github.com/qrrrv/pypy_builder/releases">qrrrv/pypy_builder</a>.\n\n'
            "💬 <b>Спрашивать</b> — покажу изменения и дождусь решения для каждой версии.\n"
            "⚡ <b>Автоматически</b> — установлю новый код без повторного запроса и пришлю список изменений.\n"
            "🔕 <b>Отключить</b> — без фоновых проверок.\n\n"
            "Режим можно изменить в любой момент. Модули .pypy обновляются отдельно.\n"
            f"Выбрать или изменить режим можно командой <code>{prefix}pypyupdates ask</code>, "
            f"<code>{prefix}pypyupdates auto</code> или <code>{prefix}pypyupdates off</code>."
        )
        rows = [[{"text": label, "data": f"pyrel:{token}:{mode}"}] for mode, label in _BU_MODES.items()]
        await self._release_message(text, rows)
        state.update(prompted=True, setup=token, offered=str(root) if root else None)
        _bu_save(self._release_path(), state)

    def _release_mode(self, state, mode):
        root = self._release_local()
        state.clear()
        state.update(mode=mode, prompted=True, root=str(root) if root else None)
        _bu_save(self._release_path(), state)
        if root:
            with contextlib.suppress(OSError):
                _bu_save(_bu_cli_config(root), {"managed": True})
        if hasattr(self, "_updates_wake"):
            self._updates_wake.set()
        return "✅ " + _BU_MODES[mode] + f". Настройки — <code>{self._release_prefix()}pypyupdates</code>"

    def _release_targets(self, state, version):
        root = self._release_local()
        selected = state.get("root") if state.get("mode") else (str(root) if root else None)
        if selected and (not root or str(root) != selected):
            raise ValueError("Изменился путь к билдеру. Выбери режим заново через .pypyupdates")
        old = None
        if selected:
            old = _bu_script_version((root / "pypy_build.py").read_bytes()[:8192])
        local = bool(old and _bu_newer(version, old))
        return root if local else None, old, _bu_newer(version, _BU_CURRENT)

    def _release_info(self, release, root, old, update_loader):
        version = release["version"]
        lines = [f"📦 <b>Обновление PypyBuilder {version}</b>"]
        if root:
            lines.append(f"Билдер {old} → {version}")
        if update_loader:
            lines.append(f"Загрузчик PypyLoader из релиза {version}")
        notes = re.sub(r"(?m)^#{1,6}\s+", "", release["notes"]).replace("**", "").replace("`", "")
        notes = re.sub(r"\[([^\]\n]+)\]\(https?://[^)\n]+\)", r"\1", notes)
        if notes:
            lines.extend(["", _html_escape(notes)])
        lines.extend(["", f'<a href="{_BU_SITE}tag/v{version}">Полный список изменений</a>'])
        return "\n".join(lines)

    async def _release_apply(self, state, release, root, old, update_loader, context):
        files = await asyncio.to_thread(_bu_files, release)
        source = files["PypyLoader.py"].decode("utf-8-sig")
        marker = re.search(r'^_BU_CURRENT = "([0-9.]+)"$', source, re.M)
        ver = re.search(r"^__version__ = \((\d+), (\d+), (\d+)\)$", source, re.M)
        if (not marker or marker[1] != release["version"] or not ver or
                tuple(map(int, ver.groups())) < __version__ or "class PypyLoader(loader.Module)" not in source):
            raise ValueError("Несовместимая версия PypyLoader в архиве")
        changes, kept = (await asyncio.to_thread(_bu_plan, root, old, release, files) if root else ([], []))
        if _bu_read(self._release_path()) != state or self._release_targets(state, release["version"]) != (root, old, update_loader):
            raise ValueError("Настройки или путь изменились. Повтори проверку")
        if update_loader:
            core = self.lookup("LoaderMod")
            if not core or not callable(getattr(core, "_check_pass", None)):
                raise ValueError("Heroku не может проверить разрешение на установку")
            try:
                blocked = await core._check_pass(context)
            except Exception as exc:
                raise ValueError("Открой Heroku и пройди проверку установки модулей") from exc
            if blocked:
                raise ValueError("Heroku запросил подтверждение установки модулей")
        patch = _BuilderPatch(root, changes)
        previous = getattr(self, "__source__", "")
        if update_loader and isinstance(previous, str) and previous:
            _bu_write(self._release_path().with_suffix(".py.bak"), previous.encode())
        self._updates_applying = asyncio.current_task()
        try:
            patch.apply()
            if update_loader:
                try:
                    if await core.load_module(source, None, save_fs=True) is not True:
                        raise ValueError("Heroku отклонил обновление PypyLoader")
                except BaseException:
                    patch.rollback()
                    if getattr(self, "_unloading", False) and isinstance(previous, str) and previous:
                        await core.load_module(previous, None, save_fs=True)
                    raise
        finally:
            self._updates_applying = None
        state.pop("pending", None)
        state.pop("skip", None)
        state.update(installed=release["version"], checked=int(time.time()))
        if patch.backup:
            state["backup"] = str(patch.backup)
        _bu_save(self._release_path(), state)
        return ("✅ Обновление " + release["version"] + " установлено." +
                (f" Сохранено изменённых примеров и файлов: {len(kept)}." if kept else ""))

    async def _release_check(self, state, *, manual=False, install=None, context=None):
        path = self._release_path()
        release = await asyncio.to_thread(_bu_release)
        version = release["version"]
        root, old, update_loader = self._release_targets(state, version)
        pending = state.get("pending") or {}
        if install and (version != install or pending.get("version") != version
                        or pending.get("sha") != release["sha"]
                        or pending.get("root") != (str(root) if root else None)):
            raise ValueError("Релиз или установка изменились. Повтори .pypyupdates check")
        if not root and not update_loader:
            state.pop("pending", None)
            state["checked"] = int(time.time())
            _bu_save(path, state)
            return "✅ Обновлений нет. Последний релиз " + version
        if not manual and state.get("skip") == version:
            state["checked"] = int(time.time())
            _bu_save(path, state)
            return "Версия пропущена"
        auto = not manual and state.get("mode") == "auto"
        info = self._release_info(release, root, old, update_loader)
        if auto or install:
            result = await self._release_apply(state, release, root, old, update_loader, context)
            if auto:
                state["receipt"] = result + "\n\n" + info
                _bu_save(path, state)
                await self._release_receipt(state)
            return result
        if manual or pending.get("version") != version or pending.get("sha") != release["sha"]:
            token = secrets.token_hex(8)
            prefix = self._release_prefix()
            info += (f"\n\nУстановить? <code>{prefix}pypyupdates install {version}</code>\n"
                     f"Пропустить эту версию — <code>{prefix}pypyupdates skip {version}</code>")
            rows = [[{"text": "Установить " + version, "data": f"pyrel:{token}:install"},
                     {"text": "Пропустить", "data": f"pyrel:{token}:skip"}]]
            await self._release_message(info, rows)
            state["pending"] = dict(version=version, sha=release["sha"], token=token,
                                    root=str(root) if root else None)
        state["checked"] = int(time.time())
        _bu_save(path, state)
        return "📨 Описание релиза и выбор отправлены в личные сообщения или Избранное."

    async def _release_receipt(self, state):
        await self._release_message(state["receipt"])
        state.pop("receipt")
        _bu_save(self._release_path(), state)

    async def _release_tick(self):
        async with self._release_lock():
            state = _bu_read(self._release_path())
            if state.get("receipt"):
                await self._release_receipt(state)
            if not state.get("prompted") and not state.get("mode"):
                await self._release_setup(state)
            elif _bu_due(state):
                await self._release_check(state)

    async def _release_loop(self):
        await asyncio.sleep(6)
        while not getattr(self, "_unloading", False):
            self._updates_wake.clear()
            delay = 3600
            try:
                await self._release_tick()
                state = _bu_read(self._release_path())
                delay = _BU_INTERVAL
                if state.get("mode") in ("ask", "auto"):
                    delay = max(60, min(delay, _BU_INTERVAL + state.get("checked", 0) - time.time()))
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("PypyBuilder: ошибка проверки обновлений (%s)", type(exc).__name__)
                with contextlib.suppress(Exception):
                    state = _bu_read(self._release_path())
                    if state.get("mode") == "auto" and not state.get("receipt") and time.time() - state.get("failed", 0) > _BU_INTERVAL:
                        await self._release_message(self._release_error(exc))
                        state["failed"] = int(time.time())
                        _bu_save(self._release_path(), state)
            if getattr(self, "_unloading", False):
                return
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._updates_wake.wait(), timeout=delay)

    def _release_error(self, exc):
        detail = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else "Проверь доступ к GitHub и права на папку"
        return "⚠️ Обновление не выполнено. " + _html_escape(detail[:300]) + f"\nПовторить — <code>{self._release_prefix()}pypyupdates check</code>"

    async def _release_action(self, action, context, *, token=None, version=None):
        async with self._release_lock():
            state = _bu_read(self._release_path())
            if action in _BU_MODES:
                root = self._release_local()
                if token and (token != state.get("setup") or state.get("offered") != (str(root) if root else None)):
                    raise ValueError("Выбор устарел. Открой .pypyupdates")
                return self._release_mode(state, action)
            if action == "check":
                return await self._release_check(state, manual=True, context=context)
            if action in {"skip", "install"}:
                pending = state.get("pending") or {}
                if (not pending or (token and token != pending.get("token"))
                        or (not token and version != pending.get("version"))):
                    raise ValueError("Сначала выполни .pypyupdates check")
                if action == "skip":
                    state["skip"] = pending["version"]
                    state.pop("pending")
                    _bu_save(self._release_path(), state)
                    return "Версия " + pending["version"] + " пропущена."
                return await self._release_check(state, manual=True, install=pending["version"], context=context)
            if action:
                raise ValueError("Используй .pypyupdates для просмотра команд")
            await self._release_setup(state)
            mode = _BU_MODES.get(state.get("mode"), "не выбран")
            return f"Режим — {mode}. Настройки отправлены в личные сообщения или Избранное.\nПроверить — <code>{self._release_prefix()}pypyupdates check</code>"

    @loader.command(ru_doc="| Скачать навык создания модулей PypyBuilder для ИИ")
    async def pypyskill(self, message):
        """Get the AI skill for this release of PypyBuilder."""
        url = f"{_BU_SITE}download/v{_BU_CURRENT}/pypy-builder"
        await utils.answer(
            message,
            f"🧩 <b>PypyBuilder {_BU_CURRENT} · навык для ИИ</b>\n\n"
            f'📄 <a href="{url}.md">Один файл для чата</a> · приложи к запросу с описанием модуля.\n'
            f'📦 <a href="{url}.zip">ZIP с билдером</a> · для среды, которая умеет запускать Python.\n'
            f'🛠 <a href="{url}.skill">Файл .skill</a> · для совместимого агента с установленным билдером.\n\n'
            "Пример запроса — «Прочитай навык и сделай модуль .tea с моей картинкой, "
            "поиском по сортам чая и кнопками. Проверь сценарии и собери .pypy».",
        )

    @loader.command(ru_doc="[ask|auto|off|check|install ВЕРСИЯ|skip ВЕРСИЯ] | Обновления билдера и PypyLoader")
    async def pypyupdates(self, message):
        """Configure updates of PypyBuilder and PypyLoader."""
        if not self._release_owner() or getattr(message, "sender_id", None) != self._release_owner():
            return
        args = (utils.get_args_raw(message) or "").lower().split()
        try:
            action = args[0] if args else ""
            if len(args) != (2 if action in {"install", "skip"} else int(bool(action))):
                raise ValueError("Проверь аргументы .pypyupdates")
            text = await self._release_action(action, message, version=args[1] if len(args) == 2 else None)
        except Exception as exc:
            text = self._release_error(exc)
        await utils.answer(message, text)

    @_panel_callback_decorator()
    async def pypy_release_callback(self, call):
        data = str(getattr(call, "data", ""))
        match = re.fullmatch(r"pyrel:([0-9a-f]{16}):(ask|auto|off|install|skip)", data)
        if not match or not self._release_owner() or getattr(call, "sender_id", None) != self._release_owner():
            return
        with contextlib.suppress(Exception):
            await call.answer()
        try:
            text = await self._release_action(match[2], call, token=match[1])
        except Exception as exc:
            text = self._release_error(exc)
        try:
            await call.edit(text=text, reply_markup=[])
        except Exception:
            await self._release_message(text)

    @loader.command(ru_doc="<путь> | Проверить проект без запуска кода")
    async def pypydoctor(self, message: Message):
        """<path> | Check a local module before packaging"""
        await self._build_local(message, doctor=True)

    @loader.command(
        ru_doc="<путь> [--install] [--optimize] [--bundle-deps] [--embed-assets] [--protect] [--watermark] | Собрать .pypy"
    )
    async def pypybuild(self, message: Message):
        """<path> [--install] [--optimize] [--bundle-deps] [--embed-assets] [--protect] [--watermark] | Build a local module"""
        await self._build_local(message)

    async def _build_local(self, message: Message, *, doctor=False):
        try:
            source, flags = _build_args(utils.get_args_raw(message) or "", doctor=doctor)
        except (ValueError, OSError) as exc:
            await utils.answer(message, f"❌ {utils.escape_html(str(exc))}")
            return
        do_install = "--install" in flags
        builder = _find_builder_script()
        if builder is None or _builder_version(builder) < (0, 9, 0):
            found = str(builder) if builder else "не найден"
            if builder:
                found += " (v" + ".".join(map(str, _builder_version(builder))) + ")"
            await utils.answer(
                message,
                "❌ Нужен PypyBuilder 0.9.0 или новее. Текущий путь "
                f"<code>{utils.escape_html(found)}</code>.\n"
                "Укажи файл pypy_build.py через PYPY_BUILDER_PATH "
                "или обнови ~/pypy_builder вместе с pypy_sdk.py и pypy_preview.py.",
            )
            return
        if not source.exists():
            await utils.answer(
                message,
                f"❌ Путь не найден: <code>{utils.escape_html(str(source))}</code>",
            )
            return
        loader_mod = None
        if do_install:
            loader_mod = await self._require_loader_and_pass(message)
            if not loader_mod:
                return

        await utils.answer(message, "🔍 Проверяю проект…" if doctor else "⏳ <b>Собираю .pypy...</b>")
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="pypy_tgbuild_"))
        try:
            out_file = tmp_dir / f"{source.stem}.pypy"
            cmd = [sys.executable, str(builder), str(source), "-o", str(out_file)]
            if doctor:
                cmd = [sys.executable, str(builder), "doctor", str(source)]
            if "--embed-assets" in flags:
                cmd.append("--embed-assets")
            if "--bundle-deps" in flags:
                cmd.append("--bundle-deps")
            if "--optimize" in flags:
                cmd.append("--optimize-assets")
            if "--protect" in flags:
                cmd.append("--protect")
            if "--watermark" in flags:
                cmd.append("--watermark")
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if doctor:
                report = (proc.stdout + proc.stderr).strip()
                title = "❌ Есть ошибки" if proc.returncode else "✅ Проверка завершена"
                await utils.answer(message, f"{title}\n<pre>{utils.escape_html(report[:2800])}</pre>")
                return
            if proc.returncode != 0 or not out_file.is_file():
                err = (proc.stderr or proc.stdout or "ошибка сборки").strip()[-800:]
                await utils.answer(
                    message,
                    f"❌ <b>Сборка не удалась:</b>\n<pre>{utils.escape_html(err)}</pre>",
                )
                return
            raw = out_file.read_bytes()
            state = _load_state()
            _append_history(state, "build", source.name, _human_size(len(raw)))
            _save_state(state)

            if do_install and loader_mod is not None:
                await self._install_archive(raw, message, loader_mod=loader_mod)
            else:
                bio = io.BytesIO(raw)
                bio.name = out_file.name
                caption = (
                    f"📦 <b>Собран:</b> <code>{utils.escape_html(out_file.name)}</code> "
                    f"({_human_size(len(raw))})"
                )
                if hasattr(message, "respond"):
                    await message.respond(caption, file=bio)
                else:
                    await utils.answer(message, caption)
        except Exception as exc:
            await utils.answer(
                message,
                f"❌ <b>Ошибка сборки:</b> <code>{utils.escape_html(str(exc))}</code>",
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @loader.command(
        ru_doc="[add | del | revoke | unrevoke | revoke-url | sync | strict] | Доверенные и отозванные ключи Ed25519"
    )
    async def pypytrust(self, message: Message):
        """Manage trusted/revoked Ed25519 keys, signed revocation URLs and strict mode"""
        raw_args = utils.get_args_raw(message).strip()
        parts = raw_args.split()
        state = _load_state()
        trusted = state["trusted_keys"]
        revoked = state["revoked_keys"]
        rev_sources = state["revocation_sources"]

        if not parts:
            mode = "ВКЛ" if state.get("strict_signatures") else "ВЫКЛ"
            lines = [
                "🔐 <b>Ключи разработчиков (Ed25519)</b>",
                f"• Строгий режим: <b>{mode}</b>",
                f"• Доверенных: <b>{len(trusted)}</b> | Отозванных: <b>{len(revoked)}</b> "
                f"| Списков отзыва: <b>{len(rev_sources)}</b>",
            ]
            if trusted:
                lines.append("\n<b>Доверенные:</b>")
                for kid, entry in sorted(trusted.items()):
                    lines.append(
                        f"• <code>{utils.escape_html(entry.get('owner', '?'))}</code> — "
                        f"<code>{utils.escape_html(kid)}</code>"
                    )
            if revoked:
                lines.append("\n<b>Отозванные:</b>")
                for kid, entry in sorted(revoked.items()):
                    lines.append(
                        f"• ⛔ <code>{utils.escape_html(kid)}</code> "
                        f"(<code>{utils.escape_html(entry.get('owner') or '?')}</code>): "
                        f"<code>{utils.escape_html(entry.get('reason') or 'без причины')}</code>"
                    )
            if rev_sources:
                lines.append("\n<b>Списки отзыва (revoke_url):</b>")
                for url, srec in sorted(rev_sources.items()):
                    err = srec.get("last_error")
                    mark = f" (⚠️ {utils.escape_html(str(err))})" if err else ""
                    lines.append(f"• <code>{utils.escape_html(url)}</code>{mark}")
            if not trusted and not revoked and not rev_sources:
                lines.append("<i>Списки пусты.</i>")
            lines.append(
                "\n<i>Команды:</i>\n"
                "<code>.pypytrust add @author &lt;pubkey_b64&gt;</code>\n"
                "<code>.pypytrust del &lt;key_id или @author&gt;</code>\n"
                "<code>.pypytrust revoke &lt;key_id или @author&gt; [причина]</code>\n"
                "<code>.pypytrust unrevoke &lt;key_id&gt;</code>\n"
                "<code>.pypytrust revoke-url add &lt;url&gt; [pubkey_b64]</code>\n"
                "<code>.pypytrust revoke-url del &lt;url&gt;</code>\n"
                "<code>.pypytrust sync</code>\n"
                "<code>.pypytrust strict on|off</code>"
            )
            await utils.answer(message, "\n".join(lines))
            return

        sub = parts[0].lower()
        if sub == "add":
            if len(parts) < 3:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypytrust add @author &lt;pubkey_b64&gt;</code>",
                )
                return
            owner, pub_b64 = parts[1].strip(), parts[2].strip()
            try:
                _rp, canonical_pub, key_id = _decode_ed25519_pubkey(pub_b64)
            except ValueError as exc:
                await utils.answer(
                    message,
                    f"❌ <b>Неверный ключ:</b> <code>{utils.escape_html(str(exc))}</code>",
                )
                return
            rev_entry = _lookup_revoked(state, key_id, canonical_pub)
            if rev_entry is not None:
                await utils.answer(
                    message,
                    f"⛔ <b>Ключ <code>{utils.escape_html(key_id)}</code> находится в списке отозванных</b> "
                    f"(<code>{utils.escape_html(rev_entry.get('reason') or 'без причины')}</code>).\n"
                    f"<i>Если это локальная ошибка:</i> <code>.pypytrust unrevoke {utils.escape_html(key_id)}</code>",
                )
                return
            trusted[key_id] = {
                "owner": owner,
                "public_key": canonical_pub,
                "key_id": key_id,
                "added_at": int(time.time()),
            }
            _append_history(state, "trust", owner, key_id)
            _save_state(state)
            await utils.answer(
                message,
                f"✅ <b>Ключ добавлен в доверенные:</b>\n"
                f"• Автор: <code>{utils.escape_html(owner)}</code>\n"
                f"• Key ID: <code>{utils.escape_html(key_id)}</code>",
            )
            return

        if sub in {"del", "rm", "remove"}:
            if len(parts) < 2:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypytrust del &lt;key_id или @author&gt;</code>",
                )
                return
            needle = parts[1].strip().lower()
            to_delete = [
                kid
                for kid, entry in trusted.items()
                if kid.lower() == needle
                or str(entry.get("owner") or "").lower() == needle
            ]
            if not to_delete:
                await utils.answer(
                    message,
                    f"❌ Ключ <code>{utils.escape_html(parts[1])}</code> не найден.",
                )
                return
            for kid in to_delete:
                del trusted[kid]
            _save_state(state)
            await utils.answer(
                message, f"🗑 <b>Удалено доверенных ключей:</b> {len(to_delete)}"
            )
            return

        if sub == "revoke":
            if len(parts) < 2:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypytrust revoke &lt;key_id или @author&gt; [причина]</code>",
                )
                return
            needle = parts[1].strip().lower()
            reason = " ".join(parts[2:]).strip() or "отозван локально"
            matched_kids = [
                kid
                for kid, entry in trusted.items()
                if kid.lower() == needle
                or str(entry.get("owner") or "").lower() == needle
            ]
            if not matched_kids:
                if re.fullmatch(r"[0-9a-f]{16}", needle):
                    matched_kids = [needle]
                else:
                    await utils.answer(
                        message,
                        "❌ Укажи 16-символьный <code>key_id</code> или @author из доверенных.",
                    )
                    return
            rev_at = _format_iso_utc()
            for kid in matched_kids:
                old_t = trusted.pop(kid, None)
                revoked[kid] = {
                    "key_id": kid,
                    "public_key": old_t.get("public_key") if isinstance(old_t, dict) else None,
                    "owner": old_t.get("owner") if isinstance(old_t, dict) else None,
                    "revoked_at": rev_at,
                    "reason": reason,
                    "source": "local",
                    "issuer_key_id": None,
                }
            _append_history(state, "revoke", ",".join(matched_kids), reason)
            _save_state(state)
            await utils.answer(
                message,
                f"⛔ <b>Отозвано ключей:</b> {len(matched_kids)} "
                f"(<code>{utils.escape_html(', '.join(matched_kids))}</code>)\n"
                f"• Причина: <code>{utils.escape_html(reason)}</code>",
            )
            return

        if sub == "unrevoke":
            if len(parts) < 2:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypytrust unrevoke &lt;key_id&gt;</code>",
                )
                return
            kid = parts[1].strip().lower()
            entry = revoked.pop(kid, None)
            if entry is None:
                await utils.answer(
                    message,
                    f"❌ Ключ <code>{utils.escape_html(kid)}</code> не найден в отозванных.",
                )
                return
            _save_state(state)
            warn = ""
            if isinstance(entry, dict) and entry.get("source") not in (None, "local"):
                warn = (
                    "\n<i>⚠️ Этот ключ пришёл из удалённого revoke_url — "
                    "при следующем .pypytrust sync он снова будет отозван.</i>"
                )
            await utils.answer(
                message,
                f"✅ <b>Снят отзыв с ключа <code>{utils.escape_html(kid)}</code>.</b>" + warn,
            )
            return

        if sub == "revoke-url":
            if len(parts) < 3 or parts[1].lower() not in {"add", "del", "rm", "remove"}:
                await utils.answer(
                    message,
                    "❌ Формат:\n"
                    "<code>.pypytrust revoke-url add &lt;url&gt; [pubkey_b64]</code>\n"
                    "<code>.pypytrust revoke-url del &lt;url&gt;</code>",
                )
                return
            action = parts[1].lower()
            try:
                safe_url = _validate_http_url(parts[2])
            except ValueError as exc:
                await utils.answer(
                    message,
                    f"❌ <b>Неверный URL:</b> <code>{utils.escape_html(str(exc))}</code>",
                )
                return
            if action in {"del", "rm", "remove"}:
                if safe_url not in rev_sources:
                    await utils.answer(
                        message,
                        f"❌ URL <code>{utils.escape_html(safe_url)}</code> не найден.",
                    )
                    return
                del rev_sources[safe_url]
                _save_state(state)
                await utils.answer(
                    message,
                    f"🗑 <b>Удалён список отзыва:</b> <code>{utils.escape_html(safe_url)}</code>",
                )
                return

            pinned_pub = None
            pinned_kid = None
            if len(parts) >= 4:
                try:
                    _rp, pinned_pub, pinned_kid = _decode_ed25519_pubkey(parts[3])
                except ValueError as exc:
                    await utils.answer(
                        message,
                        f"❌ <b>Неверный ключ издателя:</b> <code>{utils.escape_html(str(exc))}</code>",
                    )
                    return

            await utils.answer(message, "⏳ <b>Скачиваю и проверяю список отзыва...</b>")
            try:
                resolved_rev = await asyncio.to_thread(_resolve_smart_url_sync, safe_url)
                raw_rev = await asyncio.to_thread(
                    _download_url_sync,
                    resolved_rev,
                    REVOCATION_SYNC_TIMEOUT,
                    MAX_REVOCATION_BYTES,
                )
                verified = _verify_revocation_list(
                    raw_rev, state=state, expected_pubkey_b64=pinned_pub
                )
                rev_sources[safe_url] = {
                    "url": safe_url,
                    "issuer_pubkey": pinned_pub,
                    "issuer_key_id": pinned_kid,
                }
                applied, skipped = _apply_revocation_list(state, verified, safe_url)
                _save_state(state)
            except (ArchiveRejected, ValueError, OSError, urllib.error.URLError) as exc:
                await utils.answer(
                    message,
                    f"❌ <b>Не удалось подключить список отзыва:</b> "
                    f"<code>{utils.escape_html(str(exc))}</code>",
                )
                return

            skip_note = (
                f"\n• Пропущено без авторизации издателя: <b>{skipped}</b>"
                if skipped
                else ""
            )
            await utils.answer(
                message,
                f"✅ <b>Список отзыва подключён:</b>\n"
                f"• URL: <code>{utils.escape_html(safe_url)}</code>\n"
                f"• Издатель: <code>{utils.escape_html(verified['issuer_owner'])}</code> "
                f"(<code>{utils.escape_html(verified['issuer_key_id'])}</code>)\n"
                f"• Обновлён: <code>{utils.escape_html(verified['updated_at'])}</code>\n"
                f"• Применено записей: <b>{applied}</b>{skip_note}",
            )
            return

        if sub == "sync":
            if not rev_sources:
                await utils.answer(
                    message,
                    "ℹ️ <b>Списки отзыва не настроены.</b>\n"
                    "<i>Добавить:</i> <code>.pypytrust revoke-url add &lt;url&gt; [pubkey_b64]</code>",
                )
                return
            await utils.answer(
                message, f"⏳ <b>Синхронизирую {len(rev_sources)} списков отзыва...</b>"
            )
            rep = await asyncio.to_thread(_sync_revocation_sources_sync, state, True)
            if rep.get("changed"):
                _save_state(state)
            lines = [
                "🔄 <b>Синхронизация списков отзыва:</b>",
                f"• Проверено: <b>{rep['checked']}</b> | применено записей: <b>{rep['applied']}</b>",
            ]
            if rep["skipped"]:
                lines.append(
                    f"• Пропущено (неавторизованный издатель): <b>{rep['skipped']}</b>"
                )
            if rep["errors"]:
                lines.append(
                    "• Ошибки:\n"
                    + "\n".join(
                        f"  - <code>{utils.escape_html(e)}</code>" for e in rep["errors"]
                    )
                )
            await utils.answer(message, "\n".join(lines))
            return

        if sub == "strict":
            if len(parts) < 2 or parts[1].lower() not in {"on", "off", "1", "0", "true", "false"}:
                await utils.answer(
                    message,
                    "❌ Формат: <code>.pypytrust strict on</code> или <code>.pypytrust strict off</code>",
                )
                return
            enabled = parts[1].lower() in {"on", "1", "true"}
            state["strict_signatures"] = enabled
            _save_state(state)
            label = (
                "ВКЛЮЧЁН (ставятся только подписанные доверенными ключами .pypy)"
                if enabled
                else "ВЫКЛЮЧЕН"
            )
            await utils.answer(message, f"🔐 <b>Строгий режим подписей:</b> {label}")
            return

        await utils.answer(
            message,
            "❌ Неизвестная подкоманда. Используй <code>.pypytrust</code> для справки.",
        )

    @loader.command(
        alias="pyi",
        ru_doc="[файл или url] | Проверить .pypy до установки (баннер, подпись, файлы, AST)",
    )
    async def pypyinfo(self, message: Message):
        """[file or url] | Inspect a .pypy archive in memory before installing"""
        url = utils.get_args_raw(message).strip()
        raw: bytes | None = None

        if url:
            try:
                _validate_http_url(url)
            except ValueError as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
            await utils.answer(message, self.strings["downloading_url"])
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
                raw = await asyncio.to_thread(_download_url_sync, resolved)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return
            except (ValueError, OSError, urllib.error.URLError) as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
        else:
            target = message if message.file else (await message.get_reply_message())
            if target is None or target.media is None:
                await utils.answer(message, self.strings["provide_info"])
                return
            try:
                _check_telegram_file_size(target)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return
            raw = await target.download_media(bytes)

        if not raw:
            await utils.answer(message, self.strings["empty_file"])
            return
        if not zipfile.is_zipfile(io.BytesIO(raw)):
            await utils.answer(message, self.strings["not_zip"])
            return

        try:
            info = _inspect_archive(raw)
        except ArchiveRejected as exc:
            await utils.answer(
                message,
                self.strings["rejected"].format(utils.escape_html(str(exc))),
            )
            return
        except ValueError as exc:
            await utils.answer(
                message,
                self.strings["bad_archive"].format(utils.escape_html(str(exc))),
            )
            return

        manifest = info["manifest"]
        lines = [
            f"🔎 <b>Инспекция .pypy:</b> <code>{utils.escape_html(manifest['name'])}</code>",
            _format_sig_line(info["signature"]),
            f"• Класс: <code>{utils.escape_html(manifest['class'])}</code> "
            f"(вход: <code>{utils.escape_html(manifest['entry'])}</code>)",
        ]
        if manifest.get("version_repr"):
            lines.append(
                f"• Версия: <code>{utils.escape_html(manifest['version_repr'])}</code>"
            )
        if manifest.get("builder"):
            lines.append(
                f"• Билдер: <code>{utils.escape_html(manifest['builder'])}</code>"
            )
        if manifest.get("update_url"):
            lines.append(
                f"• Update URL: <code>{utils.escape_html(manifest['update_url'])}</code>"
            )
        declared, observed = info["permissions"]
        lines.append(_html_escape(_passport_text(manifest, info["signature"], declared, observed)))
        if info["has_libs"]:
            lines.append("• Библиотеки: <b>встроенная папка <code>libs/</code></b>")
        if isinstance(info.get("brand"), dict):
            br = info["brand"]
            b_lbl = _format_brand_badge_plain(br, str(info["signature"].get("status") or "unsigned"))
            b_line = f"• Бренд: <b>{utils.escape_html(b_lbl)}</b>"
            if br.get("channel"):
                b_line += f' (<a href="{utils.escape_html(br["channel"])}">канал</a>)'
            lines.append(b_line)
            if br.get("tagline"):
                lines.append(f"  <i>{utils.escape_html(br['tagline'])}</i>")
        if isinstance(info.get("webapp"), dict):
            lines.append(
                f"• Mini App: 🌐 <b>встроен</b> (<code>{utils.escape_html(info['webapp'].get('entry', 'webapp/index.html'))}</code>)"
            )
        if info.get("protected"):
            pr = info["protected"]
            ob = "AST + RAM-шифрование" if pr.get("obfuscated") else "RAM-шифрование"
            lk = (
                f" • привязка к <b>{len(pr.get('locked_keys') or [])}</b> ID"
                if pr.get("lock_mode") == "tg_id"
                else ""
            )
            lines.append(
                f"• Защита: 🔒 <b>{ob}</b> ({pr.get('protected_count', '?')} .py скрыто){lk}"
            )
        lines.append(
            f"• Размер: <b>{_human_size(info['archive_size'])}</b> → "
            f"<b>{_human_size(info['unpacked_size'])}</b> "
            f"({len(info['files'])} файлов)"
        )
        lines.append(f"• SHA-256: <code>{info['sha256'][:16]}</code>")

        if manifest["metadata"]:
            meta_html = "\n".join(
                f"  <code>{utils.escape_html(line)}</code>"
                for line in manifest["metadata"]
            )
            lines.append("\n📋 <b>Метаданные:</b>\n" + meta_html)

        if info["commands"]:
            cmds_html = ", ".join(
                f"<code>.{utils.escape_html(c)}</code>" for c in info["commands"]
            )
            lines.append(f"\n⚡ <b>Команды (AST):</b> {cmds_html}")

        shown = info["files"][:MAX_INFO_FILES]
        files_html = "\n".join(
            f"  • <code>{utils.escape_html(fname)}</code> ({_human_size(fsize)})"
            for fname, fsize in shown
        )
        if len(info["files"]) > MAX_INFO_FILES:
            files_html += f"\n  <i>... и ещё {len(info['files']) - MAX_INFO_FILES}</i>"
        lines.append("\n📁 <b>Файлы:</b>\n" + files_html)

        if info["findings"]:
            audit_html = "\n".join(
                f"  • <code>{utils.escape_html(item)}</code>"
                for item in info["findings"][:15]
            )
            if len(info["findings"]) > 15:
                audit_html += f"\n  <i>... и ещё {len(info['findings']) - 15}</i>"
            lines.append(
                "\n⚠️ <b>Обрати внимание (базовый AST-чек):</b>\n" + audit_html
            )
        else:
            lines.append("\n✅ <b>Базовый AST-чек:</b> явных опасных вызовов не найдено")

        lines.append(
            "<i>AST-чек — вспомогательная проверка, он не заменяет чтение кода.</i>"
        )
        full_text = "\n".join(lines)

        banner = _extract_local_banner(raw) if info.get("has_banner") else None
        if banner and hasattr(message, "respond"):
            try:
                bname, bdata = banner
                bio = io.BytesIO(bdata)
                bio.name = bname
                short_cap = f"🔎 <b>{utils.escape_html(manifest['name'])}</b>"
                if manifest.get("version_repr"):
                    short_cap += f" <code>{utils.escape_html(manifest['version_repr'])}</code>"
                await message.respond(short_cap, file=bio)
            except Exception:
                logger.debug("PypyLoader: не удалось отправить баннер в .pypyinfo")

        await utils.answer(message, full_text)

    @loader.command(
        ru_doc="[all] | Удалить осиротевшие папки .pypy (с all — также снимки для отката)"
    )
    async def pypyclean(self, message: Message):
        """[all] | Remove orphaned unpacked .pypy folders (use 'all' to also purge rollbacks)"""
        arg = utils.get_args_raw(message).strip().lower()
        include_rollbacks = arg == "all"
        removed = _cleanup_orphans(include_rollbacks=include_rollbacks)
        if removed is None:
            await utils.answer(message, self.strings["cleanup_skipped"])
        elif not removed:
            await utils.answer(message, self.strings["cleanup_none"])
        else:
            await utils.answer(
                message, self.strings["cleanup_done"].format(len(removed))
            )

    @loader.command(ru_doc="| Показать статус PypyLoader и установленные нативные .pypy")
    async def pypystatus(self, message: Message):
        """Show PypyLoader status and installed native .pypy packages"""
        base = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
        refs = _referenced_packages()
        state = _load_state()
        modules_state = state.get("modules", {})

        items: list[str] = []
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_symlink() or not child.is_dir():
                    continue
                if refs is not None and child.name not in refs:
                    continue
                marker = child / MARKER_NAME
                try:
                    data = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict) or not data.get("sha256"):
                    continue
                class_name = str(data.get("class") or "?")
                name = str(data.get("name") or class_name)

                tags: list[str] = []
                rec = modules_state.get(class_name)
                if isinstance(rec, dict) and rec.get("package") == child.name:
                    sig_kid = rec.get("signature_key_id")
                    sig_pub = rec.get("signature_pubkey")
                    if isinstance(sig_kid, str) and sig_kid and _lookup_revoked(state, sig_kid, sig_pub):
                        tags.append("⛔revoked")
                    elif rec.get("signature_status") == "trusted":
                        tags.append("✅")
                    sig_exp = rec.get("signature_expires_at")
                    if isinstance(sig_exp, str) and sig_exp:
                        try:
                            if time.time() > _parse_iso_utc(sig_exp).timestamp():
                                tags.append("⌛expired")
                        except ValueError:
                            pass
                    b_obj = rec.get("brand") or data.get("brand")
                    if isinstance(b_obj, dict) and (b_obj.get("badge") or b_obj.get("name")):
                        tags.append(str(b_obj.get("badge") or b_obj.get("name"))[:16])
                    if isinstance(rec.get("webapp") or data.get("webapp"), dict):
                        tags.append("🌐webapp")
                    if rec.get("protected") or data.get("protected"):
                        tags.append("🔒")
                    if rec.get("pinned"):
                        tags.append("pin")
                    if rec.get("update_url"):
                        tags.append("update")
                    if isinstance(rec.get("previous"), dict):
                        tags.append("rollback")
                suffix = f" [{' | '.join(tags)}]" if tags else ""
                items.append(
                    self.strings["status_item"].format(
                        utils.escape_html(class_name),
                        utils.escape_html(name),
                        suffix,
                    )
                )

        version_str = ".".join(str(x) for x in __version__)
        text = self.strings["status_title"].format(version_str, len(items))
        text += "\n" + ("\n".join(items) if items else self.strings["status_none"])
        mode_str = "ВКЛ" if state.get("strict_signatures") else "ВЫКЛ"
        text += "\n" + self.strings["status_trust"].format(
            len(state.get("trusted_keys", {})),
            len(state.get("revoked_keys", {})),
            len(state.get("revocation_sources", {})),
            mode_str,
        )
        if state.get("notify_enabled"):
            text += f"\n🔔 Уведомления об обновах: <b>ВКЛ</b> ({state['notify_interval_hours']} ч.)"
        orphans = _find_orphans()
        if orphans:
            text += "\n" + self.strings["status_orphans"].format(len(orphans))
        await utils.answer(message, text)


    # --- Интерактивная Rich-панель и Витрина PypyHub (v1.5.0) ---------------
    async def _panel_load_module_silent(self, loader_mod, doc: str, fallback_msg=None) -> bool:
        """Загружает модуль через LoaderMod, не ломая активную Rich-форму панели."""
        try:
            return await loader_mod.load_module(doc, None, save_fs=True) is not False
        except (AttributeError, TypeError):
            if fallback_msg is None:
                return False
            return await loader_mod.load_module(doc, fallback_msg, save_fs=True) is not False

    async def _panel_install_raw(
        self,
        raw: bytes,
        loader_mod,
        *,
        source_url: str | None = None,
        fallback_msg=None,
        event_name: str = "install",
    ) -> tuple[bool, str]:
        """Устанавливает .pypy или .py для панели (с полной проверкой Ed25519/лимитов)."""
        if not raw:
            return False, "пустой файл"
        if not zipfile.is_zipfile(io.BytesIO(raw)):
            try:
                doc = raw.decode("utf-8")
            except UnicodeDecodeError:
                return False, "файл не в UTF-8"
            if not await self._panel_load_module_silent(loader_mod, doc, fallback_msg=fallback_msg):
                return False, "Heroku отклонил Python-модуль"
            return True, "Python-модуль установлен"

        state = _load_state()
        if source_url and state.get("revocation_sources"):
            sync_rep = await asyncio.to_thread(_sync_revocation_sources_sync, state)
            if sync_rep.get("changed"):
                _save_state(state)

        cur_tg_id = getattr(getattr(self, "client", None), "tg_id", None)
        if cur_tg_id is None and os.environ.get("PYPY_TG_ID", "").strip().isdigit():
            cur_tg_id = int(os.environ["PYPY_TG_ID"].strip())
        try:
            manifest = _parse_manifest(raw)
            sig_result = _verify_archive_signature(raw, manifest, state=state)
            _enforce_signature_policy(sig_result, state)
            _check_protected_tg_id(manifest.get("protected"), cur_tg_id)
            digest = hashlib.sha256(raw).hexdigest()
            package = _package_name(manifest["class"], digest)
            report, pending = await self._review_install(
                raw, manifest, sig_result, state, source_url, event_name)
            if pending:
                prefix = self.get_prefix() if hasattr(self, "get_prefix") else "."
                return False, f"Нужно подтверждение. Открой паспорт через {prefix}pypypass {pending}"
            _extract_native(raw, manifest, package, digest)
            shim = _render_shim(manifest, package, sig_status=str(sig_result.get("status") or "unsigned"))
        except (ArchiveRejected, ValueError) as exc:
            return False, str(exc)
        except Exception as exc:
            return False, f"ошибка распаковки: {exc}"

        if cur_tg_id is not None:
            setattr(loader, "_PYPY_ACTIVE_TG_ID", int(cur_tg_id))
        try:
            if not await self._panel_load_module_silent(loader_mod, shim, fallback_msg=fallback_msg):
                return False, "Heroku отклонил модуль"
        finally:
            if hasattr(loader, "_PYPY_ACTIVE_TG_ID"):
                delattr(loader, "_PYPY_ACTIVE_TG_ID")
        with contextlib.suppress(Exception):
            _record_installed_module(
                manifest,
                package,
                digest,
                sig_result,
                source_url=source_url,
                event_name=event_name,
            )
        with contextlib.suppress(Exception):
            _cleanup_orphans(keep={package}, grace=AUTO_CLEAN_GRACE)
        return True, f"{manifest['name']} установлен"

    def _panel_render_current(self) -> _Markup:
        win = self._get_win()
        state = _load_state()
        installed = _get_installed_panel_items(state)
        cat_items = win.get("catalog_items") or []
        if not cat_items:
            cache = state.get("catalog_cache") or {}
            for rurl in state.get("catalog_repos") or []:
                rec = cache.get(rurl)
                if isinstance(rec, dict) and isinstance(rec.get("items"), list):
                    cat_items.extend(rec["items"])
            win["catalog_items"] = cat_items

        view = win.get("view", "modules")
        status_text = str(win.get("status") or "")
        busy = bool(win.get("busy"))

        if view == "mod_detail":
            mid = win.get("selected_mod_id", "")
            found = next((i for i in installed if i["id"] == mid), None)
            if found is not None:
                return _render_panel_mod_detail(
                    state,
                    found,
                    status_text=status_text,
                    confirm_purge=bool(win.get("confirm_purge")),
                )
            win["view"] = "modules"

        if view == "cat_detail":
            cid = win.get("selected_cat_id", "")
            found = next((i for i in cat_items if i["id"] == cid), None)
            if found is not None:
                is_inst = any(
                    m["class"].lower() == found["class"].lower() for m in installed
                )
                return _render_panel_cat_detail(
                    state,
                    found,
                    is_inst,
                    status_text=status_text,
                    audit_text=str(win.get("audit") or ""),
                    busy=busy,
                )
            win["view"] = "catalog"

        if view == "catalog":
            return _render_panel_catalog(
                state,
                cat_items,
                installed,
                page=int(win.get("cat_page") or 0),
                status_text=status_text,
                busy=busy,
            )

        if view == "repos":
            return _render_panel_repos(state, status_text=status_text)

        if view == "top":
            return _render_panel_top(state, len(installed), len(cat_items), status_text=status_text)

        if view == "log":
            return _render_panel_log(state, len(installed), len(cat_items))

        if view == "settings":
            return _render_panel_settings(
                state, len(installed), len(cat_items), status_text=status_text
            )

        return _render_panel_modules(
            state,
            installed,
            len(cat_items),
            page=int(win.get("mod_page") or 0),
            status_text=status_text,
            busy=busy,
        )

    async def _panel_show(self, view: str | None = None):
        win = self._get_win()
        if view is not None:
            win["view"] = view
        form = win.get("form")
        if form is None:
            return
        page = self._panel_render_current()
        await form.edit(rich_message=page)

    async def _open_panel(self, message: Message, initial_view: str = "modules") -> bool:
        inline_mgr = getattr(self, "inline", None)
        if inline_mgr is None or not hasattr(inline_mgr, "form"):
            return False
        await self._release_panel_form()
        win = self._new_panel_win()
        win["view"] = initial_view
        win["origin_msg"] = message
        self._panel_win = win
        try:
            win["form"] = await inline_mgr.form(
                "",
                message,
                reply_markup=[
                    [
                        {
                            "text": PANEL_HIDDEN_BTN,
                            "input": "Вставь ссылку на GitHub-репо или прямой URL (.pypy/.py)",
                            "handler": self._panel_input_install,
                            "_switch_query": PANEL_QUERY_INSTALL,
                        }
                    ],
                    [
                        {
                            "text": PANEL_HIDDEN_BTN,
                            "input": "Вставь ссылку на GitHub-репозиторий (owner/repo или https://github.com/...)",
                            "handler": self._panel_input_repo,
                            "_switch_query": PANEL_QUERY_REPO,
                        }
                    ],
                ],
                rich_message="<aside><b>PypyHub</b><br/><i>Загружаю панель...</i></aside>",
                ttl=PANEL_FORM_LIFETIME,
                silent=True,
            )
            await asyncio.sleep(PANEL_SETTLE_DELAY)
            return True
        except Exception as exc:
            logger.warning("PypyHub rich_message unavailable: %s", exc)
            self._panel_win = self._new_panel_win()
            return False

    async def _panel_input_install(self, call, value: str):
        win = self._get_win()
        if win.get("busy"):
            return "⏳ Подожди завершения текущей операции"
        urls = _extract_urls_from_text(value or "")
        if not urls:
            # Поддержка короткого owner/repo
            raw = (value or "").strip()
            if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw):
                urls = [f"https://github.com/{raw}"]
            else:
                return "❌ Вставь http/https ссылку или owner/repo"
        loader_mod = self.lookup("LoaderMod")
        if not loader_mod:
            return "❌ Не найден LoaderMod"
        url = urls[0]
        win["busy"] = True
        win["status"] = f"⏳ Скачиваю {url}..."
        with contextlib.suppress(Exception):
            await self._panel_show("modules")
        try:
            resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
            raw_bytes = await asyncio.to_thread(_download_url_sync, resolved)
            saved_source = url if _is_dynamic_repo_url(url) else resolved
            ok, msg = await self._panel_install_raw(
                raw_bytes,
                loader_mod,
                source_url=saved_source,
                fallback_msg=win.get("origin_msg"),
            )
            win["status"] = f"✅ {msg}" if ok else f"❌ {msg}"
        except Exception as exc:
            win["status"] = f"❌ {exc}"
        finally:
            win["busy"] = False
            with contextlib.suppress(Exception):
                await self._panel_show("modules")
        return None

    async def _panel_input_repo(self, call, value: str):
        win = self._get_win()
        if win.get("busy"):
            return "⏳ Подожди завершения текущей операции"
        try:
            repo_url = _normalize_catalog_repo_url(value or "")
        except ValueError as exc:
            return f"❌ {exc}"
        state = _load_state()
        repos = state.setdefault("catalog_repos", [])
        if repo_url not in repos:
            repos.append(repo_url)
            _append_history(state, "hub_add", repo_url, "витрина")
            _save_state(state)
        win["busy"] = True
        win["status"] = f"⏳ Сканирую {repo_url}..."
        with contextlib.suppress(Exception):
            await self._panel_show("catalog")
        try:
            items, errs = await asyncio.to_thread(_refresh_catalog_sync, state, force=True)
            win["catalog_items"] = items
            win["status"] = (
                f"✅ Подключён {repo_url}"
                if not errs
                else f"⚠️ Обновлено с ошибками ({len(errs)})"
            )
        except Exception as exc:
            win["status"] = f"❌ {exc}"
        finally:
            win["busy"] = False
            with contextlib.suppress(Exception):
                await self._panel_show("catalog")
        return None

    @loader.command(
        alias="pyp",
        ru_doc="| Открыть интерактивную Rich-панель управления модулями и Витрину PypyHub",
    )
    async def pypypanel(self, message: Message):
        """Open the interactive PypyHub Rich Message dashboard"""
        opened = await self._open_panel(message, initial_view="modules")
        if not opened:
            await self.pypystatus(message)
            return
        await self._panel_show("modules")

    @loader.command(
        alias="pyhub",
        ru_doc="[add|del <repo_url>] | Открыть Витрину модулей PypyHub или управлять репозиториями",
    )
    async def pypyhub(self, message: Message):
        """[add|del <repo_url>] | Open the PypyHub Showcase or manage catalog repositories"""
        args = utils.get_args_raw(message).strip().split()
        if len(args) >= 2 and args[0].lower() in {"add", "del", "rm", "remove"}:
            action = args[0].lower()
            try:
                repo_url = _normalize_catalog_repo_url(args[1])
            except ValueError as exc:
                await utils.answer(
                    message,
                    f"❌ <b>Неверная ссылка:</b> <code>{utils.escape_html(str(exc))}</code>",
                )
                return
            state = _load_state()
            repos = state.setdefault("catalog_repos", [])
            if action == "add":
                if repo_url not in repos:
                    repos.append(repo_url)
                _append_history(state, "hub_add", repo_url, "витрина")
                _save_state(state)
                items, errs = await asyncio.to_thread(_refresh_catalog_sync, state, force=True)
                await utils.answer(
                    message,
                    f"✅ <b>Репозиторий добавлен в Витрину:</b> <code>{utils.escape_html(repo_url)}</code>\n"
                    f"• Найдено модулей в витрине: <b>{len(items)}</b>"
                    + (f"\n⚠️ Предупреждений: {len(errs)}" if errs else ""),
                )
                return
            if repo_url in repos:
                repos.remove(repo_url)
                state.get("catalog_cache", {}).pop(repo_url, None)
                _append_history(state, "hub_del", repo_url, "витрина")
                _save_state(state)
                await utils.answer(
                    message,
                    f"🗑 <b>Убран из Витрины:</b> <code>{utils.escape_html(repo_url)}</code>",
                )
            else:
                await utils.answer(
                    message,
                    f"❌ <code>{utils.escape_html(repo_url)}</code> нет в списке Витрины.",
                )
            return

        opened = await self._open_panel(message, initial_view="catalog")
        if not opened:
            state = _load_state()
            items, _ = await asyncio.to_thread(_refresh_catalog_sync, state, force=False)
            lines = [f"🛍 <b>Витрина PypyHub ({len(items)}):</b>"]
            for it in items[:15]:
                lines.append(
                    f"• <b>{utils.escape_html(it['name'])}</b> — "
                    f"<code>.dlm {utils.escape_html(it['install_url'])}</code>"
                )
            await utils.answer(message, "\n".join(lines))
            return

        win = self._get_win()
        state = _load_state()
        win["busy"] = True
        win["status"] = "⏳ Загружаю витрину..."
        await self._panel_show("catalog")
        items, errs = await asyncio.to_thread(_refresh_catalog_sync, state, force=False)
        win["catalog_items"] = items
        win["busy"] = False
        win["status"] = f"⚠️ Ошибок репо: {len(errs)}" if errs else ""
        await self._panel_show("catalog")

    @_panel_callback_decorator()
    async def pypy_panel_callback(self, call):
        data = str(getattr(call, "data", "") or "")
        if not data.startswith("pypyui_"):
            return
        toast = await self._handle_panel_action(data)
        with contextlib.suppress(Exception):
            if toast is not None:
                await call.answer(toast)
            else:
                await call.answer()

    async def _handle_panel_action(self, data: str) -> str | None:
        win = self._get_win()
        if data == "pypyui_noop":
            return None

        if data == "pypyui_close":
            form = win.get("form")
            await self._release_panel_form()
            if form is not None:
                with contextlib.suppress(Exception):
                    await form.delete()
            return "Закрыто"

        if win.get("busy"):
            return "⏳ Операция выполняется..."

        if data == "pypyui_tab_modules":
            win["status"] = ""
            win["confirm_purge"] = False
            await self._panel_show("modules")
            return None

        if data == "pypyui_tab_catalog":
            win["status"] = ""
            win["audit"] = ""
            state = _load_state()
            if not win.get("catalog_items"):
                win["busy"] = True
                win["status"] = "⏳ Загружаю витрину..."
                await self._panel_show("catalog")
                items, errs = await asyncio.to_thread(_refresh_catalog_sync, state, force=False)
                win["catalog_items"] = items
                win["busy"] = False
                win["status"] = f"⚠️ Ошибок репо: {len(errs)}" if errs else ""
            await self._panel_show("catalog")
            return None

        if data == "pypyui_tab_repos":
            win["status"] = ""
            await self._panel_show("repos")
            return None

        if data == "pypyui_tab_top":
            win["status"] = ""
            await self._panel_show("top")
            return None

        if data.startswith("pypyui_killt_"):
            tid = data[len("pypyui_killt_") :]
            state = _load_state()
            killed = False
            for tk in _collect_pypy_tasks(state):
                if tk["id"] == tid:
                    tk["task"].cancel()
                    killed = True
                    _append_history(state, "kill_task", tk["module"], tk["name"])
                    _save_state(state)
                    win["status"] = f"🛑 Задача {tk['name']} ({tk['module']}) остановлена"
                    break
            if not killed:
                win["status"] = "⚠️ Задача уже завершилась"
            await self._panel_show("top")
            return win["status"]

        if data == "pypyui_sync_adv":
            state = _load_state()
            win["busy"] = True
            win["status"] = "⏳ Проверяю подписанные объявления и Kill-Switch..."
            await self._panel_show("top")
            advs = await asyncio.to_thread(_fetch_repo_advisories_sync, state)
            killed_mods = await self._enforce_killswitches(state)
            win["busy"] = False
            win["status"] = (
                f"📢 Объявлений: {len(advs)}"
                + (f" | 🚨 Kill-Switch: {', '.join(killed_mods)}" if killed_mods else "")
            )
            await self._panel_show("top")
            return win["status"]

        if data == "pypyui_t_guard":
            state = _load_state()
            order = ("untrusted", "all", "off")
            cur = state.get("guard_mode", "untrusted")
            nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "untrusted"
            state["guard_mode"] = nxt
            _save_state(state)
            await self._panel_show("settings")
            return f"PypyGuard: {nxt}"

        if data == "pypyui_tab_log":
            win["status"] = ""
            await self._panel_show("log")
            return None

        if data == "pypyui_tab_settings":
            win["status"] = ""
            await self._panel_show("settings")
            return None

        if data.startswith("pypyui_mp_"):
            with contextlib.suppress(ValueError):
                win["mod_page"] = max(0, int(data[len("pypyui_mp_") :]))
            await self._panel_show("modules")
            return None

        if data.startswith("pypyui_cp_"):
            with contextlib.suppress(ValueError):
                win["cat_page"] = max(0, int(data[len("pypyui_cp_") :]))
            await self._panel_show("catalog")
            return None

        if data == "pypyui_catrefresh":
            state = _load_state()
            win["busy"] = True
            win["status"] = "⏳ Обновляю витрину..."
            await self._panel_show("catalog")
            items, errs = await asyncio.to_thread(_refresh_catalog_sync, state, force=True)
            win["catalog_items"] = items
            win["busy"] = False
            win["status"] = (
                f"✅ Обновлено: {len(items)} модулей"
                if not errs
                else f"⚠️ Модулей: {len(items)}, ошибок: {len(errs)}"
            )
            await self._panel_show("catalog")
            return "Витрина обновлена"

        if data.startswith("pypyui_rdel_"):
            rid = data[len("pypyui_rdel_") :]
            state = _load_state()
            repos = state.get("catalog_repos") or []
            target_r = next((r for r in repos if _short_id(r) == rid), None)
            if target_r:
                repos.remove(target_r)
                state.get("catalog_cache", {}).pop(target_r, None)
                _append_history(state, "hub_del", target_r, "витрина")
                _save_state(state)
                win["catalog_items"] = [
                    it for it in (win.get("catalog_items") or []) if it.get("repo_url") != target_r
                ]
                win["status"] = f"🗑 Убран {target_r}"
                await self._panel_show("repos")
                return "Репозиторий удалён"
            return "Не найден"

        if data == "pypyui_rreset":
            state = _load_state()
            state["catalog_repos"] = list(DEFAULT_CATALOG_REPOS)
            state["catalog_cache"] = {}
            _save_state(state)
            win["catalog_items"] = []
            win["status"] = "↺ Восстановлены стандартные репозитории"
            await self._panel_show("repos")
            return "Сброшено"

        if data.startswith("pypyui_m_"):
            win["selected_mod_id"] = data[len("pypyui_m_") :]
            win["confirm_purge"] = False
            win["status"] = ""
            await self._panel_show("mod_detail")
            return None

        if data.startswith("pypyui_c_"):
            win["selected_cat_id"] = data[len("pypyui_c_") :]
            win["status"] = ""
            win["audit"] = ""
            await self._panel_show("cat_detail")
            return None

        if data.startswith("pypyui_ca_"):
            cid = data[len("pypyui_ca_") :]
            item = next((i for i in (win.get("catalog_items") or []) if i["id"] == cid), None)
            if not item:
                return "Модуль не найден"
            win["busy"] = True
            win["status"] = f"🔎 Проверяю {item['name']} в памяти..."
            win["audit"] = ""
            await self._panel_show("cat_detail")
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, item["download_url"])
                raw = await asyncio.to_thread(_download_url_sync, resolved)
                if zipfile.is_zipfile(io.BytesIO(raw)):
                    info = _inspect_archive(raw)
                    sig_st = info["signature"].get("status", "unsigned")
                    findings = info.get("findings") or []
                    audit_s = (
                        f"<b>AST-чек ({_human_size(info['archive_size'])}, {len(info['files'])} ф.):</b><br/>"
                        f"Подпись: <code>{_html_escape(sig_st)}</code><br/>"
                        + (
                            "⚠️ " + "; ".join(_html_escape(f) for f in findings[:4])
                            if findings
                            else "✅ Явных опасных вызовов не найдено"
                        )
                    )
                else:
                    audit_s = f"<b>Python-файл ({_human_size(len(raw))})</b> — готов к установке."
                win["audit"] = audit_s
                win["status"] = ""
            except Exception as exc:
                win["status"] = f"❌ Ошибка проверки: {exc}"
            finally:
                win["busy"] = False
                await self._panel_show("cat_detail")
            return "Проверка завершена"

        if data.startswith("pypyui_ci_"):
            cid = data[len("pypyui_ci_") :]
            item = next((i for i in (win.get("catalog_items") or []) if i["id"] == cid), None)
            if not item:
                return "Модуль не найден"
            loader_mod = self.lookup("LoaderMod")
            if not loader_mod:
                return "❌ Не найден LoaderMod"
            win["busy"] = True
            win["status"] = f"⏳ Устанавливаю {item['name']}..."
            await self._panel_show("cat_detail")
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, item["download_url"])
                raw = await asyncio.to_thread(_download_url_sync, resolved)
                ok, msg = await self._panel_install_raw(
                    raw,
                    loader_mod,
                    source_url=item["install_url"],
                    fallback_msg=win.get("origin_msg"),
                )
                win["status"] = f"✅ {msg}" if ok else f"❌ {msg}"
            except Exception as exc:
                win["status"] = f"❌ {exc}"
            finally:
                win["busy"] = False
                await self._panel_show("cat_detail")
            return win["status"][:180]

        if data.startswith("pypyui_mpin_"):
            mid = data[len("pypyui_mpin_") :]
            state = _load_state()
            item = next((i for i in _get_installed_panel_items(state) if i["id"] == mid), None)
            if not item:
                return "Модуль не найден"
            cls_name = item["class"]
            rec = state["modules"].get(cls_name)
            if isinstance(rec, dict):
                rec["pinned"] = not bool(rec.get("pinned"))
                _append_history(state, "pin" if rec["pinned"] else "unpin", cls_name, "панель")
                _save_state(state)
                win["status"] = "📌 Заморожен" if rec["pinned"] else "📍 Разморожен"
                await self._panel_show("mod_detail")
                return win["status"]
            return "Нет записи в состоянии"

        if data.startswith("pypyui_mu_"):
            mid = data[len("pypyui_mu_") :]
            state = _load_state()
            item = next((i for i in _get_installed_panel_items(state) if i["id"] == mid), None)
            if not item:
                return "Модуль не найден"
            rec = item["rec"]
            upd_url = rec.get("update_url")
            if not upd_url:
                return "Нет URL обновления"
            loader_mod = self.lookup("LoaderMod")
            if not loader_mod:
                return "❌ Не найден LoaderMod"
            win["busy"] = True
            win["status"] = f"⏳ Проверяю обновление {item['class']}..."
            await self._panel_show("mod_detail")
            try:
                d_mode, d_raw, d_stats = await asyncio.to_thread(
                    _try_delta_update_sync, upd_url, item["class"], rec
                )
                if d_mode == "uptodate":
                    win["status"] = "✅ Уже актуальная версия"
                    win["busy"] = False
                    await self._panel_show("mod_detail")
                    return win["status"]
                if d_mode == "delta" and d_raw:
                    raw = d_raw
                else:
                    resolved = await asyncio.to_thread(_resolve_smart_url_sync, upd_url)
                    raw = await asyncio.to_thread(_download_url_sync, resolved)
                    d_stats = None
                if hashlib.sha256(raw).hexdigest() == rec.get("sha256"):
                    win["status"] = "✅ Уже актуальная версия"
                else:
                    ok, msg = await self._panel_install_raw(
                        raw,
                        loader_mod,
                        source_url=upd_url,
                        fallback_msg=win.get("origin_msg"),
                        event_name="update",
                    )
                    win["status"] = f"🔄 {msg}" if ok else f"❌ {msg}"
            except Exception as exc:
                win["status"] = f"❌ {exc}"
            finally:
                win["busy"] = False
                await self._panel_show("mod_detail")
            return win["status"][:180]

        if data.startswith("pypyui_mrb_"):
            mid = data[len("pypyui_mrb_") :]
            state = _load_state()
            item = next((i for i in _get_installed_panel_items(state) if i["id"] == mid), None)
            if not item:
                return "Модуль не найден"
            cls_name = item["class"]
            rec = state["modules"].get(cls_name)
            prev = rec.get("previous") if isinstance(rec, dict) else None
            if not isinstance(prev, dict):
                return "Нет снимка для отката"
            prev_kid = prev.get("signature_key_id")
            if isinstance(prev_kid, str) and prev_kid and _lookup_revoked(state, prev_kid, prev.get("signature_pubkey")):
                win["status"] = f"⛔ Откат заблокирован: ключ {prev_kid} отозван"
                await self._panel_show("mod_detail")
                return "Ключ отозван"
            prev_pkg = prev.get("package")
            prev_entry = prev.get("entry") or "main.py"
            prev_sha = prev.get("sha256") or ""
            target = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME / str(prev_pkg)
            if not _marker_matches(target / MARKER_NAME, prev_sha, target, prev_entry):
                win["status"] = "❌ Папка предыдущей версии уже удалена"
                await self._panel_show("mod_detail")
                return "Снимок удалён"
            loader_mod = self.lookup("LoaderMod")
            if not loader_mod:
                return "❌ Не найден LoaderMod"
            manifest = {
                "class": prev.get("class") or cls_name,
                "name": prev.get("name") or cls_name,
                "entry": prev_entry,
                "metadata": list(prev.get("metadata") or []),
                "version_repr": prev.get("version_repr"),
                "protected": prev.get("protected"),
                "_installed_hashes": prev.get("installed_hashes"),
                "_verified_pubkey": prev.get("signature_pubkey"),
            }
            shim = _render_shim(manifest, prev_pkg, sig_status=prev.get("signature_status", "unsigned"))
            if not await self._panel_load_module_silent(loader_mod, shim, fallback_msg=win.get("origin_msg")):
                win["status"] = "❌ Heroku отклонил откат. История не изменена."
                await self._panel_show("mod_detail")
                return win["status"]
            old_cur = {k: v for k, v in rec.items() if k != "previous"}
            swapped = dict(prev)
            swapped["installed_at"] = int(time.time())
            swapped["pinned"] = bool(rec.get("pinned"))
            swapped["previous"] = old_cur
            state["modules"][cls_name] = swapped
            _append_history(state, "rollback", cls_name, str(prev_pkg))
            _save_state(state)
            win["status"] = f"⏪ Откатил {cls_name}"
            await self._panel_show("mod_detail")
            return "Откат выполнен"

        if data.startswith("pypyui_maskrm_"):
            win["selected_mod_id"] = data[len("pypyui_maskrm_") :]
            win["confirm_purge"] = True
            win["status"] = "⚠️ Выбери режим удаления ниже"
            await self._panel_show("mod_detail")
            return None

        if data.startswith("pypyui_mrm_") or data.startswith("pypyui_mpurge_"):
            purge = data.startswith("pypyui_mpurge_")
            mid = data[len("pypyui_mpurge_") :] if purge else data[len("pypyui_mrm_") :]
            state = _load_state()
            item = next((i for i in _get_installed_panel_items(state) if i["id"] == mid), None)
            if not item:
                return "Модуль не найден"
            cls_name = item["class"]
            rec = item["rec"]
            pkg_names = {p for p in (rec.get("package"), (rec.get("previous") or {}).get("package")) if isinstance(p, str)}
            loader_mod = self.lookup("LoaderMod")
            if loader_mod is not None and callable(getattr(loader_mod, "unload_module", None)):
                with contextlib.suppress(Exception):
                    r = loader_mod.unload_module(cls_name)
                    if asyncio.iscoroutine(r):
                        await r
            modules_dir = pathlib.Path(loader.LOADED_MODULES_DIR)
            if modules_dir.is_dir():
                for shim_path in modules_dir.glob("*.py"):
                    try:
                        txt = shim_path.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
                    if (cls_name in _CLASS_REF_RE.findall(txt) and _PACKAGE_REF_RE.findall(txt)) or any(
                        p in pkg_names for p in _PACKAGE_REF_RE.findall(txt)
                    ):
                        with contextlib.suppress(OSError):
                            shim_path.unlink()
            for pkg in pkg_names:
                pdir = modules_dir / NATIVE_ROOT_NAME / pkg
                if pdir.is_dir() and not pdir.is_symlink():
                    shutil.rmtree(pdir, ignore_errors=True)
            if purge:
                ddir = modules_dir / NATIVE_DATA_ROOT_NAME / cls_name
                if ddir.is_dir() and not ddir.is_symlink():
                    shutil.rmtree(ddir, ignore_errors=True)
            state["modules"].pop(cls_name, None)
            state.get("notify_seen_hashes", {}).pop(cls_name, None)
            _append_history(state, "remove", cls_name, "purge" if purge else "keep data")
            _save_state(state)
            win["confirm_purge"] = False
            win["status"] = f"🗑 Удалён {cls_name}" + (" (+DATA)" if purge else "")
            await self._panel_show("modules")
            return win["status"]

        if data == "pypyui_updall":
            loader_mod = self.lookup("LoaderMod")
            if not loader_mod:
                return "❌ Не найден LoaderMod"
            state = _load_state()
            installed = _get_installed_panel_items(state)
            cands = [i for i in installed if i["rec"].get("update_url") and not i["rec"].get("pinned")]
            if not cands:
                return "Нет модулей с update_url"
            win["busy"] = True
            win["status"] = f"⏳ Проверяю {len(cands)} модулей..."
            await self._panel_show("modules")
            upd_cnt = 0
            err_cnt = 0
            try:
                for it in cands:
                    u = it["rec"]["update_url"]
                    try:
                        res_u = await asyncio.to_thread(_resolve_smart_url_sync, u)
                        raw = await asyncio.to_thread(_download_url_sync, res_u)
                        if raw and hashlib.sha256(raw).hexdigest() != it["rec"].get("sha256"):
                            ok, _ = await self._panel_install_raw(
                                raw,
                                loader_mod,
                                source_url=u,
                                fallback_msg=win.get("origin_msg"),
                                event_name="update",
                            )
                            if ok:
                                upd_cnt += 1
                            else:
                                err_cnt += 1
                    except Exception:
                        err_cnt += 1
                win["status"] = f"🔄 Обновлено: {upd_cnt}, ошибок: {err_cnt}"
            finally:
                win["busy"] = False
                await self._panel_show("modules")
            return win["status"]

        if data == "pypyui_clean":
            removed = _cleanup_orphans()
            if removed is None:
                win["status"] = "⚠️ Чистка пропущена (проверь рабочую папку)"
            elif not removed:
                win["status"] = "✨ Чистить нечего"
            else:
                win["status"] = f"🧹 Удалено папок: {len(removed)}"
            await self._panel_show()
            return win["status"]

        if data == "pypyui_sync_rev":
            state = _load_state()
            if not state.get("revocation_sources"):
                return "Списки отзыва не настроены"
            win["busy"] = True
            win["status"] = "⏳ Синхронизирую списки отзыва..."
            await self._panel_show("settings")
            rep = await asyncio.to_thread(_sync_revocation_sources_sync, state, True)
            if rep.get("changed"):
                _save_state(state)
            win["busy"] = False
            win["status"] = f"🔄 Проверено: {rep['checked']}, применено: {rep['applied']}"
            await self._panel_show("settings")
            return win["status"]

        if data == "pypyui_t_strict":
            state = _load_state()
            state["strict_signatures"] = not bool(state.get("strict_signatures"))
            _save_state(state)
            await self._panel_show("settings")
            return "Strict: ВКЛ" if state["strict_signatures"] else "Strict: ВЫКЛ"

        if data == "pypyui_t_notify":
            state = _load_state()
            state["notify_enabled"] = not bool(state.get("notify_enabled"))
            _save_state(state)
            task = getattr(self, "_notify_task", None)
            if state["notify_enabled"]:
                if task is None or task.done():
                    self._notify_task = asyncio.create_task(self._notify_loop())
            elif task is not None and not task.done():
                task.cancel()
            await self._panel_show("settings")
            return "Уведомления: ВКЛ" if state["notify_enabled"] else "Уведомления: ВЫКЛ"

        if data == "pypyui_t_banners":
            state = _load_state()
            state["ui_show_banners"] = not bool(state.get("ui_show_banners", True))
            _save_state(state)
            await self._panel_show("settings")
            return "Баннеры: ВКЛ" if state["ui_show_banners"] else "Баннеры: ВЫКЛ"

        if data == "pypyui_t_emoji":
            state = _load_state()
            state["ui_use_tg_emoji"] = not bool(state.get("ui_use_tg_emoji", True))
            _save_state(state)
            await self._panel_show("settings")
            return "TG-эмодзи: ВКЛ" if state["ui_use_tg_emoji"] else "TG-эмодзи: ВЫКЛ"

        return None


    @loader.command(
        ru_doc="[файл или url] | Проверить .py / .pypy / .png на скрытые вотермарки (Zero-Width и PNG LSB)"
    )
    async def pypywm(self, message: Message):
        """[file or url] | Developer watermark forensics (Zero-Width Unicode & PNG LSB)"""
        url = utils.get_args_raw(message).strip()
        raw: bytes | None = None
        fname = "file"

        if url:
            try:
                _validate_http_url(url)
            except ValueError as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
            await utils.answer(message, self.strings["downloading_url"])
            try:
                resolved = await asyncio.to_thread(_resolve_smart_url_sync, url)
                raw = await asyncio.to_thread(_download_url_sync, resolved)
                fname = resolved.rsplit("/", 1)[-1] or "file"
            except Exception as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(utils.escape_html(str(exc))),
                )
                return
        else:
            target = message if message.file else (await message.get_reply_message())
            if target is None or target.media is None:
                await utils.answer(
                    message,
                    "❌ Ответь командой <code>.pypywm</code> на .py / .pypy / .png или передай URL.",
                )
                return
            try:
                _check_telegram_file_size(target)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return
            fname = str(getattr(getattr(target, "file", None), "name", None) or "file")
            raw = await target.download_media(bytes)

        if not raw:
            await utils.answer(message, self.strings["empty_file"])
            return

        state = _load_state()
        trusted = state.get("trusted_keys", {})
        zw_hits: list[tuple[str, dict]] = []
        png_hits: list[tuple[str, dict]] = []

        if zipfile.is_zipfile(io.BytesIO(raw)):
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                        continue
                    if info.filename.endswith(".py") and info.file_size <= MAX_TEXT_VIEW_BYTES:
                        txt = zf.read(info.filename).decode("utf-8-sig", errors="replace")
                        for h in _scan_zw_watermarks(txt, trusted):
                            zw_hits.append((info.filename, h))
                    elif info.filename.lower().endswith(".png") and info.file_size <= MAX_BANNER_BYTES:
                        h = _scan_png_lsb_watermark(zf.read(info.filename), trusted)
                        if h:
                            png_hits.append((info.filename, h))
        elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
            h = _scan_png_lsb_watermark(raw, trusted)
            if h:
                png_hits.append((fname, h))
        else:
            txt = raw.decode("utf-8-sig", errors="replace")
            for h in _scan_zw_watermarks(txt, trusted):
                zw_hits.append((fname, h))
            m_pay = re.search(r'_PYPY_PAYLOAD\s*=\s*"""([\s\S]*?)"""', txt)
            if m_pay:
                with contextlib.suppress(Exception):
                    zb = base64.b64decode(m_pay.group(1), validate=False)
                    if zipfile.is_zipfile(io.BytesIO(zb)):
                        with zipfile.ZipFile(io.BytesIO(zb)) as zf:
                            for info in zf.infolist():
                                if info.is_dir():
                                    continue
                                if info.filename.endswith(".py") and info.file_size <= MAX_TEXT_VIEW_BYTES:
                                    t2 = zf.read(info.filename).decode("utf-8-sig", errors="replace")
                                    for h in _scan_zw_watermarks(t2, trusted):
                                        zw_hits.append((info.filename, h))
                                elif info.filename.lower().endswith(".png") and info.file_size <= MAX_BANNER_BYTES:
                                    h = _scan_png_lsb_watermark(zf.read(info.filename), trusted)
                                    if h:
                                        png_hits.append((info.filename, h))

        lines = [f"🕵️ <b>Проверка вотермарок:</b> <code>{utils.escape_html(fname)}</code>"]
        if zw_hits:
            lines.append(f"\n<b>[Слой 1] Zero-Width Unicode ({len(zw_hits)}):</b>")
            for fn, h in zw_hits[:10]:
                v_s = "✅ Ed25519" if h.get("verified") is True else ("⚠️ не в trusted" if h.get("signed") else "хеш")
                lines.append(
                    f"• <code>{utils.escape_html(fn)}</code>: "
                    f"<b>{utils.escape_html(h['author'])}</b> / "
                    f"<code>{utils.escape_html(h['module'])}</code> ({utils.escape_html(h['date'])}, {v_s})"
                )
        else:
            lines.append("\n<b>[Слой 1] Zero-Width:</b> не найдено")

        if png_hits:
            lines.append(f"\n<b>[Слой 2] PNG LSB стеганография ({len(png_hits)}):</b>")
            for fn, h in png_hits[:10]:
                v_s = "✅ Ed25519" if h.get("verified") is True else ("⚠️ не в trusted" if h.get("signed") else "хеш")
                lines.append(
                    f"• <code>{utils.escape_html(fn)}</code>: "
                    f"<b>{utils.escape_html(h['author'])}</b> / "
                    f"<code>{utils.escape_html(h['module'])}</code> ({utils.escape_html(h['date'])}, {v_s})"
                )
        else:
            lines.append("\n<b>[Слой 2] PNG LSB:</b> не найдено")

        if not zw_hits and not png_hits:
            lines.append(
                "\n<i>Для AST-сравнения (Слой 3) используй в Termux:</i>\n"
                "<code>pypy_build.py check-wm &lt;файл&gt; --ref &lt;оригинал_или_.fp.json&gt;</code>"
            )
        await utils.answer(message, "\n".join(lines))


    async def _enforce_killswitches(self, state: dict) -> list[str]:
        """Применяет авторизованные Ed25519 Kill-Switch advisories к установленным модулям."""
        killed: list[str] = []
        modules = state.get("modules") or {}
        loader_mod = self.lookup("LoaderMod")
        modules_dir = pathlib.Path(loader.LOADED_MODULES_DIR)

        for adv in state.get("advisories") or []:
            if not isinstance(adv, dict) or adv.get("level") != "critical":
                continue
            if not (adv.get("kill_sha256") or adv.get("kill_version")):
                continue
            for mod_key, rec in list(modules.items()):
                if not isinstance(rec, dict) or rec.get("killed"):
                    continue
                if not _advisory_matches_installed(adv, rec):
                    continue
                cls_name = str(rec.get("class") or mod_key)
                if loader_mod is not None and callable(getattr(loader_mod, "unload_module", None)):
                    with contextlib.suppress(Exception):
                        r = loader_mod.unload_module(cls_name)
                        if asyncio.iscoroutine(r):
                            await r
                pkg = rec.get("package")
                if modules_dir.is_dir():
                    for sp in modules_dir.glob("*.py"):
                        try:
                            txt = sp.read_text(encoding="utf-8")
                        except (OSError, UnicodeDecodeError):
                            continue
                        if (cls_name in _CLASS_REF_RE.findall(txt) and _PACKAGE_REF_RE.findall(txt)) or (
                            isinstance(pkg, str) and pkg in _PACKAGE_REF_RE.findall(txt)
                        ):
                            with contextlib.suppress(OSError):
                                sp.unlink()
                rec["killed"] = True
                rec["killed_reason"] = adv.get("message") or "Kill-Switch"
                _append_history(state, "killswitch", cls_name, str(adv.get("message") or "")[:100])
                killed.append(cls_name)
        if killed:
            _save_state(state)
        return killed

    @loader.command(
        ru_doc="[mode off|untrusted|all | allow/deny <модуль> | log | clear] | Песочница PypyGuard"
    )
    async def pypyguard(self, message: Message):
        """Manage PypyGuard runtime sandbox & permission firewall"""
        parts = utils.get_args_raw(message).strip().split()
        state = _load_state()
        guard, _ = _get_guard_and_metrics()

        if not parts or parts[0].lower() == "status":
            evs = state.get("guard_events") or []
            ovs = state.get("guard_overrides") or {}
            lines = [
                "🛡 <b>PypyGuard — песочница и файрвол прав</b>",
                f"• Режим: <b>{utils.escape_html(state.get('guard_mode', 'untrusted'))}</b>",
                f"• Заблокировано попыток: <b>{len(evs)}</b>",
            ]
            if ovs:
                ov_s = ", ".join(
                    f"<code>{utils.escape_html(k)}={utils.escape_html(v)}</code>"
                    for k, v in sorted(ovs.items())
                )
                lines.append(f"• Исключения: {ov_s}")
            lines.append(
                "\n<i>Команды:</i>\n"
                "<code>.pypyguard mode off|untrusted|all</code>\n"
                "<code>.pypyguard allow|deny &lt;модуль&gt;</code>\n"
                "<code>.pypyguard log</code> / <code>.pypyguard clear</code>"
            )
            await utils.answer(message, "\n".join(lines))
            return

        sub = parts[0].lower()
        if sub == "mode" and len(parts) >= 2 and parts[1].lower() in {"off", "untrusted", "all"}:
            state["guard_mode"] = parts[1].lower()
            _save_state(state)
            if state["guard_mode"] != "off":
                guard.ensure_hook()
            await utils.answer(
                message,
                f"🛡 <b>Режим PypyGuard:</b> <code>{utils.escape_html(state['guard_mode'])}</code>",
            )
            return

        if sub in {"allow", "deny"} and len(parts) >= 2:
            mod_name = parts[1].strip()
            state.setdefault("guard_overrides", {})[mod_name] = sub
            _save_state(state)
            guard.set_module_guard(mod_name, guarded=(sub == "deny"))
            lbl = "разрешён (без песочницы)" if sub == "allow" else "в строгой песочнице"
            await utils.answer(
                message,
                f"🛡 <b>Модуль <code>{utils.escape_html(mod_name)}</code>:</b> {lbl}",
            )
            return

        if sub == "log":
            evs = state.get("guard_events") or []
            if not evs:
                await utils.answer(message, "🛡 <b>Журнал PypyGuard чист</b> — нарушений не зафиксировано.")
                return
            lines = [f"🛡 <b>Заблокированные попытки PypyGuard ({len(evs)}):</b>"]
            for e in reversed(evs[-12:]):
                lines.append(
                    f"• <code>{utils.escape_html(str(e.get('ts', ''))[5:16].replace('T', ' '))}</code> "
                    f"<b>{utils.escape_html(e.get('module', '?'))}</b> → "
                    f"<code>{utils.escape_html(e.get('event', '?'))}</code> "
                    f"({utils.escape_html(e.get('detail', ''))})"
                )
            await utils.answer(message, "\n".join(lines))
            return

        if sub == "clear":
            state["guard_events"] = []
            _save_state(state)
            await utils.answer(message, "🧹 <b>Журнал PypyGuard очищен.</b>")
            return

        await utils.answer(message, "❌ Формат: <code>.pypyguard [status|mode|allow|deny|log|clear]</code>")

    @loader.command(ru_doc="[kill <task_id>] | Диспетчер задач PypyTop и анти-FloodWait радар")
    async def pypytop(self, message: Message):
        """Show PypyTop resource/FloodWait radar or kill a hung module task"""
        parts = utils.get_args_raw(message).strip().split()
        state = _load_state()
        if len(parts) >= 2 and parts[0].lower() == "kill":
            tid = parts[1].strip()
            for tk in _collect_pypy_tasks(state):
                if tk["id"] == tid or str(tk["full_id"]) == tid:
                    tk["task"].cancel()
                    _append_history(state, "kill_task", tk["module"], tk["name"])
                    _save_state(state)
                    await utils.answer(
                        message,
                        f"🛑 <b>Задача остановлена:</b> <code>{utils.escape_html(tk['name'])}</code> "
                        f"(модуль <code>{utils.escape_html(tk['module'])}</code>)",
                    )
                    return
            await utils.answer(message, f"❌ Задача <code>{utils.escape_html(tid)}</code> не найдена.")
            return

        snap = _collect_pypytop_snapshot(state)
        lines = [
            f"📊 <b>PypyTop</b> — RAM: <b>{snap['rss_mb']:.1f} МБ</b> | Диск: <b>{_human_size(snap['total_disk'])}</b>",
        ]
        if snap["rows"]:
            lines.append("\n<b>Модули (анти-FloodWait радар):</b>")
            for r in snap["rows"][:12]:
                g = " 🛡" if r["guarded"] else ""
                lines.append(
                    f"• {r['flood_icon']} <code>{utils.escape_html(r['class'])}</code>{g} — "
                    f"API: <b>{r['rpm']}/мин</b> | задач: <b>{r['tasks']}</b> | DATA: {_human_size(r['data_bytes'])}"
                )
        else:
            lines.append("<i>Активных .pypy-модулей нет.</i>")
        if snap["tasks"]:
            lines.append("\n<b>Фоновые asyncio-задачи:</b>")
            for tk in snap["tasks"][:10]:
                lines.append(
                    f"• <code>{tk['id']}</code> — <b>{utils.escape_html(tk['module'])}</b>: "
                    f"<code>{utils.escape_html(tk['name'])}</code> "
                    f"(убить: <code>.pypytop kill {tk['id']}</code>)"
                )
        await utils.answer(message, "\n".join(lines))

    @loader.command(ru_doc="[sync | dismiss <id>] | Подписанные объявления и Kill-Switch от авторов")
    async def pypyadvisory(self, message: Message):
        """Sync and inspect Ed25519-signed author announcements and kill-switches"""
        parts = utils.get_args_raw(message).strip().split()
        state = _load_state()
        if parts and parts[0].lower() == "dismiss" and len(parts) >= 2:
            aid = parts[1].strip()
            dis = state.setdefault("dismissed_advisories", [])
            if aid not in dis:
                dis.append(aid)
                _save_state(state)
            await utils.answer(message, f"✅ Объявление <code>{utils.escape_html(aid)}</code> скрыто.")
            return

        if parts and parts[0].lower() == "sync":
            await utils.answer(message, "⏳ <b>Проверяю подписанные объявления и Kill-Switch...</b>")
            advs = await asyncio.to_thread(_fetch_repo_advisories_sync, state)
            killed = await self._enforce_killswitches(state)
            msg = f"📢 <b>Проверено:</b> валидных объявлений: <b>{len(advs)}</b>"
            if killed:
                msg += (
                    "\n🚨 <b>Отключены по Kill-Switch:</b> "
                    + ", ".join(f"<code>{utils.escape_html(k)}</code>" for k in killed)
                )
            await utils.answer(message, msg)
            return

        advs = state.get("advisories") or []
        if not advs:
            await utils.answer(
                message,
                "📢 <b>Активных объявлений нет.</b>\n<i>Синхронизировать:</i> <code>.pypyadvisory sync</code>",
            )
            return
        lines = [f"📢 <b>Подписанные объявления авторов ({len(advs)}):</b>"]
        for a in advs[:10]:
            ic = "🚨" if a.get("level") == "critical" else ("⚠️" if a.get("level") == "warn" else "ℹ️")
            lines.append(
                f"• {ic} <code>{utils.escape_html(a.get('id', '?'))}</code> "
                f"<b>[{utils.escape_html(a.get('module', '*'))}]</b> — "
                f"{utils.escape_html(a.get('message', ''))} "
                f"(<i>{utils.escape_html(a.get('issuer_owner', '?'))}</i>)"
            )
        await utils.answer(message, "\n".join(lines))

    @loader.command(ru_doc="[status | start | stop | port <N> | public <url|off>] | Мост Telegram Mini Apps")
    async def pypyweb(self, message: Message):
        """Manage built-in HTTP/JSON bridge for .pypy Telegram Mini Apps (webapp/)"""
        parts = utils.get_args_raw(message).strip().split()
        state = _load_state()
        srv = _get_webapp_server()

        if not parts or parts[0].lower() == "status":
            st_lbl = f"запущен на 127.0.0.1:{srv.port}" if srv.running else "остановлен"
            pub = state.get("webapp_public_url") or "не задан (локальный режим)"
            apps = sorted(srv._apps)
            lines = [
                "🌐 <b>PypyWebApp — мост Telegram Mini Apps</b>",
                f"• Статус: <b>{st_lbl}</b>",
                f"• Публичный HTTPS URL: <code>{utils.escape_html(pub)}</code>",
                f"• Зарегистрировано Mini Apps: <b>{len(apps)}</b>"
                + (f" ({', '.join(apps)})" if apps else ""),
                "\n<i>Команды:</i> <code>.pypyweb start</code>, <code>stop</code>, "
                "<code>port &lt;N&gt;</code>, <code>public &lt;https_url|off&gt;</code>",
            ]
            await utils.answer(message, "\n".join(lines))
            return

        sub = parts[0].lower()
        if sub == "start":
            port = await srv.start(int(state.get("webapp_port") or 0))
            await utils.answer(message, f"🌐 <b>PypyWebApp запущен</b> на <code>http://127.0.0.1:{port}</code>")
            return
        if sub == "stop":
            await srv.stop()
            await utils.answer(message, "🛑 <b>PypyWebApp остановлен.</b>")
            return
        if sub == "port" and len(parts) >= 2 and parts[1].isdigit():
            pnum = max(0, min(65535, int(parts[1])))
            state["webapp_port"] = pnum
            _save_state(state)
            await utils.answer(message, f"⚙️ <b>Порт PypyWebApp сохранён:</b> <code>{pnum}</code>")
            return
        if sub == "public" and len(parts) >= 2:
            val = parts[1].strip()
            if val.lower() == "off":
                state["webapp_public_url"] = ""
                _save_state(state)
                await utils.answer(message, "🌐 <b>Публичный URL сброшен (локальный режим).</b>")
                return
            try:
                safe_u = _validate_http_url(val).rstrip("/")
            except ValueError as exc:
                await utils.answer(message, f"❌ {utils.escape_html(str(exc))}")
                return
            state["webapp_public_url"] = safe_u
            _save_state(state)
            await utils.answer(
                message, f"🌐 <b>Публичный URL Mini Apps сохранён:</b> <code>{utils.escape_html(safe_u)}</code>"
            )
            return

        await utils.answer(message, "❌ Формат: <code>.pypyweb [status|start|stop|port N|public url]</code>")
