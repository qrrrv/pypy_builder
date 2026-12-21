"""PypySDK. Билдер добавляет этот файл в пакет под именем sdk.py."""
from __future__ import annotations

import asyncio
import html
import json as _json
import csv as _csv
import logging
import os
import tempfile
import threading
import time
from functools import wraps
from pathlib import Path

from .. import utils
from . import ASSETS_DIR, DATA_DIR
from . import _pypy_assets

VERSION = "0.10.0"
_log = logging.getLogger(__name__)


class SecretSettings:
    """A view of the current Heroku module's Hidden configuration fields."""

    def __init__(self):
        import weakref
        self._owners = weakref.WeakSet()

    def configure(self, module, *settings, **fields):
        """Call once from __init__. Values in fields are descriptions only."""
        from .. import loader
        if not fields or any(not name.isidentifier() or not isinstance(doc, str)
                             for name, doc in fields.items()):
            raise ValueError("Укажи имена полей и их описания")
        if getattr(module, "config", None) is not None:
            raise ValueError("Передай обычные ConfigValue в configure перед именами секретов")
        if any(getattr(item, "option", None) in fields for item in settings):
            raise ValueError("Повтор имени настройки")
        if getattr(utils, "_pypy_preview", False):
            config = {item.option: item.default for item in settings}
            config.update(dict.fromkeys(fields, ""))
        else:
            config = loader.ModuleConfig(*settings, *(
                loader.ConfigValue(name, "", doc, validator=loader.validators.Hidden())
                for name, doc in fields.items()
            ))
        self._owners.add(module)
        module.config = config
        module._pypy_secret_fields = frozenset(fields)

    def _owner(self, module):
        if module is None:
            owners = list(self._owners)
            if len(owners) != 1:
                raise ValueError("Вызови sdk.secrets.configure и укажи module=self")
            module = owners[0]
        if module not in self._owners:
            raise ValueError("Вызови sdk.secrets.configure в __init__")
        return module

    def status(self, *, module=None):
        """Return readiness flags only, without values or fragments."""
        owner = self._owner(module)
        return {key: bool(owner.config[key]) for key in sorted(owner._pypy_secret_fields)}

    async def get(self, name, *, module=None, message=None):
        owner = self._owner(module)
        if name not in owner._pypy_secret_fields:
            raise KeyError("Поле не объявлено в sdk.secrets.configure")
        value = owner.config[name]
        if value:
            return value
        if message is not None:
            prefix = owner.get_prefix() if hasattr(owner, "get_prefix") else "."
            await utils.answer(message, "🔑 Открой «Избранное», вызови <code>" +
                               escape(prefix) + "config</code> и заполни скрытое поле <code>" +
                               escape(name) + "</code> в настройках модуля.")
        return None


secrets = SecretSettings()


def escape(value) -> str:
    return html.escape(str(value), quote=False)


async def success(message, text):
    return await utils.answer(message, "✅ " + escape(text))


async def error(message, text):
    return await utils.answer(message, "❌ " + escape(text))


async def progress(message, percent, label="Загрузка"):
    percent = max(0, min(100, int(percent)))
    bar = "█" * (percent // 10) + "░" * (10 - percent // 10)
    return await utils.answer(message, f"<b>{escape(label)}</b>\n<code>{bar}</code> {percent}%")


def safe(func):
    """Пишет traceback в лог Heroku, в чат отправляет короткое сообщение."""
    @wraps(func)
    async def wrapped(self, message, *args, **kwargs):
        try:
            return await func(self, message, *args, **kwargs)
        except Exception:
            if getattr(utils, "_pypy_preview", False):
                raise
            _log.exception("Ошибка команды %s", func.__name__)
            return await error(message, "Команда не выполнена. Подробности в журнале Heroku.")
    return wrapped


def t(strings, key, *, lang="ru", fallback="en", **values):
    """Форматирует обычный текст с запасным языком."""
    table = strings.get(lang, {})
    template = table[key] if key in table else strings[fallback][key]
    return template.format(**values)


def _resource(base, name, kind=None) -> Path:
    base = Path(base).resolve()
    rel = _pypy_assets.relative(name)
    folder = (base / rel.parent).resolve()
    if not folder.is_relative_to(base):
        raise ValueError("Папка вне assets/")
    candidates = (rel.parent / child.name for child in folder.iterdir()
                  if child.is_file() and not child.is_symlink()) if folder.is_dir() else ()
    selected = _pypy_assets.select(rel, kind, candidates)
    path = (base / selected).resolve()
    if not path.is_relative_to(base):
        raise ValueError("Файл вне assets/")
    return path


def asset(name) -> Path:
    return _resource(ASSETS_DIR, name)


def image(name) -> Path:
    return _resource(ASSETS_DIR, name, "image")


def font(name) -> Path:
    return _resource(ASSETS_DIR, name, "font")


def audio(name) -> Path:
    return _resource(ASSETS_DIR, name, "audio")


def animation(name) -> Path:
    return _resource(ASSETS_DIR, name, "animation")


def video(name) -> Path:
    return _resource(ASSETS_DIR, name, "video")


def sqlite(name) -> Path:
    return _resource(ASSETS_DIR, name, "sqlite")


def json(name):
    return _json.loads(_resource(ASSETS_DIR, name, "json").read_text(encoding="utf-8-sig"))


def csv(name, **options):
    with _resource(ASSETS_DIR, name, "csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(_csv.DictReader(stream, **options))


def text(name):
    return _resource(ASSETS_DIR, name, "text").read_text(encoding="utf-8-sig")


class ResourcePack:
    """Snapshot of an installed resource pack, separate from module assets."""
    def __init__(self, path):
        self.path = path
        self.revision = int(path.name[1:])

    def asset(self, name):
        return _resource(self.path, name)

    def image(self, name):
        return _resource(self.path, name, "image")

    def audio(self, name):
        return _resource(self.path, name, "audio")

    def animation(self, name):
        return _resource(self.path, name, "animation")

    def video(self, name):
        return _resource(self.path, name, "video")

    def font(self, name):
        return _resource(self.path, name, "font")

    def json(self, name):
        return _json.loads(_resource(self.path, name, "json").read_text(encoding="utf-8-sig"))

    def text(self, name):
        return _resource(self.path, name, "text").read_text(encoding="utf-8-sig")

    def csv(self, name, **options):
        with _resource(self.path, name, "csv").open(encoding="utf-8-sig", newline="") as stream:
            return list(_csv.DictReader(stream, **options))


def _pack_dir():
    import sys
    root = getattr(sys.modules[__package__], "PACKS_DIR", None)
    if root is None or not root.is_dir():
        return None
    if root.is_symlink() or root.parent.is_symlink() or not root.resolve().is_relative_to(Path(DATA_DIR).resolve()):
        raise ValueError("Неверная папка набора")
    return root


def pack(name):
    """Select the newest fully installed revision each time a command runs."""
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError("Некорректное имя набора")
    root = _pack_dir()
    if root is not None:
        folder = root / name
        if folder.is_dir() and not folder.is_symlink():
            versions = [d for d in folder.iterdir() if d.is_dir() and not d.is_symlink()
                        and len(d.name) == 10 and d.name[0] == "r" and d.name[1:].isascii()
                        and d.name[1:].isdigit()]
            if versions:
                return ResourcePack(max(versions))
    raise FileNotFoundError(f"Набор {name} не установлен. Используй .pypypack")


def packs():
    root = _pack_dir()
    result = {}
    if root:
        for path in sorted(root.iterdir()):
            if path.name.isidentifier():
                try:
                    result[path.name] = pack(path.name).revision
                except FileNotFoundError:
                    pass
    return result


async def send_asset(message, name, caption=""):
    return await message.respond(escape(caption), file=str(asset(name)))


def card(title, *lines) -> str:
    """HTML для utils.answer. Динамические значения экранируются."""
    return "\n".join([f"<b>{escape(title)}</b>", *(escape(line) for line in lines)])


def button(text, callback, *args):
    if not callable(callback):
        raise TypeError("Для кнопки нужна функция")
    return {"text": str(text), "callback": callback, "args": args}


def link(text, url):
    if not url.startswith(("https://", "http://")):
        raise ValueError("Нужна HTTP(S)-ссылка")
    return {"text": str(text), "url": url}


async def menu(message, title, body, rows, *, rich=False):
    """Создаёт или обновляет меню. Для кнопок в Heroku нужен inline-бот."""
    text = card(title, body)
    if rich:
        return await utils.answer(
            message, text, reply_markup=rows,
            rich_message=f"<h2>{escape(title)}</h2><blockquote>{escape(body)}</blockquote>",
        )
    return await utils.answer(message, text, reply_markup=rows)


async def pages(message, title, items, *, per_page=5, rich=False):
    """Навигация по списку с редактированием одного сообщения."""
    if not isinstance(per_page, int) or per_page < 1:
        raise ValueError("per_page должен быть положительным целым")
    items = tuple(map(str, items))
    count = max(1, (len(items) + per_page - 1) // per_page)

    async def show(target, index):
        start = index * per_page
        lines = [f"{i + 1}. {v}" for i, v in enumerate(items[start:start + per_page], start)]
        nav = []
        if index:
            nav.append(button("‹ Назад", show, index - 1))
        if index + 1 < count:
            nav.append(button("Далее ›", show, index + 1))
        rows = [nav] if nav else []
        return await menu(target, f"{title} · {index + 1}/{count}", "\n".join(lines) or "Пусто", rows, rich=rich)

    return await show(message, 0)


class Storage:
    """Небольшое JSON-хранилище для одного процесса Heroku."""
    def __init__(self):
        self.path = Path(DATA_DIR) / "pypy_sdk.json"
        self._lock = threading.RLock()

    def _read(self):
        try:
            data = _json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"{self.path.name} должен содержать JSON-объект")
        return data

    def _write(self, data):
        content = _json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile("w", dir=self.path.parent, encoding="utf-8", delete=False)
        try:
            with tmp:
                tmp.write(content)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def get(self, key, default=None):
        with self._lock:
            return self._read().get(str(key), default)

    def set(self, key, value):
        with self._lock:
            data = self._read()
            data[str(key)] = value
            self._write(data)
        return value

    def increment(self, key, amount=1):
        with self._lock:
            data = self._read()
            data[str(key)] = data.get(str(key), 0) + amount
            self._write(data)
            return data[str(key)]

    def delete(self, key):
        with self._lock:
            data = self._read()
            if str(key) not in data:
                return False
            del data[str(key)]
            self._write(data)
            return True


class Database:
    """Small per-module SQLite database. All I/O runs outside the event loop."""
    def __init__(self):
        self.path = Path(DATA_DIR) / "pypy_sdk.sqlite3"

    @staticmethod
    def _name(value):
        if (not isinstance(value, str) or not value.isidentifier() or len(value) > 80
                or value.lower().startswith("sqlite_")):
            raise ValueError(f"Недопустимое имя таблицы или поля: {value!r}")
        return '"' + value + '"'

    @staticmethod
    def _id(value):
        if type(value) not in (int, str):
            raise ValueError("id должен быть строкой или целым числом")
        return value

    def _execute(self, action, write):
        import sqlite3
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("Путь к базе не должен быть ссылкой")
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                return action(conn)
        finally:
            conn.close()

    @staticmethod
    def _exists(conn, table):
        return bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE",
            (table,),
        ).fetchone())

    def _ensure(self, conn, table, columns):
        target = self._name(table)
        conn.execute(f'CREATE TABLE IF NOT EXISTS {target} ("id" BLOB PRIMARY KEY NOT NULL)')
        current = {row["name"].lower() for row in conn.execute(f"PRAGMA table_info({target})")}
        for name, kind in columns.items():
            field = self._name(name)
            if kind not in {"TEXT", "INTEGER", "REAL", "BLOB"}:
                raise ValueError("Тип поля должен быть TEXT, INTEGER, REAL или BLOB")
            if name.lower() not in current:
                conn.execute(f"ALTER TABLE {target} ADD COLUMN {field} {kind}")
                current.add(name.lower())

    async def insert(self, table, row):
        """Create or update a row by id, preserving unspecified columns."""
        row = dict(row)
        self._id(row.get("id"))
        target = self._name(table)
        names = [self._name(k) for k in row]
        fields = [self._name(k) for k in row if k != "id"]
        updates = ", ".join(f"{key}=excluded.{key}" for key in fields)
        conflict = "DO UPDATE SET " + updates if fields else "DO NOTHING"
        sql = (f"INSERT INTO {target} ({', '.join(names)}) VALUES ({', '.join('?' for _ in row)}) "
               f'ON CONFLICT("id") {conflict}')

        def save(conn):
            self._ensure(conn, table, {k: "BLOB" for k in row})
            conn.execute(sql, tuple(row.values()))
            return row["id"]
        return await asyncio.to_thread(self._execute, save, True)

    async def get(self, table, id, default=None):
        target, key = self._name(table), self._id(id)

        def fetch(conn):
            if not self._exists(conn, table):
                return default
            row = conn.execute(f"SELECT * FROM {target} WHERE id=?", (key,)).fetchone()
            return dict(row) if row is not None else default
        return await asyncio.to_thread(self._execute, fetch, False)

    async def increment(self, table, id, field, amount=1):
        target, key, column = self._name(table), self._id(id), self._name(field)
        if field.lower() == "id" or type(amount) not in (float, int):
            raise ValueError("Укажи числовую прибавку к полю кроме id")

        def add(conn):
            self._ensure(conn, table, {field: "INTEGER"})
            row = conn.execute(f"SELECT {column} FROM {target} WHERE id=?", (key,)).fetchone()
            previous = 0 if row is None or row[0] is None else row[0]
            if not isinstance(previous, (int, float)):
                raise ValueError("Значение поля не является числом")
            value = previous + amount
            conn.execute(f"INSERT INTO {target}(id, {column}) VALUES (?,?) "
                         f"ON CONFLICT(id) DO UPDATE SET {column}=excluded.{column}", (key, value))
            return value
        return await asyncio.to_thread(self._execute, add, True)

    async def top(self, table, field, limit=10):
        target, column = self._name(table), self._name(field)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Лимит от 1 до 100")

        def leaders(conn):
            if not self._exists(conn, table):
                return []
            rows = conn.execute(f"SELECT * FROM {target} AS t WHERE t.{column} IS NOT NULL "
                                f"ORDER BY t.{column} DESC, id LIMIT ?", (limit,))
            return [dict(row) for row in rows]
        return await asyncio.to_thread(self._execute, leaders, False)

    async def delete(self, table, id):
        target, key = self._name(table), self._id(id)

        def remove(conn):
            return self._exists(conn, table) and bool(
                conn.execute(f"DELETE FROM {target} WHERE id=?", (key,)).rowcount)
        return await asyncio.to_thread(self._execute, remove, True)

    async def migrate(self, version, schema):
        """Apply one additive migration atomically. Replays are no-ops."""
        if type(version) is not int or not 1 <= version <= 2147483647:
            raise ValueError("Укажи положительный номер версии")

        def change(conn):
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            if current >= version:
                return False
            if version != current + 1:
                raise ValueError("Миграции применяются по порядку, начиная с 1")
            for table, fields in schema.items():
                self._ensure(conn, table, fields)
            conn.execute(f"PRAGMA user_version={version}")
            return True
        return await asyncio.to_thread(self._execute, change, True)

    async def backup(self) -> Path:
        import sqlite3

        def copy(conn):
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix="backup-", suffix=".sqlite3")
            os.close(fd)
            try:
                output = sqlite3.connect(name)
                try:
                    conn.backup(output)
                finally:
                    output.close()
                return Path(name)
            except BaseException:
                Path(name).unlink(missing_ok=True)
                raise
        return await asyncio.to_thread(self._execute, copy, False)


class Cache:
    """Ограниченный кэш в памяти с временем жизни в секундах."""
    def __init__(self, limit=256):
        if limit < 1:
            raise ValueError("limit должен быть положительным")
        self._items = {}
        self.limit = limit

    def set(self, key, value, ttl=60):
        self._items.pop(key, None)
        if ttl <= 0:
            return
        if len(self._items) >= self.limit:
            self._items.pop(next(iter(self._items)))
        self._items[key] = (time.monotonic() + ttl, value)

    def get(self, key, default=None):
        if key in self._items:
            until, value = self._items[key]
            if time.monotonic() < until:
                return value
            self._items.pop(key)
        return default

    def clear(self):
        self._items.clear()


class Scheduler:
    """Вызови await sdk.scheduler.close() при выгрузке модуля."""
    def __init__(self):
        self._tasks = set()

    def every(self, seconds, callback, *args):
        if seconds <= 0:
            raise ValueError("Интервал должен быть больше нуля")

        async def run():
            while True:
                await asyncio.sleep(seconds)
                try:
                    await callback(*args)
                except Exception:
                    _log.exception("Ошибка фоновой задачи %r", callback)

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close(self):
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


storage = Storage()
db = Database()
cache = Cache()
scheduler = Scheduler()

if (Path(__file__).parent / "_pypy_components.json").is_file():
    from ._pypy_runtime import components
    native = components

    def __getattr__(name):
        return getattr(components, name)
