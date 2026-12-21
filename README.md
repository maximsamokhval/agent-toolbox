# Agent Toolbox

Автономные CLI-инструменты для AI-агентов: меньше шума в контексте, больше проверяемых результатов.

Один Python-файл можно перенести в любой проект и запустить через `uv run`. Каждый инструмент сам объявляет зависимости (PEP 723), содержит справку с примерами и сообщает результат короткой строкой или JSON. Общая виртуальная среда и ручная установка пакетов не нужны.

## Быстрый старт

| Инструмент | Назначение | Команда |
| :--- | :--- | :--- |
| [check_bsl.py](scripts/check_bsl.py) | Диагностика и форматирование 1С/BSL | `uv run scripts/check_bsl.py check src` |
| [pdf_to_md.py](scripts/pdf_to_md.py) | Преобразование PDF в Markdown | `uv run scripts/pdf_to_md.py report.pdf` |

**Требования:** [uv](https://docs.astral.sh/uv/getting-started/installation/), Python 3.11–3.14 для PDF (BSL: 3.11+), совместимая Java для BSL Language Server (проверено на Java 21). `uv` подбирает Python и устанавливает Python-зависимости при первом запуске. Для получения зависимостей и нового JAR нужен интернет.

```bash
git clone https://github.com/maximsamokhval/agent-toolbox.git
cd agent-toolbox
uv run scripts/check_bsl.py --help
uv run scripts/pdf_to_md.py --help
```

## 01 · BSL — проверка и форматирование

По умолчанию диагностика не изменяет исходники. Отчёт ограничен наиболее важными сообщениями, отсортированными по серьёзности и позиции.

```bash
# Проверка (только ошибки)
uv run scripts/check_bsl.py check src

# Включить предупреждения, показать максимум 10 сообщений
uv run scripts/check_bsl.py check src --level Warning --max-findings 10

# Форматировать каталог или один файл — исходники меняются!
uv run scripts/check_bsl.py format src
uv run scripts/check_bsl.py format src/Module.bsl

# Справка по конкретной команде
uv run scripts/check_bsl.py format --help
```

Пример диагностического вывода:

```text
Module.bsl:23:5 [UnreachableCode] Исправьте алгоритм, т.к. этот код никогда не будет исполнен
```

Пример форматирования:

```text
OK: format; изменено: 2/2
```

| Код | Значение |
| :---: | :--- |
| 0 | Диагностика чистая на выбранном уровне или форматирование успешно |
| 1 | Найдены диагностики |
| 2 | Проверка не выполнена: ошибка аргументов, Java, JAR или движка |

Форматирование обращается к штатному LSP-форматтеру BSL LS, а не исправляет диагностики. После изменения файлов проверь `git diff` и повтори `check`. При ошибке записи возможны частичные изменения. Статический анализ не доказывает корректность бизнес-логики.

### Кеш и воспроизводимость

Скрипт проверяет Java, загружает последний стабильный JAR из [релизов BSL Language Server](https://github.com/1c-syntax/bsl-language-server/releases/latest) и проверяет SHA-256. Жёстко заданного номера версии нет.

```bash
# Первый запуск с общим локальным кешем
uv run scripts/check_bsl.py check src --cache-dir .cache/bsl

# Повторный запуск без обращений к GitHub
uv run --offline scripts/check_bsl.py check src --cache-dir .cache/bsl --no-install

# Явная доверенная версия движка
uv run scripts/check_bsl.py check src --jar path/to/bsl-language-server-exec.jar --no-install
```

`--java PATH` переопределяет путь к Java. `--timeout` ограничивает работу движка, `--debug` показывает короткий хвост его лога в stderr. Для полностью офлайн-запуска сначала прогрей кеш `uv`. Чтобы скрыть служебные сообщения установки `uv` при первом запуске, используй `uv run --quiet`.

## 02 · PDF → Markdown

[Microsoft MarkItDown](https://github.com/microsoft/markitdown) извлекает текст из локального PDF. Документ сохраняется в Markdown, а консоль содержит только путь и размер. Это удобно для агента: сначала конвертировать, затем читать нужные фрагменты.

```bash
# report.pdf → report.md
uv run scripts/pdf_to_md.py report.pdf

# Явная папка назначения
uv run scripts/pdf_to_md.py "docs/Отчёт.pdf" -o "output/Отчёт.md"

# Компактный JSON
uv run scripts/pdf_to_md.py report.pdf --json

# Перезаписать результат только по явной команде
uv run scripts/pdf_to_md.py report.pdf --force

# Большой документ
uv run scripts/pdf_to_md.py report.pdf --timeout 300
```

Пример вывода:

```text
OK: "/path/to/report.md" | chars: 116 | bytes: 193
```

| Код | Значение |
| :---: | :--- |
| 0 | Markdown создан |
| 1 | Текст не извлечён: возможен скан без OCR |
| 2 | Ошибка входного файла, конвертации или записи |

Используется MarkItDown с PDF-зависимостями и без плагинов, API-ключей или облачного OCR. Сохранение сложных таблиц и исходного макета не гарантируется. Не подменяй отсутствующий текст предположением: для сканов нужен OCR.

## Структура

```text
agent-toolbox/
├── AGENTS.md            # контракт работы AI-агентов
├── README.md            # каталог и примеры
├── scripts/
│   ├── check_bsl.py      # диагностика и форматирование
│   └── pdf_to_md.py      # локальное преобразование PDF
└── tests/
    ├── fixtures/        # синтетические входные данные
    ├── test_check_bsl.py
    └── test_pdf_to_md.py
```

## Проверка

Тесты используют стандартный `unittest`, запускают реальные CLI-команды через `uv`, создают временные рабочие копии и проверяют результаты. Для BSL нужна совместимая Java; первый запуск скачивает JAR и Python-зависимости. Для полностью локальной проверки можно задать переменную окружения `BSL_TEST_JAR` с путём к уже проверенному JAR.

```bash
uvx ruff check scripts tests
uvx ruff format --check scripts tests
uv run --no-project python -m unittest discover -s tests -v
```

## Добавление инструмента

1. Один автономный файл в `scripts/`; зависимости в PEP 723.
2. Добавь `--help` с примерами, кодами выхода и явными побочными эффектами.
3. Ограничь вывод. Большие результаты сохраняй в файл; ошибки выводи в stderr.
4. Добавь тест успешного результата и тест отказа. Для изменяющих операций проверяй повторный запуск и границы изменений.
5. Добавь строку в каталог README.

Версии инструментов можно переносить между Windows, macOS и Linux. Нативные интеграционные тесты первоначальной версии выполнены на Linux; не считать это доказательством совместимости каждой ОС.
