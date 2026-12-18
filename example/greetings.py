from .. import utils


def build_greeting(template: str, name: str) -> str:
    """Собирает приветствие; имя экранируется для HTML-разметки Telegram."""
    return template.format(name=utils.escape_html(name))
