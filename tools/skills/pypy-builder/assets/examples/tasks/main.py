# meta developer: local
__version__ = (1, 0, 0)

from .. import loader, utils
from . import sdk


@loader.tds
class TinyPlan(loader.Module):
    """Одна задача на чат. Повторное нажатие не меняет новую задачу."""
    strings = {"name": "TinyPlan"}

    @loader.command(ru_doc="[задача] | Записать задачу или открыть текущую")
    async def tinyplan(self, message):
        """Create or display a task."""
        key = f"task:{message.chat_id}"
        text = (utils.get_args_raw(message) or "").strip()
        if len(text) > 200:
            return await sdk.error(message, "До 200 символов")
        if text:
            sdk.storage.set(key, {"text": text, "rev": sdk.storage.increment("revision")})
        task = sdk.storage.get(key)
        if not task:
            return await sdk.success(message, "Задач нет")
        btn = sdk.button("Готово", self.finish, key, task["rev"], message.sender_id)
        await sdk.menu(message, "План", task["text"], [[btn]])

    async def finish(self, call, key, revision, owner):
        actor = getattr(getattr(call, "from_user", None), "id", None) or getattr(call, "sender_id", None)
        if actor is None or actor != owner:
            return await call.answer("Только автор команды")
        task = sdk.storage.get(key)
        if not task or task["rev"] != revision:
            return await call.answer("План уже изменён")
        sdk.storage.delete(key)
        await sdk.success(call, "Выполнено")
