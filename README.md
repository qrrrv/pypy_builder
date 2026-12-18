# pypy_builder — многофайловые модули Heroku Userbot

[![Tests](https://github.com/qrrrv/pypy_builder/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/qrrrv/pypy_builder/actions/workflows/tests.yml) [![Version](https://img.shields.io/badge/version-0.4.0-blue)](https://github.com/qrrrv/pypy_builder/releases/tag/v0.4.0) [![Heroku](https://img.shields.io/badge/Heroku-2.2.0%2B-orange)](https://github.com/qrrrv/pypy_builder) [![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**Установка прямо из GitHub — без ручного скачивания файлов:**

```text
.dlm https://raw.githubusercontent.com/qrrrv/pypy_builder/main/PypyLoader.py
.pypydlm https://raw.githubusercontent.com/qrrrv/pypy_builder/main/dist/PypyDemo.pypy
```

Сначала выполните `.dlm` для установки PypyLoader; после его активации установите демо командой `.pypydlm`.


Собирает папку модуля (**main.py + helper-файлы + assets/фото**) в один **нативный `.pypy`** — настоящий zip-архив, внутри которого файлы и фото лежат как обычные файлы. Ставится он через штатный `.lm`, но для этого на Heroku должен быть установлен модуль **PypyLoader** — это модуль-установщик, который учит `.lm` понимать нативные `.pypy`.

Старый формат `wrapper` (self-extracting Python-файл, работает на стоковом `.lm` без PypyLoader) тоже остался: собирается флагом `--format wrapper`.

## Как это выглядит для пользователя

1. Один раз поставить **PypyLoader.py** обычным `.lm`. Он добавляет поддержку нативных `.pypy` без правки ядра Heroku.
2. Дальше любой нативный `.pypy` ставится так же просто:

```text
отправил PypyDemo.pypy боту → ответил .lm
```

Внутри `.lm` теперь:

| Файл | Что делает |
|---|---|
| `.py` | как раньше — ставится обычный модуль |
| старый `.pypy` (self-extracting Python) | как раньше — ставится обёртка |
| новый нативный `.pypy` (zip) | распаковывается многофайловый пакет с фото, ставится модуль |

### Как поделиться с другим пользователем

Другому Heroku-пользователю достаточно один раз установить себе `PypyLoader.py` через `.lm` (или `.dlm`). После этого его `.lm` тоже понимает нативные `.pypy`. Никаких правок файлов Heroku и перезапусков не требуется.

> [!WARNING]
> **Безопасность.** PypyLoader перехватывает `.lm`, то есть видит каждый модуль, который ты ставишь. Перед установкой прочитай `PypyLoader.py` и устанавливай только доверенный код.

`PypyLoader` не меняет ядро Heroku: он регистрирует команду `.lm`, которая перехватывает установку раньше штатного алиаса загрузчика, и сам распаковывает архив. При обновлении Heroku модуль остаётся в `loaded_modules` и продолжает работать.

## Быстрый старт

Сначала (один раз) поставь `PypyLoader.py` на свой Heroku:

1. Установи загрузчик командой `.dlm https://raw.githubusercontent.com/qrrrv/pypy_builder/main/PypyLoader.py`.
2. Проверь: `.pypystatus` — должно ответить, что PypyLoader активен.

Потом собирай и ставь нативный пример:

```bash
cd ~/pypy_builder
python3 pypy_build.py example -o dist/PypyDemo.pypy
```

Установи пример командой `.pypydlm https://raw.githubusercontent.com/qrrrv/pypy_builder/main/dist/PypyDemo.pypy`.

Проверка команд:

- `.pypydemo Тест` — текст + картинка из `assets/demo.png`;
- `.pypyextra` — команда из отдельного файла `extra.py`;
- `.pypyinfo` — инспекция `.pypy`-архива в памяти до установки (файлы, команды, базовый AST-чек);
- `.pypydlm <url>` — установка `.pypy` или `.py` по прямой http/https ссылке;
- `.pypystatus` — список активных установленных нативных пакетов и счётчик осиротевших папок.

## Структура исходников

```
example/
├── main.py         # входной файл: класс-наследник loader.Module, @loader.tds, команды
├── extra.py        # отдельный файл: миксин с ещё одной командой
├── greetings.py    # helper с функцией
├── assets/
│   └── demo.png    # картинка для модуля
└── __init__.py     # необязателен; если нет — билдер добавит пустой
```

- Входной файл: `main.py` → `module.py` → единственный `.py` в корне с классом-наследником Module. Можно указать явно: `--entry module.py`.
- Входной файл должен лежать **в корне** папки модуля и содержать класс с базой `loader.Module` (или `Module`).
- В главном файле и файлах в корне пакета работает обычный импорт Heroku: `from .. import loader, utils`.
- Если helper лежит во вложенной папке, `..` там указывает на корень пакета — для loader/utils используй абсолютный импорт `from heroku import loader, utils`.
- Команды можно объявлять в helper-файлах через миксин: главный класс наследует миксин, загрузчик видит команды (в демо это `extra.py` → `.pypyextra`).
- `__file__` у `main.py` — реальный путь к распакованному файлу; ассеты открываются как обычно: `Path(__file__).parent / "assets"`.
- Один архив = один модуль. Если в `main.py` несколько классов-наследников Module — укажи `--class-name`.

## Что переносится в метаданные

Из шапки `main.py` (комментарии до первого `class`/`def`) билдер берёт:

- строки `# meta ...` (`developer`, `banner`, `pic` и т.п.);
- `# scope: ...` (`heroku_min`, `inline`, `ffmpeg`, `hikka_only` и т.п.);
- `# requires: ...`, `# packages: ...`, `# packurl: ...`;
- `__version__ = ...` (литерал в верхнем уровне файла).

Они кладутся в манифест `.pypy`, а установщик переносит их в генерируемую обёртку, которую читает Heroku. Поэтому `# requires:` продолжает работать: Heroku сам поставит зависимости.

## Команды билдера

```bash
python3 pypy_build.py <папка_или_.py> [-o OUT.pypy] [--format native|wrapper] [--entry main.py] [--class-name ИмяКласса]
python3 pypy_build.py init <Name> [-d DIR] [--developer @JavaScript_XD]
python3 pypy_build.py inspect <file.pypy>
python3 pypy_build.py unpack <file.pypy> [-o DIR] [--force]
```

- `--format native` (по умолчанию) — настоящий zip-`.pypy`. Нужен установленный PypyLoader на том Heroku, куда ставишь.
- `--format wrapper` — старый self-extracting Python-`.pypy`; работает на стоковом `.lm` без PypyLoader. По умолчанию без `-o` файл называется `<ClassName>.wrapper.pypy`.
- Без `-o` нативный файл называется `<ClassName>.pypy` в текущей папке.
- Одиночный `.py` тоже можно собрать: `python3 pypy_build.py путь/Модуль.py`.
- Игнорируются: скрытые файлы/папки (начинающиеся с точки), `venv`, `env`, `node_modules`, `__pycache__`, `.pyc`, `.pyo`, `.pypy`, `.pyz`, симлинки. Скрытые файлы не пакуются специально, чтобы случайно не отправить токены.
- Сборка детерминированная: одинаковое содержимое даёт одинаковый архив.
- Нативный архив содержит `_pypy_manifest.json` (формат, entry, class, metadata, version) — не переименовывай этот файл в архиве и не используй такое имя в корне модуля.

## Как работает нативный .pypy

1. `.lm` перехватывается PypyLoader: он скачивает файл и проверяет, zip ли это.
2. Если zip — читает `_pypy_manifest.json`, проверяет формат и распаковывает содержимое (кроме манифеста) в:

```
~/Heroku/loaded_modules/_pypy/_pypy_<имя>_<хэш>/
```

3. Генерируется маленький `.py`-shim: он добавляет `loaded_modules/_pypy` в `heroku.__path__`, импортирует пакет `heroku._pypy_...` и отдаёт класс модуля. Этот shim регистрируется штатным `LoaderMod.load_module` и сохраняется в `loaded_modules/<Класс>_<tg_id>.py`.
4. Настоящий код модуля, helper-файлы, картинки лежат в распакованном пакете. Класс регистрируется штатно: команды, config, DB, watcher'ы, inline — всё работает.
5. При рестарте штатный загрузчик Heroku подхватывает shim из `loaded_modules`; PypyLoader для загрузки уже установленных нативных модулей не нужен.

Если же файл — не zip (обычный `.py` или старая self-extracting `.pypy`-обёртка), PypyLoader просто декодирует его и передаёт штатному `LoaderMod.load_module`, как делал старый `.lm`.

## Лимиты безопасности

PypyLoader отклоняет архив **до распаковки**, если он превышает лимиты (защита от zip-бомб), и отвечает «Архив отклонён проверкой безопасности». Билдер проверяет те же лимиты при сборке.

| Что | Лимит |
|---|---|
| сам `.pypy` | 20 МБ |
| файлов внутри | 300 |
| один файл после распаковки | 32 МБ |
| всё после распаковки | 64 МБ |
| `_pypy_manifest.json` | 256 КБ |

Симлинки внутри архива запрещены. Нужно больше — поправь константы `MAX_*` и в `PypyLoader.py`, и в `pypy_build.py`.

Если в новой версии Heroku пропадёт штатная проверка `_check_pass`, `.lm` ничего не поставит и подскажет `.ulm PypyLoader` (ставить без защиты PypyLoader не станет).

## Очистка старых версий

После каждой установки PypyLoader сам удаляет распакованные папки, на которые не ссылается ни один модуль в `loaded_modules` (старые версии), кроме свежих, младше 10 минут. Вручную:

- `.pypyclean` — удалить все осиротевшие папки сразу;
- `.pypystatus` — покажет, сколько их накопилось.

Если бот запущен не из `~/Heroku` и в `loaded_modules` нет читаемых `.py`, чистка отказывается работать, чтобы ничего не снести по ошибке.

## Обновление и удаление

- Пересобрал → отправил новый `.pypy` → `.lm`. Класс с тем же именем заменяется; новый пакет получает новый хэш, старая папка удаляется автоочисткой.
- `.ulm <имя>` выгружает модуль и удаляет shim; папка останется до следующей установки или `.pypyclean`.
- Чтобы отключить поддержку нативных `.pypy`: `.ulm PypyLoader`. После этого `.lm` снова работает как стоковый (обычные `.py` и wrapper-`.pypy`). Уже установленные нативные модули продолжат работать, т.к. их shim'ы лежат в `loaded_modules`. **Не отключай PypyLoader через togglemod** — команда `.lm` пропадёт, пока модуль выключен; для отката используй именно `.ulm PypyLoader`.
- PypyLoader можно переустановить/обновить: отправь `PypyLoader.py` и ответь `.lm`.

## Ограничения

- Нативный `.pypy` — zip; стоковый `.lm` без PypyLoader не может его прочитать (получишь `Неверная кодировка модуля` / `bad_unicode`). Поэтому PypyLoader нужно поставить один раз до установки нативных модулей.
- Нативные `.pypy` ставятся командой `.lm`. Полное имя `.loadmod` и `.dlm` остаются штатными и нативные архивы не понимают.
- Нативные `.pypy` ставятся файлом через `.lm` и по прямой http/https ссылке через `.pypydlm <url>`. Штатный `.dlm` остаётся для обычных `.py`/wrapper.
- Один архив = один модуль (любое количество helper-файлов и ассетов).
- Код архива исполняется с полными правами юзербота — ставь только свои/доверенные архивы.
- Heroku вычисляет базовую папку от текущей директории (`utils.get_base_dir()` = `os.getcwd() + "/heroku"`), поэтому бота нужно запускать из `~/Heroku`. Иначе `loaded_modules` будет искаться не там.

## Тесты

`tests/test_pypy_loader.py` проверяет без подключения к Telegram, через настоящий загрузчик Heroku 2.2.0:

- регистрацию PypyLoader и то, что его `.lm` перекрывает алиас ядра (а `.loadmod` остаётся ядровым);
- установку нативного `.pypy`: распаковку, генерацию shim, загрузку классов и команд `pypydemo`/`pypyextra`;
- сохранение shim и его загрузку штатным путём;
- fallback на старую wrapper-`.pypy`;
- отказ для «плохого» zip и работу `.pypystatus`.

`tests/test_load.py` проверяет старую wrapper-`.pypy` на стоковом загрузчике.

```bash
cd ~/pypy_builder
PYTHONDONTWRITEBYTECODE=1 HEROKU_NO_GIT=1 python3 tests/test_pypy_loader.py
PYTHONDONTWRITEBYTECODE=1 HEROKU_NO_GIT=1 python3 tests/test_load.py dist/PypyDemo.wrapper.pypy
```

Тест ничего не подключает к аккаунту и не меняет `~/Heroku/loaded_modules` (работает во временной папке).

## Файлы

- `pypy_build.py` — билдер (native по умолчанию, wrapper по флагу);
- `PypyLoader.py` — модуль-установщик нативных `.pypy`;
- `PypyLoader.wrapper.pypy` — тот же установщик в self-extracting формате (если нужно поставить его через стоковый `.lm` как `.pypy`);
- `ИНСТРУКЦИЯ.md` — пошаговая инструкция по установке, сборке и передаче модулей;
- `example/` — пример многофайлового модуля;
- `dist/PypyDemo.pypy` — собранный нативный пример;
- `dist/PypyDemo.wrapper.pypy` — собранный wrapper-пример (для стокового Heroku);
- `tests/test_pypy_loader.py`, `tests/test_load.py` — проверки через настоящий загрузчик;
- `tests/test_limits.py` — лимиты, очистка, защита; **Heroku не нужен**;
- `CHANGES.txt` — история изменений (включая 0.4.0 / 1.2.0).
- Поддерживаются `requirements.txt` (автоперенос в `# requires:`) и `.pypyignore` (исключения при сборке).
