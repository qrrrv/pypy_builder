# meta developer: @JavaScript_XD
# meta version: 1.0.0
# meta brand_badge: ⚡ XD
# meta brand_channel: https://t.me/plugin_XD
# meta brand_tagline: Авторские .pypy-модули от @JavaScript_XD

__version__ = (1, 0, 0)

from pathlib import Path

from .. import loader, utils

from .extra import ExtraMixin
from .greetings import build_greeting

ASSETS = Path(__file__).parent / "assets"


@loader.tds
class PypyDemo(ExtraMixin, loader.Module):
    """Демо многофайлового модуля .pypy: helper, отдельная команда и картинка"""

    strings = {
        "name": "PypyDemo",
        "hello": "👋 Привет, {name}! Это модуль PypyDemo из многофайлового .pypy.",
        "extra": "✅ Вторая команда пришла из отдельного файла extra.py",
    }
    strings_ru = {
        "name": "PypyDemo",
        "hello": "👋 Привет, {name}! Это модуль PypyDemo из многофайлового .pypy.",
        "extra": "✅ Вторая команда пришла из отдельного файла extra.py",
    }

    @loader.command(ru_doc="[имя] | Демо: текст + картинка из ассетов")
    async def pypydemo(self, message):
        """[name] | Demo: text + bundled image"""
        name = utils.get_args_raw(message).strip() or "мир"
        text = build_greeting(self.strings["hello"], name)
        await message.respond(text, file=str(ASSETS / "demo.png"))
