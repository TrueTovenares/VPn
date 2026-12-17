# AWG Router — VPN-роутер на Raspberry Pi 4 с веб-панелью

Комплект документации и артефактов для воспроизведения домашнего VPN-роутера
на **Raspberry Pi 4 / Debian 13 (trixie)** с **AmneziaWG** (WireGuard-совместимый
протокол с обфускацией) и собственной веб-панелью управления.

Проект решает две задачи:

1. **VPN-сервер для клиентов** — телефоны и ноутбуки подключаются к `awg0`
   и выходят в интернет через upstream-туннель `awg1`.
2. **Split-routing по России** — адреса из RU-списка идут напрямую через
   домашний роутер, весь остальной трафик — через VPN-провайдера.

Панель позволяет создавать/удалять/переименовывать клиентов, выдавать QR-коды
и конфиги, перезапускать интерфейсы, обновлять RU-маршруты и править upstream.

> **Происхождение.** Документация и текущая версия кода/скриптов подготовлены
> с помощью ИИ-ассистента (OpenCode, DeepSeek V4.1 Flash Free). Подробности —
> в [AI_DISCLOSURE.md](AI_DISCLOSURE.md). Все изменения проверены на живом
> роутере.

---

## Архитектура

```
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

---

## Компоненты

| Компонент | Путь в этой инсталляции | Назначение |
|---|---|---|
| Веб-панель | `/home/pavelilyushin/awg-migration/web/` (`app.py` + пакет `awgweb/`) | Flask-приложение: клиенты, QR, конфиги, статус, upstream |
| Юнит панели | `/etc/systemd/system/awg-web.service` | gunicorn, HTTPS `:51821`, Basic Auth |
| Серверный интерфейс | `/etc/amnezia/amneziawg/awg0.conf` | `10.8.0.1/24`, UDP `51820` |
| Upstream-интерфейс | `/etc/amnezia/amneziawg/awg1.conf` | `10.71.107.82/32`, `Table = off` |
| Клиентские конфиги | `/etc/amnezia/amneziawg/clients/` | по два файла на клиента: внешний и локальный |
| Правила маршрутизации | `/etc/systemd/system/awg-rules.service` | policy-rule, `default dev awg1` + blackhole-страховка в таблице 100; `PartOf=awg-quick@*` |
| Обновление RU-маршрутов | `/usr/local/bin/update-ru-routes.sh` | diff в таблице 100; список кэшируется в `/var/lib/ru-routes/` |
| RU: восстановление и обновление | `ru-routes.service` + `ru-routes-refresh.timer` | `--restore` из кэша при старте, скачивание каждые 6 ч |
| Healthcheck | `awg-healthcheck.timer` (1 мин) | туннель, маршруты, RU, панель; авто-рестарт и алерты |
| Бэкапы | `awg-backup.timer` (03:30) | `/var/backups/awg-router/*.tgz`, 14 последних |
| NAT/MSS | `/etc/iptables/rules.v4` | `iptables-persistent`; шаблон — `config/iptables.rules.v4` |
| Host-firewall | `/etc/iptables/rules.v4` | `INPUT DROP`; 22/80/51821 — LAN/VPN, UDP 51820 — из интернета |
| Автообновления | `unattended-upgrades` + `apt-daily-upgrade.timer` | только security, без авторебута |
| Журнал | `/etc/systemd/journald.conf.d/persistent.conf` | `Storage=persistent`, 200 МБ |
| Часы | `fake-hwclock-load.service` + `fake-hwclock-save.timer` | восстановление времени без RTC |
| Sysctl | `/etc/sysctl.d/99-amneziawg-security.conf` | `ip_forward=1`, `rp_filter=2`, BBR и др. |
| DKMS-модуль | `amneziawg` + `amneziawg-ensure-module.service` | пересборка после обновления ядра |
| Кэши панели | `/var/lib/awg-web/` | последний внешний IP, MAC пиров |

---

## Параметры этой инсталляции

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
> в конфигах и в `panel/awgweb/core/config.py` (см. `docs/INSTALL.md`, раздел 8).

---

## Структура репозитория

```
.
├── README.md                     # этот файл
├── AI_DISCLOSURE.md              # участие ИИ и проверка на живом роутере
├── docs/
│   ├── INSTALL.md                # ручная установка с нуля
│   ├── OPERATIONS.md             # эксплуатация, диагностика, бэкапы
│   └── AI_PROMPT.md              # промт для ИИ, чтобы воссоздать проект
├── panel/
│   ├── app.py                    # точка входа gunicorn (app:app)
│   ├── awgweb/
│   │   ├── core/                 # конфигурация и логирование
│   │   ├── services/             # пиры, SQLite-статистика, логи, система, upstream
│   │   ├── web/                  # Flask-приложение, auth/CSRF, маршруты
│   │   └── templates/            # HTML-шаблоны
│   └── web.pass.example          # пример файла пароля
├── tests/                        # pytest: unit + HTTP-тесты
├── pyproject.toml                # ruff, pytest, зависимости
├── systemd/
│   ├── awg-web.service           # юнит панели (gunicorn)
│   ├── awg-rules.service         # policy-rules + маршруты
│   └── amneziawg-ensure-module.service
├── scripts/
│   ├── update-ru-routes.sh       # обновление RU-маршрутов
│   ├── amneziawg-ensure-module   # пересборка DKMS после ядра
│   ├── deploy-panel.sh           # безопасное обновление панели
│   └── verify.sh                 # read-only проверка здоровья
└── config/
    ├── 99-amneziawg-security.conf
    ├── rt_tables
    ├── rules.v4.example          # NAT + MSS для iptables-persistent
    ├── awg0.conf.example         # шаблон серверного интерфейса
    └── awg1.conf.example         # шаблон upstream-интерфейса
```

---

## Быстрый старт

1. Прочитайте `docs/INSTALL.md` и выполните шаги 1–10 на чистой системе.
2. Скопируйте каталог `panel/` (вместе с пакетом `awgweb/`) и юнит, задайте пароль и сертификат.
3. Проверьте здоровье: `sudo bash scripts/verify.sh`.
4. Создайте первого клиента в панели, скачайте QR или ZIP с двумя конфигами.

Обновление панели после правок:

```bash
sudo bash scripts/deploy-panel.sh panel
```

С Mac удобно скопировать каталог целиком и запустить деплой на роутере:

```bash
scp -r panel scripts/deploy-panel.sh pavelilyushin@192.168.89.245:/tmp/
ssh pavelilyushin@192.168.89.245 'echo <пароль_sudo> | sudo -S -p "" bash /tmp/deploy-panel.sh /tmp/panel'
```

### Разработка и проверки

```bash
python3 -m pip install -e '.[dev]'   # или pytest / ruff в отдельном venv
pytest
ruff check panel tests
```

---

## Возможности панели

- HTTP Basic Auth, CSRF-токен на всех POST, rate-limit `10` неудачных попыток
  за `600` секунд на IP (ответ `429` + `Retry-After`). Служебные иконки
  (`/favicon.ico`, `/apple-touch-icon*`) отдаются без авторизации, чтобы iOS
  Safari не показывал второе окно пароля после входа.
- Дашборд: карточки `awg0`/`awg1` (состояние, порт, пиры, handshake, трафик,
  uptime), карточка RU-маршрутов, таблица клиентов.
- Handshake: зелёный ≤ 180 с, оранжевый ≤ 24 ч, красный > 24 ч, серый «нет».
- Создание клиента: ключи `awg`, IP из `10.8.0.0/24`, два конфига
  (внешний и локальный endpoint; локальный всегда указывает на LAN-адрес,
  адреса туннелей `awg0`/`awg1` исключаются).
- Переименование, удаление, перезапуск `awg0`/`awg1`, перезагрузка RPi.
- QR-страница с двумя кодами и ZIP с двумя конфигами.
- Редактор `awg1.conf` с проверкой `awg-quick strip`, автодобавлением
  `Table = off`, бэкапом и откатом, если handshake не появился за 25 с.
- Ручной запуск инкрементального обновления RU-маршрутов (добавляются только
  новые сети, удаляются только исчезнувшие) и автообновление каждые 10 с
  на странице (fetch `/api/status`, `/api/peers`, `/api/ru`).

Подробности — в `docs/OPERATIONS.md`.

---

## Безопасность

- Панель слушает только локальную сеть (по умолчанию `0.0.0.0:51821`); не
  публикуйте порт в интернет.
- Пароль хранится в файле `web.pass` с правами `600`, а не в юните.
- TLS — самоподписанный сертификат; браузер попросит принять исключение.
- Секреты (`web.pass`, `certs/server.key`, `awg*.conf`, клиентские `.conf`)
  не коммитьте в git. В репозитории только шаблоны.
- Для доступа снаружи используйте VPN, а не проброс порта панели.

---

## Проверено на

- Debian 13 (trixie), Raspberry Pi 4, kernel `6.18.50+rpt-rpi-v8`.
- `amneziawg` / `amneziawg-tools` `1.0.20210914` (Amnezia PPA, noble).
- `python3` 3.13.5, `python3-flask` 3.1.1, `gunicorn` 23.0.0.
- `qrencode` 4.1.1, `iptables-persistent` 1.0.23, `nftables` 1.1.3.

Регресс панели: 58 проверок (auth, CSRF, заголовки, API, CRUD клиента,
QR/ZIP, карточки, RU, конкурентность, rate-limit) — все зелёные.
После исправления `detect_internal()` дополнительно: `verify.sh` 25/25,
создание/удаление тестового клиента (локальный endpoint = `192.168.89.245`),
число пиров и клиентских файлов восстановлено.
После правок авторизации и RU-скрипта: иконки `/favicon.ico` и
`/apple-touch-icon*` → `204` без `WWW-Authenticate`; инкрементальное
обновление RU — второй запуск `added 0, removed 0` за 1–2 с, полная
перестройка таблицы не выполняется.
