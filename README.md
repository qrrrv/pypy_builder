# PypyBuilder 0.10.2 для Heroku Userbot

<p align="center">
  <a href="https://github.com/qrrrv/pypy_builder/actions/workflows/tests.yml"><img src="https://github.com/qrrrv/pypy_builder/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <img src="https://img.shields.io/badge/version-0.10.2-blue" alt="version 0.10.2">
  <img src="https://img.shields.io/badge/PypyLoader-1.8.2-purple" alt="PypyLoader 1.8.2">
  <img src="https://img.shields.io/badge/Heroku-2.2.0%2B-orange" alt="Heroku 2.2.0+">
  <img src="https://img.shields.io/badge/Ed25519-RFC%208032-emerald" alt="Ed25519">
  <img src="https://img.shields.io/badge/License-MIT-green" alt="License MIT">
</p>

PypyBuilder собирает один файл `.pypy` для Heroku Userbot. Положи картинки, звук и данные в `assets/`, напиши команды на Python или выбери Rust, C, C++, AssemblyScript либо готовый WebAssembly. В одном модуле можно сочетать несколько языков.

## Модуль с помощью ИИ · 0.10.2

Скачай подходящий файл и приложи его к задаче. Внутри — [навык pypy-builder](tools/skills/pypy-builder/SKILL.md), десять тематических разделов и восемь проверяемых проектов. Команда `.pypyskill` в PypyLoader 1.8.2 даёт ссылки на три формата.

| Файл | Как использовать |
|---|---|
| [pypy-builder.md](https://github.com/qrrrv/pypy_builder/releases/download/v0.10.2/pypy-builder.md) | Прикрепи один файл к чату. Он содержит инструкции, тексты примеров и сценарии |
| [pypy-builder.zip](https://github.com/qrrrv/pypy_builder/releases/download/v0.10.2/pypy-builder.zip) | Передай агенту с Python. Внутри есть билдер, PypyLoader, SDK, шаблоны, обложка и помощник проверки |
| [pypy-builder.skill](https://github.com/qrrrv/pypy_builder/releases/download/v0.10.2/pypy-builder.skill) | Импортируй в совместимый клиент или распакуй как ZIP в каталог навыков. Для сборки укажи путь к установленному PypyBuilder |

Например, приложи свою картинку и напиши запрос.

> Прочитай навык pypy-builder. Сделай для Heroku Userbot модуль .brew со справочником чая. Показывай один сорт на странице, добавь поиск по названию и команду .brewcover с моей картинкой внутри модуля. Проверь сценарии, верни исходники и файл .pypy.

Файлы можно получить локально из папки билдера. Укажи новый путь через `-o`, если файл уже существует.

```bash
python3 pypy_build.py skill
python3 pypy_build.py skill --format zip
python3 pypy_build.py skill --format skill
```

Для сборки прямо в чате нейросети нужен доступ к запуску кода. В текстовом чате попроси выдать исходники и команды для локальной проверки. [Как проверить полученный проект](ИНСТРУКЦИЯ.md#ai-skill).

## Обновления билдера и загрузчика

После установки [PypyLoader 1.8.2](PypyLoader.py) бот один раз предложит выбрать, как обновлять билдер и сам загрузчик. Можно получать описание каждого релиза с кнопками «Установить» и «Пропустить», разрешить автоматическую установку или отключить фоновые проверки. До выбора режима проверки отключены.

Если у тебя версия 0.10.0 или старше, один раз обнови PypyLoader вручную. Ответь `.lm` на новый файл `PypyLoader.py`. Сообщение придёт в личный чат с inline-ботом или в «Избранное». Открыть выбор повторно можно через `.pypyupdates`. Подробнее в [инструкции](ИНСТРУКЦИЯ.md#updates).

## Модули на нескольких языках

В [руководстве по компонентам](COMPONENTS.md) есть шаблоны, список инструментов и примеры SDK. В режиме `standalone` ты пишешь только логику своего модуля, а билдер сам создаёт Python-класс для Heroku. В `hybrid` можно оставить существующий `main.py` и вынести отдельные функции в компоненты.

Для знакомства установи [PypyLoader 1.8.2](PypyLoader.py), затем [Arena.pypy](dist/Arena.pypy) ответом `.lm` на файл. Проверь паспорт и подтверди установку через `.pypypass install КОД`. Открой `.arena` или напиши `.arenasum 37 5`. Для запуска WASM нужен Node.js в окружении юзербота. Обычный Python-модуль работает без Node.js.

```bash
python3 pypy_build.py toolchains
python3 pypy_build.py test example_components --scenario example_components/tests/demo.json
python3 pypy_build.py init MyArena --lang rust
python3 pypy_build.py init MyMix --with-component c --with-component wasm
```

## Сборка автономных модулей

- [0.10.2 · Навык создания модулей с ИИ](tools/skills/pypy-builder/SKILL.md)
- [0.10.1 · Обновление билдера и PypyLoader](ИНСТРУКЦИЯ.md#updates)
- [0.10.0 · Компоненты, языки и WASM](COMPONENTS.md)

- [0.9.9 · Подписанные наборы ресурсов .pypypack](FEATURES.md#v9)
- [0.9.8 · SQLite для статистики и рейтингов](FEATURES.md#v8)
- [0.9.7 · Проверка закрытых релизов и целостности](FEATURES.md#v7)
- [0.9.6 · Паспорт разрешений перед установкой](FEATURES.md#v6)
- [0.9.5 · Настройка ключей API через Heroku](FEATURES.md#v5)
- [0.9.4 · Компоненты .pypylib](FEATURES.md#v4)
- [0.9.3 · Встраивание медиа по ссылке](FEATURES.md#v3)
- [0.9.2 · Ресурсы по имени в PypySDK](FEATURES.md#v2)
- [0.9.1 · Автоматическая упаковка зависимостей](FEATURES.md#v1)

## Быстрый старт

**Для этой версии** установи `PypyLoader.py` из архива ответом `.lm` на файл в Telegram. Для примера установи `dist/Pulse.pypy` и вызови `.pulsecount`. Для кнопок в Telegram нужен настроенный inline-бот. Для разработки держи все файлы `pypy_*.py` рядом.

```bash
python3 pypy_build.py doctor example_sdk
python3 pypy_build.py test example_sdk --scenario example_sdk/tests/demo.json
python3 pypy_build.py init MyBox --sdk --developer @your_name
python3 pypy_build.py dev mybox
```

[Как написать модуль, записать нажатия кнопок и повторять тесты после каждого сохранения](SDK.md)

Команды `test` и `dev` запускают код проекта с правами текущего пользователя. Используй их только для своих или проверенных проектов. `doctor` проверяет проект без запуска команд модуля. При наличии компонентов он вызывает компиляторы и проверяет WASM.

### Установка опубликованной версии с GitHub

Ветка `main` может отличаться от файлов этой сборки.

```text
.dlm https://raw.githubusercontent.com/qrrrv/pypy_builder/main/PypyLoader.py
.pypydlm https://github.com/qrrrv/pypy_builder/blob/main/dist/PypyDemo.pypy
```

Сначала выполните `.dlm` для установки **PypyLoader**; после его активации команды `.dlm` и `.pypydlm` (алиас `.pydl`) понимают обычные ссылки на GitHub-репозитории (`https://github.com/user/repo`, `/tree/<ветка>`, `#ИмяМодуля`), ссылки `blob/` и страницы релизов `releases/latest`.

`pypy_builder` собирает папку модуля (**main.py + helpers + assets/ + libs/ + CHANGELOG.md**) в один **нативный `.pypy`** (zip-архив) с постоянной папкой данных, вендорингом библиотек, обновлениями/откатом, криптографической подписью **Ed25519** (срок жизни + списки отзыва) и набором QoL-команд для работы с телефона и Termux. Старый self-extracting формат `--format wrapper` для стокового `.lm` также сохранён.

> [!WARNING]
> **Безопасность.** PypyLoader перехватывает `.lm` и `.dlm`, то есть видит каждый модуль, который вы ставите. Перед установкой прочитайте `PypyLoader.py` и устанавливайте только доверенный код.

## Команды в Telegram (PypyLoader v1.8.2)

| Команда | Алиас | Что делает |
|---|---|---|
| `.pypypanel` | `.pyp` | Интерактивная Rich-панель **PypyHub** (модули, витрина, лог, настройки, установка по URL) |
| `.pypyhub [add\|del url]` | `.pyhub` | Открыть **Витрину** GitHub-репозиториев или добавить/убрать источник |
| `.lm` | — | Установить `.py`, `wrapper` или нативный `.pypy` из файла/реплая (с anti-OOM до скачивания) |
| `.dlm <url\|имя>` | — | Установить `.py`/`.pypy` по прямой ссылке или ссылке на GitHub-репозиторий (короткие имена `.addrepo` передаёт штатному `LoaderMod.dlmod`) |
| `.pypydlm <url...>` | `.pydl` | Установить `.pypy`/`.py` по ссылке на GitHub-репо (`pypy.json`/`full.txt`/Releases/Contents), `blob/`, или списком из `.txt` |
| `.pypypass [код]` | — | Паспорт ожидающей установки, подтверждение и отмена |
| `.pypypack` | — | Установка набора ресурсов в ответ на файл |
| `.pypyinfo [файл\|url]` | `.pyi` | Инспекция `.pypy` в памяти до установки (подпись, срок, отзыв, файлы, AST-чек + локальный баннер) |
| `.pypycat <цель> <файл>` | — | Открыть текстовый файл внутри `.pypy` (по имени модуля, URL или реплаю) |
| `.pypygrep <цель> <текст>` | — | Поиск строки по всем текстовым файлам внутри `.pypy` |
| `.pypyupdate [имя] [--force]` | `.pyu` | Обновить модуль или все незамороженные `.pypy` (показывает `CHANGELOG.md` и защищает подпись от downgrade) |
| `.pypyrollback <имя>` | `.pyrb` | Откатить модуль на предыдущую версию (заблокирован для отозванных ключей) |
| `.pypypin` / `.pypyunpin <имя>` | — | Заморозить / разморозить версию для массового `.pypyupdate` |
| `.pypyrm <имя> [--purge]` | — | Полностью выгрузить и удалить модуль (с `--purge` — и его `_pypy_data/`) |
| `.pypytrust [...]` | — | Доверенные и отозванные ключи Ed25519, `revoke-url`, `sync`, `strict on/off` |
| `.pypyskill` | — | Ссылки на навык для нейросети в Markdown, ZIP и формате .skill |
| `.pypyupdates [ask\|auto\|off\|check]` | — | Режим обновлений PypyBuilder и PypyLoader, проверка релиза вручную |
| `.pypynotify [on\|off\|check\|часы]` | — | Тихие уведомления об обновах в Избранное (без автоустановки, выключены по умолчанию) |
| `.pypydoctor <путь>` | — | Диагностика проекта без запуска модуля |
| `.pypybuild <путь> [--install] [--optimize] [--bundle-deps] [--embed-assets] [--protect] [--watermark]` | — | Собрать `.pypy` прямо из Telegram через `pypy_build.py` |
| `.pypywm [файл\|url]` | — | Проверить `.py`/`.pypy`/`.png` на скрытые вотермарки (Zero-Width и PNG LSB) |
| `.pypyguard [mode\|allow\|deny\|log]` | — | Песочница PypyGuard (блок `.session`, `subprocess`, записи вне `DATA_DIR`) |
| `.pypytop [kill <id>]` | — | Диспетчер задач, анти-FloodWait радар, диск/RAM и остановка зависших задач |
| `.pypyadvisory [sync\|dismiss]` | — | Подписанные Ed25519 объявления и Kill-Switch от авторов |
| `.pypyweb [start\|stop\|port\|public]` | — | Мост для встроенных Telegram Mini Apps (`webapp/`) |
| `.pypylog [N]` | — | Журнал последних 20 событий |
| `.pypystatus` / `.pypyclean [all]` | — | Активные пакеты (с метками `✅`, `⛔revoked`, `⌛expired`, `pin`, `update`, `rollback`) и очистка |

При опечатках в имени модуля команды подсказывают ближайшие совпадения.

## Подпись Ed25519, срок жизни и отзыв ключей

Схема `heroku-pypy-sig-v2` (на чистом Python, RFC 8032, без внешних зависимостей) привязывает к Ed25519-подписи хэши всех файлов, метаданные манифеста, **`signed_at`**, **`expires_at`** и **`revoke_url`**. Старые архивы `sig-v1` остаются совместимыми.

```bash
# 1. Один раз создать ключ разработчика (НЕ коммитьте .pypykey в Git!)
python3 pypy_build.py keygen -o dev.pypykey --owner @author

# 2. Собрать и подписать со сроком жизни 90 дней и URL списка отзыва
python3 pypy_build.py example -o dist/PypyDemo.pypy   --sign-key dev.pypykey   --expires-in 90d   --revoke-url https://raw.githubusercontent.com/user/repo/main/revocations.json   --optimize-assets

# 3. При компрометации или ротации ключа — выпустить подписанный revocations.json
python3 pypy_build.py revoke -k dev.pypykey --reason "key rotated" -o revocations.json
python3 pypy_build.py verify-revocations revocations.json --key dev.pypykey
python3 pypy_build.py verify dist/PypyDemo.pypy --revocations revocations.json
```

В Telegram:
* `.pypytrust add <author> <pubkey_b64>` — добавить доверенный ключ.
* `.pypytrust revoke <key_id|author> [причина]` / `unrevoke <key_id>` — локальный отзыв/снятие отзыва.
* `.pypytrust revoke-url add <url> [issuer_pubkey_b64]` и `.pypytrust sync` — подключение и синхронизация подписанного списка отзыва (авто-синхронизация в `.pypydlm`/`.pypyupdate` раз в час).
* `.pypytrust strict on|off` — разрешать только доверенные подписи.

Приоритет проверок: `invalid` → `revoked` → `expired` → `trusted` / `valid_untrusted`. Повреждённые, отозванные и истёкшие подписи отклоняются **всегда**, даже при выключенном `strict`.

## Фундамент рантайма и разработка

```text
my_module/
├── main.py          # класс-наследник loader.Module
├── extra.py         # миксины и helper-файлы
├── CHANGELOG.md     # опционально: показывается при .pypyupdate
├── assets/          # demo.png, banner.png / icon.png (показывается в .pypyinfo)
├── libs/            # опционально: pure-Python библиотеки (автоматически в sys.path)
├── requirements.txt # опционально: автоперенос в # requires:
├── .pypyignore      # опционально: glob-исключения при сборке
└── __init__.py      # опционально
```

* **Постоянные данные (`DATA_DIR`):** папка `loaded_modules/_pypy_data/<ClassName>/` переживает обновления и `.pypyclean`; доступна как `from . import DATA_DIR, ASSETS_DIR` и `self.pypy_data_dir`.
* **Глобальный конфиг билдера:** `~/.config/pypy_builder/config.json` (или `PYPY_CONFIG`) и env-переменные `PYPY_SIGN_KEY`, `PYPY_OWNER`, `PYPY_REVOKE_URL`, `PYPY_OUT_DIR`, `PYPY_EXPIRES_IN`, `PYPY_OPTIMIZE_ASSETS`:
  ```bash
  python3 pypy_build.py config set out_dir ~/storage/downloads
  python3 pypy_build.py config set owner @author
  python3 pypy_build.py config show
  ```
* **Команды `pypy_build.py` (v0.10.2):**
  ```bash
  python3 pypy_build.py skill [--format md|zip|skill] [-o FILE]
  python3 pypy_build.py self-update [ask|auto|off|check|install ВЕРСИЯ]
  python3 pypy_build.py toolchains
  python3 pypy_build.py init Name --lang c|cpp|rust|assemblyscript|wasm [--target wasm|native|both]
  python3 pypy_build.py init Name --with-component c --with-component rust
  python3 pypy_build.py build <source> [-o OUT]
  python3 pypy_build.py lib <source.c> --name Bonus --export 'twice=i32->i32' [-o FILE.pypylib]
  python3 pypy_build.py pack <assets> --module CLASS --name NAME --sign-key FILE [--revision N]
  python3 pypy_build.py lib <package|file.py> [-o FILE.pypylib]
  python3 pypy_build.py <source> [-o OUT] [--format native|wrapper] [--sign-key KEY] [--protect] [--lock-ids ID1,ID2] [--watermark] [--expires-in 90d] [--revoke-url URL] [--update-url URL] [--optimize-assets] [--version-from-git] [--bundle-deps] [--embed-assets]
  python3 pypy_build.py repo <source> [-o DIR] [--repo-url https://github.com/user/repo] [--tags ui,game] [--banner URL] [--zip repo.zip] [--sign-key KEY]
  python3 pypy_build.py init [Name] [-d DIR] [--developer @author] [--libs] [--webapp] [--sdk] [-i]
  python3 pypy_build.py doctor <source> [--strict]
  python3 pypy_build.py test <source> [команды ...] [--scenario FILE] [--reply TEXT]
  python3 pypy_build.py dev <source> [команды ...] [--scenario FILE]
  python3 pypy_build.py brand [show|set <field> <val>|init [dir]|unset <field>]
  python3 pypy_build.py advisory -k <key> --module <Name> --message <TXT> [--repo-dir DIR] [--kill-sha SHA]
  python3 pypy_build.py config [show|set <k> <v>|unset <k>|path]
  python3 pypy_build.py keygen [-o pypy_dev.pypykey] [--owner @author]
  python3 pypy_build.py sign <file.pypy> --key <key.pypykey> [--expires-in 90d] [--revoke-url URL]
  python3 pypy_build.py verify <file.pypy> [--pubkey B64 | --key FILE] [--revocations FILE]
  python3 pypy_build.py revoke -k <key.pypykey> [--revoke-key FILE | --revoke-id ID] [-o revocations.json] [--append]
  python3 pypy_build.py verify-revocations <revocations.json> [--pubkey B64 | --key FILE]
  python3 pypy_build.py inspect <file.pypy>
  python3 pypy_build.py check-wm <target> [--ref ORIG_OR_FP] [--pubkey B64 | --key FILE]
  python3 pypy_build.py unpack <file.pypy> [-o DIR] [--key FILE] [--force]
  ```


## Защита кода (`--protect`) и невидимые вотермарки (`--watermark`)

### Закрытые `.pypy` (RAM-only + AST + `--lock-ids`)

```bash
# Собрать закрытый .pypy с AST-обфускацией, шифрованием и подписью владельца
python3 pypy_build.py my_module -o dist/MyMod.pypy --sign-key dev.pypykey --protect

# Дополнительно привязать сборку к конкретным Telegram ID
python3 pypy_build.py my_module -o dist/MyMod.pypy --sign-key dev.pypykey --lock-ids 123456,789012

# Расшифровать обратно (доступно только владельцу с .pypykey)
python3 pypy_build.py unpack dist/MyMod.pypy -k dev.pypykey -o unpacked_src
```

В защищённом режиме исходники модуля помещаются в контейнер. Вручную добавленные `libs/*.py` остаются открытыми. Контейнер `_pypy_protected.bin` расшифровывается в оперативной памяти через `MetaPathFinder`, а `.pypycat` / `.pypygrep` и обычный `unpack` блокируются.

### Невидимые 3-слойные вотермарки для открытых модулей

```bash
# Вшить Zero-Width (в код) + PNG LSB (в assets/*.png) + сохранить AST-отпечаток .fp.json
python3 pypy_build.py my_module -o dist/MyMod.pypy --sign-key dev.pypykey --watermark

# Проверить подозрительный файл/папку/.pypy/.png
python3 pypy_build.py check-wm suspect.py --ref dist/MyMod.fp.json --key dev.pypykey
```

В Telegram можно быстро проверить файл или ссылку командой `.pypywm` (обычный `.pypyinfo` вотермарки не показывает).


## Экосистема v0.10.2 / PypyLoader v1.8.2

* **Видимый авторский бренд (`brand`):** настрой один раз (`pypy_build.py brand set badge "⚡ XD"` и `brand set channel https://t.me/plugin_XD`), либо положи `brand.json` / `# meta brand_badge:` в модуль. При подписании Ed25519 бренд защищён от подделки, показывается в `PypyHub`, `.pypyinfo`, `.pypystatus` и доступен внутри модуля как `from . import BRAND` и `self.pypy_brand_html()`.
* **PypyGuard (песочница):** в реальном времени блокирует для непроверенных `.pypy` запуск процессов (`subprocess`/`os.system`), чтение `.session`/`.pypykey`, доступ к `client.session` и запись вне своей `DATA_DIR` (`.pypyguard`).
* **PypyTop (диспетчер и анти-FloodWait):** вкладка **📊 Топ** в `PypyHub` и команда `.pypytop` показывают нагрузку API/мин, размер `DATA_DIR`, RAM и позволяют убить зависшую фоновую задачу в один клик.
* **Подписанный Kill-Switch и объявления (`advisory`):** `pypy_build.py advisory -k dev.pypykey --module MyMod --level critical --kill-sha <sha> --message "..." --repo-dir repo/` — дистанционно отключает сломанную сборку у пользователей с проверкой Ed25519.
* **Встроенные Telegram Mini Apps (`webapp/`):** создай заготовку через `pypy_build.py init MyMod --webapp`, регистрируй Python-хендлеры через `@self.pypy_webapp.handler("action")` и запускай мост `.pypyweb start`.
* **Delta-обновления:** `pypy_build.py repo` автоматически кладёт `delta/<Mod>/` в репозиторий; `.pypyupdate` докачивает только изменившиеся файлы с сохранением проверки Ed25519.

## Лимиты безопасности

| Что | Лимит |
|---|---|
| сам `.pypy` (проверяется до скачивания) | 20 МБ |
| файлов внутри | 300 |
| один файл после распаковки | 32 МБ |
| всё после распаковки | 64 МБ |
| `_pypy_manifest.json` / `revocations.json` | 256 КБ |

## Тесты

```bash
# Офлайн-тесты (Heroku не нужен)
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_limits.py
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_dev.py

# Интеграционные тесты с локальной копией загрузчика Heroku (Termux, без Telegram)
PYTHONDONTWRITEBYTECODE=1 HEROKU_NO_GIT=1 /data/data/com.termux/files/usr/bin/python3 tests/test_pypy_loader.py
PYTHONDONTWRITEBYTECODE=1 HEROKU_NO_GIT=1 /data/data/com.termux/files/usr/bin/python3 tests/test_load.py dist/PypyDemo.wrapper.pypy
```

## Файлы

* `pypy_build.py` (v0.10.2) — CLI SDK;
* `PypyLoader.py` (v1.8.2) и `PypyLoader.wrapper.pypy` — модуль-установщик для Heroku;
* `pypy_skill.py` и `tools/skills/pypy-builder/` — экспорт навыка и каталог шаблонов
* `pypy_updates.py` — проверка и установка релизов GitHub
* `pypy_components.py`, `pypy_engine.py`, `pypy_runtime.py` — компиляция, проверка и запуск компонентов
* [COMPONENTS.md](COMPONENTS.md), `example_components/` и `dist/Arena.pypy` — модуль на C и C++ с кнопками и SQLite
* `pypy_assets.py`, `pypy_deps.py` и `pypy_embed.py` — ресурсы и зависимости
* `pypy_sdk.py` и `pypy_preview.py` — SDK и локальное выполнение команд
* `example_sdk/`, `dist/Pulse.pypy`, `dist/Pulse.wrapper.pypy` — счётчик с кнопками и пример сценария
* `example/` и `dist/` — демо-модуль с `banner.png`, `icon.png`, `demo.png` и `CHANGELOG.md`;
* `tests/` — офлайн и интеграционные проверки;
* `ИНСТРУКЦИЯ.md` и `CHANGES.txt` — руководство и история изменений.
