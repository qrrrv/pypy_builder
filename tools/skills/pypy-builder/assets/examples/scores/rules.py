import re


def player(raw):
    name = (raw or "").strip().casefold()
    return name if re.fullmatch(r"\w{1,24}", name) else None
