# meta developer: @JavaScript_XD
# meta version: 1.0.0

__version__ = (1, 0, 0)

from pathlib import Path

from .. import loader, utils

from .extra import ExtraMixin

# Постоянная папка данных модуля (переживает обновления .pypy):
#   from . import DATA_DIR  (или self.pypy_data_dir внутри методов)
# Встроенные pure-Python библиотеки можно класть в папку libs/ рядом с main.py.
ASSETS = Path(__file__).parent / "assets"


@loader.tds
class Pulse(ExtraMixin, loader.Module):
    """Многофайловый модуль Pulse"""

    strings = {
        "name": "Pulse",
        "hello": "👋 Привет, {name}! Модуль Pulse работает.",
        "pong": "🏓 Pong из extra.py!",
    }
    strings_ru = {
        "name": "Pulse",
        "hello": "👋 Привет, {name}! Модуль Pulse работает.",
        "pong": "🏓 Pong из extra.py!",
    }

    @loader.command(ru_doc="[имя] | Базовая команда модуля")
    async def pulse(self, message):
        """[name] | Basic module command"""
        name = utils.get_args_raw(message).strip() or "мир"
        await utils.answer(
            message,
            self.strings["hello"].format(name=utils.escape_html(name)),
        )
