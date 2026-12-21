"""Bundle installed pure Python distributions without importing them."""
import ast
import json
import re
import sys
from importlib import metadata
from pathlib import Path, PurePosixPath

PREFIX = "_pypy_deps"
HOST = {"heroku", "herokutl", "telethon", "hikka", "hikkatl", "aiogram"}


def _imports(source, name):
    tree = ast.parse(source, filename=name)
    ignored = set()
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.If) and ast.unparse(stmt.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            ignored.update(n for child in stmt.body for n in ast.walk(child))
        if isinstance(stmt, ast.Try) and any(
            handler.type is None or "ImportError" in ast.unparse(handler.type)
            or "ModuleNotFoundError" in ast.unparse(handler.type) for handler in stmt.handlers
        ):
            ignored.update(n for child in stmt.body for n in ast.walk(child))
    for node in ast.walk(tree):
        if node in ignored:
            continue
        if isinstance(node, ast.Import):
            yield from (a.name.split(".")[0] for a in node.names)
        if isinstance(node, ast.ImportFrom) and not node.level:
            yield node.module.split(".")[0]


def _rewrite(data, name, roots):
    # AST offsets are UTF-8 bytes. Keep comments, headers and line numbers intact.
    data = data.decode("utf-8-sig").encode()
    offsets = [0]
    for line in data.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    prefix = "." * len(PurePosixPath(name).parts) + PREFIX
    changes = []
    for node in ast.walk(ast.parse(data, filename=name)):
        if isinstance(node, ast.ImportFrom) and not node.level and node.module.split(".")[0] in roots:
            replacement = f"from {prefix}.{node.module} import " + ", ".join(map(ast.unparse, node.names))
        elif isinstance(node, ast.Import) and any(a.name.split(".")[0] in roots for a in node.names):
            statements = []
            for alias in node.names:
                root = alias.name.split(".")[0]
                parent, dot, last = alias.name.rpartition(".")
                if root not in roots:
                    statements.append("import " + ast.unparse(alias))
                elif not dot:
                    statements.append(f"from {prefix} import {ast.unparse(alias)}")
                elif alias.asname:
                    statements.append(f"from {prefix}.{parent} import {last} as {alias.asname}")
                else:
                    statements += [f"from {prefix}.{parent} import {last} as {root}",
                                   f"from {prefix} import {root}"]
            replacement = "; ".join(statements)
        else:
            continue
        changes.append((offsets[node.lineno-1] + node.col_offset,
                        offsets[node.end_lineno-1] + node.end_col_offset,
                        (replacement + "\n" * (node.end_lineno - node.lineno)).encode()))
    for start, end, value in sorted(changes, reverse=True):
        data = data[:start] + value + data[end:]
    return data


def bundle(files, requirements, *, max_files, max_size, max_total):
    try:
        from packaging.requirements import Requirement
    except ImportError:
        try:
            from pip._vendor.packaging.requirements import Requirement
        except ImportError as exc:
            raise ValueError("Для --bundle-deps нужен packaging или pip у автора") from exc
    if any(n.split("/")[0] in {PREFIX, PREFIX + ".py"} for n in files):
        raise ValueError(f"{PREFIX} зарезервирован для зависимостей")
    imports = set()
    local = set(HOST) | set(sys.stdlib_module_names)
    for name, data in files.items():
        path = PurePosixPath(name)
        if name.startswith("libs/"):
            local.add(Path(path.parts[1]).stem)
        elif name.endswith(".py"):
            local.add(Path(path.parts[0]).stem)
            imports.update(_imports(data, name))
    index = None
    queue = [(s, "") for s in requirements]
    project_imports = imports - local
    for root in sorted(project_imports):
        try:
            direct = metadata.distribution(root)
            if any(path.parts[0] in {root, root + ".py"} for path in direct.files or []):
                queue.append((root, ""))
                continue
        except metadata.PackageNotFoundError:
            pass
        if index is None:
            index = metadata.packages_distributions()
        names = sorted(set(index.get(root) or [root]))
        if len(names) != 1:
            raise ValueError(f"Неоднозначный импорт {root}: {names}")
        queue.append((names[0], ""))

    versions, roots, processed, vendor = {}, set(), set(), {}
    total = sum(map(len, files.values()))
    while queue:
        raw, extra = queue.pop()
        req = Requirement(raw)
        if req.url:
            raise ValueError("Прямые ссылки в зависимостях не поддерживаются")
        if req.marker and not req.marker.evaluate({"extra": extra}):
            continue
        key = re.sub("[-_.]+", "-", req.name).lower()
        if key in HOST:
            continue
        dist = metadata.distribution(req.name)
        if req.specifier and not req.specifier.contains(dist.version, prereleases=True):
            raise ValueError(f"Требуется {req}, установлено {dist.version}")
        for option in sorted(req.extras | {""}):
            if (key, option) not in processed:
                processed.add((key, option))
                queue.extend((child, option) for child in dist.requires or [])
        if key in versions:
            continue
        if not dist.files:
            raise ValueError(f"{key}: нет списка файлов RECORD. Используй окружение с установленным wheel.")
        if "Root-Is-Purelib: true" not in (dist.read_text("WHEEL") or ""):
            raise ValueError(f"{key} не является установленным pure-Python wheel")
        versions[key] = dist.version
        base = Path(dist.locate_file("")).resolve()
        package_roots = set()
        for item in dist.files:
            parts = item.parts
            if not parts or ".." in parts or item.is_absolute() or "\\" in str(item):
                continue  # entry point scripts outside site-packages
            if item.suffix.lower() in {".so", ".dll", ".pyd", ".dylib", ".pth"}:
                raise ValueError(f"Непереносимый файл {key}: {item}")
            if "__pycache__" in parts or item.suffix in {".pyc", ".pyo"}:
                continue
            if parts[0].endswith(".dist-info"):
                if not any(s.lower().startswith(("license", "copying", "notice")) for s in parts[1:]):
                    continue
            else:
                root = item.stem if len(parts) == 1 and item.suffix == ".py" else parts[0]
                if not root.isidentifier() or any(p.startswith(".") for p in parts):
                    continue
                if item.suffix == ".py":
                    package_roots.add(root)
            path = Path(dist.locate_file(item))
            dest = f"{PREFIX}/{item}"
            if dest in vendor or path.is_symlink() or not path.resolve().is_relative_to(base):
                raise ValueError(f"Недопустимый путь или совпадение: {item}")
            size = path.stat().st_size
            total += size
            if size > max_size or total > max_total or len(files) + len(vendor) + 3 > max_files:
                raise ValueError(f"Пакет {key} превышает лимит архива")
            vendor[dest] = path.read_bytes()
        if not package_roots or package_roots & (local | roots):
            raise ValueError(f"Не удалось изолировать импорты {key}: {sorted(package_roots)}")
        roots.update(package_roots)
    if project_imports - roots:
        raise ValueError(f"Не найдены модули {sorted(project_imports - roots)}")
    if versions:
        files.update(vendor)
        files[f"{PREFIX}/__init__.py"] = b""
        files[f"{PREFIX}/versions.json"] = json.dumps(versions, sort_keys=True, indent=2).encode()
        for name, data in files.items():
            if name.endswith(".py") and not name.startswith("libs/"):
                files[name] = _rewrite(data, name, roots)
    return versions
