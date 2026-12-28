# M5 Bridge · чат с моделями и пульт M5Stack Cardputer-Adv

![m5v1: a voice AI remote for your PC](docs/img/banner.png)

> **English:** m5v1 turns an **M5Stack Cardputer-Adv** into a pocket remote for a Windows PC. Speak or
> type on the device and the PC bridge (local speech recognition with faster-whisper) can run
> **Claude Code** or **OpenAI Codex** agents and show their actions and answers on the device, type into
> **any open window** (Claude Desktop, ChatGPT, a messenger…) and read the reply back from the screen,
> act as a **wireless keyboard and mouse**, and run **quick PC commands** (volume, media, windows, lock).
> Agent permission prompts are answered on the device. Documentation is in Russian.

Cardputer подключается к Wi-Fi, записывает голос (или берёт текст с клавиатуры) и отправляет его
мосту на ПК. Мост распознаёт речь локально и выполняет команду в выбранном режиме. Ответ
возвращается на экран Cardputer.

| Режим | Что делает |
|---|---|
| **CLAUDE** | агент Claude Code на ПК: файлы, проекты, код, поиск. Действия и ответ видны на экране, разрешения подтверждаются на Cardputer |
| **CODEX** | то же с агентом OpenAI Codex |
| **ОКНО** | любое открытое окно ПК (чат Claude Desktop, ChatGPT, мессенджер): сообщение вставляется и отправляется, ответ считывается с экрана |
| **КЛАВ** | Cardputer работает как клавиатура и мышь ПК, голос — диктовка в активное окно |

И во всех режимах: **Fn+P** — быстрые команды ПК, **Fn+O** — выбор окна.

```
Cardputer ──Wi-Fi──► мост на ПК (aiohttp :8765) ──► faster-whisper ──► claude -p / codex exec
   ▲  UDP :8766 поиск моста        │                                    окно ПК (UI Automation)
   └──────────── ответ ◄───────────┘                                    клавиатура/мышь (SendInput)
```

## Чат с локальными и облачными моделями

Откройте **[Чат](http://localhost:8765/chat)** на компьютере с мостом. Для первого входа
понадобится токен из раздела `[server]` в `bridge/config.toml`. Для чата достаточно ПК и одной модели.

Один запрос можно отправить сразу четырём исполнителям. Например, приложите XLSX,
попросите Qwen посчитать итог, а Codex найти лидера. В каждой сессии есть своя история,
отдельные роли и список исполнителей. Доступны LM Studio, Ollama, DeepSeek, Unsloth Studio,
совместимые API, Codex CLI, DeepSeek Harness и интеграция с открытыми чатами Orca.

Кнопка **M5** закрепляет чат. На пульте в режиме CODEX введите `m5 37+5`.
Ответ появится в чате и на экране пульта. Обычная команда без префикса по-прежнему идёт в Codex.

**[Как подключить модели, приложить документы и настроить пульт](docs/ЧАТ.md)**

![Анализ таблицы в LM Studio и Codex](docs/img/chat.png)

## Панель моста

Откройте **[панель моста](http://localhost:8765/)** и выберите **Codex** или **Claude** на карте.
Справа можно отправить команду, выбрать сессию, увидеть шаги и ответ, остановить выполнение.
Вкладка **Задачи** показывает историю и очередь, **Процессы** — PID моста и запущенных им агентов.
Кнопка **Авто** переключает консоль на поступающие задачи. **Демо** показывает пример без запуска агентов.

В центре карты медленно вращается рой из 200 нейронов. При работе агента импульсы проходят
по связям. В центре роя отображаются запрос подтверждения, результат или ошибка. Кнопка паузы
в углу карты останавливает движение, при этом статусы и консоль продолжают обновляться.

На этом ПК просмотр доступен сразу. Для управления агентами нужен `token` из раздела
`[server]` в `bridge/config.toml`. С другого устройства в сети токен нужен и для просмотра.
Шестерёнка открывает настройки запуска моста и автозапуска Windows. Если мост выключен,
откройте **[локальный менеджер](http://localhost:8764/)**.

![Карта моста и консоль Codex в деморежиме](docs/img/panel.png)

## Документация

| Документ | Для кого |
|---|---|
| **[docs/УСТАНОВКА.md](docs/УСТАНОВКА.md)** | установка с нуля: мост, прошивка, связывание, автозапуск |
| **[docs/ИНСТРУКЦИЯ.md](docs/ИНСТРУКЦИЯ.md)** | как пользоваться: режимы, голос, все горячие клавиши, решение проблем |
| **[docs/НАСТРОЙКА.md](docs/НАСТРОЙКА.md)** | права агентов, Codex, свои команды, распознавание, доступ из другой сети, разработка |

## Быстрый старт

1. Нужны ПК с Windows, Python 3.12+ и выбранная модель или агент. Для пульта нужен Cardputer-**Adv**.
2. Мост:
   ```powershell
   git clone https://github.com/iQprofyTech/m5v1.git
   cd m5v1
   py -3.13 -m venv .venv
   .venv\Scripts\python -m pip install -r bridge\requirements.txt esptool
   cd bridge
   ..\.venv\Scripts\python -m m5bridge --no-preload
   ```
3. Для пульта откройте второй терминал в корне проекта. Соберите оба образа командой
   `powershell -ExecutionPolicy Bypass -File tools\build_firmware.ps1`. Они появятся в `dist\release`.
   Перед записью сохраните заводскую прошивку и выберите [способ установки](docs/УСТАНОВКА.md#4-прошить-cardputer).
4. Связывание: `.venv\Scripts\python tools\provision.py --port COM3 --ssid "ВашаСеть"`.
5. Автозапуск моста: `powershell -ExecutionPolicy Bypass -File tools\install_autostart.ps1`.

Подробно, с вариантами и решением проблем: [docs/УСТАНОВКА.md](docs/УСТАНОВКА.md).

## Безопасность

- Мост даёт управление ПК, поэтому все запросы к нему требуют токен из `bridge\config.toml`.
  Токен создаётся случайным при первом запуске и в git не попадает.
- По умолчанию агенты **только читают** файлы. Расширение прав настраивается в `config.toml`
  ([НАСТРОЙКА.md](docs/НАСТРОЙКА.md)).
- Голосовые команды выполняются только после подтверждения **Enter** на устройстве.
- Речь распознаётся на ПК локально.

## Состав

| Путь | Что это |
|---|---|
| `bridge/m5bridge/` | мост: HTTP API, распознавание речи, агенты Claude/Codex, окна, ввод, команды |
| `firmware/` | прошивка Cardputer-Adv (PlatformIO, arduino-esp32 3.x) |
| `tools/provision.py` | записать в устройство по USB сеть Wi-Fi, токен и адреса моста |
| `tools/install_autostart.ps1` | автозапуск: менеджер моста (`python -m m5bridge.control`) при входе в Windows |
| `tools/test_bridge.py` | проверить мост без устройства |
| `tools/backup_flash.ps1` | копия флеш-памяти устройства (только чтение) |
| `tools/launcher_install.py` | установить прошивку в M5Launcher по USB |
| `tools/make_release.py` | собрать файлы релиза из собранной прошивки |

## Лицензия

[MIT](LICENSE). Сторонние компоненты (M5Unified, M5Cardputer, ArduinoJson, faster-whisper и др.)
распространяются по своим лицензиям. Заводская прошивка M5Stack в проект не входит.
