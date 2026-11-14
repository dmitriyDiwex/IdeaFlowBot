# Деплой И Сервер

## Отзывы на преподавателей: обновление существующего VPS

Обновление добавляет анонимные отзывы, поиск преподавателей, модерацию и ежедневное уведомление в 05:00 Москвы. Нужны миграции `20261025_31` и `20261025_32`. На локальном тесте выполнены автоматические проверки на SQLite и PostgreSQL 17; пользователь подтвердил ручную проверку в Telegram.

В существующей папке проекта на VPS выполните команды по порядку. Продолжайте только после успешного завершения каждой команды. Существующий серверный `.env` сохраняется; тестовые токены, базы и Windows-скрипты для этого запуска не нужны.

```bash
git pull --ff-only origin main
docker compose build collector-bot

backup_dir="data/backup_teacher_reviews_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$backup_dir"
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$backup_dir/postgres.dump"
test -s "$backup_dir/postgres.dump"

docker compose run --rm --no-deps editorial-migrate
docker compose up -d --no-deps collector-bot
docker compose exec -T collector-bot alembic current
docker compose logs --tail=100 collector-bot
```

Команды предполагают, что существующая PostgreSQL уже работает. Дамп создаётся в формате PostgreSQL custom внутри отдельной папки `data/backup_teacher_reviews_*`; проверьте успешный код завершения `pg_dump`. При ошибке резервного копирования или миграции обновление следует остановить.

Ожидаемая ревизия после миграции — `20261025_32 (head)`. `--no-deps` ограничивает пересоздание контейнером `collector-bot`; остальные сервисы и PostgreSQL продолжают работать. Этот collector содержит general-бота с панелью и подключённые сабботы, поэтому во время его перезапуска они кратковременно переподключатся к Telegram. Таблицы отзывов добавляются отдельно; существующие данные постов и расписание миграции не удаляют.

После запуска откройте `/start` в одной рабочей предложке и проверьте кнопку отзывов. В её привязанном модераторском чате команда `/teacher_reviews` должна открыть очередь. Каталог появляется отдельно для каждой подслушки; локальные тестовые отзывы на VPS не переносятся.

Перед применением обновления VPS со стороны агента не изменялся. Публикация кода в GitHub сама по себе сервер не перезапускает.

## 1. Какой Сервер Нужен

Для такой системы достаточно обычного VPS.

Минимально разумно:

- 2 vCPU
- 4 GB RAM
- 30-40 GB SSD

Если каналов много и generation используется активно, лучше 4 vCPU и 8 GB RAM.

## 2. Какие Компоненты Запускаются

Проект состоит из нескольких процессов:

- `collector-bot` — старый Telegram collector
- `editorial-api` — HTTP API для review/import/manual actions
- `editorial-mcp` — защищённый MCP endpoint для модерации через Codex
- `editorial-mcp-worker` — сохраняемая очередь подтверждённых решений и синхронизации Telegram
- `editorial-importer` — переносит новые legacy сообщения в `submissions`
- `editorial-auto-slots` — раз в минуту распределяет автопланирование каналов внутри 30-минутного окна
- `editorial-scheduler` — раскладывает approved контент по слотам
- `editorial-publisher` — публикует scheduled контент в Telegram
- `postgres` — новая editorial база
- `redis` — резерв под фоновые задачи и расширение системы

## 3. Почему Здесь Есть И SQLite, И PostgreSQL

Обновление оптимизированной MCP-модерации, миграция `20261020_30` и запуск нового
воркера описаны в [MCP_FAST_WORKFLOW.md](MCP_FAST_WORKFLOW.md).

SQLite остаётся только для старого collector-слоя.

PostgreSQL нужен для новой редакционной системы, потому что там:

- больше таблиц;
- больше индексов;
- нужен `pg_trgm` для анти-повторов;
- нужна нормальная схема для scheduler/review/paste library.

## 4. Запуск Через Docker Compose

1. Скопируй `.env.example` в `.env`
2. Заполни обязательные переменные
3. Запусти:

```bash
docker compose up --build -d
```

После этого:

- PostgreSQL и Redis поднимутся как отдельные контейнеры
- API само прогонит `alembic upgrade head`
- importer/scheduler/publisher стартуют в цикле
- collector-bot поднимется отдельно
- `./data` будет общим volume для collector/importer/publisher, поэтому legacy SQLite не разъедется по разным контейнерам

## 5. Если Хочешь Запускать Процессы Вручную

Миграции:

```bash
alembic upgrade head
```

Collector:

```bash
python main.py
```

API:

```bash
uvicorn src.editorial.api.app:app --host 0.0.0.0 --port 8080
```

Importer:

```bash
python -m src.editorial.cli import-legacy
```

Auto slots:

```bash
python -m src.editorial.cli auto-slots
```

Scheduler:

```bash
python -m src.editorial.cli sync-channel-profiles
python -m src.editorial.cli schedule
```

`editorial-auto-slots` in `docker-compose.yml` checks channels once per minute. Channels sharing the same
`auto_slots_plan_time` receive stable offsets from 0 to 25 minutes, so they do not all hit PostgreSQL at once.
The planner changes only channels with `auto_slots_enabled=true`, never plans the next day early, and skips a
channel/date after a successful plan. `editorial-scheduler` continues to run independently every five minutes.

Each scheduler pass preloads active slots, paste cooldown history, reservations, and tag rules in bulk. `EDITORIAL_SCHEDULER_COMMIT_BATCH_SIZE` controls how many database-only scheduling changes are committed together (default: `25`). This does not change slot or paste eligibility rules.

`editorial-profile-sync` in `docker-compose.yml` updates channel subscriber counts and applies subscriber-based profiles once per hour.

Publisher:

```bash
python -m src.editorial.cli publish
```

Generation:

```bash
python -m src.editorial.cli generate --channel-id 1
```

## 6. Что Важно Настроить Перед Боевым Запуском

- `BOT_API_TOKEN`
- `GENERAL_ADMIN`
- `PUBLICATION_SIGNATURE_SKIP_IF_ADMIN_BOT_USERNAME`, если подпись нужно отключать в каналах, где уже админит отдельный бот подписей
- `EDITORIAL_POSTGRES_DSN`
- `EDITORIAL_REVIEW_API_KEY`
- `EDITORIAL_MCP_TOKEN` и `EDITORIAL_MCP_WRITE_ENABLED` для MCP-модерации
- `OPENROUTER_API_KEY`, если нужен OpenRouter
- слоты публикации `channel_slots`

Рекомендуемые настройки защиты от сетевых зависаний Telegram:

```env
TELEGRAM_REQUEST_TIMEOUT_SECONDS=15
TELEGRAM_RETRY_DELAY_SECONDS=60
EDITORIAL_PUBLISHER_RETRY_BASE_SECONDS=60
EDITORIAL_PUBLISHER_RETRY_MAX_SECONDS=900
```

Без слотов scheduler ничего не запланирует, и это нормально.

Подключение агента и безопасный порядок запуска описаны в `docs/MCP_MODERATION.md`.

Если пока хочешь жить без генерации, просто выставь:

```env
EDITORIAL_GENERATION_ENABLED=false
```

## 7. Как Понять, Что Всё Работает

Порядок проверки:

1. Collector продолжает принимать сообщения.
2. Importer создаёт `submissions`.
3. Через API видно pending submissions/content items.
4. Approved item попадает в `scheduled`.
5. Publisher отправляет пост в Telegram канал.
6. В `publication_log` появляется `sent`.

## 8. Более Простой Повседневный Сценарий

После локального запуска открой в Telegram главного бота и используй `/panel`.

Что умеет панель:

- модератор:
  - импорт новых сообщений;
  - просмотр incoming submissions;
  - approve / reject / hold / publish now;
  - создание paste из submission;
  - запуск scheduler/publisher;
  - создание стандартных слотов канала.
- генеральный админ:
  - всё вышеперечисленное;
  - добавление и удаление динамических модераторов;
  - добавление и удаление сабботов кнопками.

## Восстановление пропущенных медиа в альбомах

Importer ищет отсутствующие `legacy_source + legacy_row_id`, включая пропуски ниже ранее импортированного максимального ID. В общей PostgreSQL-базе это ограниченный запрос `NOT EXISTS`; для отдельного SQLite-источника используются последовательные небольшие пачки. Старый пропуск больше не блокируется более поздним импортом или ручным одобрением.

Одобрение карточки альбома переносит всю группу из `sender_info` до создания контента. Восстановленные вложения наследуют статус, анонимность и решение уже обработанной группы. Старые одобрения и опубликованные записи не создают новые посты автоматически. Перед отправкой publisher повторно проверяет исходную группу и восстанавливает недостающие источники.

Если Telegram скопировал только часть альбома, публикация получает `failed`, контент — `hold`; ошибка содержит ID уже отправленных сообщений. Автоматический повтор подавлен, чтобы не продублировать отправленные фотографии. Такая публикация требует ручной проверки канала.

После обновления кода пересоберите общий образ и обновите процессы, использующие импорт и модерацию:

```bash
docker compose build collector-bot
docker compose up -d collector-bot editorial-importer editorial-publisher editorial-api editorial-mcp
```

Миграции для этого исправления не нужны. После запуска `editorial-importer` восстанавливает пропуски автоматически, до `EDITORIAL_IMPORT_BATCH_SIZE` записей за проход (по умолчанию 200). Для немедленного дополнительного прохода:

```bash
docker compose exec editorial-importer python -m src.editorial.cli import-legacy
```

Восстановление записей базы не изменяет уже опубликованные сообщения Telegram и не публикует их повторно.

## Дубли в очереди автослотов

При расчёте дневной сетки учитываются уникальные одобренные submission/editorial, прошедшие ту же проверку дублей опубликованного контента, что и scheduler. Повторные тексты внутри очереди и несколько записей одного Telegram-альбома дают один слот. Разные медиа с одинаковыми подписями считаются отдельными постами. Статусы дублей не изменяются автоматически.

Scheduler проверяет очередь пачками по 50 записей до первого пригодного кандидата: старые дубли больше не скрывают живые посты на следующих страницах. Настройки min_slots_per_day, allow_pastes и max_paste_per_day сохраняют свою роль. Если уникальных живых постов хватает для рассчитанной сетки, дубли не добавляют места, которые затем занимали пасты.

Исправление применяется при следующем ежедневном планировании. Уже рассчитанная сетка текущего дня автоматически не пересоздаётся. Миграций нет; после пересборки общего образа перезапустите editorial-auto-slots, editorial-scheduler и editorial-publisher (либо весь compose-стек).


## Повторный запуск сабботов

После запуска collector пишет в журнал число запущенных сабботов. Если часть
ботов пропущена из-за ошибок, главный бот отправляет список с причинами в личку
пользователю из `GENERAL_ADMIN`.

Дождитесь завершения запуска и выполните нужную команду на VPS из папки проекта.

```bash
docker compose exec -T collector-bot python -m src.subbot_control status
docker compose exec -T collector-bot python -m src.subbot_control retry @имя_бота
docker compose exec -T collector-bot python -m src.subbot_control retry --all
```

В `retry` можно передать несколько username через пробел. Команда запускает
сабботов из сохранённых привязок в текущем процессе collector. После успешного
запуска саббот исчезает из списка `status`. Проверьте ответ на `/start` в его личном
чате. Если запуск снова завершился ошибкой, `status` покажет последнюю причину.

## Общие баны предложек

Общий бан сохраняется в существующей таблице banned_user с id_channel=0 и bot_id=0. Проверка входящих сообщений учитывает как бан текущего канала, так и общий бан пользователя, поэтому вновь подключённые предложки сразу применяют общие баны. Общий разбан удаляет все строки banned_user для этого Telegram user ID. Изменения схемы и миграции не требуются. Для обновления интерфейса и проверки входящих пересоберите общий образ и перезапустите collector-bot.


## Данные автора в карточках предложек

Кнопка автора показывает username (либо @None при отсутствии тэга), Telegram ID и имя. Она работает в исходной карточке, после одобрения, отклонения и публикации. В карточке слота отдельная кнопка автора сохраняется даже при ошибке получения профиля; кнопка модератора показывает данные модератора. Если профиль Telegram временно недоступен, обработчик всё равно выводит сохранённый в кнопке ID и явно обозначает недоступные данные.

Миграций нет. Для обновления обработчиков и формирования итоговых карточек пересоберите общий образ и перезапустите collector-bot и editorial-publisher.

## Ежедневная статистика в Google Таблице

После завершения ежедневного обновления подписчиков в 02:00 по Москве
`collector-bot` автоматически сохраняет статистику пабликов в Google Таблицу.
Отдельного расписания или процесса для выгрузки не требуется.

1. В [Google Cloud Console](https://console.cloud.google.com/) создай проект,
   включи Google Sheets API и создай сервисный аккаунт с JSON-ключом.
2. В целевой таблице открой «Настройки доступа» и добавь адрес `client_email`
   из JSON-ключа с ролью «Редактор».
3. Сохрани ключ на сервере в `./data/google-service-account.json`. Этот файл
   доступен контейнеру через существующий volume `./data:/app/data`.
   Ключ с таким именем исключён из Git и сборки Docker.
4. Добавь в серверный `.env`:

   ```dotenv
   STATISTICS_GOOGLE_SPREADSHEET_ID=1tIM8X0xYeSfACBk2lDakgoR39CBhM2y8lnWgAWtSat4
   STATISTICS_GOOGLE_CREDENTIALS_FILE=/app/data/google-service-account.json
   ```

   При запуске без Docker укажи путь к JSON-ключу на этой машине.
5. Собери обновлённый образ и перезапусти collector:

   ```bash
   docker compose up -d --build collector-bot
   ```

Экспорт включён, когда заданы обе переменные. Если задан ID таблицы, но нет пути
к ключу, бот пишет предупреждение о выключенной выгрузке при старте.

Каждый день создаётся лист `Статистика ГГГГ-ММ-ДД` с шестью колонками,
сортировкой по числу подписчиков, цветами групп, фильтром и закреплённой шапкой.
Изменение подписчиков и количество сообщений в предложку считаются за 7 дней,
как в Excel-выгрузке с периодом по умолчанию; необработанные сообщения — за всё
время. Дата листа определяется по Москве после завершения обновления.

Хранятся листы за текущую дату и предыдущие 29 календарных дней. При успешной
выгрузке бот удаляет более старые листы, помеченные служебными метаданными
`ideaflow_channel_statistics_date`. Остальные листы не удаляются.
Повторная выгрузка за ту же дату обновляет уже созданный лист, в том числе
после его переименования. Если название нового листа занято листом без этой
метки, выгрузка завершается ошибкой, не перезаписывая чужие данные.

Создание/обновление листа, запись данных и удаление старых листов выполняются
одним [атомарным запросом Google Sheets](https://developers.google.com/workspace/sheets/api/guides/batch).
При сетевой ошибке, ограничении частоты запросов или временной ошибке Google
бот делает до трёх попыток, каждый раз заново проверяя листы. Ошибка выгрузки
записывается в лог и не отменяет сохранённое обновление подписчиков и следующие
ночные запуски. Пока бот выключен, пропущенные дни не выгружаются задним числом.

### Обновление VPS с зашифрованным ключом из GitHub

В `deploy/google-service-account.json.enc` сохранён зашифрованный ключ
сервисного аккаунта, предоставленный для этой установки. Пароль расшифровки
передаётся отдельно и в Git не хранится. Исходные JSON-файлы в `data/`
исключены из Git, а папки `data/` и `deploy/` исключены из Docker-образа.

На VPS, в существующей папке проекта:

```bash
git pull --ff-only origin main
bash deploy/restore-google-credentials.sh
```

Введи предоставленный пароль. Скрипт требует Bash, OpenSSL и sha256sum;
восстанавливает файл `data/google-service-account.json` с правами `600`
и проверяет точное совпадение исходного JSON по SHA-256. При ошибке пароля
или проверки существующий ключ не заменяется.

В существующем серверном `.env` добавь или замени эти две строки:

```dotenv
STATISTICS_GOOGLE_SPREADSHEET_ID=1tIM8X0xYeSfACBk2lDakgoR39CBhM2y8lnWgAWtSat4
STATISTICS_GOOGLE_CREDENTIALS_FILE=/app/data/google-service-account.json
```

Сервисному аккаунту `ideaflow-statistics@ideaflowbot.iam.gserviceaccount.com`
нужен доступ редактора к таблице. После настройки выполни:

```bash
docker compose up -d --build collector-bot
docker compose logs --tail=100 collector-bot
```

Первая автоматическая выгрузка произойдёт после следующего ночного обновления
подписчиков в 02:00 по Москве.
