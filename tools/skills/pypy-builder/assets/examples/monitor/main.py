# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk


@loader.tds
class LocalFeed(loader.Module):
    """Фоновое обновление локальной ленты CSV и отдельная проверка настройки."""
    strings = {"name": "LocalFeed"}

    def __init__(self):
        sdk.secrets.configure(self, feed_key="Ключ для подключения внешней ленты")

    async def client_ready(self, client, db):
        await self.refresh()
        sdk.scheduler.every(300, self.refresh)

    async def refresh(self):
        rows = sdk.csv("feed")
        sdk.cache.set("news", [x["title"] for x in rows if x.get("title")], ttl=600)

    async def on_unload(self):
        await sdk.scheduler.close()

    @loader.command(ru_doc="| Показать заголовки из локального CSV")
    async def localfeed(self, message):
        """Show the local feed."""
        if sdk.cache.get("news") is None:
            await self.refresh()
        await utils.answer(message, sdk.card("Лента", *sdk.cache.get("news", [])))

    @loader.command(ru_doc="| Проверить наличие ключа без отправки значения")
    async def feedconfig(self, message):
        """Check the optional setting."""
        if not sdk.secrets.status(module=self)["feed_key"]:
            return await sdk.error(message, "Ключ не задан. Открой настройки модуля в Избранном")
        await sdk.success(message, "Ключ задан")
