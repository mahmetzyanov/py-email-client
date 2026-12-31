# pymail-lite

Лёгкий терминальный IMAP-клиент для чтения почты на старом железе
(ASUS Eee PC 1201HA, Intel Atom, antiX Linux i386). Основной рантайм —
стандартная библиотека Python: без `rich`, `textual`, `urwid`, `aiohttp`,
`beautifulsoup4` и прочих тяжёлых зависимостей.

Поддерживаются Linux и Windows. На Linux сторонних зависимостей нет вообще;
на Windows единственное исключение — небольшой пакет `windows-curses`, потому
что в Windows нет стандартного модуля `curses`. Им управляет `uv`.

Целевые версии Python — **3.9–3.11**. Проект оформлен как uv-пакет
(`py-email-client`); приложение называется `pymail-lite`.

## Возможности

- терминальный интерфейс на `curses` с двумя режимами: список писем и
  просмотр письма;
- загрузка только заголовков (`From`, `To`, `Subject`, `Date`) и `FLAGS` для
  списка; тела писем скачиваются лениво, по открытию;
- локальный кэш SQLite: повторное открытие уже прочитанного письма не требует
  сети;
- офлайн-режим `--offline` для чтения кэша без единого сетевого запроса;
- безопасное декодирование MIME (UTF-8, windows-1251, KOI8-R, latin-1),
  облегчённая конвертация HTML в текст, удаление ANSI/управляющих
  последовательностей;
- обработка `KEY_RESIZE`, узких (80 колонок) и не-UTF-8 терминалов;
- понятные ошибки без traceback внутри curses; терминал всегда
  восстанавливается через `curses.wrapper`.

## Быстрый старт с uv

Нужен установленный [uv](https://docs.astral.sh/uv/). Версия Python для
проекта закреплена в `.python-version` (3.11); uv сам скачает подходящий
интерпретатор, если его нет. Диапазон `>=3.9,<3.12` объявлен в
`pyproject.toml`.

```sh
uv sync
uv run pymail-lite --help
```

`uv sync` создаёт `.venv` и ставит зависимости проекта. На Linux это только
сам проект (сторонних библиотек нет), на Windows дополнительно ставится
`windows-curses`. После этого доступны команды:

```sh
uv run pymail-lite             # основной способ запуска
uv run py-email-client         # то же самое, второй entry point
uv run python main.py          # запуск через корневой скрипт
uv run python -m py_email_client
```

Все они ведут в один и тот же код. При желании можно зафиксировать другую
поддерживаемую версию Python, например:

```sh
uv run --python 3.9 pymail-lite
```

### Linux / antiX

```sh
mkdir -p ~/.config/pymail-lite
cp config.example.json ~/.config/pymail-lite/config.json
chmod 600 ~/.config/pymail-lite/config.json

# отредактируйте host/username и при необходимости остальные поля
$EDITOR ~/.config/pymail-lite/config.json

# пароль НЕ хранится в config.json:
export PYMAIL_PASS='ваш-пароль'
uv run pymail-lite
```

На Linux с Python 3.9–3.11 и встроенным `curses` можно обойтись без uv:
`python3 main.py` (корневые модули — совместимые запускаторы, см. ниже).
Путь по умолчанию: `~/.config/pymail-lite/config.json`.

### Windows

Запускать нужно в настоящем окне консоли (PowerShell, cmd или Windows
Terminal), а не в панели вывода IDE: curses нужен интерактивный TTY.

PowerShell:

```powershell
New-Item -ItemType Directory -Force "$HOME\.config\pymail-lite" | Out-Null
Copy-Item config.example.json "$HOME\.config\pymail-lite\config.json"
notepad "$HOME\.config\pymail-lite\config.json"
$env:PYMAIL_PASS = 'ваш-пароль'

uv sync
uv run pymail-lite
```

cmd.exe:

```bat
mkdir "%USERPROFILE%\.config\pymail-lite"
copy config.example.json "%USERPROFILE%\.config\pymail-lite\config.json"
notepad "%USERPROFILE%\.config\pymail-lite\config.json"
set PYMAIL_PASS=ваш-пароль

uv sync
uv run pymail-lite
```

`~` в конфиге раскрывается в профиль пользователя, поэтому на Windows пути по
умолчанию выглядят так:

- конфиг: `C:\Users\<user>\.config\pymail-lite\config.json`;
- кэш: `C:\Users\<user>\.cache\pymail-lite\mail.db`.

`uv sync` на Windows автоматически устанавливает `windows-curses` из
`pyproject.toml`. Если запустить приложение без него, оно завершится с
подсказкой использовать `uv sync` / `uv run pymail-lite`. Проверка прав
`chmod` на Windows не выполняется: файл наследует ACL профиля пользователя.

### Офлайн-режим

```sh
uv run pymail-lite --offline
# без uv, на Linux:
python3 main.py --offline
```

В этом режиме приложение не подключается к IMAP, не запрашивает пароль и
читает только SQLite-кэш. Тела писем, которые ещё не были загружены, в
офлайне недоступны — при попытке открыть такое письмо появится сообщение
`Offline: message body is not cached`.

### Параметры командной строки

```text
--config PATH    путь к config.json (по умолчанию ~/.config/pymail-lite/config.json)
--mailbox NAME   переопределить mailbox из конфига
--limit N        переопределить fetch_limit
--offline        не подключаться к IMAP, читать только кэш
```

Если переменная окружения из `password_env` не задана или пуста, пароль
запрашивается через `getpass` **до** запуска curses. Пароль никогда не
записывается в конфиг, кэш или сообщения об ошибках. Ключ `"password"` в
`config.json` игнорируется с предупреждением.

## Конфигурация

Все перечисленные поля обязательны; неизвестные поля игнорируются.

```json
{
  "imap_host": "imap.example.com",
  "imap_port": 993,
  "username": "user@example.com",
  "password_env": "PYMAIL_PASS",
  "mailbox": "INBOX",
  "fetch_limit": 50,
  "mark_seen_on_open": true,
  "cache_db": "~/.cache/pymail-lite/mail.db",
  "socket_timeout": 15
}
```

| Поле | Назначение |
|---|---|
| `imap_host`, `imap_port` | адрес и порт IMAP4 over SSL (обычно 993) |
| `username` | логин IMAP |
| `password_env` | имя переменной окружения с паролем |
| `mailbox` | ящик, например `INBOX` |
| `fetch_limit` | сколько последних писем загружать и держать в памяти |
| `mark_seen_on_open` | помечать письмо прочитанным при открытии |
| `cache_db` | путь к SQLite-базе (`~` раскрывается) |
| `socket_timeout` | таймаут сокета в секундах |

На POSIX-системах, если файл конфигурации доступен группе или другим
пользователям, при запуске выводится предупреждение с рекомендацией
`chmod 600`. На Windows используется ACL профиля пользователя.

## Клавиши

### Список писем

| Клавиша | Действие |
|---|---|
| `j` / `↓` | следующее письмо |
| `k` / `↑` | предыдущее письмо |
| `g` / `Home` | первое письмо |
| `G` / `End` | последнее письмо |
| `PgUp` / `PgDn` | на страницу вверх/вниз |
| `Enter`, `l`, `→` | открыть выбранное письмо |
| `r` | обновить заголовки с IMAP |
| `q` | выйти |

Строка списка: `[статус] [дата] | [отправитель] | [тема]`, где `*` — непрочитанное
письмо, пробел — прочитанное. Выбранная строка выделена `A_REVERSE`.

### Просмотр письма

| Клавиша | Действие |
|---|---|
| `j` / `↓` | на строку вниз |
| `k` / `↑` | на строку вверх |
| `Space` / `PgDn` | на страницу вниз |
| `b` / `PgUp` | на страницу вверх |
| `n` | следующее письмо (без возврата к списку) |
| `p` | предыдущее письмо |
| `q`, `h`, `←`, `Esc` | вернуться к списку |

Внизу показываются диапазон видимых строк, процент и подсказка по клавишам.
Заголовок письма (`From`, `To`, `Date`, `Subject`, при наличии
`[Attachments present]`) закреплён сверху и не прокручивается вместе с телом.

## Как это устроено

### Кэш и сеть

- Для списка используется `UID SEARCH ALL` (последние `fetch_limit` UID) и
  `UID FETCH ... (BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)] FLAGS)`.
  Полные письма (`RFC822`) для списка не скачиваются.
- Тело загружается только при открытии: `BODY.PEEK[]`, если
  `mark_seen_on_open=false`, и `BODY[]`, если `true`.
- Заголовки и тела сохраняются в SQLite; при повторном открытии тело берётся
  из кэша без обращения к сети, даже если клиент онлайн.
- `upsert_headers` не перезаписывает уже сохранённые тело и флаг вложений.
- В памяти одновременно находится не более `fetch_limit` заголовков и одно
  тело (текущее письмо).
- При `mark_seen_on_open=true` уже закэшированное письмо помечается
  прочитанным локально без сетевого запроса. При первой загрузке тела
  сервер помечается через `BODY[]`.

### Платформы и зависимости

- **Linux / antiX:** только стандартная библиотека Python, включая `curses`.
- **Windows:** `windows-curses>=2.4.2` (колёса для Python 3.9–3.11) —
  единственная сторонняя runtime-зависимость, и только на Windows. Она
  ставится автоматически при `uv sync` по маркеру
  `sys_platform == 'win32'`. Пакет основан на PDCurses, поддерживает
  широкие символы и принудительно использует UTF-8, поэтому русский текст в
  списке и теле письма отображается корректно.
- Сборкой пакета занимается `uv_build`; это инструмент сборки, а не
  runtime-зависимость.
- Кроссплатформенный код UI вызывает только стандартный API `curses`
  (`addnstr`, `getch`, `timeout`, `KEY_RESIZE` и т. п.). Если модуль
  `curses` недоступен, выводится подсказка про `uv sync` / `windows-curses`,
  а не traceback.

### Безопасность и устойчивость

- `ssl.create_default_context()`: проверка сертификата и имени хоста.
- Таймаут сокета применяется к подключению и операциям; при обрыве соединения
  выполняется одна попытка переподключения, затем показывается понятная
  ошибка.
- Заголовки и тела очищаются от ANSI escape-последовательностей, C0/C1,
  bidi- и zero-width-символов; переводы строк в заголовках сворачиваются.
- MIME-парсер устойчив к битым encoded-word, неизвестным кодировкам,
  повреждённому base64, пустым и вложенным частям. Для пустого письма
  показывается `(empty body)`, для пустой темы — `(no subject)`.
- Вложения только определяются (по `Content-Disposition: attachment` или
  наличию имени файла), но не сохраняются и не декодируются.
- Ошибки сети/кэша отображаются в верхней строке; при сбое сохранения списка
  старые данные остаются на месте.
- SQLite-база создаётся с правами `0600` (best effort) в каталоге
  `~/.cache/pymail-lite/`; письма не покидают машину.
- На не-UTF-8 терминале непредставимые символы заменяются на `?`; интерфейс
  использует только ASCII-оформление.

## Структура проекта

```text
py-email-client/
├── pyproject.toml       # uv-проект: Python 3.9–3.11, зависимости, entry points
├── uv.lock              # зафиксированные версии зависимостей
├── .python-version      # версия Python для uv (3.11)
├── src/py_email_client/ # каноническая реализация (uv-пакет)
│   ├── __init__.py
│   ├── __main__.py
│   ├── main.py          # CLI, жизненный цикл, очистка ресурсов
│   ├── config.py        # config.json, пароль из env/getpass
│   ├── imap_client.py   # IMAP4_SSL, UID-поиск, заголовки, тела
│   ├── parser.py        # MIME/заголовки, HTML→текст, санитизация
│   ├── parser_loader.py # совместимость со старым загрузчиком parser
│   ├── cache.py         # SQLite-кэш заголовков и тел
│   └── ui_curses.py     # контроллер (без curses) + curses-интерфейс
├── main.py              # запуск `python3 main.py`; shim к пакету
├── cache.py, config.py, imap_client.py, parser.py, parser_loader.py,
│   ui_curses.py         # compat-shims: импорт возвращает модуль пакета
├── config.example.json
├── README.md
├── LICENSE
└── tests/               # unittest-тесты, без внешней сети
```

Корневые `*.py` — тонкие совместимые обёртки: они добавляют `src` в
`sys.path` и подменяют себя настоящим модулем `py_email_client.*`. Поэтому
работают и старые команды вида `python3 main.py`, и импорты
`from parser import extract_body` / `import imap_client` в существующих тестах.
Канонический код при этом живёт в одном месте — `src/py_email_client/`.

`parser.py` внутри пакета импортируется как `py_email_client.parser`, поэтому
встроенный устаревший модуль `parser` в Python 3.9 не может его перекрыть.
`parser_loader.load_parser_module()` остаётся совместимым помощником для
старого кода и возвращает пакетный модуль.

Entry points в `pyproject.toml`:

```toml
[project.scripts]
py-email-client = "py_email_client.main:main"
pymail-lite = "py_email_client.main:main"
```

## Тесты

```sh
uv run python -m unittest discover -s tests -v
```

Без uv на Linux:

```sh
python3 -m unittest discover -s tests -v
```

Тесты не обращаются к внешним серверам и не требуют реального терминала:
IMAP-ответы имитируются, есть также сквозной тест через настоящий `imaplib`
к мини-серверу на `127.0.0.1`, а curses-рендерер проверяется через небольшой
встроенный эмулятор экрана. Покрыты парсер, кэш, конфиг, IMAP-клиент,
контроллер, клавиатурные сценарии, прокрутка, изменение размера и не-UTF-8
вывод.

## Ограничения MVP

- только чтение: отправки, удаления и управления папками нет;
- вложения не сохраняются;
- за один запуск используется один ящик (`--mailbox` / `mailbox`);
- обновление списка ручное (`r`), IDLE/push не поддерживается;
- имена ящиков и логины с не-ASCII символами не поддерживаются (IMAP требует
  modified UTF-7; в MVP его нет);
- офлайн доступны только те письма, чьи тела уже были загружены ранее.

## Проверенная совместимость

- Код и тесты проходят на Python 3.9.25, 3.10.22 и 3.11.15.
- uv-окружение на Python 3.11.15 с `windows-curses 2.4.2` проверено под
  Windows: `uv sync`, `uv run pymail-lite`, `uv run py-email-client`,
  `uv run python -m py_email_client` и тесты.
- Реальный curses-интерфейс под Windows проверялся в псевдоконсоли (ConPTY):
  запуск, список писем, открытие письма, кириллица, прокрутка, изменение
  размера окна и выход.
- На Linux под настоящим `curses` запуск следует проверить на целевом
  устройстве; сторонних зависимостей там не требуется.

Целевой объём памяти — менее 40 МБ: приложение не держит в памяти тела всех
писем.
