#!/usr/bin/env python3
"""Copy a reviewed starter or check a Heroku project with the actual PypyBuilder CLI."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import zipfile

SKILL = Path(__file__).resolve().parents[1]


def catalog():
    return json.loads((SKILL / "scripts/catalog.json").read_text(encoding="utf-8"))


def builder(explicit):
    chosen = explicit or os.environ.get("PYPY_BUILDER_PATH")
    if chosen:
        path = Path(chosen).expanduser().resolve()
        candidates = [path / "pypy_build.py" if path.is_dir() else path]
    else:
        candidates = [SKILL / "assets/builder/pypy_build.py"]
        if SKILL.parent.name == "skills" and SKILL.parent.parent.name == "tools":
            candidates.append(SKILL.parents[2] / "pypy_build.py")
        candidates.append(Path.home() / "pypy_builder/pypy_build.py")
    for candidate in candidates:
        if candidate.name == "pypy_build.py" and candidate.is_file():
            return candidate.resolve()
    raise ValueError("Укажи доверенный файл pypy_build.py через --builder или используй полный ZIP навыка")


def create(args, templates):
    if not re.fullmatch(r"@?[A-Za-z0-9_]{1,64}", args.developer):
        raise ValueError("Для --developer укажи ник с @ или без него")
    source = SKILL / "assets/examples" / args.template
    dest = args.project.expanduser().absolute()
    if dest.exists() or dest.is_symlink():
        raise ValueError(f"Выбери новую папку. Уже существует {dest}")
    if dest.resolve().is_relative_to(SKILL):
        raise ValueError("Для исходников выбери папку вне навыка")
    files = {}
    for rel in templates[args.template]["files"]:
        src = source / rel
        if not src.resolve().is_relative_to(source) or src.is_symlink() or ".." in Path(rel).parts or Path(rel).is_absolute():
            raise ValueError("Некорректный путь шаблона")
        body = src.read_bytes()
        if rel == "main.py":
            body = body.replace(b"# meta developer: local", b"# meta developer: " + args.developer.encode(), 1)
        if rel == "pypy.toml":
            body = body.replace(b'developer = "local"', f'developer = "{args.developer}"'.encode(), 1)
        files[rel] = body
    dest.mkdir(parents=True)
    for name, body in files.items():
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as target:
            target.write(body)
    print("Создан", dest, "·", templates[args.template]["description"])
    print("Измени имя класса, команды, тесты и метаданные под задачу.")


def report(path, tested):
    raw = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("_pypy_manifest.json"))
        names = archive.namelist()
        if len(set(names)) != len(names) or archive.testzip():
            raise ValueError("Повтор имён или повреждение ZIP")
        unexpected = []
        for name in names:
            rel = PurePosixPath(name)
            if (not rel.parts or rel.is_absolute() or ".." in rel.parts or "\\" in name
                    or rel.parts[0] in {"tests", ".git", "__pycache__", "node_modules"}
                    or rel.suffix.lower() in {".session", ".pypykey", ".fp", ".pem", ".key"}
                    or rel.name.lower() in {"credentials.json", "secrets.json", ".env"}
                    or name.endswith((".fp.json", ".session-journal"))):
                unexpected.append(name)
        if unexpected:
            raise ValueError(f"Проверь .pypyignore и состав сборки {unexpected!r}")
        permissions = json.loads(archive.read("permissions.json")) if "permissions.json" in names else []
        index = json.loads(archive.read("_pypy_components.json")) if "_pypy_components.json" in names else {}
        return {"class": manifest.get("class"), "version": manifest.get("version_repr"),
                "builder": manifest.get("builder", {}).get("version"), "scenario": tested,
                "mode": index.get("mode", "python"), "permissions": permissions,
                "guest_permissions": index.get("permissions", []), "files": sorted(names),
                "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def check(args):
    tool = builder(args.builder)
    project = args.project.expanduser().resolve(strict=True)
    scenario = (args.scenario or project / "tests/demo.json").expanduser().resolve()
    if args.scenario and not args.run:
        raise ValueError("Для запуска сценария добавь --run")
    if args.run and not scenario.is_file():
        raise ValueError("Нет сценария. Создай tests/demo.json или передай --scenario")
    if args.out:
        dest = args.out.expanduser().absolute()
        if (dest.suffix != ".pypy" or dest.is_symlink() or dest.exists()
                or dest.resolve().is_relative_to(project) or dest.resolve().is_relative_to(SKILL)):
            raise ValueError("Для --out нужен новый файл .pypy вне исходников и папки навыка")
    flags = []
    if args.bundle_deps:
        flags.append("--bundle-deps")
    if args.embed_assets:
        flags.append("--embed-assets")
    if args.entry:
        flags.extend(["--entry", args.entry])
    if args.class_name:
        flags.extend(["--class-name", args.class_name])
    with tempfile.TemporaryDirectory(prefix="pypy_skill_") as folder:
        # A development build should not inherit the author's signing key, branding or output path.
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYPY_")}
        env["PYPY_CONFIG"] = str(Path(folder) / "config.json")
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        def run(*cmd):
            subprocess.run([sys.executable, "-B", str(tool), *map(str, cmd)], check=True,
                           cwd=folder, env=env, stdin=subprocess.DEVNULL, timeout=300)

        run("--version")
        run("doctor", project, "--strict", *flags)
        if args.run:
            run("test", project, "--scenario", scenario, "--timeout", args.timeout, *flags)
        else:
            print("Сценарии не запускались. --run выполняет код проекта с правами текущего пользователя.", flush=True)
        output = Path(folder) / "module.pypy"
        run("build", project, "-o", output, *flags)
        run("inspect", output)
        info = report(output, "passed" if args.run else "not_run")
        if args.out:
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = output.read_bytes()
            with dest.open("xb") as target:
                target.write(data)
            info["output"] = str(dest)
        print(json.dumps(info, ensure_ascii=False, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    templates = catalog()
    sub.add_parser("list", help="Шаблоны")
    new = sub.add_parser("new", help="Скопировать пример в новую папку")
    new.add_argument("template", choices=templates)
    new.add_argument("project", type=Path)
    new.add_argument("--developer", default="local")
    validate = sub.add_parser("check", help="doctor, необязательный test, build и inspect")
    validate.add_argument("project", type=Path)
    validate.add_argument("--builder", help="Доверенная папка билдера или pypy_build.py")
    validate.add_argument("--run", action="store_true", help="Запустить код проверенного проекта")
    validate.add_argument("--scenario", type=Path)
    validate.add_argument("--timeout", type=int, default=30)
    validate.add_argument("--bundle-deps", action="store_true")
    validate.add_argument("--embed-assets", action="store_true", help="Разрешить загрузку медиа по HTTPS")
    validate.add_argument("--class-name")
    validate.add_argument("--entry")
    validate.add_argument("-o", "--out", type=Path, help="Сохранить проверенный архив")
    args = parser.parse_args()
    if args.action == "list":
        for name, item in templates.items():
            print(name.ljust(13), item["description"])
    elif args.action == "new":
        create(args, templates)
    else:
        check(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print("Ошибка проверки —", error, file=sys.stderr)
        sys.exit(1)
