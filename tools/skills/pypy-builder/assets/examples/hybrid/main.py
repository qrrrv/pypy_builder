# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk


@loader.tds
class TextMeter(loader.Module):
    """Python принимает сообщение, C обрабатывает один буфер UTF-8."""
    strings = {"name": "TextMeter"}

    @loader.command(ru_doc="<текст> | Посчитать цифры от 0 до 9")
    async def digits(self, message):
        """Count ASCII digits."""
        raw = (utils.get_args_raw(message) or "").encode("utf-8")
        if not raw or len(raw) > 16384:
            return await sdk.error(message, "Нужен текст до 16384 байт")
        count = await sdk.components.meter.count_digits(raw)
        await sdk.success(message, f"Цифр {count}")
