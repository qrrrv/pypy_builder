"""PypySDK component ABI 1. Loaded only by modules with a component index."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import os
import platform
import shlex
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from .. import loader, utils

_PKG = sys.modules[__package__]
_ROOT = Path(_PKG.PACKAGE_DIR)
_INDEX = json.loads((_ROOT / "_pypy_components.json").read_bytes())
if _INDEX.get("abi") != 1:
    raise RuntimeError("Нужна новая версия PypySDK")
_BUFFER = {"text", "bytes", "json"}
_MAX = 4 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(2)

# A separate process contains accidental native crashes. It is not a security sandbox.
_NATIVE = r"""
import base64, ctypes as c, json, sys
q = json.load(sys.stdin)
lib = c.CDLL(q["path"])
types = {"i32": c.c_int32, "i64": c.c_int64, "f32": c.c_float, "f64": c.c_double}
fn = getattr(lib, q["symbol"])
fn.restype = types.get(q["result"], c.c_int32)
fn.argtypes = [types.get(t, c.c_int32) for t in q["types"]]
def address(n):
    lib.pypy_buffer.restype = c.c_void_p
    lib.pypy_capacity.restype = c.c_int32
    addr = lib.pypy_buffer()
    if not addr or n < 0 or n > min(lib.pypy_capacity(), 4194304):
        raise ValueError("buffer")
    return addr
args = [int(x) if t == "i64" else x for x,t in zip(q["args"], q["types"])]
if q["input"] is not None:
    data = base64.b64decode(q["input"])
    c.memmove(address(len(data)), data, len(data))
    args.append(len(data))
out = fn(*args)
if q["buffer"]:
    out = base64.b64encode(c.string_at(address(out), out)).decode()
print(json.dumps(str(out)))
"""


def _native(path, request, timeout):
    if not _SLOTS.acquire(blocking=False):
        raise RuntimeError("Оба слота native заняты")
    try:
        try:
            proc = subprocess.run([sys.executable, "-I", "-S", "-c", _NATIVE],
                                  input=json.dumps(dict(request, path=str(path))).encode(),
                                  env={k: os.environ[k] for k in ("PATH", "TMPDIR", "LD_LIBRARY_PATH") if k in os.environ},
                                  capture_output=True, timeout=timeout / 1000)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("Превышен лимит времени native") from exc
        if proc.returncode:
            raise RuntimeError("Ошибка выполнения native. Проверь платформу, экспорт и ABI")
        return json.loads(proc.stdout)
    finally:
        _SLOTS.release()


def _signature(spec):
    left, right = spec.replace(" ", "").split("->")
    return left.split(",") if left else [], right


def _number(value, kind):
    if kind in {"i32", "i64"}:
        if type(value) is not int:
            raise TypeError(f"Ожидался {kind}")
        bound = 1 << (31 if kind == "i32" else 63)
        if not -bound <= value < bound:
            raise ValueError(f"Значение вне диапазона {kind}")
        return str(value) if kind == "i64" else value
    if kind not in {"f32", "f64"} or type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Нужно конечное число")
    return value


def _request(symbol, spec, args):
    types, result = _signature(spec)
    if len(types) != len(args):
        raise ValueError(f"{symbol} ожидает аргументов: {len(types)}")
    data = None
    numbers = []
    if types and types[0] in _BUFFER:
        kind, value = types[0], args[0]
        if kind == "json":
            value = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if kind != "bytes":
            if not isinstance(value, str):
                raise TypeError("Ожидался текст")
            value = value.encode("utf-8")
        if not isinstance(value, (bytes, bytearray)) or len(value) > _MAX:
            raise ValueError("Нужен буфер до 4 МиБ")
        data = base64.b64encode(value).decode("ascii")
    else:
        numbers = [_number(x, kind) for kind, x in zip(types, args)]
    return dict(symbol=symbol, types=types, result=result, args=numbers, input=data, buffer=result in _BUFFER)


def _decode(value, result):
    if result in _BUFFER:
        data = base64.b64decode(value, validate=True)
        if len(data) > _MAX:
            raise ValueError("Слишком большой результат")
        if result == "bytes":
            return data
        text = data.decode("utf-8")
        return json.loads(text) if result == "json" else text
    if result in {"i32", "i64"}:
        return int(value)
    return _number(float(value), result)


def _trusted():
    check = getattr(loader, "_pypy_component_trust", None)
    pub = getattr(_PKG, "PYPY_COMPONENT_KEY", None)
    return bool(pub and check and check(pub, getattr(_PKG, "PYPY_COMPONENT_CLASS", "")))


def _prepare(name, symbol, args):
    entry = _INDEX["components"][name]
    req = _request(symbol, entry["exports"][symbol], args)
    hashes = entry["hashes"]
    cpu = platform.machine().lower()
    cpu = {"arm64": "aarch64", "amd64": "x86_64"}.get(cpu, cpu)
    host = ("android" if hasattr(sys, "getandroidapilevel") else sys.platform) + "-" + cpu
    if getattr(utils, "_pypy_preview", False):
        native = bool(getattr(_PKG, "PYPY_NATIVE", False))
    else:
        native = os.environ.get("PYPY_NATIVE") == "1" and _trusted()
    native = native and host in hashes
    target = host if native else "wasm"
    if target not in hashes:
        raise PermissionError(f"Нет WASM или разрешённого native для {host}. Проверь доверие и PYPY_NATIVE.")
    path = _ROOT / "_pypy_bin" / name / (target + (".so" if native else ".wasm"))
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 8388608:
        raise ValueError("Некорректный путь к компоненту")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != hashes[target]:
        raise ValueError(f"Компонент {name} изменён")
    return entry, req, native, path, data


async def _invoke(name, symbol, args):
    entry, req, native, path, data = await asyncio.to_thread(_prepare, name, symbol, args)
    limits = _INDEX["limits"]
    if native:
        out = await asyncio.to_thread(_native, path, req, limits["timeout_ms"])
    else:
        worker = getattr(loader, "_pypy_wasm_v1", None)
        if not callable(worker):
            raise RuntimeError("Установи PypyLoader 1.8.0 и Node.js")
        out = await asyncio.to_thread(worker, data, entry["exports"], req, limits["memory_mb"], limits["timeout_ms"])
    return _decode(out, req["result"])


class Component:
    def __init__(self, name):
        self._name = name

    def __getattr__(self, symbol):
        if symbol not in _INDEX["components"][self._name]["exports"]:
            raise AttributeError(symbol)

        async def call(*args):
            return await _invoke(self._name, symbol, args)
        return call


components = SimpleNamespace(**{key: Component(key) for key in _INDEX["components"]})


def _permit(capability):
    if capability not in _INDEX["permissions"]:
        raise PermissionError(f"В pypy.toml нет разрешения {capability}")


def configure(owner, sdk):
    options = _INDEX["settings"]
    hidden = _INDEX["secrets"]
    if options:
        _permit("settings")
    if hidden:
        _permit("secrets")
    if getattr(utils, "_pypy_preview", False):
        plain = [SimpleNamespace(option=k, default=v) for k, v in options.items()]
    else:
        plain = [loader.ConfigValue(k, v, k) for k, v in options.items()]
    if hidden:
        sdk.secrets.configure(owner, *plain, **hidden)
    elif options:
        owner.config = dict(options) if getattr(utils, "_pypy_preview", False) else loader.ModuleConfig(*plain)


def start(owner, sdk):
    for task in _INDEX["tasks"].values():
        _permit("background")
        sdk.scheduler.every(task["seconds"], _event, owner, sdk, None, task["call"], "", "timer")


def _spec(ref):
    name, _, symbol = ref.partition(".")
    return _signature(_INDEX["components"][name]["exports"][symbol])


async def _call(ref, args):
    name, _, symbol = ref.partition(".")
    _spec(ref)
    return await _invoke(name, symbol, args)


async def _operation(owner, sdk, op, args):
    if op == "call":
        _permit("components")
        return await _call(args[0], args[1:])
    if op == "setting":
        _permit("settings")
        if args[0] not in _INDEX["settings"]:
            raise PermissionError("Неизвестная настройка")
        return owner.config[args[0]]
    if op == "secret.ready":
        _permit("secrets")
        return sdk.secrets.status(module=owner)[args[0]]
    if op in {"asset.json", "asset.text"}:
        _permit("assets")
        return await asyncio.to_thread(sdk.json if op == "asset.json" else sdk.text, args[0])
    if op in {"db.get", "db.insert", "db.increment", "db.top", "db.delete", "db.migrate"}:
        _permit("storage")
        return await getattr(sdk.db, op[3:])(*args)
    if op in {"storage.get", "storage.set", "storage.increment", "storage.delete"}:
        _permit("storage")
        return await asyncio.to_thread(getattr(sdk.storage, op[8:]), *args)
    raise PermissionError("Операция недоступна")


async def _event(owner, sdk, message, ref, raw, event):
    types, result = _spec(ref)
    if types == ["json"]:
        args = [{"event": event, "args": raw,
                 "sender_id": getattr(message, "sender_id", None),
                 "chat_id": getattr(message, "chat_id", None)}]
    elif types == ["text"]:
        args = [raw]
    elif types == ["bytes"]:
        args = [raw.encode()]
    else:
        parts = shlex.split(raw) if types else []
        if len(parts) != len(types):
            raise ValueError("Аргументы команды: " + ", ".join(types))
        args = [int(x) if t in {"i32", "i64"} else float(x) for x, t in zip(parts, types)]
    value = await _call(ref, args)
    for _ in range(8):
        if not isinstance(value, dict) or "op" not in value:
            break
        params = value.get("args", [])
        if not isinstance(params, list) or len(params) > 16:
            raise ValueError("Неверные параметры операции")
        then = value.get("then")
        if then and then.partition(".")[0] != ref.partition(".")[0]:
            _permit("components")
        if value["op"] == "secret.get":
            _permit("secrets")
            if not then or len(params) != 1 or params[0] not in _INDEX["secrets"]:
                raise PermissionError("Требуется имя настройки и обработчик результата")
            if os.environ.get("PYPY_GUEST_SECRETS") != "1" or not await asyncio.to_thread(_trusted):
                raise PermissionError("Нужны доверенная подпись и PYPY_GUEST_SECRETS=1")
            value = await sdk.secrets.get(params[0], module=owner, message=message)
            if value is None:
                return
        else:
            value = await _operation(owner, sdk, value["op"], params)
        if not then:
            break
        value = await _call(then, [value])
    else:
        raise ValueError("Превышен лимит цепочки SDK")
    if message is None:
        return
    if isinstance(value, bytes):
        data = io.BytesIO(value)
        data.name = "result.bin"
        return await message.respond(file=data)
    if not isinstance(value, dict) or not {"text", "file", "buttons"}.intersection(value):
        return await utils.answer(message, sdk.escape(str(value)[:3500]))
    text = str(value.get("text", ""))[:3500]
    if "file" in value:
        _permit("assets")
        return await sdk.send_asset(message, value["file"], text[:900])
    if value.get("buttons"):
        _permit("buttons")
        rows = []
        for button in value["buttons"][:12]:
            target = button["command"]
            if target not in _INDEX["commands"]:
                raise ValueError("Неизвестная команда кнопки")
            rows.append([sdk.button(str(button["text"])[:48], _tap, owner, sdk, target,
                                    str(button.get("args", ""))[:1024])])
        return await utils.answer(message, sdk.escape(text), reply_markup=rows)
    return await utils.answer(message, sdk.escape(text))


async def _tap(call, owner, sdk, command, raw):
    return await dispatch(owner, sdk, call, command, raw)


async def dispatch(owner, sdk, message, command, raw=None):
    if raw is None:
        raw = utils.get_args_raw(message) or ""
    try:
        return await asyncio.wait_for(
            _event(owner, sdk, message, _INDEX["commands"][command], raw, command), timeout=12)
    except Exception as exc:
        if getattr(utils, "_pypy_preview", False):
            raise
        return await sdk.error(message, f"Компонент {command}: {type(exc).__name__}. Проверь параметры и лимиты.")
