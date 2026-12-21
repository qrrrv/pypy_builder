"""Opt-in localization of literal HTTPS media in Telegram send calls."""
import ast
import hashlib
import http.client
import ipaddress
import socket
import ssl
import time
from pathlib import PurePosixPath
from urllib.parse import urlsplit

LIMIT = 8 * 1024 * 1024
SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm", ".ogg", ".mp3", ".wav"}
ALIAS = "_pypy_embedded_assets"


def _download(url, limit):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.port not in (None, 443) or parts.query or parts.fragment
            or "\\" in url or not url.isascii() or any(ord(c) <= 32 for c in url)):
        raise ValueError("Нужна прямая HTTPS-ссылка без авторизации, параметров и фрагмента")
    host = parts.hostname
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for result in addresses:
        ip = ipaddress.ip_address(result[4][0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("Адрес медиа должен быть публичным")
    if not addresses:
        raise ValueError("Адрес недоступен")
    # Use the checked IP for the socket and the original hostname for TLS.
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, timeout=8, context=ctx)
    try:
        with socket.create_connection((addresses[0][4][0], 443), timeout=8) as tcp:
            conn.sock = ctx.wrap_socket(tcp, server_hostname=host)
            conn.request("GET", parts.path, headers={"Accept-Encoding": "identity"})
            with conn.getresponse() as resp:
                if resp.status != 200:
                    raise ValueError(f"Медиа недоступно (HTTP {resp.status}). Укажите прямой URL")
                if resp.length is not None and resp.length > limit:
                    raise ValueError("Превышен лимит размера медиа")
                data = bytearray()
                deadline = time.monotonic() + 15
                while chunk := resp.read1(min(65536, limit + 1 - len(data))):
                    data.extend(chunk)
                    if len(data) > limit or time.monotonic() > deadline:
                        raise ValueError("Превышен лимит размера или времени загрузки")
                if resp.length:
                    raise ValueError("Файл загружен не полностью")
                return bytes(data)
    finally:
        conn.close()


def _valid(data, ext):
    if len(data) < 12:
        return False
    if ext in {".webp", ".wav"}:
        return data[:4] == b"RIFF" and data[8:12] == (b"WEBP" if ext == ".webp" else b"WAVE")
    if ext == ".mp4":
        return data[4:8] == b"ftyp"
    magic = {".png": (b"\x89PNG\r\n\x1a\n",), ".jpg": (b"\xff\xd8\xff",),
             ".jpeg": (b"\xff\xd8\xff",), ".gif": (b"GIF87a", b"GIF89a"),
             ".webm": (b"\x1aE\xdf\xa3",), ".ogg": (b"OggS",),
             ".mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")}
    return data.startswith(magic[ext])


def _targets(tree):
    constants = {}
    stores = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            stores[node.id] = stores.get(node.id, 0) + 1
        if isinstance(node, ast.arg):
            stores[node.arg] = 2
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name) and target.id.isupper() and stores.get(target.id) == 1:
            constants[target.id] = node.value
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        method = call.func.attr
        if method not in {"send_file", "send_message", "respond", "reply", "edit"}:
            continue
        args = [kw.value for kw in call.keywords if kw.arg == "file"]
        if method == "send_file" and len(call.args) >= 2:
            args.append(call.args[1])
        for arg in args:
            value = constants.get(arg.id) if isinstance(arg, ast.Name) else arg
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                if value.value.startswith("https://"):
                    yield arg, value.value


def embed(files, cache):
    budget = 32 * 1024 * 1024
    for name, source in list(files.items()):
        if not name.endswith(".py") or name.startswith("libs/") or name == "__init__.py":
            continue
        tree = ast.parse(source, name)
        edits = []
        for arg, url in _targets(tree):
            ext = PurePosixPath(urlsplit(url).path).suffix.lower()
            if ext not in SUFFIXES:
                continue
            if url not in cache:
                if len(cache) >= 20 or budget <= 0:
                    raise ValueError("Лимит встраивания — 20 ссылок и 32 МиБ")
                data = _download(url, min(LIMIT, budget))
                if not _valid(data, ext):
                    raise ValueError(f"{name}:{arg.lineno}: заголовок файла не соответствует {ext}")
                budget -= len(data)
                cache[url] = data
            data = cache[url]
            dest = "embedded/" + hashlib.sha256(data).hexdigest()[:24] + ext
            if files.setdefault("assets/" + dest, data) != data:
                raise ValueError(f"Конфликт имён {dest}")
            edits.append((arg, f"str({ALIAS} / {dest!r})".encode()))
        if edits:
            if ALIAS.encode() in source:
                raise ValueError(f"{name}: имя {ALIAS} зарезервировано")
            source = source.decode("utf-8-sig").encode()
            offsets = [0]
            for line in source.splitlines(keepends=True):
                offsets.append(offsets[-1] + len(line))
            insert_at = 0
            for i, node in enumerate(tree.body):
                if ((i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
                        or (isinstance(node, ast.ImportFrom) and node.module == "__future__")):
                    insert_at = node.end_lineno
                else:
                    break
            for arg, replacement in sorted(edits, key=lambda x: (x[0].lineno, x[0].col_offset), reverse=True):
                start = offsets[arg.lineno-1] + arg.col_offset
                end = offsets[arg.end_lineno-1] + arg.end_col_offset
                source = source[:start] + replacement + source[end:]
            pos = offsets[insert_at]
            dots = "." * len(PurePosixPath(name).parts)
            header = f"from {dots} import ASSETS_DIR as {ALIAS}\n".encode()
            files[name] = source[:pos] + header + source[pos:]
