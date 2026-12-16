# FunPay Parser — асинхронный парсер и SQLite-first движок аналитики FunPay

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue?style=for-the-badge&logo=python" alt="Python Version" />
  <img src="https://img.shields.io/badge/Engine-curl--cffi_TLS_Impersonate-orange?style=for-the-badge" alt="curl-cffi" />
  <img src="https://img.shields.io/badge/Storage-SQLite_WAL_%2B_Raw_Gzip_Lake-blueviolet?style=for-the-badge" alt="Storage" />
  <img src="https://img.shields.io/badge/Typing-mypy_strict_%2B_ruff-brightgreen?style=for-the-badge" alt="Typing" />
  <img src="https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/W1bbex/459f378489d53b17ac5961f94e7a5184/raw/funpay-parser.json&style=for-the-badge&logo=pytest" alt="Pytest" />
  <img src="https://img.shields.io/badge/License-MIT-green?style=for-the-badge" alt="License" />
</p>

**FunPay Parser** (`funpay_parser`) — асинхронный парсер профилей, лотов, отзывов и заказов **FunPay** с единым **SQLite WAL** хранилищем, строгой слоистой архитектурой и без промежуточных JSON/TXT файлов состояния.

---

## 🛠 Технологический стек

| Слой | Технологии и контракты |
| :--- | :--- |
| **`domain/`** | Чистые immutable DTO (`dataclass(frozen=True, slots=True)`), денежная математика в копейках/центах (`Decimal`), корзины округления FunPay и UTC-таймстампы (`zero I/O`) |
| **`storage/`** | **SQLite WAL** (`PRAGMA foreign_keys = ON`, миграции `001`–`006`), репозитории (`RunsRepository`, `SellersRepository`, `OrdersRepository`, `ProxyHealthRepository`, `AnalyticsQueries`), `RawLake` (gzip + SHA-256) для сырых HTML/MHTML захватов |
| **`collectors/`** | `curl_cffi` TLS-impersonation, [`funpayparsers`](https://github.com/funpayhub/funpayparsers), `BeautifulSoup4`, MIME/MHTML декодер — чистые коллекторы за `Protocol`-ами (`ProfileScraper`, `QueueSource`, `ProxyRanker`) без записи на диск |
| **`services/`** | `ScrapeService`, `ImportService`, `ExportService` (opt-in JSON/CSV), DI-контейнер `AppServices.from_settings(...)` |
| **`ui/`** | Единый CLI `funpay-parser` и тонкий TUI на `Rich` с отменяемым `async_input` |
| **Качество и CI** | `pytest`, `ruff` (`E/W/F/UP/B/ASYNC`), `mypy --strict` (Windows + Linux, Python 3.10–3.13) |

---

## 🏗️ Архитектура

```mermaid
flowchart TD
    UI["ui (cli.py, tui/menu.py, tui/views.py)"] -->|"вызывает use-cases и рендерит DTO"| SVC["services (ScrapeService, ImportService, ExportService)"]
    SVC -->|"оркестрирует через Protocol"| COL["collectors (FunPayScraper, RmtHubCollector, own_orders, proxies)"]
    SVC -->|"читает/пишет в транзакциях"| STG["storage (Database WAL, RawLake, Repositories)"]
    STG -->|"зависит только от моделей и Settings"| DOM["domain (models, money, lot_filter, time_utils)"]
    COL -->|"возвращает чистые модели"| DOM
    SVC --> DOM
    UI -->|"использует только DTO"| DOM
    CFG["config.py (Settings)"] --> STG
    CFG --> SVC
```

### Ключевые инварианты

1. **SQLite WAL — единственный источник истины.** Очереди запусков (`scrape_runs`, `scrape_run_items`, `scrape_run_failed_pages`), состояние прокси (`proxy_health`), снимки (`raw_snapshots`, `lot_snapshots`, `reviews`, `snapshot_candidate_lots`) и собственные заказы (`own_orders`) хранятся в одной транзакционной БД без промежуточных JSON/TXT файлов состояния.
2. **Честная изоляция запусков и возраста данных.** Сводка запуска выбирает только снимки конкретного `run_id`, фиксирует сколько снимков собрано заново и сколько переиспользовано по возрасту, а также показывает точный диапазон времени `collected_at`.
3. **Wheel-safe конфигурация (`config.py`).** При запуске из локального репозитория данные хранятся в `<repo>/data/`, при установке пакетом (`pip install .`) — в системной пользовательской директории (`%LOCALAPPDATA%\funpay-parser` на Windows, `~/.local/share/funpay-parser` на Linux, `~/Library/Application Support/funpay-parser` на macOS).

---

## 🧠 Reverse Lot Matching Engine

В публичных отзывах FunPay нет прямой ссылки на купленный лот — отображается округлённая сумма сделки и категория. Модуль `domain/lot_filter.py` сопоставляет категории и фильтрует лоты-кандидаты:

* **Ступенчатые корзины округления (`get_review_interval`)**: шаг 10 (< 100), шаг 100 (< 1000) и шаг 1000 (>= 2000) с пограничными окнами `[95, 150)` и `[950, 1500)`.
* **Точные некруглые суммы (`is_exact_candidate`)**: проверка делимости суммы отзыва на цену лота.
* **Кратность количества (`is_candidate`)**:

```math
\begin{aligned}
\text{quantity}_{\min} &= \max\left(1,\ \left\lceil \frac{\text{lower}}{\text{price}_{\text{lot}}} \right\rceil\right) \\
\text{is\_candidate} &= (\text{price}_{\text{lot}} \cdot \text{quantity}_{\min}) < \text{upper}
\end{aligned}
```

---

## 📦 Быстрый старт

### Вариант 1: Запуск в один клик (Windows)

Запустите **`run.bat`** — скрипт создаст `.venv`, установит пакет из `pyproject.toml` и откроет интерактивное TUI-меню:

```text
  1. Запуск полного сбора рынка (RMTHub -> FunPay -> SQLite)
  2. Аналитика рынка (последний запуск / вся база / экспорт)
  3. Быстрый парсинг / просмотр одного продавца по ID
  4. Прокси: калибровка и управление proxies.txt
  0. Выход
```

### Вариант 2: Установка и CLI

```powershell
git clone https://github.com/W1bbex/funpay-parser.git
cd funpay-parser
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# Интерактивное TUI-меню
.\.venv\Scripts\python.exe -u main.py
```

Основные команды CLI (`funpay-parser` или `python -m funpay_parser`):

```powershell
# Инициализировать схему и миграции SQLite
funpay-parser init-db

# Спарсить очередь топ-продавцов с RMTHub (или конкретных продавцов)
funpay-parser scrape --rmthub --target 200 --max-age-hours 24
funpay-parser scrape --seller 12345 --seller https://funpay.com/users/67890/

# Показать карточку продавца или сводку рынка (глобально / по run_id)
funpay-parser seller 12345
funpay-parser market --latest-run

# Импортировать локальные HTML-профили и MHTML/HTML собственных заказов
funpay-parser import-profile --file profile.html
funpay-parser import-orders --file orders.mhtml --allow-partial

# Опциональный экспорт отчёта в JSON или CSV
funpay-parser export --type market --format json --out market.json
funpay-parser export --type market --format csv --out market.csv
funpay-parser export --type seller --seller-id 12345 --out seller_12345.json

# Проверить и откалибровать прокси из proxies.txt в таблицу proxy_health
funpay-parser proxies --calibrate
```

### Конфигурация (`.env`)

При необходимости скопируйте `.env.example` в `.env`. Относительные пути в `.env` разрешаются относительно каталога файла `.env`:

- `FUNPAY_DATA_DIR` — корень данных (БД, `raw/`, `logs/`)
- `FUNPAY_DB_PATH` — явный путь к файлу SQLite
- `FUNPAY_PROXIES_FILE` — путь к входному списку прокси `proxies.txt`
- `FUNPAY_MAX_CONCURRENCY` — лимит параллельных воркеров скрапинга
- `FUNPAY_SQLITE_TIMEOUT_S` — таймаут ожидания блокировок SQLite

---

## 🧪 Тестирование и проверки качества

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff check --select B,ASYNC src tests main.py
.\.venv\Scripts\python.exe -m mypy --strict src/funpay_parser
```

---

## 🤝 Благодарности

* **[funpayhub/funpayparsers](https://github.com/funpayhub/funpayparsers)** — парсинг HTML-страниц и отзывов FunPay на базе `Selectolax`.
* **[RMTHub](https://rmthub.com)** — открытый рейтинг топ-продавцов.

## 👤 Автор

* Разработчик: **W1bbex** ([@w1bbex](https://t.me/w1bbex))
* Сайт: [https://w1bbex.ru](https://w1bbex.ru)
* GitHub: [@W1bbex](https://github.com/W1bbex)

## 📄 Лицензия

Проект распространяется под открытой лицензией [MIT License](LICENSE).
