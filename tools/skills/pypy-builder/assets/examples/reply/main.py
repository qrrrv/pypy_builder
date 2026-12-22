# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk


@loader.tds
class WordLens(loader.Module):
    """Считает слова в сообщении или ответе."""
    strings = {"name": "WordLens"}

    @loader.command(ru_doc="[текст] | Разобрать текст или ответ")
    @sdk.safe
    async def wordlens(self, message):
        """Count words in text or a reply."""
        raw = (utils.get_args_raw(message) or "").strip()
        if not raw and message.is_reply:
            reply = await message.get_reply_message()
            raw = (getattr(reply, "raw_text", "") or "").strip()
        if not raw:
            return await sdk.error(message, "Пришли текст или ответь на сообщение")
        if len(raw) > 4000:
            return await sdk.error(message, "До 4000 символов")
        await utils.answer(message, sdk.card("Текст", f"Слов {len(raw.split())}", raw[:80]))
