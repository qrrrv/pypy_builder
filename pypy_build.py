#!/usr/bin/env python3
"""pypy_build.py — сборка, создание, инспекция и распаковка .pypy-модулей Heroku Userbot.

Два формата сборки:

* native (по умолчанию) — настоящий zip-архив .pypy с исходниками, ассетами
  и манифестом. Его ставит через .lm / .pypydlm модуль PypyLoader.
* wrapper — self-extracting Python-файл с base64(zip) внутри.
  Штатный .lm Heroku принимает его без PypyLoader.

Подкоманды CLI:
  pypy_build.py <source> [флаги]      # сборка (совместимость со старым вызовом)
  pypy_build.py build <source> ...    # явная сборка
  pypy_build.py init <Name> ...       # создать скелет нового многофайлового модуля
  pypy_build.py inspect <file.pypy>   # инспекция архива (файлы, команды, AST-чек)
  pypy_build.py unpack <file.pypy>    # безопасная распаковка .pypy обратно в папку
"""

from __future__ import annotations

import argparse
import ast
import base64
import fnmatch
import hashlib
import io
import json
import keyword
import os
import re
import shutil
import stat
import sys
import textwrap
import tokenize
import zipfile
from pathlib import Path, PurePosixPath

TOOL_VERSION = "0.4.0"

NATIVE_FORMAT = "heroku-pypy"
NATIVE_FORMAT_VERSION = 1
NATIVE_MANIFEST_NAME = "_pypy_manifest.json"
PYPYIGNORE_NAME = ".pypyignore"
REQUIREMENTS_NAME = "requirements.txt"

IGNORE_DIRS = {
    "__pycache__",
    "venv",
    "env",
    "node_modules",
}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".pypy", ".pyz"}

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

SUBCOMMANDS = {"build", "init", "inspect", "unpack"}


class BuildError(RuntimeError):
    """Ошибка сборки, инспекции или распаковки .pypy."""


def _mb(size: int) -> str:
    return f"{size / 1048576:.1f}"


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / 1048576:.2f} МБ"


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
                files[rel_posix] = path.read_bytes()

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

import heroku as _pypy_heroku

_pypy_base_str = str(_PYPY_BASE)
if _pypy_base_str not in _pypy_heroku.__path__:
    _pypy_heroku.__path__.append(_pypy_base_str)
_pypy_importlib.invalidate_caches()

_pypy_module = _pypy_importlib.import_module(
    "heroku.{}.{}".format(_PYPY_PACKAGE, _PYPY_ENTRY)
)
__PYPY_EXPOSE__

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
) -> dict:
    """Манифест нативного .pypy-архива (читается PypyLoader)."""
    return {
        "format": NATIVE_FORMAT,
        "format_version": NATIVE_FORMAT_VERSION,
        "entry": entry.name,
        "class": class_name,
        "name": class_name,
        "version_repr": repr(version) if version is not None else None,
        "metadata": list(meta_lines),
        "builder": {"name": "pypy_build", "version": TOOL_VERSION},
    }


def build(
    source: str,
    *,
    entry: str | None = None,
    out: str | None = None,
    class_name: str | None = None,
    fmt: str = "native",
):
    """Собирает .pypy. fmt: native (zip) или wrapper (self-extracting Python)."""
    if fmt not in {"native", "wrapper"}:
        raise BuildError("Формат должен быть native или wrapper")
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

    version = _extract_version(tree)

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

    if fmt == "native":
        if NATIVE_MANIFEST_NAME in files:
            raise BuildError(
                f"В корне модуля уже есть {NATIVE_MANIFEST_NAME!r}; это имя "
                "зарезервировано под манифест. Переименуй файл."
            )
        if entry_path.name not in files:
            raise BuildError(f"Входной файл {entry_path.name} не попал в архив")

        manifest = _make_native_manifest(
            entry_path, selected_class, meta_lines, version
        )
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
    digest = hashlib.sha256(raw_file).hexdigest()
    files: list[tuple[str, int]] = []
    commands: list[str] = []
    seen_cmds: set[str] = set()
    findings: list[str] = []
    total_unpacked = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename == NATIVE_MANIFEST_NAME:
                continue
            name = info.filename
            parts = PurePosixPath(name).parts
            if not parts or ".." in parts or "\\" in name or name.startswith(("/", "\\")):
                raise BuildError(f"Опасный путь в архиве: {name!r}")
            files.append((name, info.file_size))
            total_unpacked += info.file_size
            if name.endswith(".py"):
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
        "sha256": digest,
        "archive_size": len(raw_file),
        "unpacked_size": total_unpacked,
        "files": sorted(files, key=lambda item: item[0]),
        "commands": commands,
        "findings": findings,
    }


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

    (target / "main.py").write_text(
        f'''# meta developer: {developer}
# meta version: 1.0.0

__version__ = (1, 0, 0)

from pathlib import Path

from .. import loader, utils

from .extra import ExtraMixin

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
        "notes.md\n"
        "tests/\n",
        encoding="utf-8",
    )

    return target


# --- CLI --------------------------------------------------------------------
def _build_parser(prog: str = "pypy_build.py") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Собирает многофайловый модуль Heroku Userbot (main.py + helpers + assets) "
            "в один .pypy. native — настоящий zip-архив (ставится через .lm/.pypydlm с "
            "PypyLoader); wrapper — self-extracting Python-файл (для стокового .lm)."
        ),
        epilog=(
            "Другие подкоманды:\n"
            "  pypy_build.py init <Name> [-d DIR] [--developer @JavaScript_XD]\n"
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
        "--version",
        action="version",
        version=f"pypy_build {TOOL_VERSION}",
    )
    return parser


def _run_build(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    info = build(
        args.source,
        entry=args.entry,
        out=args.out,
        class_name=args.class_name,
        fmt=args.fmt,
    )
    print(f"Модуль:   {info['class_name']}")
    print(f"Формат:   {info['format']}")
    print(f"Исходник: {info['source']}")
    print(f"Входной:  {info['entry'].name}")
    print(f"Файлов:   {len(info['files'])} ({', '.join(info['files'])})")
    if info["package"]:
        print(f"Пакет:    {info['package']}")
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
    parser.add_argument("name", help="Имя класса модуля (например, MyCoolMod)")
    parser.add_argument(
        "-d", "--dir", dest="directory", help="Папка проекта (по умолчанию ./<name>)"
    )
    parser.add_argument(
        "--developer",
        default="@JavaScript_XD",
        help="Значение для '# meta developer:' (по умолчанию @JavaScript_XD)",
    )
    args = parser.parse_args(argv)
    created = init_project(
        args.name, directory=args.directory, developer=args.developer
    )
    print(f"Создан скелет модуля {args.name}: {created}")
    print(f"Собрать: python3 pypy_build.py {created}")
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

    print(f"Модуль:    {m.get('name')} (класс {m.get('class')})")
    print(f"Формат:    {info['format']}")
    print(f"Входной:   {m.get('entry')}")
    if m.get("version_repr"):
        print(f"Версия:    {m['version_repr']}")
    if isinstance(m.get("builder"), dict):
        print(f"Билдер:    {m['builder'].get('name')} {m['builder'].get('version')}")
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


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw_argv and raw_argv[0] in SUBCOMMANDS:
            cmd, rest = raw_argv[0], raw_argv[1:]
            if cmd == "build":
                return _run_build(rest)
            if cmd == "init":
                return _run_init(rest)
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
