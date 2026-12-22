"""Official PypyBuilder releases. The shared block also ships inside PypyLoader.py."""
import hashlib
import io
import json
import os
import pathlib
import re
import stat
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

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


def _cli_check(root, current, path, state, *, action="check", wanted=None):
    release = _bu_release()
    version = release["version"]
    if wanted and wanted != version:
        raise ValueError("Последний релиз изменился. Повтори self-update check")
    if _bu_read(path) != state:
        raise ValueError("Настройки изменились. Повтори проверку")
    state["checked"] = int(time.time())
    _bu_save(path, state)
    if not _bu_newer(version, current):
        if action != "background":
            print("PypyBuilder", current, "обновление не требуется")
        return
    if action == "background" and state.get("skip") == version:
        return
    # Strip terminal controls before displaying release notes.
    notes = "".join(c for c in release["notes"] if c.isprintable() or c == "\n")
    print(f"PypyBuilder {current} → {version}\n{notes}\n{_BU_SITE}tag/v{version}")
    if action == "check":
        state["pending"] = [version, release["sha"]]
        _bu_save(path, state)
        print(f"Для установки выполни python3 pypy_build.py self-update install {version}")
        return
    if action == "install" and state.get("pending") != [version, release["sha"]]:
        raise ValueError("Сначала выполни self-update check и проверь описание релиза")
    if action == "background" and state["mode"] == "ask":
        if input("Установить обновление? [д/Н] ").strip().lower() not in {"да", "д", "yes", "y"}:
            state["skip"] = version
            _bu_save(path, state)
            return
    files = _bu_files(release)
    changes, kept = _bu_plan(root, current, release, files)
    if _bu_read(path) != state:
        raise ValueError("Настройки изменились. Повтори проверку")
    patch = _BuilderPatch(root, changes)
    patch.apply()
    print("Установлен PypyBuilder", version, "· резервная копия", patch.backup)
    if kept:
        print("Сохранены изменённые файлы", ", ".join(kept))
    state.pop("pending", None)
    state.pop("skip", None)
    _bu_save(path, state)


def cli_updates(root, current, args=None):
    path = _bu_cli_config(root)
    state = _bu_read(path)
    if args is None:
        if state.get("managed") or state.get("mode") == "off":
            return
        if not state.get("mode"):
            print("\nКак обновлять PypyBuilder из релизов qrrrv/pypy_builder на GitHub?")
            print("1 · Спрашивать каждый раз    2 · Автоматически    3 · Отключить")
            answer = input("Выбери режим [1] ").strip() or "1"
            mode = {"1": "ask", "2": "auto", "3": "off"}.get(answer)
            if not mode:
                print("Режим не выбран. Настройка через self-update")
                return
            state.update(mode=mode, checked=0)
            _bu_save(path, state)
            print("Сохранено ·", _BU_MODES[mode])
        if _bu_due(state):
            _cli_check(root, current, path, state, action="background")
        return
    if not args:
        print("PypyBuilder", current)
        print("Режим", "управляет Heroku" if state.get("managed") else _BU_MODES.get(state.get("mode"), "не выбран"))
        print("self-update [ask|auto|off|check|install ВЕРСИЯ]")
    elif len(args) == 1 and args[0] in _BU_MODES:
        _bu_save(path, {"mode": args[0]})
        print("Режим CLI ·", _BU_MODES[args[0]])
    elif args == ["check"]:
        _cli_check(root, current, path, state)
    elif len(args) == 2 and args[0] == "install":
        _bu_version(args[1])
        _cli_check(root, current, path, state, action="install", wanted=args[1])
    else:
        raise ValueError("self-update [ask|auto|off|check|install ВЕРСИЯ]")
    return 0
