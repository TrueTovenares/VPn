# AWG Router

**Русский** | [English](README.en.md)

Домашний VPN-роутер на **Raspberry Pi 4 / Debian 13 (trixie)** с
**AmneziaWG** и веб-панелью управления: клиенты подключаются к `awg0`,
выходят в интернет через upstream-туннель `awg1`, а трафик к российским
адресам идёт напрямую через LAN-шлюз.

![Platform](https://img.shields.io/badge/platform-Raspberry%20Pi%204%20%7C%20Debian%2013-blue)
![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![Flask](https://img.shields.io/badge/Flask-3.x-green)
![Tests](https://img.shields.io/badge/tests-57%20passed-brightgreen)
![License](https://img.shields.io/github/license/TrueTovenares/VPn)

## Содержание

- [О проекте](#о-проекте)
- [Возможности](#возможности)
- [Архитектура](#архитектура)
- [Компоненты](#компоненты)
- [Параметры установки](#параметры-установки)
- [Структура репозитория](#структура-репозитория)
- [Требования](#требования)
- [Быстрый старт](#быстрый-старт)
- [Использование панели](#использование-панели)
- [Конфигурация](#конфигурация)
- [Разработка и тесты](#разработка-и-тесты)
- [Обновление панели](#обновление-панели)
- [Безопасность](#безопасность)
- [Документация](#документация)
- [Лицензия](#лицензия)
- [Проверено на](#проверено-на)
- [Участие ИИ](#участие-ии)

## О проекте

Проект решает две задачи:

1. **VPN-сервер для клиентов** — телефоны и ноутбуки подключаются к `awg0`
   и выходят в интернет через upstream-туннель `awg1`.
2. **Split-routing по России** — адреса из RU-списка идут напрямую через
   домашний роутер, весь остальной трафик — через VPN-провайдера.

Веб-панель позволяет создавать, удалять и переименовывать клиентов, выдавать
QR-коды и конфиги, перезапускать интерфейсы, обновлять RU-маршруты и править
upstream-конфиг.

<img src="docs/images/panel.png" alt="Веб-панель AWG Router: интерфейсы awg0 и awg1, RU-маршруты, график скорости, журнал и список клиентов" width="900">

## Возможности

**Роутер и сеть**

- AmneziaWG-сервер `awg0` (`10.8.0.0/24`, UDP `51820`) и upstream `awg1`
  с `Table = off` и policy-routing через именованную таблицу `100`.
- Split-routing: RU-сети идут через LAN-шлюз, остальной трафик — через VPN.
- Инкрементальное обновление RU-маршрутов: добавляются только новые сети,
  исчезнувшие удаляются, неизменённые не перестраиваются.
- Fail-closed страховка `blackhole default` в таблице `100` на случай падения
  `awg1`.
- Healthcheck с авто-восстановлением, ночные бэкапы, host-firewall,
  `unattended-upgrades`, пересборка DKMS после обновления ядра.

**Веб-панель**

- HTTP Basic Auth, CSRF-токен на всех POST, rate-limit `10` неудачных попыток
  за `600` секунд на IP (`429` + `Retry-After`).
- Дашборд: карточки `awg0`/`awg1`, статус RU-маршрутов, таблица клиентов,
  журнал и проблемы, живой график скорости по пирам.
- Handshake: зелёный ≤ 180 с, оранжевый ≤ 24 ч, красный > 24 ч, серый «нет».
- Создание клиента: ключи `awg`, IP из `10.8.0.0/24`, два конфига —
  внешний и локальный endpoint.
- Карточка пира: handshake, endpoint, MAC, скорости, график и суммы за
  периоды (1 ч, 6 ч, 24 ч, 7 д, 30 д, всё время), файлы, переименование,
  удаление.
- История трафика в SQLite (`/var/lib/awg-web/peers.db`) переживает
  перезапуски панели и роутера.
- QR-страница с двумя кодами и ZIP с двумя конфигами.
- Редактор `awg1.conf` с проверкой `awg-quick strip`, автодобавлением
  `Table = off`, бэкапом и откатом, если handshake не появился за 25 с.
- Автообновление страницы: `/api/status`, `/api/peers`, `/api/ru` каждые
  10 с, `/api/logs` — каждые 30 с.

## Архитектура

```text
            LAN 192.168.89.0/24
                    │
   ┌────────────────┼─────────────────┐
   │                │                 │
[телефон]       [ноутбук]         [другие]
   │                │
   └─────── awg0 (UDP 51820, 10.8.0.0/24) ───────┐
                                                 │
                                   Raspberry Pi 4 (192.168.89.245)
                                   ├── eth0 → 192.168.89.1 → Интернет
                                   └── awg1 (10.71.107.82/32) → VPN-провайдер
```

Маршрутизация клиентов:

| Что | Куда |
|---|---|
| RU-адреса (таблица `100`, имя `awg_foreign`) | `via 192.168.89.1 dev eth0` — напрямую |
| Всё остальное (`default` в таблице `100`) | `dev awg1` — через VPN |
| Правило выбора таблицы | `ip rule from 10.8.0.0/24 lookup awg_foreign priority 400` |
| NAT | `MASQUERADE` для `10.8.0.0/24` в `eth0` и `awg1` |
| MSS | `TCPMSS --set-mss 1240` на `awg1` (защита от фрагментации) |

## Компоненты

| Компонент | Путь в этой инсталляции | Назначение |
|---|---|---|
| Веб-панель | `/opt/awg-web/` (`app.py` + пакет `awgweb/`) | Flask-приложение: клиенты, QR, конфиги, статус, upstream |
| Юнит панели | `/etc/systemd/system/awg-web.service` | gunicorn, HTTPS `:51821`, Basic Auth |
| Серверный интерфейс | `/etc/amnezia/amneziawg/awg0.conf` | `10.8.0.1/24`, UDP `51820` |
| Upstream-интерфейс | `/etc/amnezia/amneziawg/awg1.conf` | `10.71.107.82/32`, `Table = off` |
| Клиентские конфиги | `/etc/amnezia/amneziawg/clients/` | по два файла на клиента: внешний и локальный |
| Правила маршрутизации | `/etc/systemd/system/awg-rules.service` | policy-rule, `default dev awg1` + blackhole-страховка; `PartOf=awg-quick@*` |
| Обновление RU-маршрутов | `/usr/local/bin/update-ru-routes.sh` | diff в таблице 100; кэш в `/var/lib/ru-routes/` |
| RU: восстановление и обновление | `ru-routes.service` + `ru-routes-refresh.timer` | `--restore` из кэша при старте, скачивание каждые 6 ч |
| HTTP → HTTPS | `awg-http-redirect.service` (`/usr/local/bin/awg-http-redirect.py`) | редирект `:80` на `https://<роутер>:51821` |
| Healthcheck | `awg-healthcheck.timer` (1 мин) | туннель, маршруты, RU, панель; авто-рестарт и алерты |
| Бэкапы | `awg-backup.timer` (03:30) | `/var/backups/awg-router/*.tgz`, 14 последних |
| NAT/MSS и firewall | `/etc/iptables/rules.v4` | `iptables-persistent`; шаблон — `config/iptables.rules.v4` |
| Автообновления | `unattended-upgrades` | только security, без авторебута |
| Журнал | `/etc/systemd/journald.conf.d/persistent.conf` | `Storage=persistent`, 200 МБ |
| Часы | `fake-hwclock-load.service` + `fake-hwclock-save.timer` | восстановление времени без RTC |
| Sysctl | `/etc/sysctl.d/99-amneziawg-security.conf` | `ip_forward=1`, `rp_filter=2`, BBR и др. |
| DKMS-модуль | `amneziawg` + `amneziawg-ensure-module.service` | пересборка после обновления ядра |
| Кэши панели | `/var/lib/awg-web/` | SQLite-статистика, MAC пиров, последний внешний IP |

## Параметры установки

| Параметр | Значение |
|---|---|
| Плата | Raspberry Pi 4 Model B Rev 1.5, 4 GB |
| ОС | Debian GNU/Linux 13 (trixie), kernel 6.18.50+rpt-rpi-v8, arm64 |
| LAN | `192.168.89.0/24`, шлюз `192.168.89.1`, интерфейс `eth0` |
| Адрес роутера | `192.168.89.245` (DHCP, закреплён на домашнем роутере) |
| VPN-сервер | `awg0`, `10.8.0.1/24`, UDP `51820` |
| Upstream | `awg1`, `10.71.107.82/32`, `Table = off` |
| Панель | `https://192.168.89.245:51821`, Basic Auth |
| RU-таблица | `100` (`awg_foreign`), ~8.6 тыс. маршрутов |
| Часовой пояс | `Europe/Samara` (+04) |

> Значения — пример. Для другой сети замените IP, шлюз, интерфейс и подсеть
> в конфигах и в `panel/awgweb/core/config.py` (см. [docs/INSTALL.md](docs/INSTALL.md),
> раздел 8.6).

## Структура репозитория

```text
.
├── README.md                     # обзор проекта (русский)
├── README.en.md                  # overview and quick start (English)
├── LICENSE                       # лицензия MIT
├── AI_DISCLOSURE.md              # участие ИИ и проверка на живом роутере
├── pyproject.toml                # зависимости, ruff, pytest
├── docs/
│   ├── README.md                 # навигация по документации
│   ├── INSTALL.md                # ручная установка с нуля
│   ├── OPERATIONS.md             # эксплуатация, диагностика, бэкапы
│   ├── AI_PROMPT.md              # промт для ИИ, чтобы воссоздать проект
│   ├── AUDIT-2026-12-16.md       # исторический отчёт аудита
│   └── images/panel.png          # скриншот веб-панели
├── panel/
│   ├── app.py                    # точка входа gunicorn (app:app)
│   ├── awgweb/
│   │   ├── core/                 # PanelConfig и логирование
│   │   ├── services/             # пиры, статистика, логи, система, upstream
│   │   ├── web/                  # Flask-приложение, auth/CSRF, маршруты
│   │   └── templates/            # HTML-шаблоны
│   └── web.pass.example          # пример файла пароля
├── tests/                        # pytest: unit- и HTTP-тесты
├── systemd/                      # юниты и таймеры
├── scripts/
│   ├── update-ru-routes.sh       # обновление RU-маршрутов
│   ├── amneziawg-ensure-module   # пересборка DKMS после ядра
│   ├── deploy-panel.sh           # безопасное обновление панели
│   ├── verify.sh                 # read-only проверка здоровья
│   ├── awg-apply-rules.sh        # применение policy-rules
│   ├── awg-backup.sh             # бэкап + SQLite online backup
│   ├── awg-healthcheck.sh        # проверки и авто-восстановление
│   └── awg-http-redirect.py      # редирект :80 → HTTPS-панель
└── config/                       # sysctl, rt_tables, iptables, шаблоны *.example
```

## Требования

- **Аппаратная часть:** Raspberry Pi 4 (или совместимая плата с arm64).
- **ОС:** Debian 13 (trixie) с systemd и iptables-persistent.
- **Сеть:** AmneziaWG (`awg`, `awg-quick`, DKMS-модуль) и доступ к
  upstream-провайдеру.
- **Для панели:** Python 3.9+ (на роутере 3.13), Flask 3, gunicorn,
  `qrencode`; для разработки — `pytest` и `ruff`.
- **Права:** установка и управление сервисами выполняются через `sudo`.

Полный список пакетов и команд — в [docs/INSTALL.md](docs/INSTALL.md).

## Быстрый старт

1. Прочитайте [docs/INSTALL.md](docs/INSTALL.md) и выполните шаги 0–11 на
   чистой системе.
2. Скопируйте каталог `panel/` (вместе с пакетом `awgweb/`) и юнит (по
   умолчанию `/opt/awg-web`, `WEB_USER=admin`), задайте пароль и
   TLS-сертификат.
3. Проверьте здоровье: `sudo bash scripts/verify.sh`.
4. Откройте панель, создайте первого клиента и скачайте QR или ZIP.

```bash
# на роутере из каталога репозитория
sudo bash scripts/verify.sh
```

Обновление уже установленной панели — см. [Обновление панели](#обновление-панели).

## Использование панели

1. Откройте `https://<адрес_роутера>:51821` и введите логин/пароль.
2. Нажмите **«+ Создать клиента»**, при необходимости переименуйте пира.
3. Нажмите **QR** (два кода: внешний и локальный) или **`.conf ×2`** (ZIP).
4. Импортируйте конфиг в AmneziaWG/WireGuard-клиент.
5. Через 10–30 секунд в таблице появится handshake и трафик.

Клик по имени клиента открывает страницу пира с графиком и историей.
Кнопка обновления RU-маршрутов запускает инкрементальное обновление.
Подробности и типовые проблемы — в [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Конфигурация

Параметры читаются из переменных окружения и собираются в типизированный
объект `PanelConfig` в `panel/awgweb/core/config.py`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `WEB_USER` | `admin` | логин Basic Auth |
| `WEB_PASSWORD` / `WEB_PASSWORD_FILE` | — | пароль или файл с паролем (обязательно) |
| `WEB_PORT` | `51821` | порт панели |
| `WEB_BIND` | `0.0.0.0` | адрес прослушивания |
| `WEB_TLS_CERT` / `WEB_TLS_KEY` | — | сертификат и ключ TLS |
| `AWG_LISTEN_PORT` | из `awg0.conf` / `51820` | внешний порт в клиентских конфигах |
| `EXTERNAL_ENDPOINT` | определяется автоматически | внешний IP для клиентских конфигов |
| `INTERNAL_ENDPOINT` | LAN-адрес роутера | локальный endpoint для клиентских конфигов |

Остальные пути и пороги (подсеть, период выборки, handshake-цвета, RU-таблица)
заданы в `PanelConfig`; таблица соответствий — в
[docs/INSTALL.md](docs/INSTALL.md#86-константы-конфигурации).

## Разработка и тесты

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e '.[dev]'
pytest
ruff check panel tests
```

Проверки перед коммитом:

- `pytest` — **57 тестов** (конфиг, утилиты, `awg0.conf`, SQLite-статистика,
  логи, операции с пирами, HTTP: auth, CSRF, rate-limit, API, страницы,
  upstream);
- `ruff check panel tests` — без замечаний.

## Обновление панели

На роутере скрипт делает бэкап `app.py` и `awgweb/`, проверяет синтаксис,
устанавливает файлы, перезапускает `awg-web.service` и проверяет `401`/`200`;
при неудаче откатывает бэкап. Каталог и логин берутся из `PANEL_DIR` и
`WEB_USER` или из установленного юнита (по умолчанию `/opt/awg-web`, `admin`).

```bash
# на роутере из каталога репозитория
sudo bash scripts/deploy-panel.sh panel
```

С Mac удобно скопировать каталог целиком и запустить деплой на роутере
(`user` замените на своего SSH-пользователя):

```bash
scp -r panel scripts/deploy-panel.sh user@192.168.89.245:/tmp/
ssh user@192.168.89.245 \
  'echo <пароль_sudo> | sudo -S -p "" bash /tmp/deploy-panel.sh /tmp/panel'
```

Ручной откат и подробности — в [docs/OPERATIONS.md](docs/OPERATIONS.md#6-обновление-панели).

## Безопасность

- Панель слушает `0.0.0.0:51821` в локальной сети; не публикуйте порт в
  интернет. Для доступа снаружи используйте VPN.
- Пароль хранится в файле `web.pass` с правами `600`, а не в юните.
- TLS — самоподписанный сертификат; браузер попросит принять исключение.
- Host-firewall: `INPUT DROP`; SSH `22`, HTTP `80` и панель `51821` доступны
  только из LAN и VPN, UDP `51820` — из интернета для клиентов.
- CSRF-токен на всех POST, rate-limit на неудачные попытки входа,
  security-заголовки (`CSP`, `X-Frame-Options`, `nosniff`, `no-store`).
- Секреты (`web.pass`, `certs/server.key`, `awg*.conf`, клиентские `.conf`)
  не коммитьте в git; в репозитории только шаблоны `*.example`.

Подробнее — в [docs/OPERATIONS.md](docs/OPERATIONS.md#11-безопасность).

## Документация

| Документ | Содержание |
|---|---|
| [README.en.md](README.en.md) | English overview and quick start |
| [docs/README.md](docs/README.md) | навигация по всей документации и соглашения |
| [docs/INSTALL.md](docs/INSTALL.md) | ручная установка с нуля: пакеты, интерфейсы, маршрутизация, панель |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | эксплуатация, диагностика, бэкапы, обновление, безопасность |
| [docs/AI_PROMPT.md](docs/AI_PROMPT.md) | готовый промт для воссоздания проекта ИИ-агентом |
| [docs/AUDIT-2026-12-16.md](docs/AUDIT-2026-12-16.md) | исторический отчёт аудита и статус выполненных работ |
| [AI_DISCLOSURE.md](AI_DISCLOSURE.md) | происхождение решений, участие ИИ и проверка |

## Лицензия

Проект распространяется под лицензией [MIT](LICENSE). Вы можете использовать,
изменять и распространять код с сохранением copyright и текста лицензии.

## Проверено на

- Debian 13 (trixie), Raspberry Pi 4, kernel `6.18.50+rpt-rpi-v8`.
- `amneziawg` / `amneziawg-tools` `1.0.20210914` (Amnezia PPA, noble).
- `python3` 3.13.5, `python3-flask` 3.1.1, `gunicorn` 23.0.0.
- `qrencode` 4.1.1, `iptables-persistent` 1.0.23, `nftables` 1.1.3.
- Автотесты панели: `pytest` — **57 passed**, `ruff check panel tests` — чисто.
- На живом роутере: `scripts/verify.sh` зелёный, создание/удаление тестового
  клиента с восстановлением числа пиров и файлов, инкрементальное обновление
  RU (`added 0, removed 0` за 1–2 с), иконки `/favicon.ico` и
  `/apple-touch-icon*` → `204` без `WWW-Authenticate`, корректные
  security-заголовки и rate-limit.

## Участие ИИ

Документация и текущая версия кода/скриптов подготовлены с помощью
ИИ-ассистента (OpenCode, DeepSeek V4.1 Flash Free). Все изменения проверены
на живом роутере и автотестами. Подробности — в [AI_DISCLOSURE.md](AI_DISCLOSURE.md).
