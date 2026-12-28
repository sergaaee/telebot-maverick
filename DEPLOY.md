# Развёртывание на VPS (Docker + nginx)

Всё собирается и запускается из контейнеров: `docker compose up -d --build`.

```
интернет ──► web (nginx :80/:443, фронтенд, TLS, ограничение частоты запросов)
                  └─► backend (FastAPI :8000, только во внутренней сети)   ┐
             signalbot (aiogram, Telegram-бот сигналов)                    ├─ общий том data
                                                                           ┘  (база, история, свечи, сессия Telegram)
             certbot (Let's Encrypt, по профилю tls)
```

Наружу публикуются только порты 80 и 443. backend и бот снаружи недоступны. Backend запускается в **одном** процессе (фоновые подгрузки истории и свечей живут в нём).

## 1. Сервер

Подойдёт любой VPS с Ubuntu 22.04+ / Debian 12 (1 vCPU, 1–2 ГБ RAM, 10+ ГБ диска; свечи BTC за полгода занимают порядка десятков МБ).

```bash
curl -fsSL https://get.docker.com | sh                 # Docker + плагин compose
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
git clone -b server <адрес-репозитория> maverick && cd maverick
```

Для HTTPS домену нужна A-запись на IP сервера. Без домена сайт работает по `http://IP` (см. шаг 5).

## 2. Настройка

```bash
cp .env.server.example .env
nano .env
```

Минимум: `TG_API_ID` и `TG_API_HASH` (my.telegram.org → API development tools), `SIGNALBOT_TOKEN` (если нужен бот), `SYMBOLS`. Остальное можно оставить. Файл `.env` читают и compose, и контейнеры; он не попадает ни в образ, ни в git.

```bash
docker compose up -d --build
docker compose ps                                       # backend и web должны стать healthy
```

## 3. Пользователи

Регистрации на сайте нет — пользователей создаёт администратор:

```bash
deploy/cli.sh user add ЛОГИН                            # пароль спросит; первый пользователь — администратор
deploy/cli.sh user list
```

Остальные команды (`passwd`, `disable`, `remove`, `link-code` …) — `deploy/cli.sh user -h`.

## 4. История сообщений и свечи

**История** (отчёты Maverick-ботов) подгружается из вашего Telegram-аккаунта. Первая выгрузка и вход (код придёт в Telegram) делаются один раз, сессия сохранится в томе `data`:

```bash
deploy/cli.sh export data/history.csv --chat 3217240841
deploy/cli.sh export data/history_binance.csv --chat 2119980662
docker compose restart backend                          # дальше сервер сам подгружает новые сообщения: при запуске и каждые HISTORY_SYNC_MIN минут
```

Пути и чаты совпадают с `SOURCE_*_FILE` / `SOURCE_*_CHAT` в `.env`.

**Свечи** докачиваются сами: при запуске backend и далее каждые `CANDLES_SYNC_MIN` минут (первая полная загрузка идёт в фоне, ход — `docker compose logs -f backend` и полоса «Сейчас» на сайте).

**Перенос готовых данных с другого компьютера** (чтобы не качать заново):

```bash
docker compose cp ./data/. backend:/app/data/           # свечи, history*.csv, ui_state.json, signalbot.json, *.session
# режим «TradFi»: база marketdata.db (собирается download/to_sqlite.py в tradfi_smart) кладётся туда же: docker compose cp marketdata.db backend:/app/data/marketdata.db
# (путь — TRADFI_DB; на время копирования выключите автообновление TRADFI_SYNC=false или остановите backend; ключ 0xArchive — OXARCHIVE_API_KEY в backend/.env)
docker compose exec -u root backend chown -R app:app /app/data
deploy/cli.sh user import-legacy ЛОГИН                  # прежние настройки интерфейса и конфиги бота -> в аккаунт (только если пользователь был один)
```

### Файл индикаторов режима PLATFORM в Docker

Файл кладётся в том `data` один раз — сайт подхватит его сам, перезапуск не нужен:

```bash
docker compose cp btc_indicators.csv backend:/app/data/btc_indicators.csv
docker compose exec -u root backend chown app:app /app/data/btc_indicators.csv
```

Проверка: в режиме «PLATFORM» в блоке «Данные» появятся биржа, таймфрейм и число значений; в `docker compose logs backend` — строка «PLATFORM: прочитан …» (или причина, по которой файл не прочитан).
Прочитанное хранится в `/app/data/platform.db`, сам CSV после этого можно удалить. Новые данные — положите новый файл на то же место.

### База режима TradFi (`marketdata.db`) в Docker

Контейнер видит только **том `data`** (внутри — `/app/data`). Папка `./data` рядом с `docker-compose.yml` на хосте — другое место: том именованный, поэтому файл, положенный туда, backend **не увидит**.

```bash
docker compose cp marketdata.db backend:/app/data/marketdata.db          # положить файл в том
docker compose exec -u root backend chown app:app /app/data/marketdata.db   # владелец — пользователь app, иначе файл не откроется
# либо rsync прямо в каталог тома на хосте:
VOL=$(docker volume inspect maverick_data -f '{{ .Mountpoint }}')
rsync -av marketdata.db root@сервер:$VOL/ && chown 10001:10001 $VOL/marketdata.db
```

- **Наборы tradfi_smart** (папка `presets` из проекта tradfi_smart, внутри — папки инструментов `gold`, `sp500`, …) кладутся в том так же, рядом с базой — и появляются в интерфейсе списком, без импорта по одному файлу:
  `docker compose cp presets/. backend:/app/data/presets/ && docker compose exec -u root backend chown -R app:app /app/data/presets`
  (или `rsync -av presets/ root@сервер:$VOL/presets/ && chown -R 10001:10001 $VOL/presets`). Путь — `TRADFI_PRESETS` (по умолчанию `../data/presets`, в контейнере `/app/data/presets`). Новые и изменённые файлы подхватываются
  без перезапуска (кнопка ↻ у списка); чтобы наборы, сохранённые в дашборде tradfi_smart, попадали на сервер сами, повторяйте эту команду (например, по cron).
- Путь по умолчанию подходит: `TRADFI_DB=../data/marketdata.db` (в контейнере это `/app/data/marketdata.db`) — в `.env` его менять не нужно. Если файл лежит в другом месте тома, укажите путь **внутри контейнера**
  в корневом `.env` (того, что рядом с `docker-compose.yml`, а не `backend/.env`) и пересоздайте контейнер: `docker compose up -d` (`restart` файл `.env` заново не читает).
- Ключ `OXARCHIVE_API_KEY` (автообновление базы) — там же, в корневом `.env`.
- **Проверка:** `docker compose logs backend | grep -i tradfi` — «режим TradFi включён: база …» или причина, по которой он выключен (нет файла, нет прав, не та база); `docker compose exec backend ls -la /app/data/marketdata.db`.
  Эта же причина видна в `GET /api/config` (поле `tradfi.reason`), а в списке «Вход по» пункт TradFi неактивен.
- **Свои наборы TradFi** сохраняются с сайта в `presets/<инструмент>/` (по умолчанию `/app/data/presets`): серверу нужно право записи — `docker compose exec -u root backend chown -R 10001:10001 /app/data/presets` (или `chown -R 10001:10001 $VOL/presets` на хосте). Без права записи сайт ответит, какую папку проверить.
- **Сигналы в Telegram по конфигам TradFi.** Работают в контейнере `backend` (`SIGNALBOT_TOKEN` берётся из того же `.env`; Telegram пользователь привязывает командой `/link` боту, как обычно).
  Отдельной настройки не нужно; `TRADFI_SIGNALS=false` отключает. В журнале: `docker compose logs backend | grep -i "сигналы TradFi"` — «выключены: …» с причиной или ошибки отправки. Очередь неотправленных сообщений и открытые
  позиции хранятся в базе `data/maverick.db` (том `data`), поэтому пересборка контейнера их не теряет. После обновления образа пересоберите его (`docker compose up -d --build`): добавлена библиотека Pillow для картинки сигнала.
- **Лимит тейков RISEx:** не больше 10 TAKE_PROFIT-ордеров на рынок (`RISEX_MAX_TP_PER_MARKET`, 0 — не проверять); вход, превышающий лимит, пропускается до отправки ордера.
- **BloFin (крипто и TradFi).** Счёт подключается в боте командой `/blofin` (API-ключ, секрет и passphrase; ключ с правом торговли, без права вывода и переводов; у демо-торговли свои ключи). Сервер должен иметь доступ к `openapi.blofin.com` (демо — `demo-trading-openapi.blofin.com`) и точные часы (подпись запроса действует минуту: ошибка 152405 — расхождение времени). Если у ключа включён белый список IP — добавьте IP сервера бота. В `.env`: `BLOFIN_API_URL`, `BLOFIN_MARGIN_MODE` (`isolated` по умолчанию / `cross`), `BLOFIN_BROKER_ID` (только для ключей, привязанных к брокеру — обычному ключу его передавать нельзя). Режим позиций счёта (Net или Long/Short «multi-mode») бот определяет сам. Новых зависимостей нет. Приватная часть на живом счёте не запускалась: начните с демо-торговли. Ключ счёта лид-трейдера **Copy Trading** подключается там же («👥 Copy Trading (лид-трейдер)»; только боевая сеть, адрес тот же `openapi.blofin.com`, новых переменных нет): сделки бота копируют подписчики лидера, поэтому начинайте с минимального размера; на живом копи-счёте адаптер не запускался.
- **RISEx (только TradFi).** Счёт подключается в боте командой `/risex` (адрес аккаунта и ключ API-кошелька, созданного на сайте RISEx). Нужна библиотека `eth-account` (в `backend/requirements.txt`): после обновления пересоберите образ `app`. Адрес API и граница цены входа — `RISEX_API_URL`, `RISEX_SLIPPAGE_PCT` в `.env`; сервер должен иметь доступ к `api.rise.trade` (тестовая сеть — `api.testnet.rise.trade`). Код проверен на тестовой сети, на основной — нет.
- **Несколько позиций по тикеру (настройка конфига TradFi, предел — `TRADFI_AUTO_MAX_STACK`).** Для каждой позиции бот хранит в базе свой объём, id своих ордеров стопа и тейков и остаток, поэтому после перезапуска или пересборки контейнера он продолжает вести каждую позицию отдельно и по-прежнему не трогает чужое. Галочка «игнор. чужих поз.» (настройка биржи у конфига TradFi) включает тот же учёт «своих» позиций и рядом с ручной: чужую часть бот не ведёт и не трогает. Если процесс оборвался между отправкой ордера и записью объёма, такая позиция не берётся в учёт (бот напишет в Telegram, что нужно проверить счёт). Ордера позиций стоят на бирже и при остановленном боте: стоп и тейки сработают сами, но переноса в безубыток и закрытия по сигналу в это время не будет.
- **Вход лимиткой (настройка конфига TradFi, не переменная окружения).** Ждущие лимитные ордера и их состояние хранятся в базе `data/maverick.db`: после перезапуска или пересборки контейнера бот продолжает вести ордер на бирже (исполнение, срок, снятие). Если процесс оборвался в момент постановки ордера, повторно он не ставится — бот напишет в Telegram, что нужно проверить открытые ордера. Ордер, стоящий на бирже, не снимется, пока бот остановлен: при длительной остановке снимите его на бирже или нажмите «СТОП ВСЁ» (`/panic`) после запуска.
- После обновления кода — `docker compose up -d --build`: интерфейс собирается внутри образа `web`, backend — внутри образа `app`; без пересборки нового режима не будет.

## 5. HTTPS

```bash
deploy/get-cert.sh your.domain you@mail.com             # [--staging] для пробного выпуска
```

Скрипт записывает `DOMAIN` и `COOKIE_SECURE=true` в `.env`, получает сертификат Let’s Encrypt, перезапускает nginx (он сам включает HTTPS, если сертификат найден) и запускает автопродление. HTTP начинает перенаправлять на HTTPS, добавляется HSTS.

**Без домена** (по IP): оставьте `DOMAIN=_` и `COOKIE_SECURE=false`. Вход по `http://` с `COOKIE_SECURE=true` не работает — браузер не сохраняет Secure-cookie.

## 6. Бот сигналов

1. Создайте бота у @BotFather, токен — в `.env` (`SIGNALBOT_TOKEN`), имя без `@` — в `SIGNALBOT_USERNAME`.
2. `docker compose up -d signalbot` (или `docker compose restart signalbot`).
3. На сайте: меню пользователя → «Привязать Telegram» → отправьте боту `/link КОД`.

Пока токена или пользователей нет, контейнер бота не падает, а ждёт (в логах объяснение). Подробности — `signalbot/README.md`.

## 7. Эксплуатация

| Что | Как |
|---|---|
| Логи | `docker compose logs -f backend` (`signalbot`, `web`); ротация 10 МБ × 5 |
| Обновить сервер | `deploy/update.sh` (git pull, пересборка, перезапуск; данные сохраняются) |
| Резервная копия | `deploy/backup.sh` (полная) или `deploy/backup.sh --small` (без кеша свечей) → `backups/*.tgz`; база в архиве — `maverick.db.bak` |
| Восстановить | остановить сервисы, распаковать архив в том: `docker run --rm -u root -v maverick_data:/data -v $PWD/backups:/in --entrypoint tar maverick-app:latest xzf /in/ФАЙЛ.tgz -C /data`, затем `mv` `maverick.db.bak` → `maverick.db` в томе |
| Перезапуск | `docker compose restart backend` |
| Остановить всё | `docker compose down` (тома остаются; `down -v` удалит и данные!) |
| Сменить пароль | `deploy/cli.sh user passwd ЛОГИН` (все входы пользователя закрываются) |

Рекомендуется раз в сутки запускать `deploy/backup.sh --small` из cron и забирать архив с сервера.

## Безопасность

- Контейнеры backend/бот работают не от root (uid 10001); секреты — только в `.env` на сервере.
- nginx: заголовки безопасности и CSP, `server_tokens off`, ограничение частоты запросов (вход — 10 в минуту на IP, остальной API — 30/с), TLS 1.2+.
- Пароли хранятся хэшем scrypt, сессии — в базе, cookie HttpOnly + SameSite=Lax (+ Secure по HTTPS), защита от перебора пароля и CSRF.
- Файлы с сессией Telegram (`data/*.session`) дают доступ к вашему аккаунту — не копируйте их в открытые места, бэкапы храните приватно.
- Если сервер открыт в интернет, не отключайте `AUTH_ENABLED`.

## Если что-то не работает

| Симптом | Причина / что делать |
|---|---|
| Вход «не держится», после логина снова форма | `COOKIE_SECURE=true`, а сайт открыт по `http://`. Откройте по HTTPS или поставьте `false` |
| 429 при входе | сработало ограничение частоты (nginx или защита от перебора) — подождите минуту |
| В полосе «Сейчас» «автообновление выключено» | не заданы `TG_API_ID`/`TG_API_HASH` или `HISTORY_SYNC=false` |
| «Сессия Telegram не авторизована» | выполните шаг 4 (`export`), потом `docker compose restart backend` |
| Нет свечей / ошибка биржи | `docker compose logs backend`; биржа может блокировать IP дата-центра — смените `EXCHANGE` или сервер |
| Бот молчит | `docker compose logs signalbot`: токен, привязка Telegram (`/link`), есть ли конфиги (`/list`) |
