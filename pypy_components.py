"""Build-time component support. No package managers, build scripts or project imports."""
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from pypy_engine import (
    COMPONENT_ABI, COMPONENT_BUFFERS, COMPONENT_CAPS, COMPONENT_INDEX, component_entry,
    component_limits, component_name, component_platform, component_signature, wasm_worker,
)

SOURCES = {".c": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".rs": "rust",
           ".ts": "assemblyscript", ".wasm": "wasm"}
TARGETS = {"linux-x86_64", "linux-aarch64", "android-aarch64", "android-x86_64"}
ABI_LIB = "_pypy_library.json"
ROOT = Path(__file__).parent
BINARY_LIMIT = 8 * 1024 * 1024
RESERVED = {"pypy_buffer", "pypy_capacity", "memory"}


def _keys(data, allowed, where):
    if not isinstance(data, dict):
        raise ValueError(f"{where} должен быть таблицей")
    unknown = set(data) - set(allowed)
    if unknown:
        raise ValueError(f"{where}: неизвестные поля {sorted(unknown)}")


def _safe_file(root, name):
    if not isinstance(name, str) or "\\" in name:
        raise ValueError("Нужен относительный путь к файлу компонента")
    rel = PurePosixPath(name)
    if rel.is_absolute() or not rel.parts or any(p.startswith(".") for p in rel.parts):
        raise ValueError(f"Недопустимый путь {name}")
    path = root / rel
    if not path.is_file() or path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Нет обычного файла {name} внутри проекта")
    if path.stat().st_size > BINARY_LIMIT:
        raise ValueError(f"{name} превышает 8 МиБ")
    return path


def project(root):
    config = root / "pypy.toml"
    if not config.exists():
        return None
    if config.is_symlink() or not config.is_file() or config.stat().st_size > 131072:
        raise ValueError("pypy.toml должен быть обычным файлом до 128 КиБ")
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError as exc:
            raise ValueError("Нужен Python 3.11+ или tomli") from exc
    doc = tomllib.loads(config.read_text(encoding="utf-8-sig"))
    _keys(doc, {"module", "components", "limits", "commands", "permissions", "tasks",
                "secrets", "settings"}, "pypy.toml")
    mod = doc.get("module", {})
    _keys(mod, {"name", "version", "developer", "mode", "entry"}, "module")
    mode = mod.get("mode", "hybrid" if (root / "main.py").is_file() else "standalone")
    if mode not in {"standalone", "hybrid", "python"}:
        raise ValueError("module.mode — standalone, hybrid или python")
    if mode == "standalone":
        component_name(mod.get("name"))
        if "entry" in mod or (root / "main.py").exists():
            raise ValueError("В standalone точку входа создаёт билдер. Для main.py выбери hybrid")
    elif "entry" in mod:
        entry = mod["entry"]
        if not isinstance(entry, str) or Path(entry).name != entry or not entry.endswith(".py"):
            raise ValueError("module.entry — имя .py в корне проекта")
    version = mod.get("version", "1.0.0")
    author = mod.get("developer", "@developer")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,6}){1,3}", version):
        raise ValueError("module.version — например \"1.0.0\"")
    if not isinstance(author, str) or not re.fullmatch(r"[^\x00-\x1f\r\n]{1,100}", author):
        raise ValueError("Проверь module.developer")
    if mode != "standalone" and any(doc.get(k) for k in ("commands", "tasks", "settings", "secrets", "permissions")):
        raise ValueError("Команды, права гостя и настройки в TOML применяются в standalone. В hybrid используй Python и permissions.json.")
    caps = doc.get("permissions", [])
    if not isinstance(caps, list) or not all(isinstance(k, str) and k in COMPONENT_CAPS for k in caps):
        raise ValueError("Проверь permissions в pypy.toml")
    limits = doc.get("limits", {})
    _keys(limits, {"memory_mb", "timeout_ms"}, "limits")
    memory, timeout = limits.get("memory_mb", 32), limits.get("timeout_ms", 5000)
    component_limits(memory, timeout)
    for k in ("components", "commands", "tasks", "settings", "secrets"):
        if not isinstance(doc.get(k, {}), dict):
            raise ValueError(f"{k} должен быть таблицей")
        if len(doc.get(k, {})) > (32 if k == "components" else 64):
            raise ValueError(f"Слишком много записей в {k}")
    for area in ("secrets", "settings"):
        for name, value in doc.get(area, {}).items():
            component_name(name)
            if area not in caps or not isinstance(value, str) or len(value) > 200:
                raise ValueError(f"Для {area} нужны одноимённое разрешение и строковые описания")
    if set(doc.get("settings", {})) & set(doc.get("secrets", {})):
        raise ValueError("Названия настроек и секретов совпадают")
    doc["mode"], doc["module"] = mode, mod
    doc["limits"] = {"memory_mb": memory, "timeout_ms": timeout}
    return doc


def synthetic_source(doc):
    mod = doc["module"]
    return (f"# meta developer: {mod.get('developer', '@developer')}\n"
            f"__version__ = {tuple(map(int, mod.get('version','1.0.0').split('.')))!r}\n"
            + component_entry(mod["name"], doc.get("commands", {})))


def _run(command, cwd):
    if not shutil.which(command[0]):
        raise ValueError(f"Не найден {command[0]} в PATH")
    try:
        proc = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=90, text=True, errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{command[0]} превысил лимит 90 секунд") from exc
    if proc.returncode:
        if command[0] == "rustc" and "wasm32-unknown-unknown" in command and "E0463" in proc.stderr:
            raise ValueError("Нет Rust target wasm32-unknown-unknown. Используй rustup target add wasm32-unknown-unknown на машине с rustup или готовый .wasm")
        raise ValueError(f"{command[0]}: {proc.stderr[-1800:] or proc.stdout[-800:]}")


def _compile(source, symbols, memory, native):
    lang = SOURCES[source.suffix.lower()]
    if lang == "wasm":
        if native:
            raise ValueError("Готовый WASM нельзя преобразовать в .so")
        return source.read_bytes()
    with tempfile.TemporaryDirectory(prefix="pypy_cc_") as folder:
        output = Path(folder) / ("code.so" if native else "code.wasm")
        max_bytes = memory * 1024 * 1024
        if lang == "rust":
            args = ["rustc", "--edition=2021", "--crate-name", "pypy_component", "--crate-type=cdylib",
                    "-C", "opt-level=2", "-C", "panic=abort", "-C", "strip=symbols"]
            if native and component_platform().startswith("android-"):
                args.extend(["-C", "linker=" + str(Path(sys.executable).with_name("clang"))])
            if not native:
                args.extend(["--target", "wasm32-unknown-unknown", "-C", f"link-arg=--max-memory={max_bytes}"])
            args.extend([str(source), "-o", str(output)])
        elif lang == "assemblyscript":
            if native:
                raise ValueError("Для AssemblyScript доступен только wasm")
            args = ["asc", str(source), "-o", str(output), "--runtime", "stub", "--optimize",
                    "--maximumMemory", str(memory * 16)]
        else:
            cpp = lang == "cpp"
            cc = ("c++" if cpp else "cc") if native else ("clang++" if cpp else "clang")
            if component_platform().startswith("android-"):
                cc = str(Path(sys.executable).with_name("clang++" if cpp else "clang"))
            args = [cc, "-O2", "-std=c++17" if cpp else "-std=c11"]
            if native:
                args.extend(["-fPIC", "-shared"])
            else:
                args.extend(["--target=wasm32", "-nostdlib", "-Wl,--no-entry", "-Wl,--export-memory",
                             "-Wl,--strip-all", f"-Wl,--max-memory={max_bytes}"])
                if cpp:
                    args.extend(["-fno-exceptions", "-fno-rtti"])
                args.extend("-Wl,--export=" + sym for sym in sorted(symbols))
            args.extend([str(source), "-o", str(output)])
        _run(args, folder)
        if not output.is_file() or output.stat().st_size > BINARY_LIMIT:
            raise ValueError("Результат компиляции отсутствует или больше 8 МиБ")
        return output.read_bytes()


def _exports(exports):
    if not isinstance(exports, dict) or not 1 <= len(exports) <= 64:
        raise ValueError("Нужна таблица exports, от 1 до 64 функций")
    symbols = set()
    for symbol, spec in exports.items():
        if component_name(symbol) in RESERVED:
            raise ValueError(f"Имя {symbol} зарезервировано для ABI")
        symbols.add(symbol)
        args, result = component_signature(spec)
        if (set(args) | {result}) & COMPONENT_BUFFERS:
            symbols.update({"pypy_buffer", "pypy_capacity"})
    return symbols


def _validate_binary(kind, data, exports, memory):
    if not data or len(data) > BINARY_LIMIT:
        raise ValueError("Неверный размер компонента")
    if kind == "wasm":
        wasm_worker(data, exports, {}, memory, 10000)
    elif kind not in TARGETS or (len(data) < 64 or data[:6] != b"\x7fELF\x02\x01"
            or int.from_bytes(data[16:18], "little") != 3 or
            int.from_bytes(data[18:20], "little") != (183 if kind.endswith("aarch64") else 62)):
        raise ValueError(f"Библиотека не соответствует платформе {kind}")
    else:
        nm = shutil.which("llvm-nm") or (shutil.which("nm") if sys.platform.startswith("linux") else None)
        if nm:
            with tempfile.TemporaryDirectory(prefix="pypy_symbols_") as folder:
                path = Path(folder) / "component.so"
                path.write_bytes(data)
                try:
                    result = subprocess.run([nm, "-D", "--defined-only", str(path)], timeout=15,
                                            capture_output=True, text=True, errors="replace")
                except subprocess.TimeoutExpired as exc:
                    raise ValueError("Превышено время проверки экспортов native") from exc
                functions = set()
                for line in result.stdout.splitlines():
                    fields = line.split()
                    if len(fields) >= 2 and fields[-2] in {"T", "W", "i"}:
                        functions.add(fields[-1].split("@")[0])
                missing = _exports(exports) - functions
                if result.returncode or missing:
                    raise ValueError(f"Проверь экспорты native для {kind}: {sorted(missing)}")


def compile_component(root, cfg, memory):
    _keys(cfg, {"source", "exports", "target", "native"}, "components")
    exports = cfg.get("exports")
    symbols = _exports(exports)
    target = cfg.get("target", "wasm")
    if target not in ("wasm", "native", "both"):
        raise ValueError("target должен быть wasm, native или both")
    inputs = []
    bins = {}
    if "source" in cfg:
        source = _safe_file(root, cfg["source"])
        inputs.append(source.relative_to(root).as_posix())
        if source.suffix.lower() not in SOURCES:
            raise ValueError(f"Неизвестный язык {source.name}")
        if target != "native":
            bins["wasm"] = _compile(source, symbols, memory, False)
        if target != "wasm":
            host = component_platform()
            if host not in TARGETS:
                raise ValueError(f"Для native нужна поддерживаемая платформа, сейчас {host}")
            bins[host] = _compile(source, symbols, memory, True)
    elif target != "native":
        raise ValueError("Нужен source для WASM")
    native = cfg.get("native", {})
    _keys(native, TARGETS, "native")
    for platform, source in native.items():
        if platform in bins:
            raise ValueError(f"Повтор платформы {platform}")
        path = _safe_file(root, source)
        inputs.append(path.relative_to(root).as_posix())
        bins[platform] = path.read_bytes()
    if not bins:
        raise ValueError("Нет компонентов для выбранной платформы")
    for kind, data in bins.items():
        _validate_binary(kind, data, exports, memory)
    return exports, bins, inputs


def make_library(source, name, exports, target):
    component_name(name)
    cfg = {"source": source.name, "exports": exports, "target": target}
    exports, blobs, _ = compile_component(source.parent, cfg, 128)
    manifest = {"format": "pypy-component-1", "name": name, "exports": exports,
                "targets": sorted(blobs)}
    return {ABI_LIB: json.dumps(manifest, sort_keys=True).encode(), **blobs}


def _libraries(files, memory):
    for path in list(files):
        if not re.fullmatch(r"libraries/[^/]+\.pypylib", path):
            continue
        data = files[path]
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            header = archive.getinfo(ABI_LIB)
            if header.file_size > 16384:
                raise ValueError(f"Слишком большой заголовок {path}")
            meta = json.loads(archive.read(header))
            if not isinstance(meta, dict) or meta.get("format") != "pypy-component-1":
                continue
            targets = meta.get("targets")
            if (not isinstance(targets, list) or not targets or
                    not all(isinstance(k, str) and k in TARGETS | {"wasm"} for k in targets)
                    or sorted(archive.namelist()) != sorted([ABI_LIB, *set(targets)])):
                raise ValueError(f"Неверные платформы {path}")
            exports = meta.get("exports")
            _exports(exports)
            bins = {}
            for item in archive.infolist():
                if stat.S_ISLNK(item.external_attr >> 16) or item.flag_bits & 1 or item.file_size > BINARY_LIMIT:
                    raise ValueError(f"Недопустимая запись в {path}")
                if item.filename != ABI_LIB:
                    payload = archive.read(item)
                    _validate_binary(item.filename, payload, exports, memory)
                    bins[item.filename] = payload
            files.pop(path)
            yield component_name(meta.get("name")), exports, bins


def assemble(doc, root, files, guest, native_format):
    doc = doc or {}
    limits = doc.get("limits", {"memory_mb": 32, "timeout_ms": 5000})
    memory = limits["memory_mb"]
    components = {}
    commands = doc.get("commands", {})
    tasks = doc.get("tasks", {})
    if not doc.get("components") and not any(k.endswith(".pypylib") for k in files):
        if guest:
            raise ValueError("Нужен хотя бы один компонент")
        files.pop("pypy.toml", None)
        return None

    def add(name, exports, bins):
        component_name(name)
        if name in components or len(components) >= 32:
            raise ValueError(f"Повтор имени или превышен лимит 32 компонентов: {name}")
        hashes = {}
        for variant, data in bins.items():
            dest = f"_pypy_bin/{name}/{variant}." + ("wasm" if variant == "wasm" else "so")
            if dest in files:
                raise ValueError(f"Занят путь {dest}")
            files[dest] = data
            hashes[variant] = hashlib.sha256(data).hexdigest()
        components[name] = {"exports": exports, "hashes": hashes}

    aliases = []
    for name, exports, bins in _libraries(files, memory):
        add(name, exports, bins)
        aliases.append(name)
    for name, config in doc.get("components", {}).items():
        component_name(name)
        exports, bins, paths = compile_component(root, config, memory)
        add(name, exports, bins)
        for path in paths:
            files.pop(path, None)
    if not components:
        if guest:
            raise ValueError("В standalone нужен WASM или native компонент")
        return None
    if not native_format or doc.get("mode") == "python":
        raise ValueError("Для компонентов нужен нативный формат .pypy и режим standalone или hybrid")
    if "_pypy_runtime.py" in files or COMPONENT_INDEX in files or "sdk.py" in files:
        raise ValueError("Зарезервированы sdk.py, _pypy_runtime.py и " + COMPONENT_INDEX)
    for name in list(files):
        rel = PurePosixPath(name)
        if (name == "pypy.toml" or rel.parts[0] in {"src", "components", "target", "node_modules"}
                and rel.suffix.lower() in set(SOURCES) | {".h", ".hpp", ".so", ".o", ".a", ".rlib", ".toml", ".lock"}):
            files.pop(name)
    if guest:
        for path in files:
            if path in {"main.py", "__init__.py", "permissions.json"} or path.startswith(("_pypy_bin/", "assets/")):
                continue
            raise ValueError(f"Лишний файл standalone: {path}. Перенеси ресурсы в assets/ или используй .pypyignore")
        if files["__init__.py"].strip() or any(n.startswith("assets/") and n.endswith((".py", ".so")) for n in files):
            raise ValueError("Standalone не поддерживает произвольный Python или .so в assets")
        files["__init__.py"] = b""
    elif aliases:
        if "libraries/__init__.py" in files and files["libraries/__init__.py"].strip():
            raise ValueError("Для импорта библиотек нужен пустой libraries/__init__.py")
        files["libraries/__init__.py"] = ("from .. import sdk\n" + "".join(
            f"{name} = sdk.components.{name}\n" for name in aliases)).encode()
    for task, timer in tasks.items():
        component_name(task)
        _keys(timer, {"call", "seconds"}, "tasks")
        if ("background" not in doc.get("permissions", []) or type(timer.get("seconds")) is not int
                or not 1 <= timer["seconds"] <= 86400):
            raise ValueError("Фоновая задача требует background и seconds от 1 до 86400")
    for ref in [*commands.values(), *(task.get("call") for task in tasks.values())]:
        mod, _, fn = str(ref).partition(".")
        if fn not in components.get(mod, {}).get("exports", {}):
            raise ValueError(f"Нет компонента или экспорта {ref}")
    for task in tasks.values():
        mod, _, fn = task["call"].partition(".")
        args, _ = component_signature(components[mod]["exports"][fn])
        if args not in ([], ["json"]):
            raise ValueError("Таймер принимает JSON или вызывается без аргументов")
    config = dict(abi=COMPONENT_ABI, mode="standalone" if guest else "hybrid", limits=limits,
                  components=components, commands=commands, tasks=tasks,
                  permissions=doc.get("permissions", []), settings=doc.get("settings", {}),
                  secrets=doc.get("secrets", {}))
    data = json.dumps(config, sort_keys=True, ensure_ascii=False).encode()
    if len(data) > 131072:
        raise ValueError("Описание компонентов больше 128 КиБ")
    files[COMPONENT_INDEX] = data
    files["_pypy_runtime.py"] = (ROOT / "pypy_runtime.py").read_bytes()
    return config


C_START = """#ifdef __cplusplus
extern "C" {
#endif
static unsigned char buffer[65536];
unsigned char *pypy_buffer(void) { return buffer; }
int pypy_capacity(void) { return sizeof buffer; }
int echo(int size) { return size; }
int add(int a, int b) { return (int)((unsigned)a + (unsigned)b); }
#ifdef __cplusplus
}
#endif
"""
RUST_START = """static mut BUF: [u8; 65536] = [0; 65536];
#[no_mangle]
pub extern "C" fn pypy_buffer() -> *mut u8 { core::ptr::addr_of_mut!(BUF).cast() }
#[no_mangle]
pub extern "C" fn pypy_capacity() -> i32 { 65536 }
#[no_mangle]
pub extern "C" fn echo(size: i32) -> i32 { size }
#[no_mangle]
pub extern "C" fn add(a: i32, b: i32) -> i32 { a.wrapping_add(b) }
"""
AS_START = """const BUF: usize = memory.data(65536);
export function pypy_buffer(): usize { return BUF; }
export function pypy_capacity(): i32 { return 65536; }
export function echo(size: i32): i32 { return size; }
export function add(a: i32, b: i32): i32 { return a + b; }
"""
# (module (func (export "add") (param i32 i32) (result i32) local.get 0 local.get 1 i32.add))
WASM_START = bytes.fromhex("0061736d0100000001070160027f7f017f030201000707010361646400000a09010700200020016a0b")


TEMPLATES = {"rust": ("rs", RUST_START), "cpp": ("cpp", C_START), "c": ("c", C_START),
                 "assemblyscript": ("ts", AS_START), "wasm": ("wasm", WASM_START)}


def init_component(name, root, lang, author, target):
    component_name(name)
    if root.exists() and any(root.iterdir()):
        raise ValueError(f"Папка {root} не пуста")
    if target != "wasm" and lang in {"wasm", "assemblyscript"}:
        raise ValueError(f"{lang} доступен только в режиме wasm")
    ext, body = TEMPLATES[lang]
    config = ('permissions = []\n\n[module]\nmode = "standalone"\n'
              f'name = "{name}"\nversion = "1.0.0"\ndeveloper = {json.dumps(author, ensure_ascii=False)}\n'
              '\n[limits]\nmemory_mb = 32\ntimeout_ms = 5000\n'
              f'\n[components.math]\nsource = "src/main.{ext}"\ntarget = "{target}"\n'
              '\n[components.math.exports]\nadd = "i32,i32->i32"\n')
    if lang != "wasm":
        config += 'echo = "text->text"\n'
    config += '\n[commands]\nsum = "math.add"\n'
    steps = [{"send": ".sum 19 23", "expect": "42"}]
    if lang != "wasm":
        config += 'echo = "math.echo"\n'
        steps.append({"send": ".echo Привет!", "expect": "Привет!"})
    for subdir in ("src", "tests", "assets"):
        (root / subdir).mkdir(parents=True, exist_ok=True)
    (root / f"src/main.{ext}").write_bytes(body if isinstance(body, bytes) else body.encode())
    (root / "pypy.toml").write_text(config, encoding="utf-8")
    (root / ".pypyignore").write_text("tests/\ntarget/\nREADME.md\n", encoding="utf-8")
    (root / "tests/demo.json").write_text(json.dumps(steps, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return root


def add_hybrid(root, languages, target):
    """Add an actual Python command that pipes one component's result to the next."""
    (root / "components").mkdir()
    config = '[module]\nmode = "hybrid"\n'
    main = root / "main.py"
    source = main.read_text(encoding="utf-8").replace("from .. import loader, utils",
                                                       "from .. import loader, utils\nfrom . import sdk")
    source += '\n    @loader.command()\n    async def mix(self, message):\n        value = 40\n'
    for i, lang in enumerate(languages, 1):
        ext, body = TEMPLATES[lang]
        name = f"step{i}"
        rel = f"components/{name}.{ext}"
        (root / rel).write_bytes(body if isinstance(body, bytes) else body.encode())
        cfg_target = "wasm" if lang in {"assemblyscript", "wasm"} else target
        config += (f'\n[components.{name}]\nsource = "{rel}"\ntarget = "{cfg_target}"\n'
                   'exports = { add = "i32,i32->i32" }\n')
        source += f"        value = await sdk.{name}.add(value, 1)\n"
    source += "        await utils.answer(message, str(value))\n"
    main.write_text(source, encoding="utf-8")
    (root / "pypy.toml").write_text(config, encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests/mix.json").write_text(
        json.dumps([{"send": ".mix", "expect": str(40 + len(languages))}]) + "\n", encoding="utf-8")


def toolchains():
    print("Платформа", component_platform())
    for name in ("node", "clang", "clang++", "wasm-ld", "rustc", "asc", "cc", "c++"):
        print(name, shutil.which(name) or "нет в PATH")
    if shutil.which("rustc"):
        result = subprocess.run(["rustc", "--print", "target-libdir", "--target=wasm32-unknown-unknown"],
                                capture_output=True, text=True, timeout=15)
        available = (result.returncode == 0 and result.stdout.strip() and
                     any(Path(result.stdout.strip()).glob("libcore-*.rlib")))
        print("Rust wasm32-unknown-unknown", "готов" if available else "нет стандартной библиотеки")
    try:
        if wasm_worker(WASM_START, {"add": "i32,i32->i32"}, {
            "args": [40, 2], "types": ["i32", "i32"], "symbol": "add", "input": None, "buffer": False,
        }, 8, 5000) != "42":
            raise ValueError("Неверный результат")
    except (OSError, ValueError, RuntimeError) as exc:
        print("WASM недоступен", exc)
        return 1
    print("WASM OK · 40 + 2 = 42")
    return 0
