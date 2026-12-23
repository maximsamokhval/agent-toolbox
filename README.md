# Agent Toolbox

Автономні CLI-інструменти для AI-агентів: менше шуму в контексті, більше перевірюваних результатів.

Кожен Python-скрипт можна перенести в інший проєкт і запустити через `uv run`. Залежності описані у файлі (PEP 723), довідка містить приклади команд, а результат виводиться стислим рядком або JSON. Спільне віртуальне середовище та ручне встановлення пакетів не потрібні.

## Швидкий старт

| Інструмент | Призначення | Команда |
| :--- | :--- | :--- |
| [check_bsl.py](scripts/check_bsl.py) | Діагностика та форматування 1С/BSL | `uv run scripts/check_bsl.py check src` |
| [v8_archive.py](scripts/v8_archive.py) | Розпаковка та збірка контейнерів 1С | `uv run scripts/v8_archive.py extract report.epf output/report` |
| [pdf_to_md.py](scripts/pdf_to_md.py) | Перетворення PDF на Markdown | `uv run scripts/pdf_to_md.py report.pdf` |
| [update_bsl_indexer.py](scripts/update_bsl_indexer.py) | Оновлення Code Index MCP та переіндексація (Windows) | `uv run scripts/update_bsl_indexer.py --help` |

**Вимоги:** [uv](https://docs.astral.sh/uv/getting-started/installation/), Python 3.11–3.14 для PDF (BSL: 3.11+), сумісна Java для BSL Language Server (мінімум залежить від JAR; з 1.1.0-rc.12 потрібна Java 25+). `uv` підбирає Python і встановлює Python-залежності під час першого запуску. Для отримання залежностей та нового JAR потрібен інтернет.

```bash
git clone https://github.com/maximsamokhval/agent-toolbox.git
cd agent-toolbox
uv run scripts/check_bsl.py --help
uv run scripts/pdf_to_md.py --help
uv run scripts/v8_archive.py --help
# Лише Windows: оновлення Code Index MCP
uv run scripts/update_bsl_indexer.py --help
```

## Toolbox: інструкція для AI-агента

Скопіюй цей блок у завдання для агента або в `AGENTS.md` свого проєкту.

```text
Використовуй Agent Toolbox для перевірки BSL, читання PDF, роботи з контейнерами 1С та обслуговування локального Code Index MCP у Windows.

1. Перевір наявність git та uv (git --version, uv --version).
   Якщо uv відсутній, скористайся офіційною інструкцією:
   https://docs.astral.sh/uv/getting-started/installation/

2. З кореня робочого проєкту виконай:
   git clone https://github.com/maximsamokhval/agent-toolbox.git .tools/agent-toolbox

   Якщо Toolbox уже встановлено, використовуй наявну копію.
   Не додавай каталог .tools/agent-toolbox, кеші чи робочі дані до Git.

3. Залишайся в корені робочого проєкту. Перед першим запуском
   прочитай --help потрібного скрипту. Заміни src і report.pdf
   на фактичні шляхи до файлів проєкту.

   Діагностика BSL (потрібна сумісна Java):
   uv run .tools/agent-toolbox/scripts/check_bsl.py check src

   Форматування BSL (лише за потреби, змінює код):
   uv run .tools/agent-toolbox/scripts/check_bsl.py format src/Module.bsl

   Перетворення PDF на Markdown:
   uv run .tools/agent-toolbox/scripts/pdf_to_md.py report.pdf

   Розпаковка та збірка контейнерів 1С (нові шляхи):
   uv run .tools/agent-toolbox/scripts/v8_archive.py extract report.epf source
   uv run .tools/agent-toolbox/scripts/v8_archive.py build source rebuilt.epf

   Перевірка оновлення Code Index MCP (лише Windows, без зупинки демона):
   uv run .tools/agent-toolbox/scripts/update_bsl_indexer.py --exe "C:\tools\bsl-indexer.exe" --home "C:\tools\code-index" --check-only

   Заміни --exe та --home на фактичні шляхи. Для встановлення нової
   версії прибери --check-only лише після погодження вікна обслуговування.
   Скрипт бере шляхи з daemon.toml; окремо index --force запускати не потрібно.

4. Аналізуй стислий результат і код виходу:
   0 — операція успішна;
   1 — діагностичні зауваження BSL або PDF без видобутого тексту;
   2 — помилка виконання; не вважай перевірку успішною.

5. Виправляй лише причину відмови або релевантні зауваження.
   Після зміни BSL перевір git diff і повтори check.
   Читай потрібні фрагменти Markdown, а не весь документ.
   Перевіряй бізнес-логіку окремими тестами.
```

Перший запуск через `uv run` потребує мережі для завантаження залежностей та, для BSL, JAR. Ручне встановлення Python-пакетів не потрібне.

## 01 · BSL: перевірка та форматування

Діагностика не змінює вихідні файли. Звіт містить найважливіші повідомлення, відсортовані за рівнем важливості та позицією.

```bash
# Перевірка (лише помилки)
uv run scripts/check_bsl.py check src

# Додати попередження, показати щонайбільше 10 повідомлень
uv run scripts/check_bsl.py check src --level Warning --max-findings 10

# Форматувати каталог або один файл (змінює вихідні файли!)
uv run scripts/check_bsl.py format src
uv run scripts/check_bsl.py format src/Module.bsl

# Довідка щодо конкретної команди
uv run scripts/check_bsl.py format --help
```

Приклад формату діагностики:

```text
Module.bsl:23:5 [UnreachableCode] Исправьте алгоритм, т.к. этот код никогда не будет исполнен
```

Приклад форматування:

```text
OK: format; змінено: 2/2
```

| Код | Значення |
| :---: | :--- |
| 0 | Немає зауважень на обраному рівні або форматування успішне |
| 1 | Знайдено діагностичні зауваження |
| 2 | Перевірку не виконано: помилка аргументів, Java, JAR або рушія |

Форматування використовує штатний LSP-форматер BSL LS і не виправляє діагностичні зауваження. Після зміни файлів перевір `git diff` та повтори `check`. У разі помилки запису можливі часткові зміни. Статичний аналіз не доводить коректність бізнес-логіки. Повідомлення самого скрипту українською; синтаксис BSL і оригінальні повідомлення рушія не перекладаються.

### Кеш і відтворюваність

Скрипт завантажує останній стабільний JAR з [релізів BSL Language Server](https://github.com/1c-syntax/bsl-language-server/releases/latest) і перевіряє SHA-256. Номер версії не задано жорстко.

Перед запуском скрипт визначає мінімальну Java за байткодом JAR (зокрема класами застосунку Spring Boot), а не за назвою релізу. Стабільний JAR працює із сумісною старішою Java; 1.1.0-rc.12 потребує Java 25+. Автоматично обирається сумісна встановлена Java з JAVA_HOME, PATH або типових каталогів JDK. Якщо її немає, скрипт повертає код 2 і точну вимогу до Java; системну Java не змінює та не встановлює без явної дії користувача.

```bash
# Перший запуск зі спільним локальним кешем
uv run scripts/check_bsl.py check src --cache-dir .cache/bsl

# Повторний запуск без звернення до GitHub
uv run --offline scripts/check_bsl.py check src --cache-dir .cache/bsl --no-install

# Явна довірена версія рушія
uv run scripts/check_bsl.py check src --jar path/to/bsl-language-server-exec.jar --no-install
```

`--java PATH` задає конкретну Java без автоматичного підбору. Наприклад, для локального перевіреного JAR RC12:

```bash
uv run scripts/check_bsl.py check src --jar path/to/bsl-language-server-1.1.0-rc.12-exec.jar --java path/to/jdk-25/bin/java --no-install
```

`--timeout` обмежує час роботи рушія, `--debug` показує короткий фрагмент журналу в stderr. Для повністю автономного запуску без мережі спочатку підготуй кеш `uv`. Щоб приховати службові повідомлення встановлення під час першого запуску, використовуй `uv run --quiet`.

## 02 · PDF → Markdown

[Microsoft MarkItDown](https://github.com/microsoft/markitdown) видобуває текст із локального PDF. Документ зберігається у Markdown, а консоль містить лише шлях і розмір. Агент спочатку перетворює документ, потім читає потрібні фрагменти.

```bash
# report.pdf → report.md
uv run scripts/pdf_to_md.py report.pdf

# Явний шлях до результату
uv run scripts/pdf_to_md.py "docs/Звіт.pdf" -o "output/Звіт.md"

# Стислий JSON
uv run scripts/pdf_to_md.py report.pdf --json

# Перезаписати результат лише за явною командою
uv run scripts/pdf_to_md.py report.pdf --force

# Великий документ
uv run scripts/pdf_to_md.py report.pdf --timeout 300
```

Приклад виводу:

```text
OK: "/path/to/report.md" | символів: 116 | байтів: 193
```

| Код | Значення |
| :---: | :--- |
| 0 | Markdown створено |
| 1 | Текст не видобуто: можливе скановане зображення без OCR |
| 2 | Помилка вхідного файла, перетворення або запису |

Використовується MarkItDown із PDF-залежностями, без плагінів, API-ключів або хмарного OCR. Збереження складних таблиць і початкового макета не гарантоване. Не підмінюй відсутній текст припущенням: для сканів потрібен OCR.

## 03 · 1С: розпаковка та збірка контейнерів

[v8unpack](https://github.com/saby-integration/v8unpack) 1.2.15 (MIT) читає CF, CFE, EPF і ERF без встановленої платформи 1С. Пакет містить `src/` (JSON, BSL та ресурси), можливі відносні include поруч із ним і `.v8-archive.json` із версією рушія та типом контейнера. Це **не** XML конфігуратора.

```bash
uv run scripts/v8_archive.py extract report.epf source --json
uv run scripts/check_bsl.py check source
uv run scripts/v8_archive.py build source rebuilt.epf
uv run scripts/v8_archive.py extract app.cf app-source --timeout 600 --processes 2
```

Консоль: `OK: Розпаковано ".../source" | BSL: 6 | JSON: 13 | інші: 1`. Код 0 — результат створено; 2 — помилка. `--json` повертає типізований результат; `--debug` додає до восьми рядків журналу рушія в stderr. Перший запуск потребує мережі для uv; далі можна запускати з підготовленим кешем через `uv run --offline`.

- Результат має бути новим, батьківський каталог — наявним. Вхідні файли не перезаписуються. Не запускай паралельні операції на одному шляху.
- Збірка повторно розпаковує контейнер і порівнює склад файлів та SHA-256 вмісту (крім службових заголовків `src/Configuration.json`, `src/ConfigurationExtension.json`, у яких рушій генерує версії та хеші). Це не доводить коректність заголовків чи працездатність у 1С. Перевіряй у тестовій базі перед застосуванням. Інші відмінності JSON блокують збірку; після перевірки причини можна явно використати `--allow-metadata-drift`. JSON-звіт показує кількість і до 10 шляхів змінених метаданих. Відмінності BSL, ресурсів або складу файлів завжди блокують публікацію.
- Не видаляй маніфест із пакета: при збірці перевіряється точна версія рушія та тип контейнера. Для звичайного дерева v8unpack без маніфесту джерело має бути самодостатнім.
- Працюй тільки з довіреними файлами в ізольованому робочому середовищі. Рушій може обробляти відносні include, тимчасові каталоги не є захисною пісочницею. Багатопродуктові індекси не підтримуються. Не додавай робочі контейнерні файли або розпаковані дані до публічного Git.

## 04 · Оновлення Code Index MCP у Windows

Автономний updater [Code Index MCP](https://github.com/Regsorm/code-index-mcp) перевіряє стабільний реліз GitHub. Якщо версія не змінилась, він не зупиняє демон і не перебудовує індекси. Перед новою версією перевіряє SHA-256, зберігає попередній виконуваний файл і SQLite-індекси, зупиняє тільки локальні процеси цього indexer, виконує `index <шлях> --force` послідовно для всіх `[[paths]]` у `daemon.toml`, перевіряє статистику й запускає демон.

```powershell
# Перевірити реліз без зміни файлів чи процесів
uv run scripts/update_bsl_indexer.py --exe "C:\tools\bsl-indexer.exe" --home "C:\tools\code-index" --check-only

# Оновити тільки за наявності нової стабільної версії
uv run scripts/update_bsl_indexer.py --exe "C:\tools\bsl-indexer.exe" --home "C:\tools\code-index" --log-file "C:\tools\code-index\updater.jsonl"
```

- Вбудована довідка: `uv run scripts/update_bsl_indexer.py --help`. Параметр `--timeout` задає ліміт секунд для одного індексу.
- `--daemon-timeout SECONDS` (типово 1800): очікування готовності всіх шляхів після переіндексації; перевіряється точна версія демона й перелік шляхів у JSON.
- Результат — компактний JSON; код 0 означає, що оновлення виконано, доступне або не потрібне (`status` уточнює стан), 2 — помилка.
- `--stop-orphan`: лише для виділеного виконуваного файла однієї локальної інсталяції. Якщо штатна зупинка не спрацювала, дозволяє завершити один процес `daemon run` без `daemon.json` після очікування; за наявності інших процесів (зокрема індексації) або runtime-файла аварійне завершення заборонене.
- Для щоденного запуску створіть завдання Windows Task Scheduler від імені поточного користувача: програма — повний шлях до `uv.exe`, аргументи — `run` та повний шлях до скрипту з параметрами, тригер — щодня поза робочим часом (наприклад, 03:00), пропускати запуск, якщо комп'ютер вимкнений або користувач не ввійшов у систему, та не запускати паралельні екземпляри. Перший запуск потребує інтернету.
- Під час оновлення локальні MCP-з'єднання тимчасово розриваються. Якщо клієнт не під'єднався повторно, відкрийте нову сесію. Віддалені MCP-сервери та вихідний код не змінюються.
- Зберігається остання успішна резервна копія в `CODE_INDEX_HOME/toolbox-updates`; результати невдалих спроб лишаються для перевірки. При помилці скрипт намагається відновити попередні індекси та версію. Якщо процес перервано або відкат не завершено, `pending.json` блокує наступне оновлення; перевірте резервну копію і стан демона, перш ніж прибирати маркер.
- Перевірено на Windows: реальна перевірка актуальної версії, синтетичний відкат і очікування готовності демона. Повний автоматичний цикл залежить від стану локальних процесів; не запускайте клієнти MCP під час оновлення.


## Структура

```text
agent-toolbox/
├── AGENTS.md            # правила роботи AI-агентів
├── README.md            # каталог і приклади
├── scripts/
│   ├── check_bsl.py     # діагностика та форматування
│   ├── pdf_to_md.py     # локальне перетворення PDF
│   ├── update_bsl_indexer.py # щоденне оновлення у Windows
│   └── v8_archive.py    # контейнери 1С
└── tests/
    ├── fixtures/        # синтетичні вхідні дані
    ├── test_check_bsl.py
    ├── test_bsl_java.py
    ├── test_pdf_to_md.py
    ├── test_update_bsl_indexer.py
    └── test_v8_archive.py
```


## Перевірка

Тести використовують стандартний `unittest`, запускають реальні CLI-команди через `uv`, створюють тимчасові робочі копії та перевіряють результати. Для BSL потрібна сумісна Java; перший запуск завантажує JAR і Python-залежності. Для перевірки з уже завантаженим перевіреним JAR можна задати змінну середовища `BSL_TEST_JAR` із його шляхом.

```bash
uvx ruff check scripts tests
uvx ruff format --check scripts tests
uv run --no-project --with 'pydantic>=2.10,<3' python -m unittest discover -s tests -v
```

Для реальних round-trip тестів v8unpack потрібен окремий checkout публічних тестових контейнерів upstream (не додається до Toolbox). Наприклад у Linux/macOS:

```bash
git clone https://github.com/saby-integration/v8unpack.git /tmp/v8unpack-fixtures
git -C /tmp/v8unpack-fixtures checkout deba8926fab78f67b8c362c010397a38967a2820
V8_TEST_FIXTURES=/tmp/v8unpack-fixtures/tests uv run --no-project --with 'pydantic>=2.10,<3' python -m unittest discover -s tests -p test_v8_archive.py -v
```

Без `V8_TEST_FIXTURES` запускаються негативні CLI-тести, а реальні контейнери пропускаються. У Windows задай змінну через `$env:V8_TEST_FIXTURES = 'C:\path\v8unpack-fixtures\tests'`.

## Додавання інструмента

1. Один автономний файл у `scripts/`; залежності в PEP 723.
2. Додай `--help` із прикладами, кодами виходу та явними побічними ефектами.
3. Обмеж вивід. Великі результати зберігай у файл, помилки виводь у stderr.
4. Додай тест успішного результату й тест відмови. Для операцій, які змінюють дані, перевір повторний запуск і межі змін.
5. Додай рядок до каталогу README.

Інструменти призначені для Windows, macOS і Linux; `update_bsl_indexer.py` працює лише у Windows. Нативні інтеграційні тести початкової версії виконано на Linux; updater перевірено у Windows.
