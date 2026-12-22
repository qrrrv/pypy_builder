# Mini App и PypyBridge

Для простых действий хватает меню Telegram. Для задачи с полноценным интерфейсом внутри модуля начни с `python3 "$B" init Dashboard --webapp --developer local -d dashboard`. Страница входа должна лежать в `webapp/index.html`. При наличии папки без этого файла сборка завершится ошибкой. Используй формат архива для PypyLoader.

## Два конца одного действия

```python
async def client_ready(self, client, db):
    bridge = getattr(self, "pypy_webapp", None)
    if bridge:
        bridge.register("double", self.double)

@staticmethod
def double(payload):
    value = payload.get("value") if isinstance(payload, dict) else None
    if type(value) is not int or not 0 <= value <= 1000:
        return {"error": "Нужно целое от 0 до 1000"}
    return {"result": value * 2}
```

```html
<output id="result" aria-live="polite"></output>
<script src="/pypy-bridge.js"></script>
<script>
async function calculate() {
  const view = document.getElementById("result")
  try {
    const data = await window.PypyBridge.call("double", {value: 21})
    view.textContent = data.error || String(data.result)
  } catch {
    view.textContent = "Нет связи с модулем"
  }
}
calculate()
</script>
```

Имя `double` должно совпасть на обеих сторонах. Обработчик принимает один объект, может быть асинхронным и возвращает результат, представимый как JSON. Для регистрации доступен также `bridge.handler("имя")` как декоратор. Покажи пустое состояние, ожидание и понятную ошибку. Для динамического текста используй `textContent`. Не размещай секреты в HTML, исходниках JS или возвращаемом объекте.

## Как проверить

- В отдельной Python-функции проверь валидный ввод, неверный тип, отрицательные значения, ноль и слишком большие числа. Логику из команды и веб-интерфейса вынеси в одну функцию, как в примере `miniapp`.
- Выполни `inspect`. Проверь присутствие `webapp/index.html` и отметку о Mini App. Локальный preview не создаёт полноценный `pypy_webapp` и не запускает клиент Telegram.
- На тестовом Heroku при наличии разрешения проверь `.pypyweb status` и локальный запуск `.pypyweb start`. Ссылку на приложение формирует `self.pypy_webapp.url()`. Локальный адрес компьютера может быть недоступен с телефона. Настройка `.pypyweb public` сама не разворачивает публичный сервер.
- Адрес приложения содержит чувствительный параметр доступа. Не публикуй его, не записывай в тесты и не пересылай внешним сайтам. Не доверяй переданным клиентом ролям. Не делай произвольные пути, команды ОС или общий вызов методов доступными через мост. Для смены публичной доступности или подключения внешней инфраструктуры требуется соответствующая задача.
