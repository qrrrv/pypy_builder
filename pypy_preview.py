"""Локальная репетиция команд Heroku. Запускает Python-код только своих проектов."""
from __future__ import annotations

import argparse
import asyncio
import html
import importlib
import inspect
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import traceback
import types
import zipfile
from pathlib import Path


def _steps(args):
    if args.scenario:
        steps = json.loads(args.scenario.read_text(encoding="utf-8-sig"))
        if not isinstance(steps, list) or not steps:
            raise ValueError("Сценарий должен содержать непустой список шагов")
    else:
        steps = [_parse_line(line) for line in args.commands]
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict) or ("send" in step) == ("tap" in step):
            raise ValueError(f"Шаг {i} должен содержать send или tap")
        unknown = set(step) - {"send", "tap", "reply", "expect", "file", "buttons"}
        if unknown:
            raise ValueError(f"Шаг {i}, неизвестное поле {sorted(unknown)[0]}")
        for key in ("send", "reply", "expect", "file"):
            if key in step and not isinstance(step[key], str):
                raise ValueError(f"Шаг {i}, поле {key} должно быть строкой")
        if "buttons" in step and not isinstance(step["buttons"], list):
            raise ValueError(f"Шаг {i}, buttons должен быть списком")
        if "send" in step and args.reply is not None:
            step.setdefault("reply", args.reply)
    return steps


def _parse_line(line):
    if line.startswith(":tap "):
        return {"tap": line[5:].strip()}
    return {"send": line}


def _snapshot(source, scenario):
    paths = [source] if source.is_file() else []
    if source.is_dir():
        for directory, dirs, files in os.walk(source):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in
                       {"venv", "env", "node_modules", "__pycache__"}]
            paths.extend(Path(directory) / f for f in files if not f.endswith((".pyc", ".pypy")))
    if scenario:
        paths.append(scenario)
    paths.extend(Path(__file__).with_name(n) for n in ("pypy_sdk.py", "pypy_assets.py", "pypy_engine.py", "pypy_components.py", "pypy_runtime.py"))
    state = {}
    for path in paths:
        try:
            st = path.stat()
            state[str(path)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
    return state


def preview(argv, *, build, build_error, watch):
    name = "dev" if watch else "test"
    parser = argparse.ArgumentParser(
        prog="pypy_build.py " + name,
        description="Запускает код проекта в отдельном процессе. Только для своего кода, без песочницы.",
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("commands", nargs="*", help='Например ".hello Мир" ":tap +1"')
    parser.add_argument("--scenario", type=Path, help="Сценарий в JSON")
    parser.add_argument("--reply", help="Текст сообщения, на которое отвечает команда")
    parser.add_argument("--embed-assets", action="store_true", help="Скачать и встроить медиа из HTTPS-ссылок")
    parser.add_argument("--bundle-deps", action="store_true", help="Встроить установленные pure-Python зависимости")
    parser.add_argument("--allow-native", action="store_true", help="Выполнить доверенный машинный код локально")
    parser.add_argument("--entry")
    parser.add_argument("--class-name")
    parser.add_argument("--timeout", type=int, default=30, help="Лимит секунд на весь сценарий")
    parser.add_argument("--watch", action="store_true", help="Повторять при изменениях")
    args = parser.parse_intermixed_args(argv)
    args.source = args.source.expanduser().resolve()
    if args.timeout <= 0 or not args.source.exists():
        parser.error("Нужен существующий проект и положительный --timeout")
    if args.scenario and args.commands:
        parser.error("Выбери команды или --scenario")
    watch = watch or args.watch
    if watch and not args.commands and not args.scenario:
        args.scenario = args.source / "tests" / "demo.json"
        if not args.scenario.is_file():
            parser.error('Укажи команду, например ".hello", или --scenario tests/demo.json')

    def once():
        try:
            steps = _steps(args)
            with tempfile.TemporaryDirectory(prefix="pypy_preview_") as folder:
                root = Path(folder)
                out = root / "preview.pypy"
                info = build(str(args.source), out=str(out), entry=args.entry, class_name=args.class_name, embed_assets=args.embed_assets, bundle_deps=args.bundle_deps)
                with zipfile.ZipFile(out) as archive:
                    archive.extractall(root / "_pypy_preview")
                plan = dict(steps=steps, module=info["class_name"], entry=info["entry"].stem,
                            cwd=str(Path.cwd()), reply=args.reply, allow_native=args.allow_native)
                (root / "plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-u", str(Path(__file__).resolve())],
                    cwd=folder, timeout=args.timeout if steps else None,
                )
                return 0 if proc.returncode == 0 else 1
        except subprocess.TimeoutExpired:
            print(f"Превышен лимит {args.timeout} с", file=sys.stderr)
        except (build_error, OSError, ValueError, zipfile.BadZipFile) as exc:
            print(f"Ошибка проверки: {exc}", file=sys.stderr)
        return 1

    print("Локальный запуск кода проекта. Telegram имитируется, это не песочница.", flush=True)
    try:
        if not watch:
            return once()
        print("Наблюдаю за файлами. Выход по Ctrl+C.", flush=True)
        last = None
        while True:
            state = _snapshot(args.source, args.scenario)
            if state != last:
                time.sleep(0.2)
                last = _snapshot(args.source, args.scenario)
                status = once()
                print("✓ Проверка пройдена" if not status else "✗ Исправь ошибку и сохрани файл", flush=True)
            time.sleep(0.65)
    except KeyboardInterrupt:
        return 130


class Module:
    def get(self, key, default=None):
        return self._preview_db.get(key, default)

    def set(self, key, value):
        self._preview_db[key] = value
        return True

    def get_prefix(self):
        return "."


def _command(func=None, **options):
    def register(f):
        f.is_command = True
        f.preview_alias = options.get("alias")
        return f
    return register(func) if func else register


def _decorator(func=None, **kwargs):
    return func if func else lambda fn: fn


def _raw(message):
    parts = getattr(message, "message", message).split(maxsplit=1)
    return parts[1] if len(parts) == 2 else ""


def _register(name, **attrs):
    obj = types.ModuleType(name)
    obj.__dict__.update(attrs)
    sys.modules[name] = obj
    if "." in name:
        parent, attr = name.rsplit(".", 1)
        setattr(sys.modules[parent], attr, obj)
    return obj


class Message:
    out = True
    chat_id = sender_id = id = 1
    file = media = None

    def __init__(self, screen, text, reply=None):
        self._screen = screen
        self.client = screen.client
        self.text = self.message = self.raw_text = text
        self._reply = Message(screen, reply) if reply is not None else None
        self.is_reply = self._reply is not None

    async def get_reply_message(self):
        return self._reply

    async def respond(self, text="", reply_markup=None, **kwargs):
        self._screen.display(kwargs.pop("response", text), reply_markup, **kwargs)
        return self

    edit = reply = respond

    async def delete(self):
        self._screen.display("[удалено]")

    async def answer(self, text="", **kwargs):
        if text:
            print("  Уведомление", text)


class Screen:
    def __init__(self):
        self.buttons = []
        self.text = ""
        self.attachments = []
        self.replies = []
        self.client = types.SimpleNamespace(tg_id=1, send_message=self.send, send_file=self.file)

    async def send(self, peer, text, **kwargs):
        return await Message(self, "").respond(text, **kwargs)

    async def file(self, peer, file, caption="", **kwargs):
        return await Message(self, "").respond(caption, file=file, **kwargs)

    def display(self, text="", reply_markup=None, file=None, rich_message=None, **kwargs):
        self.text = str(rich_message or text)
        self.replies.append(self.text)
        self.buttons = []
        print("  ↳", self.text)
        if file is not None:
            for value in file if isinstance(file, (list, tuple)) else [file]:
                if isinstance(value, (str, Path)):
                    path = Path(value)
                    name, size = path.name, path.stat().st_size
                else:
                    name = Path(getattr(value, "name", "file")).name
                    size = len(value.getvalue() if hasattr(value, "getvalue") else value)
                print(f"  📎 {name} ({size} Б)")
                self.attachments.append(name)
        rows = [reply_markup] if isinstance(reply_markup, dict) else reply_markup or []
        for row in rows:
            labels = []
            for btn in row if isinstance(row, (tuple, list)) else [row]:
                self.buttons.append(btn)
                labels.append(f"[{len(self.buttons)} · {btn['text']}]")
            print("    " + " ".join(labels))

    def load(self, plan):
        root = Path.cwd()
        _register("heroku", __path__=[str(root)])
        _register("heroku.loader", Module=Module, command=_command, tds=lambda cls: cls,
                  watcher=_decorator, callback_handler=_decorator, inline_handler=_decorator,
                  owner=_decorator, unrestricted=_decorator, LOADED_MODULES_DIR=str(root))
        _register("heroku.utils", _pypy_preview=True, get_args_raw=_raw, get_args=lambda msg: shlex.split(_raw(msg)),
                  escape_html=lambda text: html.escape(str(text), quote=False), answer=Message.respond)
        _register("herokutl", __path__=[])
        _register("herokutl.tl", __path__=[])
        _register("herokutl.tl.types", Message=Message)
        path = root / "_pypy_preview"
        if (path / "libs").is_dir():
            sys.path.append(str(path / "libs"))
        pkg = importlib.import_module("heroku._pypy_preview")
        pkg.PACKAGE_DIR, pkg.ASSETS_DIR = path, path / "assets"
        pkg.DATA_DIR, pkg.WEBAPP_DIR = root / "data", path / "webapp"
        pkg.DATA_DIR.mkdir()
        if (path / "_pypy_components.json").is_file():
            import importlib.util as util
            spec = util.spec_from_file_location("pypy_engine", Path(__file__).with_name("pypy_engine.py"))
            engine = util.module_from_spec(spec)
            spec.loader.exec_module(engine)
            sys.modules["heroku.loader"]._pypy_wasm_v1 = engine.wasm_worker
            pkg.PYPY_NATIVE = plan.get("allow_native", False)
        pkg.BRAND = json.loads((path / "_pypy_manifest.json").read_text(encoding="utf-8")).get("brand")
        main = importlib.import_module(pkg.__name__ + "." + plan["entry"])
        cls = getattr(main, plan["module"])
        cls.pypy_data_dir, cls.pypy_brand = pkg.DATA_DIR, pkg.BRAND
        self.instance = cls()
        self.instance.client = self.client
        self.instance._preview_db = {}
        self.commands = {}
        for attr, method in inspect.getmembers(self.instance, inspect.ismethod):
            if attr.endswith("cmd") or getattr(method, "is_command", False):
                self.commands[attr.removesuffix("cmd").lower()] = method
                alias = getattr(method, "preview_alias", None)
                if isinstance(alias, str):
                    self.commands[alias.lower()] = method
        print(plan["module"], "·", " ".join("." + k for k in sorted(self.commands)))

    async def run(self, step):
        self.replies.clear()
        self.attachments.clear()
        if "send" in step:
            text = step["send"].strip()
            cmd = text.partition(" ")[0].lstrip(".").lower()
            if cmd not in self.commands:
                raise ValueError(f"Нет команды .{cmd}")
            self.buttons = []
            await self.commands[cmd](Message(self, text, step.get("reply")))
        else:
            tap = str(step["tap"])
            btn = next((b for b in self.buttons if b["text"] == tap), None)
            if not btn and tap.isdigit() and 1 <= int(tap) <= len(self.buttons):
                btn = self.buttons[int(tap) - 1]
            if not btn or not callable(btn.get("callback")):
                raise ValueError(f"Нет кнопки с обработчиком {tap!r}")
            await btn["callback"](Message(self, self.text), *btn.get("args", ()), **btn.get("kwargs", {}))
        labels = [btn["text"] for btn in self.buttons]
        if "expect" in step and not any(step["expect"] in text for text in self.replies):
            raise ValueError(f"В ответе нет {step['expect']!r}")
        if "file" in step and step["file"] not in self.attachments:
            raise ValueError(f"Не получен файл {step['file']!r}")
        if "buttons" in step and step["buttons"] != labels:
            raise ValueError(f"Ожидались кнопки {step['buttons']!r}, получены {labels!r}")
        recorded = dict(step)
        if self.replies:
            recorded["expect"] = self.replies[-1]
        if self.attachments:
            recorded["file"] = self.attachments[-1]
        if labels:
            recorded["buttons"] = labels
        return recorded


async def _interactive(screen, plan):
    print("Введи команду или :tap НОМЕР, :reply ТЕКСТ, :save ФАЙЛ.json, :quit")
    history = []
    reply = plan["reply"]
    while True:
        try:
            line = (await asyncio.to_thread(input, "> ")).strip()
        except EOFError:
            return
        if not line:
            continue
        if line == ":quit":
            return
        try:
            if line.startswith(":save "):
                path = Path(plan["cwd"]) / line[6:].strip()
                if not history or path.suffix != ".json":
                    raise ValueError("Сначала выполни команды и укажи имя файла .json")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as file:
                    json.dump(history, file, ensure_ascii=False, indent=2)
                print(f"Сохранено {len(history)} шагов в {path}")
            elif line == ":reply" or line.startswith(":reply "):
                reply = line[6:].strip() or None
            else:
                step = _parse_line(line)
                if "send" in step and reply is not None:
                    step["reply"] = reply
                history.append(await screen.run(step))
        except (ValueError, OSError) as exc:
            print("Ошибка", exc)


async def _worker():
    plan = json.loads(Path("plan.json").read_text(encoding="utf-8"))
    screen = Screen()
    screen.load(plan)
    ready = getattr(screen.instance, "client_ready", None)
    if ready:
        params = inspect.signature(ready).parameters.values()
        argc = sum(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params)
        await ready(*(screen.client, screen.instance._preview_db)[:argc])
    try:
        steps = plan["steps"]
        if not steps:
            return await _interactive(screen, plan)
        for index, step in enumerate(steps, 1):
            print(f"{index}/{len(steps)}", step.get("send") or "→ " + str(step.get("tap")))
            await screen.run(step)
        print(f"✓ Выполнено шагов: {len(steps)}")
    finally:
        unload = getattr(screen.instance, "on_unload", None)
        if unload:
            await unload()


if __name__ == "__main__":
    try:
        asyncio.run(_worker())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        for frame in frames:
            if "_pypy_preview/" in frame.filename:
                print(f"{frame.filename.split('_pypy_preview/')[-1]}:{frame.lineno} {frame.line}", file=sys.stderr)
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
