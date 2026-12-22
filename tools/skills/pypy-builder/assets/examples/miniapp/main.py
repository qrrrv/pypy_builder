# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk


@loader.tds
class UnitBox(loader.Module):
    """Перевод минут в секунды с общим обработчиком для чата и Mini App."""
    strings = {"name": "UnitBox"}

    async def client_ready(self, client, db):
        bridge = getattr(self, "pypy_webapp", None)
        if bridge:
            bridge.register("convert", self.convert)

    @staticmethod
    def convert(payload):
        raw = payload.get("minutes") if isinstance(payload, dict) else None
        if not isinstance(raw, str) or not 1 <= len(raw) <= 5 or not raw.isascii() or not raw.isdigit():
            return {"error": "Укажи целое число от 0 до 99999"}
        return {"seconds": int(raw) * 60}

    @loader.command(ru_doc="<минуты> | Перевести минуты в секунды")
    async def unitbox(self, message):
        """Convert minutes to seconds."""
        result = self.convert({"minutes": (utils.get_args_raw(message) or "").strip()})
        if "error" in result:
            return await sdk.error(message, result["error"])
        await sdk.success(message, f"Секунд {result['seconds']}")
