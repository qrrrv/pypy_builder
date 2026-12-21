# Компоненты PypyBuilder 0.10.0

В [Arena](example_components/) меню и кнопки написаны на C++, а сложение выполняет функция на C. Билдер создаёт Python-класс для Heroku, компилирует оба файла в WebAssembly (WASM) и кладёт всё в один `.pypy`. Своего Python-кода в этом проекте нет.

## Как попробовать Arena

1. В окружении Heroku проверь `node --version`. Для WASM рекомендуется Node.js 22. Для обычных Python-модулей он не нужен.
2. Установи [PypyLoader 1.8.0](PypyLoader.py) командой `.lm` в ответ на файл. Затем ответь `.lm` на [Arena.pypy](dist/Arena.pypy).
3. Проверь автора и разрешения в паспорте. Подтверди установку через `.pypypass install КОД` с кодом из сообщения.
4. Напиши `.arenasum 37 5`. Ответом будет `42`. Если настроен inline-бот, открой `.arena` и нажми «Победа». Кнопка увеличивает общий счётчик SQLite. «Бонус» показывает результат запроса к компоненту `score`.

Получателю достаточно готового модуля, загрузчика и среды выполнения. Компиляторы нужны автору на машине сборки.

## Выбор режима

| Что хочется сделать | С чего начать |
|---|---|
| Обычный Python-модуль с картинками, кнопками, API и базой | `init Box --sdk`, [PypySDK](SDK.md) |
| Telegram и сеть на Python, обработка данных на C | `init Mix --with-component c` |
| Python, Rust и C++ в одном архиве | `init Mix --with-component rust --with-component cpp` |
| Вся логика на одном языке без ручного `main.py` | `init Box --lang rust` или `c`, `cpp`, `assemblyscript` |
| Уже есть готовая функция в WebAssembly | `init Box --lang wasm` и замена `src/main.wasm` |

WASM здесь служит форматом для запуска скомпилированных функций. Вызов создаёт отдельный процесс. Для обработки большого массива передавай сразу одну порцию данных, замеряй время вместе с передачей и сравнивай на целевом устройстве. Серия мелких вызовов может оказаться медленнее Python.

## Проверка инструментов

Команды выполняются из каталога билдера. Для `pypy.toml` нужен Python 3.11+ или установленный `tomli`. В Termux можно использовать `python3 pypy_build.py` вместо `./pypy`, в том числе из папки Download.

```bash
python3 pypy_build.py toolchains
python3 pypy_build.py doctor example_components --strict
python3 pypy_build.py test example_components --scenario example_components/tests/demo.json
python3 pypy_build.py build example_components -o Arena.pypy
```

`toolchains` ищет утилиты в PATH, проверяет библиотеку Rust для WASM и запускает тест `40 + 2`. Он ничего не устанавливает. `doctor` вызывает компилятор и проверяет экспорты WASM без запуска команд проекта. Собирай и тестируй только проекты, которым доверяешь.

| Исходник | Инструменты сборки WASM |
|---|---|
| `.wasm` | Только Node.js для проверки файла |
| `.c` | `clang` и [wasm-ld](https://lld.llvm.org/WebAssembly.html) |
| `.cpp`, `.cc`, `.cxx` | `clang++` и `wasm-ld`. Для экспортов нужен `extern "C"` |
| `.rs` | `rustc` и библиотека для [wasm32-unknown-unknown](https://doc.rust-lang.org/rustc/platform-support/wasm32-unknown-unknown.html). На машине с rustup цель можно добавить командой `rustup target add wasm32-unknown-unknown` |
| `.ts` | [Компилятор AssemblyScript](https://www.assemblyscript.org/compiler.html) с командой `asc` в PATH. Это исходник AssemblyScript |

Для всех вариантов WASM нужен Node.js 20+ на этапе сборки и запуска. Если в Termux отсутствует нужный компилятор или библиотека Rust, можно собрать компонент на другой машине и указать готовый `.wasm`. Билдер вызывает компилятор напрямую. C и C++ собираются без стандартной библиотеки, C++ без исключений и RTTI. Для сложного проекта с Cargo, CMake или сторонними зависимостями подготовь бинарный файл отдельно с совместимыми экспортами.

## Новый модуль без ручного Python

```bash
python3 pypy_build.py init Counter --lang rust -d counter
python3 pypy_build.py test counter --scenario counter/tests/demo.json
python3 pypy_build.py build counter -o Counter.pypy
```

В шаблоне есть `.sum 19 23` и `.echo Привет!`. Минимальный шаблон `--lang wasm` включает только `.sum`. Для C можно написать `src/main.c` из одной функции.

```c
int add(int a, int b) { return (int)((unsigned)a + (unsigned)b); }
```

Ей соответствует такой `pypy.toml`. Список разрешений находится в начале файла, перед первой секцией. Версия в `[module]` принадлежит твоему модулю.

```toml
permissions = []

[module]
mode = "standalone"
name = "Counter"
version = "1.0.0"
developer = "@your_name"

[limits]
memory_mb = 32
timeout_ms = 5000

[components.math]
source = "src/main.c"
target = "wasm"
exports = { add = "i32,i32->i32" }

[commands]
sum = "math.add"
```

Имена начинаются с латинской буквы. Дальше допустимы буквы, цифры и подчёркивания. Команды пишутся в нижнем регистре без точки. Для каждого нового компонента добавь секцию `[components.имя]`. Допустимо до 32 компонентов и до 64 экспортов в каждом.

Храни медиа в `assets/`, внутренние исходники в `src/` и сценарии в `tests/`. Исключи сценарии и лишние файлы через `.pypyignore`, как в примере. Загрузчик сверяет сгенерированный класс и файлы SDK. Ручные изменения этих файлов требуют пересборки. В standalone используется обычная подпись `--sign-key`. Флаги обработки Python `--protect`, `--watermark`, `--bundle-deps` и `--embed-assets` доступны для гибридного проекта.

## Добавление компонентов к Python

```bash
python3 pypy_build.py init Mix --with-component c --with-component wasm -d mix
python3 pypy_build.py test mix --scenario mix/tests/mix.json
python3 pypy_build.py build mix -o Mix.pypy
```

В `.mix` первая функция получает `40` и `1`. Следующая прибавляет ещё единицу. Для существующего проекта оставь класс и обработчики в `main.py`. Добавь `pypy.toml` с `[module]` и `mode = "hybrid"`, затем секции компонентов, как выше. Если используется другой файл, укажи `entry = "bot.py"` в `[module]`. Команды и настройки определяй в Python. Для декларации прав есть [permissions.json](FEATURES.md#v6).

```python
from . import sdk

# Внутри async-обработчика
points = await sdk.components.math.add(19, 23)
```

### Повторное использование через .pypylib

Пусть рядом с проектом `mix` есть `bonus.c` с функцией `int twice(int x) { return 2*x; }`.

```bash
python3 pypy_build.py lib bonus.c --name Bonus --export 'twice=i32->i32' -o mix/libraries/Bonus.pypylib
```

В `mix/main.py` импортируй `from .libraries import Bonus` и вызови `await Bonus.twice(21)` из обработчика. В standalone библиотеку из `libraries/` можно указать прямо в `[commands]` строкой `bonus = "Bonus.twice"`. У каждой библиотеки должно быть своё имя. Для нескольких экспортов повтори `--export`.

## Как передаются данные

| Сигнатура | Что получает функция | Что возвращает |
|---|---|---|
| `i32,i32->i32` | Два целых | Целое число |
| `->text` | Без аргументов | Текст UTF-8 |
| `text->text` | Текст команды после имени | Текст UTF-8 |
| `bytes->bytes` | Байты, в standalone текст аргументов в UTF-8 | В Python объект bytes, в чате файл `result.bin` |
| `json->json` | Объект события или данные из Python | Данные или запрос к SDK |

Поддерживаются до 16 числовых аргументов типов `i32`, `i64`, `f32`, `f64` либо один буфер `text`, `bytes` или `json`. Результат всегда один. Буферные типы на границе скомпилированной функции используют длину в байтах типа `i32`. Экспортируй `pypy_buffer()` с адресом начала буфера и `pypy_capacity()` с его вместимостью. WASM также должен экспортировать `memory`. Вход и выход используют один буфер. Примеры есть в [panel.cpp](example_components/src/panel.cpp) и в шаблонах `init`. Шаблон AssemblyScript выделяет буфер через [memory.data](https://www.assemblyscript.org/stdlib/globals.html).

## Команды, кнопки и данные в standalone

Сигнатура `json->json` передаёт событие с полями `event`, `args`, `sender_id` и `chat_id`. Для команды `.play 7` это имя `play` и строка `"7"`. У таймера `event` равен `timer`. Идентификаторы могут отсутствовать и тогда равны `null`.

Функция может вернуть текст, число или JSON. Например, для кнопки требуется `permissions = ["buttons"]` и команда `play` в `[commands]`.

```json
{"text":"Ещё раунд?","buttons":[{"text":"Играть","command":"play","args":"7"}]}
```

Чтобы отправить картинку из `assets/`, добавь разрешение `assets` и верни `{"text":"Победа!","file":"win.png"}`. Ссылку на картинку указывать не нужно.

Для действий с данными верни `op`, массив `args` и при необходимости `then`. Функция из `then` получит один аргумент с результатом операции. Пример из Arena увеличивает счётчик и передаёт результат в `panel.show`.

```json
{"op":"db.increment","args":["players",1,"wins"],"then":"panel.show"}
```

| Разрешение | Что доступно |
|---|---|
| `buttons` | До 12 кнопок с именами объявленных команд |
| `assets` | Отправка файла, `asset.json` и `asset.text` по имени ресурса |
| `storage` | `storage.get/set/increment/delete` и `db.get/insert/increment/top/delete/migrate` с аргументами [SQLite SDK](FEATURES.md#v8) |
| `components` | `{"op":"call","args":["score.total",35,7],"then":"panel.show"}` и передача результата другому компоненту |
| `settings` | `setting` с именем настройки |
| `secrets` | `secret.ready` и отдельно разрешаемый `secret.get` |
| `background` | Таймеры с интервалом 1–86400 секунд |

В этом фрагменте `math.tick` должен быть объявлен в `exports` и принимать один JSON или вызываться без аргументов. Обработчик таймера может записать данные, текст в чат при этом не отправляется.

```toml
# В начале файла
permissions = ["settings", "secrets", "background"]

# После описания компонентов
[settings]
city = "Москва"

[secrets]
weather = "Ключ сервиса погоды"

[tasks.refresh]
seconds = 60
call = "math.tick"
```

Значения `[settings]` служат настройками по умолчанию. В `[secrets]` пиши только описание. Владелец вводит ключ в настройках Heroku. `secret.ready` возвращает признак наличия. Для `secret.get` обязательны объявленное имя, обработчик `then`, доверенная подпись и явное включение `PYPY_GUEST_SECRETS=1` в окружении Heroku. Это позволяет компоненту прочитать значение и потенциально вывести его в чат. Включай только для проверенного кода.

## Запуск, ограничения и публикация

- По умолчанию `target = "wasm"`. Код получает только аргументы и не имеет прямого доступа к Telegram, файлам, сети или WASI. Из [импортов WebAssembly](https://developer.mozilla.org/en-US/docs/WebAssembly/Reference/JavaScript_interface/Module/imports_static) допустима только функция `env.abort`. Данные между вызовами сохраняй в SDK.
- Лимит линейной памяти WASM составляет 2–128 МиБ, по умолчанию 32 МиБ. Память самого процесса Node.js учитывается отдельно. На вызов отводится 100–10000 мс, по умолчанию 5000. Размер одного компонента до 8 МиБ, буфера до 4 МиБ. Параллельно доступно до четырёх вызовов WASM. Для команды действует общий тайм-аут 12 секунд и ограничение длины цепочки SDK.
- `target = "both"` добавляет к WASM библиотеку `.so` текущей платформы для C, C++ или Rust. `target = "native"` оставляет только машинный код. Для заранее собранных вариантов можно добавить таблицу `[components.math.native]` с записями вроде `linux-x86_64 = "bin/math.so"`. Поддерживаются `linux-x86_64`, `linux-aarch64`, `android-x86_64` и `android-aarch64`. Библиотека должна быть совместима с устройством и его системными библиотеками.
- В Heroku вариант `.so` требует подходящей платформы, подписи доверенным ключом, разрешения PypyGuard и переменной `PYPY_NATIVE=1`. В остальных случаях выбирается WASM, если он присутствует. Для локального теста своего машинного кода есть `test ... --allow-native`. Нативный код и пользовательский Python могут обращаться к системе с правами процесса. Отдельный процесс для `.so` помогает при сбое, но не обеспечивает изоляцию прав.
- Компоненты используют формат архива `.pypy` с PypyLoader. Старый `--format wrapper` для таких проектов недоступен. Название формата архива `--format native` само по себе не включает машинный код.
- Команда `repo` по умолчанию копирует и исходники проекта. Для публикации только сборки используй новую выходную папку, например `python3 pypy_build.py repo counter -o CounterRelease --no-sources --no-delta`. Проверь список файлов перед публикацией. Скомпилированный код поддаётся анализу. Не встраивай ключи и пароли в бинарные файлы или ресурсы.
