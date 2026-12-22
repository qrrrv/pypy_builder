# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk


@loader.tds
class PocketGuide(loader.Module):
    """Локальный справочник с обложкой."""
    strings = {"name": "PocketGuide"}

    @loader.command(ru_doc="| Отправить обложку из архива")
    async def pocketcover(self, message):
        """Send a bundled image."""
        await sdk.send_asset(message, "cover.png", "Карманный справочник")

    @loader.command(ru_doc="[слово] | Показать карточки")
    async def pocket(self, message):
        """Browse or search the cards."""
        query = (utils.get_args_raw(message) or "").strip().casefold()
        cards = sdk.json("cards")
        items = [f"{k} — {v}" for k, v in cards.items() if query in k.casefold()]
        if not items:
            return await sdk.error(message, "Карточка не найдена")
        if query and len(items) == 1:
            return await utils.answer(message, sdk.card("Карточка", items[0]))
        await sdk.pages(message, "Карточки", items, per_page=2)
