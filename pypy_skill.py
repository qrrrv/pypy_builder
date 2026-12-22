"""Export just the curated PypyBuilder skill, never the developer's project tree."""
import argparse
import io
import json
from pathlib import Path, PurePosixPath
import re
import stat
import zipfile


NAME = "pypy-builder"
GUIDES = ("project", "telegram", "assets", "state", "services", "components",
          "webapp", "testing", "release", "examples")
ENGINE = ("pypy_build.py", "pypy_sdk.py", "pypy_preview.py", "pypy_assets.py",
          "pypy_deps.py", "pypy_embed.py", "pypy_components.py", "pypy_engine.py",
          "pypy_runtime.py", "pypy_updates.py", "pypy_skill.py", "PypyLoader.py", "LICENSE")
FORMATS = ("md", "zip", "skill")


def _read(root, name):
    rel = PurePosixPath(name)
    if rel.is_absolute() or ".." in rel.parts or "\\" in name or ":" in name or rel.as_posix() != name:
        raise ValueError(f"Недопустимый путь {name!r}")
    path = root / name
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError(f"Проверь файлы комплекта PypyBuilder. Нужен обычный файл {name}")
    return path.read_bytes()


def _sources(root):
    folder = root / "tools/skills" / NAME
    if root.name == "builder" and root.parent.name == "assets" and root.parent.parent.name == NAME:
        folder = root.parent.parent
    paths = ["SKILL.md", "agents/openai.yaml", "scripts/module.py", "scripts/catalog.json"]
    paths += [f"references/{key}.md" for key in GUIDES]
    data = {rel: _read(folder, rel) for rel in paths}
    catalog = json.loads(data["scripts/catalog.json"])
    for key, entry in catalog.items():
        if not re.fullmatch("[a-z][a-z0-9-]*", key):
            raise ValueError("Неверное имя примера")
        for file in entry["files"]:
            path = f"assets/examples/{key}/{file}"
            if path in data or (file != ".pypyignore" and PurePosixPath(file).suffix not in
                                {".py", ".json", ".png", ".csv", ".txt", ".toml", ".c", ".cpp", ".html"}):
                raise ValueError(f"Неверная запись шаблона {path}")
            data[path] = _read(folder, path)
    return data


def _markdown(data, version):
    def anchor(name):
        return "pypy-" + re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")

    def rewrite(match):
        name = match[2].removeprefix("../")
        if name in data:
            return f"[{match[1]}](#{anchor(name)})"
        return match[0]

    def linked(name):
        return re.sub(r"\[([^\]\n]+)\]\(([^)\n]+)\)", rewrite, data[name].decode("utf-8").strip())

    lines = [f"# PypyBuilder {version} · материал для ИИ",
             "В этом файле собраны инструкция, справочник, проекты со сценариями и исходники помощника. "
             "Следуй запросу автора и читай разделы по задаче. Исходники примеров предназначены для адаптации. "
             "Бинарный ресурс обложки и исполняемые файлы билдера доступны в "
             f"[полном ZIP](https://github.com/qrrrv/pypy_builder/releases/download/v{version}/pypy-builder.zip). "
             "Если среда не выполняет код, отдай файлы проекта текстом и явно укажи непроверенные шаги.",
             linked("SKILL.md").split("---\n", 2)[-1].lstrip()]
    for key in GUIDES:
        path = f"references/{key}.md"
        lines.extend([f'<a id="{anchor(path)}"></a>', linked(path)])
    lines.extend(["# Приложение · файлы проектов",
                  "Каждая папка внутри `assets/examples/` — отдельный проект. "
                  "Для галереи сохрани свою картинку под именем `assets/cover.png` в проекте или возьми оригинал по ссылке."])
    languages = {".py": "python", ".json": "json", ".toml": "toml", ".c": "c", ".cpp": "cpp", ".html": "html"}
    for path in [p for p in data if p.startswith("assets/examples/")] + ["scripts/catalog.json", "scripts/module.py"]:
        if path == "scripts/catalog.json":
            lines.append("# Приложение · помощник для локальной проверки")
        lines.extend([f'<a id="{anchor(path)}"></a>', f"## `{path}`"])
        if path.endswith(".png"):
            url = f"https://raw.githubusercontent.com/qrrrv/pypy_builder/v{version}/tools/skills/{NAME}/{path}"
            lines.append(f"[Скачать обложку PNG]({url})")
        else:
            body = data[path].decode("utf-8").rstrip()
            lang = languages.get(PurePosixPath(path).suffix, "text")
            lines.append(f"````{lang}\n{body}\n````")
    return ("\n\n".join(lines) + "\n").encode()


def export(fmt, version, root=None):
    if fmt not in FORMATS:
        raise ValueError("Нужен формат md, skill или zip")
    root = Path(root or Path(__file__).parent).resolve()
    data = _sources(root)
    if fmt == "md":
        return _markdown(data, version)
    if fmt == "zip":
        for name in ENGINE:
            data["assets/builder/" + name] = _read(root, name)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, body in sorted(data.items()):
            entry = zipfile.ZipInfo(NAME + "/" + name, (2026, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(entry, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return stream.getvalue()


def cli(argv, version):
    parser = argparse.ArgumentParser(prog="pypy_build.py skill", description="Сохранить навык для ИИ")
    parser.add_argument("--format", choices=FORMATS, help="md для чата, zip с билдером, skill для агента")
    parser.add_argument("-o", "--out", type=Path, help="Новый файл. По умолчанию pypy-builder.md")
    args = parser.parse_args(argv)
    dest = args.out.expanduser() if args.out else Path(NAME + "." + (args.format or "md"))
    fmt = args.format or dest.suffix.lower().lstrip(".")
    if fmt not in FORMATS or dest.suffix.lower() != "." + fmt:
        raise ValueError("Расширение файла должно соответствовать формату md, zip или skill")
    if dest.exists() or dest.is_symlink():
        raise ValueError("Файл уже существует. Выбери новый путь через -o")
    data = export(fmt, version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as target:
        target.write(data)
    print(f"Готово · {dest.absolute()} · {len(data)} Б")
    return 0
