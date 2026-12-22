# PypySDK и локальная разработка в PypyBuilder 0.10.2

[Выбор ресурсов по имени](FEATURES.md#v2) · [Ключи API](FEATURES.md#v5) · [SQLite и рейтинги](FEATURES.md#v8) · [Внешние наборы](FEATURES.md#v9)

[Навык pypy-builder для нейросети](tools/skills/pypy-builder/SKILL.md) · [Примеры с тестами](tools/skills/pypy-builder/references/examples.md) · [Экспорт и подключение](ИНСТРУКЦИЯ.md#ai-skill)

## Вызов компонента из Python

```bash
python3 pypy_build.py init Mix --with-component c --with-component wasm -d mix
python3 pypy_build.py test mix --scenario mix/tests/mix.json
```

В `mix/main.py` команда `.mix` передаёт результат одной функции другой. Сигнатуры находятся в `mix/pypy.toml`. Для компонентов нужен PypyLoader 1.8.0. Для WASM также нужен Node.js.

```python
from . import sdk

# Внутри async-обработчика
value = await sdk.components.step1.add(40, 1)
value = await sdk.components.step2.add(value, 1)
```

Короткая запись `sdk.step1` работает, когда имя свободно в SDK. Для любых имён используй `sdk.components.step1`. Псевдоним `sdk.native` обращается к тому же набору и соблюдает правила выбора платформы. Подробнее о [самостоятельных модулях, разрешениях, типах данных и библиотеках](COMPONENTS.md).

## Первые пять минут

Перейди в папку `pypy_builder`. Если ты работаешь в Termux с установленной копией, используй `cd ~/pypy_builder`. Храни все файлы `pypy_*.py` рядом. Получателю модуля достаточно собранного архива и совместимого загрузчика.

Запусти пример без Telegram. Он нажмёт кнопку, откроет справку и проверит, что счётчик запомнил значение.

```bash
python3 pypy_build.py doctor example_sdk --strict
python3 pypy_build.py test example_sdk --scenario example_sdk/tests/demo.json
```

Создай свой проект. Укажи свой ник вместо `@your_name`. Билдер создаст папку `mybox` и тест в `mybox/tests/demo.json`.

```bash
python3 pypy_build.py init MyBox --sdk --developer @your_name
python3 pypy_build.py dev mybox
```

Измени `mybox/extra.py` и сохрани файл. После каждого сохранения `dev` повторит сценарий на свежей сборке. Ошибка в файле оставит наблюдение включённым. Выход по Ctrl+C. Для другого проекта укажи команду или путь к сценарию явно.

```bash
python3 pypy_build.py dev example ".pypydemo Мир" ".pypyextra"
python3 pypy_build.py test mybox ".myboxcount" ":tap +1"
python3 pypy_build.py mybox -o dist/MyBox.pypy
```

Для установки открой в Telegram файл `PypyLoader.py` из комплекта билдера и ответь на документ командой `.lm`. Затем установи `dist/MyBox.pypy` таким же способом. Для работы кнопок в Telegram должен быть настроен inline-бот Heroku. В готовом `dist/Pulse.pypy` команды называются `.pulse`, `.pulseping` и `.pulsecount`.

## Запись сценария в терминале

Запусти `python3 pypy_build.py test example_sdk` без списка команд. Введи по одной строке.

```text
.pulsecount
:tap +1
:tap Справка
:tap Далее ›
.pulsecount
:save example_sdk/tests/my_run.json
:quit
```

Команда `:tap` принимает подпись или номер кнопки, начиная с 1. Если совпадают номер и подпись, приоритет у подписи. Для имитации реплая введи `:reply Текст` перед командой. Одна `:reply` сбросит текст. Файл `:save` содержит историю, включая введённый текст и полученные ответы. Существующий файл не перезаписывается. Используй тестовые данные.

Повторить запись один раз или при каждом сохранении можно так.

```bash
python3 pypy_build.py test example_sdk --scenario example_sdk/tests/my_run.json
python3 pypy_build.py dev example_sdk --scenario example_sdk/tests/my_run.json
```

Сценарий можно написать вручную. Поле `expect` ищет подстроку в ответах текущего шага, `file` проверяет имя вложения, `buttons` сравнивает все подписи по порядку. Ошибка даёт код выхода 1. Пример для `example` с картинкой и командой из миксина.

```json
[
  {"send": ".pypydemo Луна", "expect": "Привет, Луна!", "file": "demo.png"},
  {"send": ".pypyextra", "expect": "extra.py"}
]
```

**Границы проверки.** `test` и `dev` исполняют Python-код с правами текущего пользователя. Запускай только свои или проверенные проекты. Каждый прогон получает отдельный процесс, временную папку данных и имитацию основных методов сообщения, `utils.answer`, `client_ready`, `on_unload`, кнопок с Python-обработчиками и простого клиента. Сторонние вызовы из кода могут обращаться к диску и сети. Реальные Telegram API, авторизация, внешний вид клиента, полноценный Heroku, фоновые события и все виды разметки здесь не воспроизводятся. Показывается исходная HTML-разметка. У сценария по умолчанию 30 секунд на весь прогон, меняется флагом `--timeout 60`. У интерактивного режима лимита нет.

## Добавление SDK в существующий модуль

В `main.py` или `extra.py` в корне проекта добавь `from . import sdk`. Во вложенном файле на один уровень ниже используй `from .. import sdk`. Билдер автоматически кладёт `sdk.py` в нативный архив и wrapper, включая сборку нативного архива с `--protect`. Если в проекте уже есть собственный `sdk.py` или `sdk/__init__.py`, он имеет приоритет. Исходная папка при сборке не меняется. Прямой импорт из `__init__.py` слишком ранний, так как пути к данным появляются после инициализации пакета.

Минимальный рабочий `main.py` с постоянным счётчиком.

```python
# meta developer: @your_name
__version__ = (1, 0, 0)

from .. import loader
from . import sdk

@loader.tds
class Coffee(loader.Module):
    """Сколько чашек кофе выпито"""
    strings = {"name": "Coffee"}

    @loader.command(ru_doc="| Записать чашку кофе")
    @sdk.safe
    async def coffee(self, message):
        """Count a cup of coffee"""
        cups = sdk.storage.increment("cups")
        await sdk.success(message, f"Чашек выпито — {cups}")
```

| Вызов | Результат |
|---|---|
| `await sdk.success(message, text)`, `await sdk.error(message, text)` | Экранированный текст с отметкой результата |
| `await sdk.progress(message, 75, "Сборка")` | Полоса прогресса, диапазон 0–100 |
| `sdk.asset("img/logo.png")` | Путь `Path` к существующему файлу внутри `assets/` |
| `await sdk.send_asset(message, "a.png", "Фото")` | Ответ с файлом |
| `sdk.card(title, *lines)` | HTML-карточка для `utils.answer` |
| `sdk.button(text, callback, *args)`, `sdk.link(text, url)` | Кнопка обработчика или HTTP(S)-ссылка |
| `await sdk.menu(message, title, body, rows, rich=True)` | Меню с рядами кнопок. По умолчанию `rich=False` |
| `await sdk.pages(message, title, items, per_page=5)` | Страницы с кнопками навигации |
| `sdk.storage.get(key, default)`, `set(key, value)`, `increment(key, amount)`, `delete(key)` | Небольшие JSON-данные модуля |
| `sdk.cache.set(key, value, ttl=60)`, `get(key, default)`, `clear()` | Кэш в памяти, срок в секундах, до 256 записей |
| `sdk.t({"en": {"hi": "Hi {name}"}}, "hi", lang="ru", name="Dev")` | Подстановка переменных с запасным языком `en` |
| `sdk.scheduler.every(60, self.refresh)` | Задача вызывает асинхронный обработчик после каждого интервала |
| `@sdk.safe` под `@loader.command(...)` | Исключение попадает в лог, пользователь видит короткий ответ. Локальный тест сообщает об ошибке |

Для своего меню передай вложенный список кнопок. Обработчик получает объект нажатия и дополнительные аргументы.

```python
async def show(self, message, delta=0):
    value = sdk.storage.increment("votes", delta)
    rows = [[sdk.button("−1", self.show, -1), sdk.button("+1", self.show, 1)]]
    await sdk.menu(message, "Голосование", f"Голосов {value}", rows)
```

Вызови `await self.show(message)` из своей команды. Встроенный пример `example_sdk/extra.py` показывает переход к справке. При использовании планировщика освобождай задачи в методе модуля.

```python
async def on_unload(self):
    await sdk.scheduler.close()
```

`storage` хранит данные в `DATA_DIR/pypy_sdk.json`, заменяя файл целиком. Подходит для небольших значений в одном процессе. Данные разделяются по имени класса, не по чату. Для разных чатов добавляй `message.chat_id` в ключ. При каждом новом локальном прогоне данные сбрасываются. В Heroku они переживают обновления, а `.pypyrm Имя --purge` удаляет их.

## Диагностика

`doctor` выполняет пробную сборку во временной папке без импорта модуля. Проверяет синтаксис упакованных файлов, простые относительные импорты верхнего уровня, лимиты архива, повторяющиеся имена команд и буквальные пути в `sdk.asset` и `sdk.send_asset`. Динамические импорты и зависимости в окружении проверь отдельно. При `--strict` предупреждения дают код выхода 1.

В Telegram пути относятся к машине, где запущен Heroku. Поддерживаются пути в кавычках.

```text
.pypydoctor "~/Мои модули/MyBox"
.pypybuild "~/Мои модули/MyBox" --install
```

PypyLoader 1.8.2 проверяет версию локального билдера для обеих команд. Если задан `PYPY_BUILDER_PATH`, используется именно этот путь. Иначе выбирается наиболее новая копия рядом с загрузчиком, в рабочей папке или `~/pypy_builder`. Для этих команд нужна версия от 0.9.0.
