from .. import loader, utils


class ExtraMixin:
    """Команда лежит в отдельном файле и наследуется главным классом."""

    @loader.command(ru_doc="| Команда из отдельного файла")
    async def pypyextra(self, message):
        """Second command from a separate file"""
        await utils.answer(message, self.strings["extra"])
