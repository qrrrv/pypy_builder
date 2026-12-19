# meta developer: @JavaScript_XD
# scope: heroku_min 2.2.0

"""PypyLoader — нативные .pypy-архивы для Heroku Userbot (v1.4.0 / PypyBuilder v0.6.0).

Модуль-расширение загрузчика. Перехватывает .lm и .dlm, обучая их ставить
настоящие zip-архивы .pypy (с исходниками, ассетами и libs/) из файлов, прямых URL
и обычных ссылок на GitHub-репозитории (https://github.com/user/repo).

Возможности v1.4.0:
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
import datetime
import difflib
import hashlib
import io
import json
import keyword
import logging
import os
import pathlib
import re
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

__version__ = (1, 4, 0)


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
    }
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return default
    if not isinstance(data, dict):
        return default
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
        "pinned": pinned,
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
        "_raw": manifest,
    }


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
        "signature": sig_result,
        "sha256": digest,
        "archive_size": len(raw),
        "unpacked_size": total_unpacked,
        "files": sorted(files, key=lambda item: item[0]),
        "commands": commands,
        "findings": findings,
        "has_libs": has_libs,
        "has_banner": any(f.lower() in BANNER_CANDIDATES for f, _ in files),
    }


# --- Распаковка, shim и сборка мусора ---------------------------------------
def _marker_matches(
    marker: pathlib.Path, digest: str, target: pathlib.Path, entry: str
) -> bool:
    try:
        if not marker.is_file():
            return False
        if not (target / entry).is_file() or not (target / "__init__.py").is_file():
            return False
        data = json.loads(marker.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("sha256") == digest
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _extract_native(
    raw: bytes, manifest: dict, package: str, digest: str
) -> pathlib.Path:
    base = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
    target = base / package
    marker = target / MARKER_NAME
    entry = manifest["entry"]

    if _marker_matches(marker, digest, target, entry):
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


def _render_shim(manifest: dict, package: str) -> str:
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
        + "_pypy_pkg.PACKAGE_DIR = _PYPY_PKG_DIR\n"
        + '_pypy_pkg.ASSETS_DIR = _PYPY_PKG_DIR / "assets"\n'
        + "_pypy_module = _pypy_importlib.import_module(\n"
        + '    "heroku.{}.{}".format(_PYPY_PACKAGE, _PYPY_ENTRY)\n'
        + ")\n"
        + f"{class_name} = getattr(_pypy_module, _PYPY_CLASS)\n"
        + f'if not hasattr({class_name}, "pypy_data_dir"):\n'
        + f"    {class_name}.pypy_data_dir = _PYPY_DATA_DIR\n"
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


def _find_builder_script() -> pathlib.Path | None:
    env_path = os.environ.get("PYPY_BUILDER_PATH")
    candidates: list[pathlib.Path] = []
    if env_path:
        candidates.append(pathlib.Path(env_path).expanduser())
    here = pathlib.Path(__file__).resolve().parent
    candidates.extend(
        [
            here / "pypy_build.py",
            pathlib.Path.cwd() / "pypy_build.py",
            pathlib.Path.home() / "pypy_builder" / "pypy_build.py",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


@loader.tds
class PypyLoader(loader.Module):
    """Установщик нативных .pypy-архивов (v1.4.0: .dlm/.pypydlm по ссылке на GitHub-репо, DATA_DIR, libs/, Ed25519)"""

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

    async def client_ready(self, client=None, db=None):
        self._notify_task = None
        try:
            state = _load_state()
            if state.get("notify_enabled"):
                self._notify_task = asyncio.create_task(self._notify_loop())
        except Exception:
            logger.exception("PypyLoader: не удалось запустить фоновую проверку обнов")

    async def on_unload(self):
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
                    failed.append(f"{url}: отклонён")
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
        await loader_mod.load_module(doc, message, save_fs=True)
        return True

    async def _install_archive(
        self,
        raw: bytes,
        message: Message,
        loader_mod=None,
        source_url: str | None = None,
        require_trusted_downgrade_check: bool = False,
        prev_trusted_key: str | None = None,
        event_name: str = "install",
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
            _extract_native(raw, manifest, package, digest)
            shim = _render_shim(manifest, package)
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

        await loader_mod.load_module(shim, message, save_fs=True)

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
            if ok and changelog:
                await utils.answer(
                    message,
                    f"🔄 <b>Обновлён <code>{utils.escape_html(mod_key)}</code></b>\n\n"
                    f"📝 <b>Что нового:</b>\n<pre>{utils.escape_html(changelog)}</pre>",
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
                    failed.append(f"{mod_key}: отклонено при установке")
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
        }
        shim = _render_shim(manifest, prev_pkg)
        await loader_mod.load_module(shim, message, save_fs=True)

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

    @loader.command(
        ru_doc="<путь> [--install] [--optimize] | Собрать .pypy прямо из Telegram через pypy_build.py"
    )
    async def pypybuild(self, message: Message):
        """<path> [--install] [--optimize] | Build a .pypy module straight from Telegram"""
        tokens = utils.get_args_raw(message).strip().split()
        do_install = "--install" in tokens
        do_optimize = "--optimize" in tokens
        paths = [t for t in tokens if t not in {"--install", "--optimize"}]
        if not paths:
            await utils.answer(
                message,
                "❌ Формат: <code>.pypybuild &lt;путь_к_папке_или_.py&gt; [--install] [--optimize]</code>",
            )
            return
        builder = _find_builder_script()
        if builder is None:
            await utils.answer(
                message,
                "❌ <b>Не нашёл <code>pypy_build.py</code>.</b>\n"
                "<i>Положи его в <code>~/pypy_builder/pypy_build.py</code> "
                "или задай переменную окружения <code>PYPY_BUILDER_PATH</code>.</i>",
            )
            return
        source = pathlib.Path(paths[0]).expanduser().resolve()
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

        await utils.answer(message, "⏳ <b>Собираю .pypy...</b>")
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="pypy_tgbuild_"))
        try:
            out_file = tmp_dir / f"{source.stem}.pypy"
            cmd = [sys.executable, str(builder), str(source), "-o", str(out_file)]
            if do_optimize:
                cmd.append("--optimize-assets")
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
            )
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
        if info["has_libs"]:
            lines.append("• Библиотеки: <b>встроенная папка <code>libs/</code></b>")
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
