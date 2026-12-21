"""Shared file selection for PypySDK and the offline project checker."""
from pathlib import PurePosixPath

TYPES = {
    "image": (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".avif", ".bmp"),
    "font": (".ttf", ".otf", ".woff", ".woff2"),
    "audio": (".mp3", ".ogg", ".opus", ".wav", ".m4a", ".aac", ".flac"),
    "animation": (".gif", ".tgs", ".webm", ".mp4", ".json", ".lottie"),
    "video": (".mp4", ".webm", ".mov", ".mkv"),
    "json": (".json",),
    "csv": (".csv",),
    "sqlite": (".db", ".sqlite", ".sqlite3"),
    "text": (".txt", ".html", ".css", ".js", ".md", ".xml", ".svg"),
}


def relative(name):
    rel = PurePosixPath(name)
    if not rel.name or rel.is_absolute() or ".." in rel.parts or "\\" in str(rel):
        raise ValueError("Нужен относительный путь внутри assets/")
    return rel


def select(name, kind, candidates):
    """Match an exact name first, then a stem in the same folder."""
    rel = relative(name)
    allowed = TYPES[kind] if kind else None
    matches = []
    for path in candidates:
        if path.parent != rel.parent or (allowed and path.suffix.lower() not in allowed):
            continue
        if path == rel:
            return path
        if path.stem == rel.name:
            matches.append(path)
    if not matches:
        raise FileNotFoundError(f"Нет assets/{rel} ({kind or 'файл'})")
    if len(matches) > 1:
        raise ValueError("Укажи расширение: " + ", ".join(sorted(map(str, matches))))
    return matches[0]
