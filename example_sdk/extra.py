from . import sdk
from .. import loader, utils


class ExtraMixin:
    """Дополнительные команды в отдельном файле."""

    @loader.command(ru_doc="| Проверка команды из отдельного файла")
    async def pulseping(self, message):
        """Check command from a separate file"""
        await utils.answer(message, self.strings["pong"])

    @loader.command(ru_doc="| Открыть счётчик с кнопками")
    @sdk.safe
    async def pulsecount(self, message):
        """Show the counter"""
        await self._counter(message)

    async def _counter(self, message, delta=0):
        value = sdk.storage.increment("count", delta) if delta else sdk.storage.get("count", 0)
        await sdk.menu(message, "Счётчик", f"Значение {value}", [
            [sdk.button("−1", self._counter, -1), sdk.button("+1", self._counter, 1)],
            [sdk.button("Справка", self._help_pages)],
        ])

    async def _help_pages(self, call):
        await sdk.pages(call, "Справка", [
            "Нажми +1 или −1 для изменения счётчика.",
            "Значение сохраняется в DATA_DIR.",
            "Команда .pulsecount снова откроет счётчик.",
        ], per_page=1)
