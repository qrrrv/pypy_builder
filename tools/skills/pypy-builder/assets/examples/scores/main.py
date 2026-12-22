# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk
from .rules import player


@loader.tds
class LeagueBoard(loader.Module):
    """Общая таблица побед по псевдонимам."""
    strings = {"name": "LeagueBoard"}

    async def client_ready(self, client, db):
        await sdk.db.migrate(1, {"players": {"wins": "INTEGER"}})

    @loader.command(ru_doc="<имя> | Добавить одну победу в общую таблицу")
    @sdk.safe
    async def leaguewin(self, message):
        """Record one win."""
        name = player(utils.get_args_raw(message))
        if not name:
            return await sdk.error(message, "Нужно имя из 1–24 букв, цифр или подчёркиваний")
        wins = await sdk.db.increment("players", name, "wins")
        await sdk.success(message, f"{name} · побед {wins}")

    @loader.command(ru_doc="| Показать общую таблицу")
    @sdk.safe
    async def leaguetop(self, message):
        """Show the top ten."""
        rows = await sdk.db.top("players", "wins", limit=10)
        lines = [f"{i}. {row['id']} — {row['wins']}" for i, row in enumerate(rows, 1)]
        await utils.answer(message, sdk.card("Лига", *(lines or ["Пока нет побед"])))
