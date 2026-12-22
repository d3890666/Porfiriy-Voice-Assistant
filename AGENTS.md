# Porfiriy Voice Assistant - AI Memory & Project Conventions

Этот файл содержит память проекта, актуальные процессы разработки/деплоя и правила для агента. **Агент обязан учитывать этот файл при каждом новом сеансе работы.**

> **Живая База Знаний (`docs/kb/`) и автотесты (`tests/`):** Актуальная карта архитектуры, реестр модулей/роутов и журнал рефакторинга ведутся в `docs/kb/00_INDEX.md` .. `06_ROADMAP.md` и машинной карте `docs/kb/kb_manifest.json` (обновление: `python tools/kb_index.py build`). После любых правок кода обязательно прогонять `pytest tests/` (включая архитектурные гейты `tests/test_10_architecture_gates.py`).

---

# 🛑🛑🛑 ГЛАВНЫЕ ЖЕЛЕЗНЫЕ ПРАВИЛА ОБНОВЛЕНИЯ ДЛЯ АГЕНТА (ЧИТАТЬ В ПЕРВУЮ ОЧЕРЕДЬ!) 🛑🛑🛑

## 🚨 ПРАВИЛО №1: СКОМПИЛИРОВАТЬ И ПОЛОЖИТЬ ПРОШИВКУ ДЛЯ ESP32 ПЕРЕД PUSH!
**ЕСЛИ ХОТЬ КАК-ТО МЕНЯЛСЯ КОД ПРОШИВКИ ESP32 ИЛИ ДОБАВЛЯЛИСЬ НОВЫЕ ФИЧИ/КОМАНДЫ ДЛЯ КОЛОНОК:**
1. **ОБЯЗАТЕЛЬНО ПОДНЯТЬ ВЕРСИЮ В КОДЕ ПРОШИВКИ**: В файле `esp32_firmware/src/main.cpp` изменить `#define FIRMWARE_VERSION "X.X.XX"`.
2. **СКОМПИЛИРОВАТЬ ПРОШИВКУ ЧЕРЕЗ PLATFORMIO**:
   Выполнить: `pio run -d esp32_firmware`
3. **ОБЯЗАТЕЛЬНО СКОПИРОВАТЬ СКОМПИЛИРОВАННЫЙ БИНАРНИК В АДДОН**:
   Скопировать `esp32_firmware/.pio/build/esp32-s3-devkitc-1/firmware.bin` в `backend/firmware/firmware.bin`.
4. **СИНХРОНИЗИРОВАТЬ ЦЕЛЕВУЮ ВЕРСИЮ В БЭКЕНДЕ**: В файле `backend/device_manager.py` указать `TARGET_FIRMWARE_VERSION = "X.X.XX"`.
> **ПОЧЕМУ ЭТО КРИТИЧНО:** Аддон раздает файл `backend/firmware/firmware.bin` колонкам по воздуху (WebSocket OTA). Если агент не скомпилирует бинарник и не положит его в `backend/firmware/firmware.bin`, пользователь нажмет кнопку «⚡ OTA», но колонка прошьет старый код! Пользователь шьет плату на **другом компьютере** через веб-интерфейс, используя готовый `firmware.bin` — агент не запускает `pio run -t upload`.

## 🚨 ПРАВИЛО №1б: WEAR OS APK (PIXEL WATCH 2 OTA)
**ЕСЛИ МЕНЯЛСЯ КОД ПРИЛОЖЕНИЯ `wear_os_app/` (`ru.porfiriy.watch`):**
1. **ПОДНЯТЬ ВЕРСИЮ В `wear_os_app/app/build.gradle.kts`**: увеличить `versionCode` и обновить `versionName = "X.Y.Z"`.
2. **СОБРАТЬ РЕЛИЗНЫЙ APK С ТЕМ ЖЕ KEYSTORE**:
   В `wear_os_app/` с установленным `ANDROID_HOME` (JDK 17 + Android SDK) выполнить `./gradlew assembleRelease` (на Windows `.\gradlew.bat assembleRelease`). Приложение **обязательно** должно подписываться релизным ключом (`~/.android/porfiriy-watch.jks`, alias `porfiriy`), иначе Android отклонит OTA-обновление поверх установленной версии!
3. **СКОПИРОВАТЬ APK В АДДОН**: скопировать `wear_os_app/app/build/outputs/apk/release/app-release.apk` в `backend/firmware/porfiriy-watch.apk`.
4. **СИНХРОНИЗИРОВАТЬ ВЕРСИЮ В БЭКЕНДЕ**: В файле `backend/device_manager.py` обновить `TARGET_WATCH_VERSION = "X.Y.Z"`.

## 🚨 ПРАВИЛО №2: ВСЕГДА ПОДНИМАТЬ ВЕРСИЮ АДДОНА В CONFIG.YAML И ОБНОВЛЯТЬ НАПРЯМУЮ НА HA!
**ПЕРЕД КАЖДЫМ `git push` С ЛЮБЫМИ ИЗМЕНЕНИЯМИ ДЛЯ ПОЛЬЗОВАТЕЛЯ:**
1. **УВЕЛИЧИТЬ ВЕРСИЮ** в `config.yaml` (`version: "1.0.0.XX"`).
2. **ПЕРЕСОБРАТЬ FRONTEND (ЕСЛИ МЕНЯЛСЯ `frontend/`)**: `backend/static/` теперь является Vite+Preact сборкой из `frontend/` (`npm run build` генерирует content-hashed `./assets/app-<hash>.js` и `./assets/index-<hash>.css`), а `{{VERSION}}` в `backend/static/index.html` подставляется динамически из `config.yaml`. Ручные правки `?v=...` в `index.html` больше не требуются. *(Для чисто документационных правок в `AGENTS.md`/`CHANGELOG.md`/`docs/kb/` без изменений кода аддона поднимать версию и пересобирать аддон не требуется.)*
> **ПОЧЕМУ ЭТО КРИТИЧНО:** Home Assistant проверяет обновления ТОЛЬКО по номеру `version` в `config.yaml`.

### Прямой доступ и обновление на Home Assistant (после одобрения пользователя!)
*   У агента настроен **беспарольный SSH-доступ к серверу Home Assistant (`BatchMode=yes`)**. Точный хост, порт, slug аддона, внутренний URL и все доступы к остальным серверам/API хранятся строго вне git в `/share/.porfiriy_infra_notes.json` на сервере HA.
*   После `git push` в `main` агент **напрямую обновляет и проверяет аддон на HA** (когда пользователь просил сделать/обновить или утвердил план):
    *   Обновление аддона: `ha store reload && ha apps update <addon_slug>` *(использовать `ha apps ...`, так как `ha addons` в HA 2026.11 помечена deprecated)*.
    *   Проверка статуса и логов: `ha apps info <addon_slug>`, `ha apps logs <addon_slug> -n 200`.
    *   HTTP API аддона внутри HA: `/api/devices`, `/api/providers`, `/api/watch/apk/info`, управление Станцией `/api/station/{mac}/stationd`, а также отправка уведомлений пользователю в Telegram от имени Порфирия через `POST /api/providers/builtin.telegram_bot/test` (`target="denis"`).
*   **Технюансы работы по SSH с HAOS:**
    *   Из Windows PowerShell передавать многострочные bash-скрипты на HA через пайп: `@' ... '@ | ssh -p <port> -o BatchMode=yes root@<host> "tr -d '\r' | bash -s"` (исключает проблемы с экранированием кавычек и CRLF).
    *   На хосте HAOS нет `python3` — для парсинга и HTTP-запросов на хосте использовать `jq` и `curl`.
    *   При деплое `stationd` через внутренний Docker URL аддона (`POST /api/station/{mac}/stationd` с `action: "deploy"`) **обязательно** передавать заголовок `-H "Host: <HA_LAN_IP>:8099"`, чтобы в `/data/opt/porfiriy_host` на Станции записался реальный LAN IP Home Assistant, а не внутренний адрес Docker-сети.

## 🚨 ПРАВИЛО №3: ВСЕГДА ПУШИТЬ В ВЕТКУ MAIN!
**ДЛЯ ОТПРАВКИ ИЗМЕНЕНИЙ В GITHUB:**
Выполнять: `git push origin main` (или `git push origin HEAD:main`, если локальная рабочая ветка отличается, например worktree).

## 🚨 ПРАВИЛО №4: ВСЕГДА И СТРОГО ИСПОЛЬЗОВАТЬ ТОЛЬКО GEMINI LIVE API (WEBSOCKET) ДЛЯ ЖИВЫХ СЕССИЙ!
**НИКОГДА НЕ ПЕРЕВОДИТЬ ЖИВЫЕ ГОЛОСОВЫЕ/ДИАЛОГОВЫЕ СЕССИИ НА ЧТО-ТО КРОМЕ LIVE API:**
1. **ЗАПРЕЩЕНО** заменять основной диалог REST-вызовами `generate_content` или сторонними текстовыми эндпоинтами Google API.
2. **ВСЕ ОСНОВНЫЕ ЗАПРОСЫ** (ESP32, Яндекс Станция 2, Wear OS, Telegram Gateway, PC Streamer) и синтез фраз (`phrase_manager.py`) обязаны идти **СТРОГО через WebSocket Gemini Live API (`bidiGenerateContent`)**.
3. **СТРОГО ТА МОДЕЛЬ, ЧТО ВЫБРАНА В НАСТРОЙКАХ**: Основная модель берётся из `options["gemini_model"]` (например, `models/gemini-3.8-live`); при сбое/ошибке квоты допускается переключение на явно заданную пользователем резервную Live-модель `options["gemini_fallback_model"]` — тоже строго через Live API. НИКАКИХ скрытых фолбэков на не-Live модели!
4. Live-модели Gemini поддерживают модальность `response_modalities=["AUDIO"]` (модальность TEXT отклоняется сервером Google с ошибкой `1007`). Для текстовых каналов (`alice_tts`, `wear_os`, Telegram-карточки/текст) включается `output_audio_transcription=types.AudioTranscriptionConfig()`, а текст собирается из потока `server_content.output_transcription.text`.
5. Отправка клиентского контента выполняется через `session.send_client_content(...)`, а ответы на вызовы инструментов (`tool_call`) — через `session.send_tool_response(...)`.
6. **`BigModelPool` (`backend/big_models.py`)** (отдельный пул с приоритетами и ротацией ключей, БЕЗ `GoogleSearch` grounding — см. правило про веб-поиск ниже) используется **исключительно** как вспомогательный слой: `Context Gate` (сжатие больших ответов инструментов), явный `ask_big_model`, пост-фактчекинг `web_search` (через Serper) и LLM-фолбэк для сложной нормализации чисел (`text_formatter.py`). Он никогда не подменяет основную Live-модель.

---

## Архитектура проекта (актуально на v1.0.0.12)
*   **Единый 2-модельный пайплайн (`PorfiriyKernel` + `BigModelPool`)**:
    *   `backend/kernel/porfiriy_kernel.py`: единая точка входа `PorfiriyKernel.run_turn(TurnRequest)` (строго Gemini Live API `bidiGenerateContent`), а также общие Live-примитивы `run_single_shot_live(...)` (используется в `PhraseManager.synthesize_text` и `IntercomWatcher._verify_with_gemini`) и `execute_live_tool_batch(...)` (общий диспетчер `tool_call` для `station_ws.py` и `watch_ws.py` с `chrome_semaphore` и мультимодальным `FunctionResponse.parts` + fallback).
    *   `BigModelPool` (`backend/big_models.py`) остаётся исключительно вспомогательным слоем (`ask_big_model`, `Context Gate`, фактчекинг `web_search`, `homelab_investigate`, ITN-фолбэк, vision-фолбэк в Telegram).
*   **Модульный Backend (`backend/main.py` + `backend/app_context.py`)**:
    *   `backend/app_context.py` — единый контекст приложения и event-loop-safe keep-alive HTTP-пул `borrow_http_session()` (используется плагинами `yandex_maps`, `kinowatch`, `keenetic`, `homelab`).
    *   `backend/storage/` — репозитории SQLite (`schema.py`, `scopes.py`, `memory_repo.py`, `users_repo.py`, `providers_repo.py`, `scheduler_repo.py`, `dialogues_cards_repo.py`, `cluster_sync_repo.py`); `backend/db.py` — тонкий фасад обратной совместимости.
    *   `backend/capabilities/` — схемы нативных инструментов (`declarations.py`), обработчики (`ha_music_handlers.py`, `scheduler_handlers.py`, `search_bigmodel_handlers.py`, `vision_intercom_handlers.py`) и диспетчер `registry.py`; `backend/tool_executor.py` — тонкий фасад.
    *   `backend/channels/` — тонкие транспортные адаптеры: `station_ws.py`, `watch_ws.py`, `ws_router.py` и `telegram/` (`gateway.py`, `menus_and_commands.py`, `content_hooks.py`, `video_downloader_hook.py` — скачивание Instagram Reels / TikTok / YouTube Shorts / VK Clips через `yt-dlp` без вызова LLM).
    *   `backend/api/` — разделённые HTTP-роуты (`devices_station_routes.py`, `providers_plugins_routes.py`, `system_cluster_schedules_routes.py`, `users_biometrics_routes.py`, `debug_and_legacy_routes.py`).
    *   `backend/watchers_base.py` — базовый класс персистентного вотчера `PersistentWatcherBase` (на него переведён `IntercomWatcher`).
    *   **Удалённые рудименты:** `openai_service.py`, `fast_commands.py`, `dlna_player.py`, `client/*` (PC Streamer), legacy `backend/static/app.js` и `style.css`, а также устаревший `audioop` (заменён на векторизованный `numpy`).
*   **Новый Web UI (`frontend/` → `backend/static/`, Vite + Preact)**:
    *   HA-style боковая панель, светлая/тёмная тема, 1-колоночная мобильная адаптация, поиск `Ctrl+K`, пакетное сохранение (`DirtyBar`) и схема-ориентированные формы (`SchemaForm` со слайдерами `−`/`+`).
    *   5 разделов: `DashboardPage` (Пульт, `/api/system/self_check`, песочница `/api/debug/turn`, лента `/api/activity/feed`), `DevicesPage`, `UsersPage`, `PluginsPage` (включая per-tool тумблеры `disabled_tools` и селектор `default_player` для MA MCP), `SystemPage` (статус/разбан `BigModelPool`, тихий режим, промпты, кластер, скачать/восстановить бэкап `/api/backup/restore`, логи).
*   **Music Assistant MCP, `PlaybackStateWatcher` и звук на Станции (`v1.0.0.4–v1.0.0.13`)**:
    *   Мультизонный `PlaybackStateWatcher` (`backend/playback_watcher.py`) + единый инструмент `media_control` управляют воспроизведением и громкостью во всех зонах/колонках (`MA` / `AirPlay` / `idle`), сохраняя `last_active_source`.
    *   `porfiriy_stationd.py` читает `/tmp/shairport-sync-metadata` (`ShairportMetadataDacp`) и шлёт нативные DACP-команды (`pause`, `play`, `next`, `previous`, `volume_up/down`) прямо на iPhone, с авто-возвратом ALSA `Music=95%` по окончании AirPlay.
    *   При активном MA MCP устаревшие `search_music_assistant`/`play_music_assistant` и дублирующие `control_player`/`set_volume` автоматически скрываются — MA MCP отвечает только за поиск и запуск (`search_music`, `play`).
*   **Ключевые модули ядра**: `config.py`, `device_manager.py`, `gemini_client.py`, `big_models.py`, `plugin_registry.py`, `prompt_builder.py`, `serper_search.py`, `text_formatter.py` (гибридный русский ITN чисел), `scheduler.py` (`SchedulerEngine` + HA-триггеры), `quiet_mode.py`, `tg_approvals.py`, `mcp_client.py` (Streamable HTTP), `phrase_manager.py`, `audio_utils.py`.
*   **Встроенные плагины (`backend/plugins/`)**:
    *   `telegram_bot.py` — отправка сообщений/HTML-карточек (с поддержкой авто-миграции супергрупп `migrate_to_chat_id`).
    *   `telegram_userbot.py` — чтение/поиск чатов Telegram на базе Telethon (семейные аккаунты).
    *   `memory.py` — долговременная память (SQLite FTS5) и списки покупок/дел.
    *   `mail_imap.py` — read-only поиск и чтение писем по IMAP (включая Архив и `CHARSET UTF-8`).
    *   `keenetic.py` — управление FQDN/IPv4 группами Keenetic через HA-интеграцию + подтверждения в Telegram.
    *   `kinowatch.py` — KinoWatch / KinoPub (OAuth2 Device Flow + закладки).
    *   `yandex_maps.py` — `builtin.yandex_maps` (Geosuggest с явным percent-encoding + Geocoder для проверенных адресов/ссылок с авто-отправкой в Telegram).
    *   `digest.py` — `builtin.digest` (дайджест Telegram-каналов и важной почты с курсорами прочитанного `digest_cursors`).
    *   `homelab.py` — `builtin.homelab` (read-only диагностика сети/устройств/HA/MCP, многошаговый разбор логов через `BigModelPool`, watchdog и безопасные действия строго через `tg_approvals`).
    *   `max_userbot.py` — `builtin.max_userbot` (read-only чтение/поиск чатов MAX на базе `maxapi-python==2.5.0` с QR-авторизацией через Telegram).
    *   `tg_actions.py` — персистентные интерактивные Telegram Action Cards (`tg_card_actions`, TTL 72 ч).
*   **Внешний MCP (`mcp.marketplaces`)**: Streamable HTTP (`RuMarketplaceMCP`, конфиг и пути сервиса на Windows ПК описаны в `/share/.porfiriy_infra_notes.json`). Промпт с правилами выбора площадок по видам товаров для `compare_prices` (`ozon`, `wildberries`, `yandex_market`, `dns`, `citilink`, `lamoda`, `avito`) и приоритетом карт/кошельков хранится в **`config.prompt_hint`** провайдера `mcp.marketplaces` (`GET/POST /api/providers`, динамически подставляется через `PluginRegistry.get_prompt_snippet`). Карточки товаров и недвижимости Циан (`🏠 Подборка Циан`) автоматически отправляются в Telegram через `PluginRegistry`. *(Примечание: `mcp_client.py` пробрасывает `image`-блоки из MCP, включая `compare_browser_snapshot`, напрямую в Gemini Live через `on_media` → `FunctionResponse.parts`.)*
*   **Home Assistant API (`backend/ha_api.py`)**: Синглтон-клиент REST/WS HA и Music Assistant.
    *   **Личная интеграция `moscow_transport`** (`https://github.com/d3890666/moscow_transport`): работает в энергосберегающем режиме. Доработана до универсального поиска остановки по `entity_id`, `stop_id` и `stop_name` (нормализация `ё`/`е`) в `get_arrivals` и `wake_up`; в живом `prompt_smart_home` на HA задано краткое универсальное правило (4 строки без привязки к конкретным UUID).
*   **Station / Quasar (`backend/quasar_manager.py`, `backend/station_ducking.py`, `backend/station_dist/*`)**: Нативный демон `stationd-1.7` на Яндекс Станции 2 (`LiveKit WakeWord v2` / `openWakeWord`, динамические VAD-слайдеры паузы речи `silence_timeout_ms` / `max_utterance_s` / `listen_timeout_s`, мягкие `eos`/`timeout` биперы, универсальный 5-сек таймер фраз раздумья, ALSA `Master` / `music_duck`).
*   **Wear OS (`wear_os_app/`, `ru.porfiriy.watch`, `v1.0.2`)**: Нативный Kotlin/Compose-клиент для Pixel Watch 2 (`MicRecorder.kt`, `PorfiriyViewModel.kt`, `PorfiriyWebSocketClient.kt`). В `v1.0.2` источник звука переключён на `AudioSource.MIC` + аппаратный `AutomaticGainControl` + мягкий программный буст `2.5×` с лимитером, а защита от тишины переведена на логарифмическую шкалу (`-56 dBFS`, `AtomicInteger`). Раздаётся по OTA из `backend/firmware/porfiriy-watch.apk`.
*   **ESP32 Firmware (`esp32_firmware/src/main.cpp`)** и **PC Client (`client/streamer.py`, `client/debug_client.py`)**.
*   **Нативное зрение Gemini Live и PTZ-камеры (`gemini_client.py`, `tool_executor.py`, `prompt_builder.py`)**: Кадры камер передаются напрямую в `FunctionResponse.parts` (`FunctionResponsePart` + `FunctionResponseBlob`, с fallback на `send_client_content`), чтобы Live-модель видела снимки без галлюцинаций. Для PTZ-камер действуют строгие антигаллюцинационные правила (`camera_image_received`, `previous_preset`, `available_presets`), разделение домашних камер и уличного домофона, поиск животных и полный обход пресетов по запросу.
*   **Умный мониторинг домофона (`intercom_watcher.py`, `models/face_detection_yunet_2023mar.onnx`)**: Инструмент `intercom_watch` получает HLS-поток домофона через `ha_api.get_camera_stream_url` (`rtkey`), локально детектирует лица (YuNet ONNX `640×640`), отправляет на верификацию в Gemini Live и открывает дверь только при подтверждении. Включает режим отладки (кольцевой буфер `/data/intercom_debug/`) и отдельную нативную автоматизацию HA для авто-открытия по звонку.
*   **Синхронизация Станции и защита от случайных нажатий в Web UI (`main.py`, `static/app.js`)**: При подключении Станции сервер автоматически отправляет полный `set_config` (восстанавливая настройки после ребута). В Web UI ползунки скрыты в свёрнутых `<details>`-аккордеонах (сохраняющих состояние между перерисовками), добавлены кнопки `−`/`+` и пакетное сохранение (`stageDeviceConfig` → «Применить»/«Отменить»), а карточка домофона перенесена во вкладку «Плагины».
*   **Двухдомный кластер (`cluster_manager.py`, `plugins/multi_home.py`, `db.py` migration v2)**:
    *   Два равноправных HA-аддона (`moscow` = `Primary`, `dacha` = `Standby`), связь по WireGuard на внешнем порту `:8000` (`/api/cluster/*` с `X-Porfiriy-Cluster-Token`); доступы к дачному HA хранятся в `/share/.porfiriy_infra_notes.json` (`dacha_ha`).
    *   **Железные инварианты БД (`db.py`)**:
        1. Любой новый ключ в `kv_store` **обязан** быть зарегистрирован в `KV_SCOPE_REGISTRY` (`shared` или `local`) или передавать явный `sync_scope` (иначе `ValueError`).
        2. Заводские сиды (`_seed_defaults`) всегда используют `SEED_EPOCH = "1970-01-01T00:00:00+00:00"`, чтобы пустой свежий узел никогда не перетирал настроенного мастера; `users.voice_embedding` при синке обновляется строго через `COALESCE`.
        3. Изоляция `local` vs `shared`: `playbook` в памяти, HA-задачи планировщика, `ha_tracker`, `keenetic`, `homelab` и сессии `telegram_userbot`/`max_userbot` — строго **`local`** (никогда не синхронизируются). Общие чаты, списки, заметки, факты, `users`, `shared`-провайдеры и `cluster_shared_brain_options` — **`shared`** по `sync_uuid` + LWW (`updated_at`) + soft-delete (`deleted_at`).
        4. При несовместимом изменении формата синка поднимать `SYNC_PROTOCOL_VERSION` в `db.py` (защита от рассинхрона версий).
        5. Делегирование `delegate_to_home` (`/api/cluster/delegate`) обязано работать строго через **Gemini Live API** (`GeminiProxyClient` с `system_prompt=...`, `ha_api=...`, `response_modalities=["AUDIO"]`, `manual_vad=True`) и с защитой от рекурсии (`allow_cluster_delegate=False`).
        6. Деплой обновлений выполняется на **оба** узла (Москва + Дача; пути и команды в `/share/.porfiriy_infra_notes.json`).
*   **Звук, голос и шиммеры (железные правила громкости)** — подробно в `docs/AUDIO_AND_MEDIA_ARCHITECTURE.md` (ОБЯЗАТЕЛЬНО читать перед любыми правками звука/медиа):
    1. **НИКОГДА** не отправлять сырой PCM (`synthesize_text`, Gemini audio) или earcons (`get_earcon_pcm(..., volume=1.0)`) на колонки без масштабирования под настройки устройства (Яндекс Станция играет PCM с `1.0` на полной аппаратной громкости).
    2. Любой голос (диалог, планировщик, OpenAI/Quasar, ESP32, PC-стример) обязан проходить через `compute_response_voice_gain(...)` + `scale_pcm16(...)` (с учётом `speaker_volume`, адаптивной громкости и `quiet_mode`).
    3. Любые шиммеры/биперы/таймеры (`wake`, `eos`, `timeout`, `smarthome`, `volume`, `alarm_chime`, тест в Web UI, `play_earcon_ssh`) обязаны проходить через `compute_earcon_volume(base_gain, dev_cfg, options, quiet_active)` (с учётом `earcon_volume_scale` и `quiet_mode`).
*   **Персистентность всех запущенных задач и слежек (переживание рестартов)**:
    - Любые запущенные пользователем фоновые задачи, таймеры, напоминания, отслеживания (`bus_watch`, `intercom_watch` и любые новые вотчеры/радары) **обязаны** сохранять своё активное состояние и дедлайн (`expires_at`) в SQLite (`scheduled_jobs` или локальный ключ `kv_store` в `KV_SCOPE_REGISTRY`) и автоматически восстанавливаться при старте сервера (`_reconcile_on_startup`, `restore_if_active`).
    - При `CancelledError` / остановке контейнера персистентное состояние **НЕ очищается** (очищать только при явном `stop` пользователем, выполнении или истечении таймера).

## Особые правила общения с пользователем и процессом разработки
*   **Никаких самовольных правок и деплоя**: НИКОГДА не редактировать код, не устанавливать сервисы и не деплоить, пока пользователь явно не попросит или не утвердит план (на вопросы, идеи и обсуждения сначала отвечать текстом и предлагать план).
*   **Маркетплейсы без непрошеных тестов**: НЕ запускать тестовые поисковые запросы в маркетплейсы без прямой просьбы пользователя.
*   **Инфраструктура и доступы (строго вне git)**: Все IP-адреса, SSH-учётки, пароли, токены, API-ключи и заметки по домашним серверам хранятся на сервере Home Assistant в `/share/.porfiriy_infra_notes.json` (права `600`, примонтирован и в контейнер Порфирия). **НИКОГДА не коммитить пароли, ключи, токены и приватные IP/chat_id в `AGENTS.md` или репозиторий.**
*   **Выбор модели**: НИКОГДА не предлагать пользователю поменять выбранную модель Gemini на другую. Проблема всегда должна решаться в рамках текущей выбранной модели.
*   **Веб-поиск только через Serper (НЕ Gemini Search Grounding)**: На API-ключах пользователя давно нет квоты на `GoogleSearch` grounding у текстовых моделей `BigModelPool` — передача `enable_google_search=True` сразу даёт `429 RESOURCE_EXHAUSTED`. Для любого веб-поиска, фактчекинга и проверки качественных критериев (`soft_criteria` в турах, маркетплейсах и др.) использовать **Serper** (`backend/serper_search.py`, `options["serper_api_key"]`), а НЕ `enable_google_search=True` в `BigModelPool`.

## Текущие открытые вопросы (контекст на конец сессии)
*   **Отложенные идеи (разделение голосов и серверный аудио-движок)**:
    *   Адаптация серверного `wakeword_engine.py` под stateful ONNX-модель **LiveKit WakeWord v2** (единая модель для Станции, ESP32 и ПК-сервера) и опциональный перенос WW + Silero VAD на сервер, если ребуты Станции продолжатся.
    *   Разделение голосов (слушать и ждать окончания только целевого спикера): (1) Target-Speaker VAD по `voiceprint.py` на сервере; (2) 4-микрофонный Beamforming / DOA на `hw:0,2` (каналы `0, 2, 4, 7`) по углу вейкворда; (3) Target Speaker Extraction (`SpEx+` / `SpeakerBeam` / `MossFormer2`) на ПК-сервере.
*   **Мини-баны маркетплейсов по домашнему IP**: `mcp.marketplaces` (`RuMarketplaceMCP`) и телефон пользователя на домашнем Wi-Fi делят общий WAN IP. Массовые запросы в маркетплейсы иногда вызывают временный IP-лимит, и ссылки не открываются с телефона по Wi-Fi (при переключении на мобильную сеть всё открывается). Обсуждаются варианты решения (изоляция исходящего трафика `mcp.marketplaces` через отдельный РФ-прокси/туннель/4G-модем и/или гибридный поиск через Serper) — ждёт выбора пользователя, без правок до согласования.

## Аппаратная архитектура Яндекс Станции 2 (подтверждено SSH-разведкой)
*   **CPU / ОС**: 64-битное ядро Linux 4.9.68 `aarch64` (4 ядра ARM Cortex-A53 с NEON/asimd), но **32-битный userspace (`armhf`, `/lib/ld-linux-armhf.so.3`, `glibc 2.30`, `libstdc++.so.6.0.28`, BusyBox 1.31.1 без Python)**. При наличии изолированного `arm64` загрузчика (`ld-linux-aarch64.so.1` + `lib64`) на 64-битном ядре свободно запускаются нативные 64-битные бинарники и `onnxruntime` (ARMv8 NEON).
*   **Память и диск**: `489 МБ` RAM (`~310 МБ` доступно в простое), `/data` (`/bkupgrade`) — `198.8 МБ` (`~157 МБ` свободно), `/tmp` (`tmpfs`) — `245 МБ`. Температура SoC в простое `40–42 °C`.
*   **Аудио-захват и аппаратный AEC-loopback**:
    *   `hw:0,1` (`TDM-C-tlv320adc3101-adc`, 2 ch @ 48 кГц) — держится открытым сервисом `S40adc` (`/usr/bin/arecord -D hw:0,1 ... /dev/null`) для подачи аппаратного loopback динамика в PDM-мультиплексор.
    *   `hw:0,2` (`PDM-dummy`, 16 ch @ 48 кГц, `S16_LE`) — единый аппаратно синхронизированный поток: **4 микрофона** (`ch 0, 2, 4, 7` по `hw_feedback_and_mics_raw`, на сыром `hw:0,2` активны `0..7` с выраженным PDM DC-offset — обязателен DC-блокер/HPF!) + **2 канала аппаратного feedback динамика** (`ch 8, 9`) для программного AEC (WebRTC AEC3 / SpeexDSP).
    *   При работающей Алисе `hw:0,2` монопольно занят `maind` (`S99quasar` / `quasar_launcher2`). Системный watchdog (`/etc/init.d/S01watchdog`, `/dev/watchdog`) от `maind` **не зависит** — Алису можно безопасно останавливать (`killall quasar_launcher2 maind`; в BusyBox нет `pkill`), освобождая `hw:0,2`.
*   **Производительность `openWakeWord` (ONNX) на Станции**: полная тройка `melspectrogram.onnx` + `embedding_model.onnx` + `porfiriy.onnx` (IR v10 ➔ `onnxruntime >= 1.19`) на **1 потоке** выполняется за `40.7–45.8 мс` (`max 52.6 мс` при бюджете `80 мс`) — всего **~14% суммарного CPU** (4 ядра), `Temp 40–44 °C`.
*   **Подсветка / периферия**: LED-панель инициализируется `/etc/init.d/S29led_panel_midi`; кнопки и Bluetooth в нативном режиме Порфирия не требуются.

### Алгоритм калибровки микрофонов и усиления Станции 2
При изменении места установки колонки или поиске оптимального качества речи (согласные 2–7 кГц):
1. Остановить `/etc/init.d/S99porfiriy-stationd stop` и прогнать sweep `amixer cset numid=42 <g>` для `g` в `32, 36, 40, 44, 48`, записывая по 1–1.5 с с `arecord -D hw:0,2 -r 48000 -f S16_LE -c 16 -d 1 -t raw -q`, затем сразу вернуть `/etc/init.d/S99porfiriy-stationd start`.
2. Отбросить первые ~50 мс каждой записи (аппаратный PDM startup transient даёт ~0.4% сэмплов в клиппинге независимо от усиления).
3. Сравнить одиночные каналы (`ch0, ch2, ch4, ch7`) против усреднения `avg(0,2,4,7)` по `RMS/dBFS`, `peak` и спектральному балансу `hi/lo` (`2–7 кГц` / `0.1–1.5 кГц`).
4. Выбрать одиночный канал с лучшим `hi/lo` (исключает гребенчатый фильтр на согласных при несовпадении фаз между микрофонами), высокий `pdm_gain` без реального клиппинга и умеренный `mic_gain` (`2.5–4.0x`), чтобы речь держалась в районе `-18..-14 dBFS` без перегруза `tanh`-лимитера (`24000`).
5. **Эталон для текущего постоянного места (`192.168.110.39`)**: `mic_channel = 2` (`ch2`, `hi/lo = -18.6..-19.0 dB` против `-20.7..-22.2 dB` у `avg4`), `pdm_gain = 44`, `mic_gain = 3.0` (`stationd-1.15`).

---

## Последние ключевые релизы (полная история — в `CHANGELOG.md`)
*   **`1.0.0.1–1.0.0.12`**: Большой архитектурный рефакторинг и Живая База Знаний (`docs/kb/` + `tools/kb_index.py` + `pytest tests/`): единый 2-модельный `PorfiriyKernel`, модульные `storage/`, `capabilities/`, `channels/`, `api/`, новый Vite+Preact Web UI (`frontend/` → `backend/static/`), `PersistentWatcherBase`, `yt-dlp` Telegram-хук, замена `audioop` на `numpy`, удаление `openai_service`/`fast_commands`/`dlna_player`/`client/*`, а также интеграция Music Assistant MCP (`disabled_tools`, `default_player`, ALSA `Music=95%`, фикс громкости fallback-фраз Станции).
*   **`0.0.326–0.0.330`**: Двухдомный кластер (`Москва` + `Дача` по WireGuard): `builtin.multi_home`, дельта-синхронизация `shared`-данных (`sync_uuid` + LWW + tombstones), изоляция `local`-плейбуков и HA-задач, Active/Standby failover Telegram-бота, `delegate_to_home` через Gemini Live API, локация/координаты дома для промпта и Яндекс.Карт, мягкая блокировка Standby UI, `SYNC_PROTOCOL_VERSION` и горячие онлайн-бэкапы SQLite (`/api/backup/download`).
*   **`0.0.283–0.0.303`**: Мультиязычная транскрипция (`ru-RU`/`en-US`), калибровка `ch2` Станции 2 (`pdm_gain=44`, `mic_gain=3.0`), нативное зрение Gemini Live (`FunctionResponse.parts`) + PTZ антигаллюцинации, `intercom_watch` (HLS + YuNet `640×640` + Gemini Live + отладка + HA-автоматизация по звонку), авто-синхронизация `set_config` при подключении Станции и реорганизация Web UI (аккордеоны, `−`/`+` степперы, пакетное сохранение, перенос домофона в Плагины).

*   **`0.0.229`**: Wear OS `v1.0.2` (фикс тихого микрофона Pixel Watch 2: `AudioSource.MIC`, `AutomaticGainControl`, мягкий буст `2.5×`, порог тишины `-56 dBFS`, потокобезопасный `AtomicInteger`), подписанный релизный APK для OTA.
*   **`0.0.228`**: Динамические слайдеры VAD-паузы речи для Яндекс Станции (`silence_timeout_ms`, `max_utterance_s`, `listen_timeout_s`), мягкие `eos` и `timeout` биперы с авто-mute в тихом режиме, демон `stationd-1.7`.
*   **`0.0.227`**: Гибридный нормализатор русских чисел `text_formatter.py` для Telegram/часов, резервная Live-модель `gemini_fallback_model`, аккордеоны настроек во вкладке «Мозг», переключатель `ww_server_enabled`, подсказки и Telegram-карточка Циан (`🏠 Подборка Циан`).
*   **`0.0.226`**: Фикс целевого `chat_id` в `builtin.yandex_maps`, умный пост-фактчекинг `web_search` против актуальной даты, авто-обработка `migrate_to_chat_id` в Telegram и быстрый выход после текстовой карточки.
*   **`0.0.224–0.0.225`**: Встроенный плагин `builtin.yandex_maps` (Geosuggest с явным percent-encoding + Geocoder + авто-отправка в TG) и универсальный 5-сек таймер фраз раздумья с 10 не повторяющимися фразами.
*   **`0.0.220–0.0.223`**: Запуск нативного клиента Wear OS (Pixel Watch 2) + OTA по WebSocket, единая БД диалогов `dialogue_messages`, Telegram Reply-треды (глубина 16), умный ночной тихий режим и адаптивная громкость.
