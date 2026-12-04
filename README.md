# PC Bridge — HTTPS-мост ИИ ↔ ваш ПК

Та же архитектура, что в FridMan, но для ПК и других задач:

```text
ИИ-агент (оператор) → HTTPS relay (Render) → pc_agent на вашем ПК → файлы / PowerShell / скрипты
ИИ-агент ← статусы, результаты заданий, журналы ← pc_agent
```

Один relay = одна очередь заданий. Одно задание за раз, настоящие ID, без слепых повторов —
как в вашем FridMan-протоколе. Проверено end-to-end: status / run / read / write / list + 401 на неверный токен.

## Состав

```text
pc-bridge/
├── server/server.py        # relay на Render (Python, без зависимостей)
├── client/pc_agent.py      # клиент на вашем Windows-ПК
├── client/policy.json      # политика: режим confirm/auto, workdir, запреты
├── operator/pcbridge.py    # клиент для ИИ-агента (операторская сторона)
├── render.yaml             # Blueprint Render (альтернатива ручной настройке)
└── requirements.txt        # пустой — только stdlib
```

## 1. Деплой relay на Render (по вашей форме)

1. Создайте репозиторий на GitHub и загрузите туда папку `pc-bridge/` (или только `server/`, `requirements.txt`, `render.yaml`).
2. В Render: **New → Web Service**, подключите репозиторий, ветка `main`, регион Ohio — как у вас на скриншоте.
3. Заполните форму:
   | Поле | Значение |
   |---|---|
   | Runtime | Python |
   | Build Command | `pip install -r requirements.txt` |
   | Start Command | `python server/server.py` |
   | Health Check Path | `/healthz` |
   | Compute | Free ($0) — хватит |
4. **Environment Variables** — добавьте две и нажмите у каждой **Generate** (кнопка есть в форме):
   | KEY | VALUE |
   |---|---|
   | `OPERATOR_TOKEN` | Generate |
   | `DEVICE_TOKEN` | Generate |
5. **Deploy web service**. В логах должно появиться: `PC Bridge relay on 0.0.0.0:10000`.
6. Запишите адрес сервиса, например `https://pc-bridge-xxxx.onrender.com`.

> Альтернатива: если репозиторий содержит `render.yaml`, Render может создать сервис по Blueprint — токены сгенерируются автоматически.

## 2. Клиент на вашем ПК (Windows)

Нужен Python 3.10+ (python.org, галочка «Add to PATH»).

```powershell
cd путь\к\pc-bridge\client
$env:PC_BRIDGE_URL    = "https://pc-bridge-xxxx.onrender.com"   # ваш адрес из Render
$env:PC_DEVICE_TOKEN  = "ваш DEVICE_TOKEN из Render"
python pc_agent.py
```

В консоли появится `PC Bridge agent starting ... mode: confirm` — клиент опрашивает relay каждые ~25 секунд.
Он же не даёт free-инстансу Render «заснуть»: пока клиент работает, relay активен.

**Автозапуск при входе в Windows:**

```powershell
schtasks /create /tn "PCBridge" /tr "python C:\pc-bridge\client\pc_agent.py" /sc onlogon
```

### Политика (client/policy.json)

| Поле | Смысл |
|---|---|
| `mode` | `confirm` (по умолчанию) — каждая команда/запись файла требует подтверждения в консоли ПК; `auto` — без подтверждения |
| `workdir` | Рабочая папка (по умолчанию `C:\AI-Tasks`) — операции с файлами ограничены ей |
| `allow_outside_workdir` | `false` — выход за пределы папки запрещён |
| `run_timeout` | Максимум секунд на команду |
| `deny_patterns` | Грубый стоп-лист опасных команд (format, shutdown, rm -rf и т.п.) |

Начните с `confirm`, переключайтесь на `auto`, когда доверяете потоку.

## 3. Подключение ИИ-агента (операторская сторона)

Файл `operator/pcbridge.py` — один в один по духу вашего `bridge.py`: одна работа за раз,
журнал `job-journal.jsonl`, никаких автоматических повторов POST.

Переменные окружения для агента:

```text
PC_BRIDGE_URL             = https://pc-bridge-xxxx.onrender.com
PC_BRIDGE_OPERATOR_TOKEN  = ваш OPERATOR_TOKEN
```

**Передача токена приватно.** Не публикуйте токен в чате и в репозитории. Варианты:
положить файл `pc_bridge_token.txt` в Google Drive (к подключённому аккаунту) — агент прочитает его
через Drive-коннектор и будет держать только в памяти сессии; или задать переменные вручную
в среде агента.

## 4. Протокол заданий

| op | Параметры | Результат |
|---|---|---|
| `status` | — | hostname, ОС, workdir, режим, время |
| `run` | `cmd` | exit_code, stdout, stderr (PowerShell на Windows) |
| `list` | `path` (опц.) | список файлов/папок с размерами |
| `read` | `path` | текст файла + sha256 (до 200 КБ) |
| `write` | `path`, `content` | запись + sha256; прежняя версия уходит в `.pcbridge-backups/` |

Состояния заданий: `queued → delivered → answered` (плюс `expired` — истёк TTL, нужна сверка, повтор вслепую запрещён).
Сервер не примет новое задание, пока предыдущее не завершено (HTTP 409 `busy`).

Примеры:

```bash
python operator/pcbridge.py status
python operator/pcbridge.py job '{"op":"status","ttl":60}'
python operator/pcbridge.py job '{"op":"run","cmd":"Get-ChildItem","ttl":120}'
python operator/pcbridge.py job '{"op":"write","path":"note.txt","content":"hi","ttl":60}'
python operator/pcbridge.py job '{"op":"read","path":"note.txt","ttl":60}'
```

## 5. Безопасность — прочтите обязательно

1. **`OPERATOR_TOKEN` = полный удалённый доступ к ПК** (команды, файлы). Это ваш личный пароль: не светите в читах/скриншотах, не коммитьте. Утечка = ротация токена в Render и перезапуск клиента.
2. Два разных токена (оператор/устройство) — устройство не может принимать задания оператора и наоборот.
3. Работайте в `confirm`-режиме, пока не доверяете потоку; держите `workdir`-ограничение включённым.
4. Relay слушает публичный HTTPS — защита только токенами. Это осознанный компромисс (как в FridMan), TLS-проверку не отключать.
5. Это средство для **вашего** ПК и **вашей** автоматизации. Не ставьте клиент на чужие машины.
6. Windows Defender/антивирус может спросить про сетевой доступ python — разрешите для частной сети.

## 6. Ограничения Render Free

- Инстанс «засыпает» при простое; пока `pc_agent` работает, его опросы держат сервис активным.
- Если клиент был выключен долго — первый запрос проснёт сервис за ~30–60 секунд.
- 512 МБ RAM и 0.1 CPU хватает: relay только пересылает JSON. Для «zero downtime» есть платные тарифы ($7+).

## 7. Что дальше (расширение ops)

`ALLOWED_OPS` в `server.py` и `OPS` в `client/pc_agent.py` — единственное место, куда добавляются новые
типы заданий: управление браузером, запуск локальной LLM (Ollama), cron-расписания и т.д.
Остальной протокол менять не нужно.

## Диагностика

| Симптом | Причина | Решение |
|---|---|---|
| `401 unauthorized` | Неверный токен или не тот (OPERATOR вместо DEVICE) | Проверьте переменные; в Render — Regenerate при утечке |
| `online: false` в status | Клиент не запущен / упал | Запустите `pc_agent.py`, смотрите его консоль |
| `busy` (409) | Есть незавершённое задание | Дождитесь/сверите его через `status`, не слайте повтор |
| `expired` у задания | Клиент не ответил за TTL | Сверьтесь со статусом; увеличьте `ttl` (макс. 600) |
| Долгий первый запрос | Free-инстанс просыпается | Норма для Render Free; клиент держит его активным |
