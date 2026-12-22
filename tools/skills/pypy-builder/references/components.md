# Компоненты и несколько языков

## Решение о режиме

| Задача | Режим |
|---|---|
| Команды Telegram, простая логика и сеть | Python с SDK |
| Существующий модуль с тяжёлой функцией на Rust или C | `hybrid`, Python вызывает компонент |
| Все пользовательские обработчики на компилируемых языках | `standalone`, класс Heroku генерируется |
| Уже собранный бинарный модуль | Подключить `.wasm` с совместимым ABI |
| Машинный код на контролируемых устройствах | `target = "both"` с WASM либо `native` при явном выборе |

WASM — целевой формат. AssemblyScript — исходный язык, использующий файлы `.ts`. Возможен дополнительный расход времени на запуск процесса и передачу буфера. Доказательством ускорения служит замер полной операции на целевом устройстве. Строй интерфейс из крупных операций, например одного вызова на массив.

```bash
python3 "$B" toolchains
python3 "$B" init CalcRust --lang rust --developer local -d calc-rs
python3 "$B" init CalcC --lang c --developer local -d calc-c
python3 "$B" init CalcCpp --lang cpp --developer local -d calc-cpp
python3 "$B" init CalcAS --lang assemblyscript --developer local -d calc-as
python3 "$B" init RawWasm --lang wasm --developer local -d raw
python3 "$B" init Mix --with-component c --with-component wasm --developer local -d mix
python3 "$B" test mix --scenario mix/tests/mix.json
```

Выбери только подходящий шаблон. Для `pypy.toml` нужен Python с `tomllib` или `tomli`. Для проверки и запуска WASM нужен Node.js 20+ в PATH. Компиляторам место в окружении автора. C использует `clang`, C++ — `clang++` с `wasm-ld`, без обычной libc, исключений C++ и RTTI. Экспорты C++ объявляются с `extern "C"`. Rust использует `rustc`, `cdylib` и цель `wasm32-unknown-unknown`. Для AssemblyScript нужен `asc`. Билдер не разрешает зависимости Cargo или npm за тебя. Сложную сборку подготовь отдельно и передай совместимый WASM.

## Минимальный самостоятельный проект

```toml
permissions = []

[module]
mode = "standalone"
name = "Price"
version = "1.0.0"
developer = "local"

[limits]
memory_mb = 16
timeout_ms = 5000

[components.cost]
source = "src/cost.rs"
target = "wasm"
exports = { total = "i32,i32->i32" }

[commands]
total = "cost.total"
```

`src/cost.rs`

```rust
#[no_mangle]
pub extern "C" fn total(price: i32, count: i32) -> i32 {
    if price < 0 || count < 0 { return -1 }
    price.checked_mul(count).unwrap_or(-1)
}
```

Для `.total 7 6` ожидается 42. Проверяй также ноль, недопустимое отрицательное значение и переполнение. Удали ручной `main.py` из standalone-проекта только если он действительно лишний и его содержимое сохранено. Для смешанного проекта оставь `main.py`, установи `mode = "hybrid"` и перенеси регистрацию команд в Python. Импортируй `from . import sdk` и используй `await sdk.components.cost.total(7, 6)`. Вызов `sdk.native` не отменяет правила выбора платформы.

## ABI 1

Значения `i32` и `i64` — знаковые целые, `f32` и `f64` — конечные числа. До 16 числовых аргументов или один `bytes`, `json`, `text`. Результат ровно один. `->json` обозначает вызов без аргументов. Нельзя смешать буфер и число в одной сигнатуре. Для такой задачи упакуй поля в JSON или согласованный бинарный формат.

Для буфера нужны `memory` в WASM, функции `pypy_buffer()` с адресом и `pypy_capacity()` с размером. Вызов получает число байтов типа `i32`. Вход уже записан по этому адресу. Буферный результат запиши туда же и верни длину, числовой результат верни напрямую. Длина UTF-8 отличается от количества символов. Не передавай указатели между вызовами. Проверь границы до чтения и записи. Глобальные переменные компонента не подходят для постоянного состояния.

## События standalone и SDK

Для `json->json` команда получает объект с `event`, `args`, `sender_id` и `chat_id`. Таймер получает `event = "timer"`. `text` передаёт остаток команды, `bytes` — UTF-8 аргументов. Получение вложения из Telegram требует отдельной логики в Python. `bytes` на выходе команды возвращает `result.bin`.

Разрешения пишутся перед первой таблицей TOML. Все вызовы `then` ссылаются на экспорт и принимают один результат операции. Когда целевой компонент меняется, укажи `components`.

| Права | Пример результата или операции |
|---|---|
| `buttons` | `{"text":"Меню","buttons":[{"text":"Добавить","command":"win","args":"1"}]}` |
| `assets` | `{"file":"photo.png","text":"Готово"}`, `asset.json`, `asset.text` |
| `storage` | `{"op":"db.increment","args":["players",1,"wins"],"then":"panel.show"}` |
| `components` | `{"op":"call","args":["cost.total",7,6]}` |
| `settings` | `{"op":"setting","args":["city"]}` с обычным значением в `[settings]` |
| `secrets` | `secret.ready` для объявленного в `[secrets]` имени |
| `background` | `[tasks.refresh]` с `seconds = 60` и `call = "panel.refresh"` |

У кнопки должен быть обработчик в `[commands]`. Доступны до 12 кнопок. Операции `storage.get/set/delete/increment`, `db.get/insert/increment/top/delete/migrate` принимают позиционные аргументы соответствующего SDK. Не запрашивай секрет целиком ради проверки наличия. `secret.get` требует объявленного имени, `then`, доверенной подписи и отдельного `PYPY_GUEST_SECRETS=1`. Для таймера подойдёт функция без аргументов или с JSON, период 1–86400 секунд. Таймер не отвечает в чат.

## Ограничения и распространение

- `memory_mb` от 2 до 128, обычно 32. Это линейная память WASM. `timeout_ms` от 100 до 10000, обычно 5000. На команду действует дополнительный предел 12 секунд и ограничение длины цепочки. Один бинарный файл до 8 МиБ, буфер до 4 МиБ, до четырёх параллельных вызовов WASM.
- Разрешён только импорт `env.abort`. WASI, произвольные импорты сети, Telegram и файлов не предоставляются. Размести такую логику в Python, если она нужна по задаче.
- Платформы для `.so` — `linux-x86_64`, `linux-aarch64`, `android-x86_64` и `android-aarch64`. Для дополнительных готовых вариантов используй таблицу `[components.cost.native]`. Для настоящего запуска нужны доверенная подпись, совместимая платформа, разрешение PypyGuard и включение `PYPY_NATIVE=1` владельцем. Локальный `test --allow-native` выполняет доверенный машинный код. Не включай его по умолчанию.
- Для библиотек доступно `python3 "$B" lib bonus.c --name Bonus --export 'twice=i32->i32' -o MyMod/libraries/Bonus.pypylib`. Подключи `from .libraries import Bonus` и вызови `await Bonus.twice(21)`. Функция должна быть реализована и экспортирована.
- Выходной архив для компонентов только `--format native`. Слово native в этом флаге обозначает формат архива. Для standalone используй локальные ресурсы и подпись при необходимости. Флаги обработки Python `--protect`, `--watermark`, `--bundle-deps` и `--embed-assets` применяй к Python и hybrid. Старый wrapper не поддерживает компоненты. Не заменяй сгенерированные файлы SDK и класса в готовом архиве.
