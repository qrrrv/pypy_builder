# meta developer: @JavaScript_XD
# scope: heroku_min 2.2.0

"""PypyLoader — нативные .pypy-архивы для Heroku Userbot.

Модуль-расширение загрузчика. Перехватывает .lm и учит его ставить
настоящие zip-архивы .pypy (с файлами и фото внутри) в дополнение к
обычным .py-модулям и старым self-extracting .pypy-обёрткам.

Также добавляет:
  • .pypydlm <url> — потоковая установка .pypy/.py по http/https ссылке
    с проверкой лимитов безопасности;
  • .pypyinfo [url] — инспекция .pypy-архива в памяти до установки
    (метаданные, список файлов, команды, базовый AST-аудит);
  • .pypystatus — список активных нативных .pypy и число осиротевших папок;
  • .pypyclean — очистка осиротевших распакованных папок.

Другим пользователям достаточно поставить этот .py через .lm (или .dlm),
чтобы их Heroku тоже понимал нативные .pypy.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import json
import keyword
import logging
import pathlib
import re
import shutil
import stat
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
MARKER_NAME = ".pypy_payload"
PACKAGE_PREFIX = "_pypy_"

# --- Лимиты безопасности (держи в синхроне с pypy_build.py) -----------------
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024  # сам .pypy-файл
MAX_FILES = 300  # файлов внутри архива
MAX_FILE_UNPACKED = 32 * 1024 * 1024  # один файл после распаковки
MAX_TOTAL_UNPACKED = 64 * 1024 * 1024  # весь архив после распаковки
MAX_MANIFEST_BYTES = 256 * 1024  # _pypy_manifest.json
AUTO_CLEAN_GRACE = 600  # сек: свежие папки автоочистка не трогает
COPY_CHUNK = 64 * 1024
DOWNLOAD_TIMEOUT = 30  # сек на загрузку по URL в .pypydlm / .pypyinfo
MAX_INFO_FILES = 15  # сколько файлов показывать списком в .pypyinfo

# Ссылка на пакет в сохранённом модуле (и в shim, и в wrapper-.pypy).
_PACKAGE_REF_RE = re.compile(
    r"^_PYPY_PACKAGE\s*=\s*[\"\']([A-Za-z0-9_]+)[\"\']", re.MULTILINE
)

__version__ = (1, 2, 0)


class ArchiveRejected(ValueError):
    """Архив не прошёл проверки безопасности (лимиты, симлинки, пути)."""


def _mb(size: int) -> str:
    return f"{size / 1048576:.1f}"


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / 1048576:.2f} МБ"


def _check_telegram_file_size(target) -> None:
    """Проверяет размер документа в Telegram ДО скачивания в память."""
    file_obj = getattr(target, "file", None)
    declared_size = getattr(file_obj, "size", None)
    if (
        isinstance(declared_size, int)
        and not isinstance(declared_size, bool)
        and declared_size > MAX_ARCHIVE_BYTES
    ):
        raise ArchiveRejected(
            f"файл слишком большой: {_mb(declared_size)} МБ "
            f"(лимит {_mb(MAX_ARCHIVE_BYTES)} МБ)"
        )


def _check_limits(raw_size: int, archive: zipfile.ZipFile) -> None:
    """Проверяет заявленные размеры ДО распаковки (защита от zip-бомб)."""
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
    """Копирует поток, но не больше limit байт (на случай «вранья» в заголовках)."""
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


def _download_url_sync(url: str, timeout: float = DOWNLOAD_TIMEOUT) -> bytes:
    """Потоково скачивает файл по http/https с жёстким лимитом MAX_ARCHIVE_BYTES."""
    safe_url = _validate_http_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    version_str = ".".join(str(x) for x in __version__)
    req = urllib.request.Request(
        safe_url,
        headers={"User-Agent": f"PypyLoader/{version_str}"},
    )
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if final_url:
            _validate_http_url(final_url)
        content_length = resp.headers.get("Content-Length")
        if content_length and content_length.strip().isdigit():
            declared = int(content_length.strip())
            if declared > MAX_ARCHIVE_BYTES:
                raise ArchiveRejected(
                    f"файл по ссылке слишком большой: {_mb(declared)} МБ "
                    f"(лимит {_mb(MAX_ARCHIVE_BYTES)} МБ)"
                )
        buf = bytearray()
        while True:
            chunk = resp.read(COPY_CHUNK)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_ARCHIVE_BYTES:
                raise ArchiveRejected(
                    f"файл по ссылке превышает лимит {_mb(MAX_ARCHIVE_BYTES)} МБ"
                )
        return bytes(buf)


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


def _parse_manifest(raw: bytes) -> dict:
    """Читает и проверяет _pypy_manifest.json из zip-архива."""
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
        RuntimeError,  # зашифрованный zip
        NotImplementedError,  # неподдерживаемое сжатие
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

    return {
        "entry": entry,
        "class": class_name,
        "name": name.strip(),
        "metadata": _safe_metadata(manifest.get("metadata")),
        "version_repr": _safe_version_repr(manifest.get("version_repr")),
        "builder": builder_info,
    }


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
    """Ищет команды модуля и потенциально чувствительные вызовы через AST."""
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


def _inspect_archive(raw: bytes) -> dict:
    """Инспектирует нативный .pypy в памяти без распаковки на диск."""
    manifest = _parse_manifest(raw)
    digest = hashlib.sha256(raw).hexdigest()
    files: list[tuple[str, int]] = []
    commands: list[str] = []
    seen_cmds: set[str] = set()
    findings: list[str] = []
    total_unpacked = 0

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            name = info.filename
            parts = pathlib.PurePosixPath(name).parts
            if not parts or ".." in parts or "\\" in name or name.startswith(("/", "\\")):
                raise ArchiveRejected(f"опасный путь в архиве: {name!r}")
            files.append((name, info.file_size))
            total_unpacked += info.file_size
            if name.endswith(".py"):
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
        "sha256": digest,
        "archive_size": len(raw),
        "unpacked_size": total_unpacked,
        "files": sorted(files, key=lambda item: item[0]),
        "commands": commands,
        "findings": findings,
    }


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
    """Распаковывает нативный .pypy в loaded_modules/_pypy/<package>/."""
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
    """Мини-файл-обёртка, который Heroku загрузит как обычный модуль.

    Он добавляет loaded_modules/_pypy в heroku.__path__ и импортирует
    настоящий класс модуля из распакованного пакета. Благодаря этому
    модуль переживает рестарты даже без активного PypyLoader.
    """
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
        + "import heroku as _pypy_heroku\n"
        + "from .. import loader as _pypy_loader\n"
        + f"_PYPY_PACKAGE = {package!r}\n"
        + f"_PYPY_ENTRY = {entry_stem!r}\n"
        + f"_PYPY_CLASS = {class_name!r}\n"
        + '_PYPY_BASE = _pypy_pathlib.Path(_pypy_loader.LOADED_MODULES_DIR) / "_pypy"\n'
        + "_pypy_base_str = str(_PYPY_BASE)\n"
        + "if _pypy_base_str not in _pypy_heroku.__path__:\n"
        + "    _pypy_heroku.__path__.append(_pypy_base_str)\n"
        + "_pypy_importlib.invalidate_caches()\n"
        + "_pypy_module = _pypy_importlib.import_module(\n"
        + '    "heroku.{}.{}".format(_PYPY_PACKAGE, _PYPY_ENTRY)\n'
        + ")\n"
        + f"{class_name} = getattr(_pypy_module, _PYPY_CLASS)\n"
    )


def _referenced_packages() -> set[str] | None:
    """Имена пакетов, на которые ссылаются сохранённые модули.

    None — если проверять небезопасно (в loaded_modules нет ни одного .py или
    какой-то файл не читается): тогда ничего не удаляем.
    """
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


def _find_orphans(keep=(), grace: float = 0.0) -> list[pathlib.Path] | None:
    """Распакованные папки, на которые не ссылается ни один сохранённый модуль."""
    base = pathlib.Path(loader.LOADED_MODULES_DIR) / NATIVE_ROOT_NAME
    if not base.is_dir():
        return []
    refs = _referenced_packages()
    if refs is None:
        return None
    refs |= set(keep)

    now = time.time()
    result: list[pathlib.Path] = []
    for child in sorted(base.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if not child.name.startswith(PACKAGE_PREFIX) or child.name in refs:
            continue
        try:
            age = now - child.stat().st_mtime
        except OSError:
            continue
        if age < grace:
            continue
        result.append(child)
    return result


def _cleanup_orphans(keep=(), grace: float = 0.0) -> list[str] | None:
    orphans = _find_orphans(keep, grace)
    if orphans is None:
        return None
    removed: list[str] = []
    for path in orphans:
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            removed.append(path.name)
    return removed


@loader.tds
class PypyLoader(loader.Module):
    """Установщик нативных .pypy-архивов (файлы и фото внутри)"""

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
            "❌ <b>Укажи прямую ссылку на .pypy или .py:</b>\n"
            "<code>.pypydlm https://example.com/Module.pypy</code>"
        ),
        "provide_info": (
            "❌ <b>Ответь командой <code>.pypyinfo</code> на .pypy-файл "
            "или передай ссылку:</b>\n"
            "<code>.pypyinfo https://example.com/Module.pypy</code>"
        ),
        "downloading_url": "⏳ <b>Скачиваю модуль по ссылке...</b>",
        "download_failed": (
            "❌ <b>Не удалось скачать по ссылке:</b>\n<code>{}</code>"
        ),
        "status_title": (
            "🧩 <b>PypyLoader активен</b> (v{})\n"
            "Активных нативных .pypy-пакетов: <b>{}</b>"
        ),
        "status_none": "<i>Пока ни одного активного нативного .pypy нет.</i>",
        "status_item": "• <code>{}</code> — {}",
        "status_orphans": (
            "🧹 Осиротевших папок: <b>{}</b> — убрать: <code>.pypyclean</code>"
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
    }

    async def _require_loader_and_pass(self, message: Message):
        loader_mod = self.lookup("LoaderMod")
        if not loader_mod:
            await utils.answer(message, self.strings["no_loader"])
            return None

        # Сохраняем штатную проверку LoaderMod (защита установки модулей).
        # Если в новой версии Heroku её переименовали — НЕ ставим без защиты.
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

        target = (
            message
            if message.file
            else (await message.get_reply_message())
        )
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
        ru_doc="<url> | Скачать и установить нативный .pypy (или .py) по прямой ссылке"
    )
    async def pypydlm(self, message: Message):
        """<url> | Download and install a native .pypy (or .py) module from URL"""
        loader_mod = await self._require_loader_and_pass(message)
        if not loader_mod:
            return

        url = utils.get_args_raw(message).strip()
        if not url:
            await utils.answer(message, self.strings["provide_url"])
            return

        try:
            safe_url = _validate_http_url(url)
        except ValueError as exc:
            await utils.answer(
                message,
                self.strings["download_failed"].format(utils.escape_html(str(exc))),
            )
            return

        await utils.answer(message, self.strings["downloading_url"])
        try:
            raw = await asyncio.to_thread(_download_url_sync, safe_url)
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

        await self._install_bytes(raw, message, loader_mod)

    async def _install_bytes(self, raw: bytes, message: Message, loader_mod):
        if zipfile.is_zipfile(io.BytesIO(raw)):
            await self._install_archive(raw, message, loader_mod=loader_mod)
            return

        try:
            doc = raw.decode("utf-8")
        except UnicodeDecodeError:
            await utils.answer(message, loader_mod.strings["bad_unicode"])
            return

        await loader_mod.load_module(doc, message, save_fs=True)

    async def _install_archive(
        self, raw: bytes, message: Message, loader_mod=None
    ):
        if loader_mod is None:
            loader_mod = self.lookup("LoaderMod")
        if not loader_mod:
            await utils.answer(message, self.strings["no_loader"])
            return

        try:
            manifest = _parse_manifest(raw)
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
            return
        except Exception as exc:
            logger.exception("PypyLoader: не удалось распаковать .pypy")
            await utils.answer(
                message,
                self.strings["extract_failed"].format(utils.escape_html(str(exc))),
            )
            return

        # Дальше работает штатный загрузчик Heroku: регистрирует класс,
        # вызывает client_ready, сохраняет .py-обёртку в loaded_modules.
        await loader_mod.load_module(shim, message, save_fs=True)

        # Старая версия этого же модуля теперь осиротела — убираем её.
        # Ошибка чистки не должна ломать уже выполненную установку.
        try:
            _cleanup_orphans(keep={package}, grace=AUTO_CLEAN_GRACE)
        except Exception:
            logger.exception("PypyLoader: автоочистка не удалась")

    @loader.command(
        ru_doc="[файл или url] | Проверить .pypy-архив до установки (файлы, команды, AST)"
    )
    async def pypyinfo(self, message: Message):
        """[file or url] | Inspect a .pypy archive in memory before installing"""
        url = utils.get_args_raw(message).strip()
        raw: bytes | None = None

        if url:
            try:
                safe_url = _validate_http_url(url)
            except ValueError as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(
                        utils.escape_html(str(exc))
                    ),
                )
                return
            await utils.answer(message, self.strings["downloading_url"])
            try:
                raw = await asyncio.to_thread(_download_url_sync, safe_url)
            except ArchiveRejected as exc:
                await utils.answer(
                    message,
                    self.strings["rejected"].format(utils.escape_html(str(exc))),
                )
                return
            except (ValueError, OSError, urllib.error.URLError) as exc:
                await utils.answer(
                    message,
                    self.strings["download_failed"].format(
                        utils.escape_html(str(exc))
                    ),
                )
                return
        else:
            target = (
                message
                if message.file
                else (await message.get_reply_message())
            )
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
                audit_html += (
                    f"\n  <i>... и ещё {len(info['findings']) - 15}</i>"
                )
            lines.append(
                "\n⚠️ <b>Обрати внимание (базовый AST-чек):</b>\n" + audit_html
            )
        else:
            lines.append("\n✅ <b>Базовый AST-чек:</b> явных опасных вызовов не найдено")

        lines.append(
            "<i>AST-чек — вспомогательная проверка, он не заменяет чтение кода.</i>"
        )
        await utils.answer(message, "\n".join(lines))

    @loader.command(
        ru_doc="| Удалить распакованные папки .pypy, на которые не ссылается ни один модуль"
    )
    async def pypyclean(self, message: Message):
        """Remove unpacked .pypy folders that no installed module refers to"""
        removed = _cleanup_orphans()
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
                items.append(
                    self.strings["status_item"].format(
                        utils.escape_html(class_name),
                        utils.escape_html(name),
                    )
                )

        version_str = ".".join(str(x) for x in __version__)
        text = self.strings["status_title"].format(version_str, len(items))
        text += "\n" + (
            "\n".join(items) if items else self.strings["status_none"]
        )
        orphans = _find_orphans()
        if orphans:
            text += "\n" + self.strings["status_orphans"].format(len(orphans))
        await utils.answer(message, text)
