"""Host side of Pypy component ABI 1. Kept in the standalone loader by tools/sync_engine.py."""
import base64
import json
import keyword
import os
import re
import shutil
import subprocess
import sys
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
