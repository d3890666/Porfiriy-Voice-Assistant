# Porfiriy Voice Assistant (`v0.0.351`) — Полная архитектура текущей системы (без фронтенда `backend/static/*`)

> Документ составлен по результатам полного двухпроходного аудита 100% кодовой базы (56 Python-модулей / 52 класса / 966 функций и методов + прошивка ESP32-S3 C++ + нативный демон `stationd` и сервис-скрипты Яндекс Станции 2 + Wear OS Kotlin приложение `v1.0.5` + PC-клиенты) и служит эталонной спецификацией **«как всё реально устроено и что нельзя потерять при рефакторинге»**.
> Полный поимённый чек-лист всех функций, классов, 131 HTTP/WS-роута, 15 SQLite-таблиц и 51 инструмента вынесен в парный документ `docs/CURRENT_CONTRACTS_AND_INVENTORY.md`.

---

## 1. Топология рантайма, процессы и сетевые порты

Аддон Home Assistant (`slug: porfiriy_voice_assistant`, `init: false`) стартует из `run.sh`, который через `bashio::services` экспортирует `HA_MQTT_HOST/PORT/USERNAME/PASSWORD` и запускает **единый процесс `python3 /backend/main.py`** в одном `asyncio` event loop (плюс фоновые потоки `paho-mqtt` и `asyncio.to_thread` для SQLite/ONNX/IMAP/ffmpeg).

### Открытые порты и серверы внутри процесса
1. **Порт `8765/tcp` (`websockets.serve(handle_client, "0.0.0.0", 8765)`)** — главный бинарно-текстовый WebSocket-сервер голосовых устройств (`ping_interval=30`, `ping_timeout=60`). По полю `device_type` в первом JSON-сообщении `{"type": "register", ...}` мультиплексирует соединение в одну из **4 независимых реализаций сессий** в `backend/main.py`:
   - `handle_client` (`L85–803`) — **ESP32-S3** колонки (`device_type="esp32"`, по умолчанию) и текстовые debug-клиенты;
   - `handle_pc_streamer` (`L805–1189`) — тонкий **PC Streamer** (`device_type="pc_streamer"`), всегда работающий через серверный `WakeWordEngine`;
   - `handle_yandex_station_streamer` (`L1192–2747`) — нативный демон **`porfiriy_stationd.py`** на Яндекс Станции 2 (`device_type="yandex_station"`);
   - `handle_watch_client` (`L2750–3424`) — часы **Pixel Watch 2 / Wear OS** (`device_type="wear_os"`).
2. **Порт `8099/tcp` (HA Ingress `WebServer`, `aiohttp` в `backend/web_server.py`)** — обслуживает:
   - 123 REST/SSE роута управления аддоном (`/api/*`, включая SSE `/api/events`, `/api/ww_monitor`, OTA/APK раздачу, диагностику микрофонов, управление Станцией по SSH, пользователей/биометрию, провайдеров/аккаунтов, память, расписания, логи, снимки камер);
   - UPnP/DLNA MediaRenderer роуты (`/dmr/{mac}/*`, регистрируются из `DLNAMediaManager.register_routes(self.app)`);
   - коллбэки состояния от скриптов Яндекс Станции (`POST /api/station/alice_state`, `POST /api/station/airplay_state`);
   - P2P-эндпоинты двухдомного кластера (`/api/cluster/health`, `/api/cluster/sync`, `/api/cluster/delegate`, `/api/cluster/tg_message`).
3. **Порт `8000/tcp` (`OpenAIService`, отдельный `aiohttp` сервер или подключённые роуты в `backend/openai_service.py`)** — внешний порт (проброшен наружу контейнера):
   - OpenAI-совместимый шлюз `POST /v1/chat/completions` (и `/chat/completions`, `GET /v1/models`) для **Quasar Bridge** на Яндекс Станции (режим перехвата фраз у Алисы);
   - **ВНИМАНИЕ (важная особенность текущей реализации)**: P2P-роуты кластера (`/api/cluster/*`) зарегистрированы на `WebServer` (`8099`), а также пробрасываются/проксируются согласно настройке `peer_url` (обычно WireGuard IP `:8000` или `:8099` — проверить при рефакторинге, на каком `aiohttp.Application` висят `/api/cluster/*`!). В текущем `web_server.py:L182–190` они зарегистрированы в `WebServer._setup_routes()`, а в `main.py` `OpenAIService` запускается на `:8000` (либо делит роуты — при рефакторинге обязательно сохранить доступность P2P-роутов на том порту, куда смотрит `peer_url`!).
4. **UDP Multicast `239.255.255.250:1900` (`DLNAMediaManager.start_ssdp`)** — SSDP-анонсы виртуальных DLNA-рендереров для каждой ESP32-колонки (`urn:schemas-upnp-org:device:MediaRenderer:1`).
5. **Фоновые долгоживущие циклы в `main()` (`backend/main.py:L3501–3596`)**:
   - `ha_api.start_state_listener` (внутри `WebServer.start`) — постоянный WebSocket к Home Assistant Core (`max_msg_size=16MB`) с подпиской на `state_changed` всех доменов и пробросом в `PresenceProxyManager`, `QuietModeManager`, `SchedulerEngine`, `IntercomWatcher`;
   - `MQTTDiscoveryManager` (`paho-mqtt` фоновый поток) — автодискавери сущностей колонок + виртуальных `device_tracker.porfiriy_presence_<user>` в HA;
   - `QuietModeManager._clock_loop` (каждые 30 с) — расчёт ночного окна + «кто не спит» и пуш `ww_threshold` на онлайн-устройства при смене фазы;
   - `SchedulerEngine._tick_loop` — выполнение таймеров, будильников, `cron`, `interval`, HA-триггеров и персистентного `bus_watch`;
   - `IntercomWatcher.restore_if_active` — автовосстановление активного наблюдения за домофоном из `kv_store["intercom_active_watch"]`;
   - `TelegramBotGateway.start` — long-polling `getUpdates` (`timeout=35s`, строго только на `Primary`-узле кластера: `cluster_manager.should_poll_telegram()`);
   - `ClusterManager.start` — `_heartbeat_loop` (проверка пира каждые N сек, таймаут 3.5 с, авто-failover `Primary <-> Standby`) и `_sync_loop` (инкрементальная репликация `shared`-данных, таймаут 8.0 с);
   - `BigModelPool.start_periodic_health_check` — фоновая проверка моделей каждые 4 часа с персистентным баном нерабочих/квотных моделей на 4 часа в `kv_store["big_models_health_v1"]`;
   - `_memory_cleanup_loop` (каждые 6 часов) — TTL/decay/cap очистка `memory_items`, `dialogue_messages`, `rich_results`, `tg_card_actions`, `job_runs` и tombstones старше 30 дней.

---

## 2. Хранилище данных, Конфигурация и Двухдомный Кластер (`config.py`, `db.py`, `cluster_manager.py`)

### 2.1. Трёхуровневая конфигурация (и исторический рассинхрон хранилищ)
Сейчас настройки размазаны по **4 местам** (главный кандидат на унификацию при рефакторинге с сохранением обратной совместимости `/data/*`):
1. **`/data/options.json`** (`SYSTEM_OPTIONS_PATH`) — системные опции HA Supervisor (`mqtt_*`, `debug_mode`, `debug_audio`). При сохранении глобальных настроек `web_server.py:L560` пушит их обратно в `POST http://supervisor/addons/self/options`.
2. **`/data/porfiriy_config.json`** (`USER_CONFIG_PATH` в `backend/config.py`) — основной JSON всех глобальных настроек (`gemini_api_key` в виде CSV для round-robin ротации в `get_active_api_key`, `gemini_model`, `gemini_fallback_model`, `gemini_dialogue_model`, `gemini_dialogue_thinking_level`, `voice_name`, `prompt_persona`, `prompt_users`, `prompt_smart_home`, `prompt_general`, `big_models_*`, `serper_api_key`, `quiet_mode_*`, `intercom_*`, `earcon_*`, `ww_*`, `default_music_player`, `ducking_*`, `normalize_numbers_enabled` и др.). Кэшируется в памяти в `_runtime_options`.
3. **`/data/devices.json`** (в `DeviceManager`, `backend/device_manager.py`) — реестр всех зарегистрированных устройств (ESP32, Яндекс Станции, Wear OS, PC Streamer) и их индивидуальных `config` (`DEFAULT_DEVICE_CONFIG`: `mic_gain`, `speaker_volume`, `earcon_volume_scale`, `adaptive_volume_mode`, `ww_threshold`, `ww_vad_threshold`, `ww_patience`, `silence_timeout_ms`, `max_utterance_s`, `listen_timeout_s`, `eos_snr_gate_*`, `eos_vad_keep_threshold`, `eos_voiceprint_cutoff_enabled`, `barge_in_*`, `led_*`, `wake_word_mode`, `output_mode`, `music_player`, `response_player`, `assigned_user_id` и др.). При записи `_save()` принудительно сбрасывает `is_online=False, state="offline"` на диске.
4. **SQLite `/data/porfiriy.db`** (`PorfiriyDB` в `backend/db.py`, 3415 строк, `WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, глобальный `threading.RLock`, новое соединение на каждый вызов + кастомная функция `py_lower` с нормализацией `ё -> е`):
   - **15 таблиц + 3 FTS5-триггера**: `schema_migrations`, `users`, `user_channels`, `tool_providers`, `provider_accounts`, `memory_items`, `memory_fts` (FTS5 virtual table + триггеры `memory_ai/ad/au`), `memory_cleanup_log`, `scheduled_jobs`, `job_runs`, `tool_audit_log`, `rich_results` (кэш карточек 72 ч), `tg_card_actions` (интерактивные кнопки карточек 72 ч), `dialogue_messages` (история диалогов колонок и reply-треды Telegram с защитой от циклов `max_depth=16`), `kv_store`.

### 2.2. Двухдомный кластер Москва ↔ Дача и Железные инварианты репликации
Два равноправных экземпляра аддона (`moscow` и `dacha`) связаны по WireGuard и управляются `ClusterManager` (`backend/cluster_manager.py`) + плагином `builtin.multi_home` (`set_active_home`, `get_homes_status`, `delegate_to_home`):
- **Роли и Failover**: В `kv_store["cluster_desired_primary"]` (`shared`) хранится желаемый мастер (обычно `moscow`). `_recompute_role()` делает узел `Primary`, если он `desired_primary`, либо если он `Standby`, но пир недоступен дольше порога failover. **Только `Primary`** поллит `TelegramBotGateway` (`should_poll_telegram()`) и исполняет `shared`-задачи планировщика! На `Standby`-узле Web UI блокирует редактирование `shared`-настроек.
- **Протокол инкрементального синка (`export_sync_delta` / `apply_sync_delta`, `SYNC_PROTOCOL_VERSION = 1`)**:
  1. **`KV_SCOPE_REGISTRY` обязателен**: любая запись в `kv_store` без зарегистрированного ключа (`shared`: `digest_cursors`, `cluster_user_homes`, `cluster_desired_primary`, `cluster_shared_brain_options`; `local`: `big_models_health_v1`, `homelab_watchdog_state`, `cluster_sync_cursors`, `intercom_active_watch`) и без явного `sync_scope` кидает `ValueError`.
  2. **`SEED_EPOCH = "1970-01-01T00:00:00+00:00"`**: все заводские дефолты (`_seed_defaults`) записываются с эпохой 1970 года, чтобы свежеустановленный пустой узел при первом LWW-синке (`updated_at`) **никогда не затёр** боевых провайдеров, пользователей и настройки живого мастера.
  3. **Защита биометрии**: `users.voice_embedding` и файлы эталонных голосов/фото обновляются строго через `COALESCE` (пустой эмбеддинг с другого узла не стирает обученный профиль).
  4. **Строгая граница `shared` vs `local`**:
     - `shared` (синхронизируются по `sync_uuid`, `updated_at`, soft-delete `deleted_at` с хранением tombstones 30 дней): `users`, `user_channels` (кроме `ha_tracker`), `memory_items` (`fact`, `note`, `list_item`, `preference` — **КРОМЕ `playbook`!**), `tool_providers` / `provider_accounts` общих сервисов (`telegram_bot`, `mail_imap`, `kinowatch`, `yandex_maps`, `digest`, `multi_home`), общие задачи `scheduled_jobs` (без локальных HA-триггеров и без `voice`-доставки в конкретную комнату), `rich_results`, `tg_card_actions`, `dialogue_messages` (канал Telegram) и `SHARED_BRAIN_OPTION_KEYS` (ключи/модели/персона из `porfiriy_config.json` через `cluster_shared_brain_options`).
     - `local` (**никогда не покидают свой дом**): `memory_items` с `kind='playbook'` (инструкции по конкретным устройствам дома), `user_channels` типа `ha_tracker`, сессии `builtin.telegram_userbot` и `builtin.max_userbot` (чтобы два IP одновременно не открывали один MTProto/MAX сокет и не ловили `AuthKeyDuplicatedError`!), `builtin.keenetic`, `builtin.homelab`, `mcp.*`, локальные HA-задачи и `bus_watch`/`intercom_watch`.
  5. **Междомовая маршрутизация и делегирование**:
     - В `cluster_user_homes` хранится, в каком доме сейчас каждый жилец (обновляется вручную через `/home` / `set_active_home` / Web UI или автоматически по `PresenceProxyManager` → `touch_user_presence`).
     - Если жилец пишет в Telegram, а его активный дом — `dacha` (которая сейчас `Standby` и не поллит TG), `moscow` пересылает апдейт на дачу через `POST /api/cluster/tg_message` (`forward_tg_message_to_peer`), чтобы запрос выполнился в контексте дачного HA и локальных дачных устройств!
     - Инструмент `delegate_to_home(target_home, request)` вызывает `POST /api/cluster/delegate` → `execute_local_delegated_request()`, который поднимает полноценную локальную сессию **`GeminiProxyClient` (строго Live API, `response_modalities=["AUDIO"]`, `manual_vad=True`)** с локальным `ha_api` второго дома и защитой от бесконечной рекурсии (`allow_cluster_delegate=False`).
  6. **Горячие бэкапы**: `PorfiriyDB.create_backup()` делает консистентный `sqlite3.Connection.backup()` с ротацией `keep_last=7` (доступно по `/backup` в TG и `GET /api/backup/download`) и умеет восстанавливать `shared`-таблицы при старте (`_restore_shared_from_backup_if_present`).

---

## 3. Ядро Gemini Live API, Промпты, Progressive Disclosure и `BigModelPool`

### 3.1. Железный стандарт Gemini Live (`gemini_client.py`)
- **Единый протокол диалога**: ВСЕ голосовые и текстовые диалоговые каналы (ESP32, Яндекс Станция `stationd`, Яндекс Станция `OpenAIService`, Wear OS, Telegram Gateway, `PhraseManager.synthesize_text`, `IntercomWatcher._verify_with_gemini`, `ClusterManager.execute_local_delegated_request`) работают **исключительно** через WebSocket `client.aio.live.connect` (`bidiGenerateContent`).
- **Модальность и API версия**:
  - `response_modalities=["AUDIO"]` **всегда** (текстовая модальность на Live-моделях отклоняется Google с кодом `1007`). Для каналов, которым нужен текст (`OpenAIService` в режиме `alice_tts`, `Wear OS`, `TelegramBotGateway`, `IntercomWatcher`), включается `output_audio_transcription=types.AudioTranscriptionConfig()`, а также `input_audio_transcription` (`["ru-RU", "en-US"]`), и текст склеивается из `server_content.output_transcription.text`.
  - Выбор версии API в `GeminiProxyClient`: при `manual_vad=True` используется **`v1beta`** (с `AutomaticActivityDetection(disabled=True)`, `activity_handling="NO_INTERRUPTION"`, `turn_coverage="TURN_INCLUDES_ONLY_ACTIVITY"` — клиент управляет границами речи через `ActivityStart` / `ActivityEnd` или отправку завершённого хода); при серверном VAD (`ESP32`, `PC Streamer`) — **`v1alpha`** с `silence_duration_ms` (по умолчанию `600` мс).
  - Для моделей с `extended-thinking` пропускается `BLOCKING` behavior в объявлениях тулов (`v0.0.282`) и настраивается `ThinkingConfig` (`low=1024`, `medium=4096`, `high=8192` токенов).
- **Pre-warmed Live WS Session (Станция 2, `main.py:L1310–1505`)**:
  - Чтобы убрать задержку TLS + WS handshake (~0.8–1.4 с) после wake-word, `handle_yandex_station_streamer` держит фоновую прогретую сессию `_warm_keeper_loop` (TTL `_WARM_TTL_S`, переподключение за 45 с до истечения), **только когда кто-то дома (`presence_proxy.is_anyone_home()`) И не активен ночной `quiet_mode`**. При совпадении `model` и `prompt_hash` прогретый сокет мгновенно забирается под живой ход!
- **Выделенная модель диалога и Seamless Handover (`v0.0.271–276`)**:
  - Первый ход (быстрые команды умного дома) выполняется на быстрой `gemini_model`, а если модель сама пригласила к беседе через инструмент `set_dialogue_mode(mode="conversation" | "clarify_once")`, следующий follow-up ход может прозрачно переключаться на `gemini_dialogue_model` (с `gemini_dialogue_thinking_level`) и передачей накопленной истории `pending_handover_history`.
- **Мультимодальное зрение в Live API**:
  - Снимки камер (`inspect_camera`), фото из MAX (`max_read_messages`) и скриншоты из MCP (`compare_browser_snapshot` через `on_media`) передаются **напрямую внутрь `FunctionResponse.parts`** (`FunctionResponsePart` + `FunctionResponseBlob`, `build_function_response_with_media`), а если конкретная Live-модель отклоняет мультимодальный `FunctionResponse` — срабатывает автоматический фолбэк `send_live_media_via_client_content` + обычный `FunctionResponse` без потери сессии!

### 3.2. Сборка системного промпта и Progressive Disclosure (`prompt_builder.py`, `plugin_registry.py`)
- `build_system_prompt()` кэширует собранный промпт на `_PROMPT_CACHE_TTL_S = 30.0` с.
- Включает: персону Виктора Порфирьевича (`prompt_persona`), компактную карточку членов семьи из БД (`db.build_users_prompt_section`, с правилами харизмы/обращений: незнакомому голосу сохраняется харизма Порфирия, но отключаются мат и обращение по имени хозяйскому, плюс блокируются чувствительные тулы), список только **Assist-exposed и включённых** сущностей HA с наследованием `area_id` от родительского устройства (`ha_api.get_entities_prompt`) и список сервисов HA с возвратом данных (`get_data_actions_prompt`, вкл. `moscow_transport`), контекст комнаты вызова, текущего спикера (по Voiceprint или TG chat) и активного дома.
- **Progressive Disclosure**: чтобы не раздувать Live-промпт огромными инструкциями плагинов (> `max_inline_chars`), `PluginRegistry.get_active_prompt_sections(compact_long=True)` подставляет краткий анонс, а полные правила (например `config.prompt_hint` провайдера `mcp.marketplaces` с матрицей площадок и приоритетом карт) модель подгружает на лету инструментом `get_domain_instructions(domain)`.

### 3.3. Вспомогательный пул `BigModelPool` (`big_models.py`)
- **Никогда не ведёт основной диалог** — используется строго как сопроцессор:
  1. **Context Gate (`CONTEXT_GATE_TOOLS` в `plugin_registry.py`)** — сжатие гигантских JSON-ответов MCP/почты/юзерботов (>4000 символов) под вопрос пользователя перед отдачей в Live-модель;
  2. Явный инструмент `ask_big_model(task, context)`;
  3. Синтез и фактчекинг `web_search` (с таймаутом 6–8 с и мгновенным фолбэком на сырые сниппеты Serper) + формирование HTML-карточек для Telegram;
  4. Многошаговое расследование логов в `builtin.homelab` (`homelab_investigate`, до 4 шагов);
  5. Опциональный LLM-фолбэк русской нормализации сложных числительных (`text_formatter.py`, таймаут 4.5 с, проверка длины `0.45 <= ratio <= 1.35`, запускается только если регулярный Python ITN `normalize_ru_numbers_python` оставил сложные косвенные падежи `has_complex_number_words`).
- Умеет вызывать в пуле как обычные `generate_content` модели (с `GoogleSearch` grounding), так и Live-модели (`_call_live_model` с `AUDIO` + транскрипцией), ротирует CSV-ключи при 429/quota и банит сбойные модели на 4 часа с сохранением в `kv_store["big_models_health_v1"]`.

---

## 4. Аудио-архитектура, Голос, Шиммеры, WakeWord и Voiceprint (КРИТИЧЕСКИЕ ИНВАРИАНТЫ)

### 4.1. Железные правила громкости и разделения каналов ALSA (`audio_utils.py`, `porfiriy_stationd.py`, `docs/AUDIO_AND_MEDIA_ARCHITECTURE.md`)
1. **Частоты дискретизации**:
   - Вход с микрофонов всех устройств -> **`16000 Hz`, `S16_LE`, Mono** (на Станции 2 захват `hw:0,2` идёт в `48000 Hz`, 16 каналов PDM -> децимация 3:1 + IIR + DC-blocker + 2-канальный `libspeexdsp` AEC по референсным loopback-каналам в `DSPProcessor.process_48k_16ch`, дефолтный калиброванный микрофон `ch2`).
   - Выход Gemini Live API, `PhraseManager` и студийных шиммеров `EARCON_CATALOG` -> **`24000 Hz`, `S16_LE`, Mono** (на ESP32 при необходимости/настройке поток чанкуется по 4096 байт; в DLNA транскодируется `ffmpeg` в 16 кГц).
2. **Разделение ALSA `Master` и `Music` на Яндекс Станции 2 (`v0.0.349–351`)**:
   - Аппаратный ALSA **`Master`** зафиксирован на базовом уровне **`MASTER_VOICE_BASE_PCT = 62%`** при старте `stationd`. Его **категорически запрещено** крутить командами управления музыкой!
   - Вся музыка (`shairport-sync` AirPlay и `squeezelite` через `/etc/asound.conf`) идёт через отдельный программный ALSA softvol-канал **`Music`** (`10..100%`, хранится в `MUSIC_VOL_STATE_PATH`, репортится каждые 2 с в сервер сообщением `media_state`).
   - Дакинг музыки на Станции опускает `Music` до `min(25%, music_vol_pct)` и после ответа возвращает строго в `music_vol_pct` (а НЕ в 100%!).
   - Громкость самого Порфирия крутится только программным масштабированием PCM (`speaker_volume` `0.04..1.0` и `earcon_volume_scale` `0.0..1.5`) через отдельный инструмент **`set_assistant_audio`** (или слайдеры устройства).
3. **Запрет на нескейленный PCM**:
   - **Любой голос** во всех каналах (`main.py`, `scheduler.py`, `openai_service.py`, `fast_commands.py`, `phrase_manager.py`) обязан проходить через `compute_response_voice_gain(speech_dbfs, dev_cfg, options, quiet_active, ambient_dbfs)` + `scale_pcm16(pcm, gain)` (учитывает `speaker_volume`, `adaptive_volume_mode` `weak/medium/strong`, фоновый шум и `quiet_mode_volume`). *Исключение для ESP32 в `set_config`*: на самой плате ESP32 есть локальный множитель громкости, поэтому в `set_config` ей отдаётся её `speaker_volume` (или сервер масштабирует в зависимости от типа клиента — сохранить точное поведение `device_manager.py:L534` и `main.py`!).
   - **Любой шиммер/бипер/будильник** (`wake`, `eos`, `timeout`, `smarthome`, `volume`, `alarm_chime`, превью на колонке, `play_earcon_ssh`) обязан проходить через `compute_earcon_volume(...)`.
   - **Буферизация в `quiet_mode` (`main.py:L2195–2257`)**: ночью в тихом режиме первые аудио-чанки ответа удерживаются в `quiet_audio_buf` и воспроизводятся только если подтверждено, что ответ содержательный (текст ≥ 10 символов или выполнен инструмент / была реальная речь), чтобы случайный ложный шорох ночью не будил спальню пустым ответом!

### 4.2. WakeWord-пайплайн, Защита от ТВ и Voiceprint (`wakeword_engine.py`, `ww_capture.py`, `voiceprint.py`)
- **Паритет Станции и Сервера (`WakeWordEngine` и `LocalOWW` + `SileroVAD`)**:
  - Чанк `1280` сэмплов (`80 мс` @ 16 кГц = `2560` байт), преролл `8` чанков (`640 мс`).
  - Двухступенчатый `ww_gate`: требует `score >= effective_threshold` (в `quiet_mode` порог поднимается через `quiet_mode.get_effective_ww_threshold`) в течение `ww_patience` чанков И подтверждения человеческой речи от `SileroVAD` (`vad_peak >= ww_vad_threshold` в окне 1.0 с).
  - Кольцевой захват срабатываний и `near_miss` (`WakeWordCaptureStore`, `/data/ww_captures`, до 200 WAV + `metadata.csv`, с дозаписью транскрипта и исхода хода `update_outcome`).
- **Тройная защита конца речи от работающего телевизора (`v0.0.319`, `porfiriy_stationd.py` + `main.py`)**:
  1. `eos_snr_gate_enabled`: при старте слушания фиксируется шумовая полка комнаты/ТВ (`_snapshot_eos_context`), и для продолжения удержания речи требуется превышение SNR-порога над фоном;
  2. `eos_vad_keep_threshold`: повышенный порог Silero VAD для удержания фразы после того, как человек замолчал, а фоном бубнит ТВ;
  3. **`eos_voiceprint_cutoff_enabled` (`main.py:L1772–1845`)**: сервер прямо во время приёма речи каждые `0.4–0.8 с` (после первой секунды речи) гоняет последний 1-секундный хвост (`32000` байт) через `VoiceprintEngine.identify()`. Если в начале говорил хозяин, а потом 2 раза подряд (`vp_foreign_streak >= 2`) в хвосте пошёл чужой голос диктора с ТВ (`score < 0.35`, `dBFS >= -44`), сервер **отрезает последние 0.8 с буфера**, шлёт Станции `{"type": "force_eos"}` и немедленно завершает приём фразы!
- **Голосовая биометрия (`VoiceprintEngine` в `backend/voiceprint.py`)**:
  - Нативный расчёт 80-канального Mel-filterbank (`compute_fbank_80`, преэмфазис `0.97`, окно 25 мс / шаг 10 мс, VAD-отсев тихих фреймов) -> ONNX-модель WeSpeaker/ECAPA на `CPUExecutionProvider` (`intra_op=2, inter_op=1`).
  - Идентификация по косинусной близости к центроидам сэмплов пользователей (`/data/voiceprints/<user_id>/`, до 10 WAV-образцов на человека): уверенное совпадение при `best_score >= 0.55` и отрыве от второго места `margin >= 0.06` (в follow-up окне фильтр отсекает фоновый ТВ при `score < 0.50`).

---

## 5. Протоколы и особенности 4 типов голосовых клиентов

### 5.1. Яндекс Станция 2 — два режима работы (`quasar_manager.py`, `porfiriy_stationd.py`, `openai_service.py`, `station_ducking.py`)
Станция управляема по SSH без ключей на порту `2222` (`root`, rootfs read-only -> все правки `/etc/*` строго через `mount -o remount,rw /` -> атомарный tmp+mv -> `sync` -> `mount -o remount,ro /`; рабочие сервисы живут в `/data/opt/*`):
1. **Режим Native `stationd` (основной, `porfiriy_stationd.py`, `v1.15+`)**:
   - Нативная Алиса отключена флагом `/data/opt/disable_alice`; `stationd` напрямую читает 16-канальный PDM `hw:0,2`, управляет 2D LED-фреймбуфером `/dev/fb0` (`StationLEDController`), крутит локальный ONNX WakeWord + Silero VAD + Barge-in (`threshold + 0.35`, в коридоре `0.85..0.95`), хранит локальный конфиг атомарно с `fsync` и `.bak`-восстановлением (`LOCAL_CONFIG_PATH`), автоматически подхватывает свежую кастомную `.onnx` модель и выбирает IP сервера по текущему Wi-Fi SSID (`wifi_servers.json` — автопереключение Москва/Дача при перевозке колонки!).
   - **Инвариант порядка пакетов при Wake / Barge-in**: `stationd` отправляет `wake_word_detected` / `barge_in_wake` и **сразу следом** выгружает бинарные чанки `pre-roll` буфера, затем живую речь до локального VAD EOS (`{"type": "end_of_speech"}`) или серверного `force_eos`.
   - При каждом WS-подключении сервер шлёт полный `set_config` (восстанавливая настройки после ребута), а `stationd` каждые 2 с шлёт `media_state` (текущая громкость `Music` и активность AirPlay по `/proc/asound/...`).
   - Взаимное переключение **AirPlay (`shairport-sync`) ↔ Squeezelite (Music Assistant)** координируется `alice_watcher_service.sh` (с mutex grace-периодом и Python HTTP POST на `/api/station/airplay_state` и `/api/station/alice_state`). При паузе/стопе музыки `fast_commands.py` и `tool_executor.py` точечно гасят активный AirPlay на самой Станции (`stop_station_airplay_if_playing`), не ломая чужие плееры MA.
2. **Режим Quasar Bridge (`OpenAIService` на `:8000`, `POST /v1/chat/completions`)**:
   - Когда штатная Алиса включена, перехватчик на Станции маршрутизирует запросы в `/v1/chat/completions`.
   - Поддерживает два режима вывода: `alice_tts` (возврат очищенного текста `sanitize_text_for_speech` в JSON ответа OpenAI, чтобы озвучила сама Алиса) и `direct_live_audio` (`_stream_live_audio_direct` — прямой стриминг 24 кГц PCM из Gemini Live по SSH в `aplay -t raw -D default -r 24000 -f S16_LE -c 1` с масштабированием громкости и возвратом пустого текста Алисе). Координирует приглушение музыки через `StationDuckingManager` (с 8-секундным сторожевым таймером восстановления).

### 5.2. Колонки ESP32-S3 (`esp32_firmware/src/main.cpp` + `handle_client` в `main.py`)
- На борту: I2S микрофон (16 кГц) с DC-фильтром и программным `AudioLimiter` (`gain = mic_gain * 1.8f`, порог `26000`), TFLite Micro с локальной моделью `porfiriy` (`model.h`), I2S усилитель динамика, адресное кольцо `FastLED` (обновление не чаще 33 мс), локальный Captive Portal `Porfiriy_Setup` (`192.168.4.1`, роуты `/`, `/save`, `/status`, `/reconnect`) при потере Wi-Fi.
- Поддерживает как локальный TFLite wake-word на чипе (`wake_word_detected`), так и непрерывный стриминг в серверный `WakeWordEngine` (`wake_word_mode == "server"`), серверный Barge-in по адаптивному порогу эха (`max(indiv_rms, echo_baseline_rms * 2.2)`), удалённый тест микрофона (`start_mic_test` -> `mic_test_complete`), вывод ответа на внешний HA `media_player` (`output_mode == "external_player"` через `/api/virtual/{mac}/response.wav`) либо как виртуальный DLNA-рендерер (`dlna_player.py`), и **WebSocket OTA-прошивку** (`ota_start` -> задержка `0.3 с` + обнуление I2S DMA буфера -> бинарные чанки по `2048` байт каждые `15 мс` -> `ota_end` -> `Update.end()` -> `ESP.restart()`).
- **Критичный инвариант Gemini Live для ESP32**: во время выполнения тула (`session_state["is_tool_pending"] == True`) сервер **блокирует** пересылку входящих аудио-чанков микрофона в `session.send_realtime_input`, иначе Gemini Live разрывает сокет с ошибкой `1008`!

### 5.3. Часы Pixel Watch 2 / Wear OS (`wear_os_app/`, `v1.0.5` + `handle_watch_client` в `main.py`)
- Нативное Compose-приложение (`MainActivity`, `PorfiriyAssistService` на долгое удержание кнопки ассистента, `PorfiriyComplicationService` для циферблата, `PorfiriyOrbCanvas` с 60 FPS анимацией орба по RMS и фазе, `SettingsScreen` с Rotary-скроллом и `RemoteInput` для мультисерверных профилей **Москва / Дача** + fallback URL в `SettingsStore`).
- Захват звука в `MicRecorder.kt`: 16 кГц PCM16, приоритет источников микрофона с фолбэком, аппаратный `AutomaticGainControl`, мягкий буст `2.5×` с лимитером, логарифмический детектор тишины (`-56 dBFS`) и локальный авто-EOS по паузе речи; буфер `preRoll` до 110 чанков пока устанавливается WS-соединение (`probeConnection`: 3 с на узел / 8 с общий таймаут).
- **Специфичный воркэраунд `v0.0.348` (`__WAV__`)**: для моделей семейства `gemini-live-1` / Live на часах аудио собирается и отправляется атомарным WAV-блоком (`audio/wav`) при EOS (либо потоковым PCM с `ActivityEnd`), стримит на экран живые `input_transcript`, `tool_call` бейджи и очищенные от служебных тегов/чисел `text_delta` (`format_reply_text`), позволяет в 1 тап переслать ответ в Telegram (`send_to_tg` -> `tg_sent`), дожидается завершения хода в фоне до 12 с при опускании запястья (`pendingBgDisconnectJob`), автоматически закрывает приложение после чтения ответа (`4.5 с` для коротких `<=45` симв., `12 с` для длинных) и обновляется по **WebSocket OTA APK** (`download_apk` -> `apk_start` -> бинарные чанки -> `apk_end` с проверкой SHA-256 -> `FileProvider` package installer intent).

### 5.4. PC-клиенты и диагностические утилиты (`client/*`, `tools/*`)
- `client/streamer.py` (`StreamerClient`) — полноценный десктопный сателлит на `PyAudio` (вход 16 кГц -> серверный WW -> выход 24 кГц с авто-ресемплингом под частоту звуковой карты Windows).
- `client/debug_client.py`, `client/watch_emulator.py`, `client/test_text.py` — консольные клиенты/эмуляторы протокола WS `:8765`.
- `tools/mic_diagnostic.py` — UART-диагностика микрофона ESP32 (`diagnostic_main.cpp`, пакеты `0xAA 0x55 ... 0x55 0xAA`).

---

## 6. Home Assistant, Умное Присутствие, Тихий Режим, Планировщик, Автобусы и Домофон

### 6.1. `HomeAssistantAPI` (`ha_api.py`), `MQTTDiscoveryManager` и `PresenceProxyManager`
- `HomeAssistantAPI` совмещает REST и короткие/длинные WS-вызовы к HA (`SUPERVISOR_TOKEN` внутри аддона или `ha_url`/`ha_token` standalone).
- Гибридный `call_ha_action`: по кэшированной схеме `get_services` (TTL 5 мин) сам определяет, поддерживает ли сервис `return_response` (например `moscow_transport.get_arrivals`), и вызывает его по WebSocket с `return_response=True` (с фолбэком на обычный вызов).
- **Music Assistant**: `search_music_assistant` (LRU-кэш на 80 запросов, умное ранжирование по `artist_hint`, ретраи по словам) и `play_music_assistant` (в `tool_executor.py` дополнен **pre-check** на `unavailable`/`unknown`, ожиданием `1.8 с` и **post-check** перехода в `playing`/`buffering`, плюс авто-фолбэк на `library://` URI при сбое `mass.play_media`).
- **Защита `call_ha_service` в `tool_executor.py`**:
  - жёсткий `target guard` (запрещает пустой `entity_id` для 15 доменов, подставляя `target_default_player` только для `media_player`);
  - для внешних `media_player` конвертирует `volume_up`/`volume_down` в точный `volume_set` с шагом **`±12%` (`0.12`)**;
  - проигрывает короткий шиммер `smarthome` / `volume` вместо болтовни голосом на простых командах света/розеток/медиа.
- **`PresenceProxyManager` (`presence_proxy.py`)**: создаёт через MQTT Discovery виртуальные трекеры `device_tracker.porfiriy_presence_<slug>` для каждого пользователя, агрегируя по логическому **ИЛИ** несколько исходных сущностей HA (Wi-Fi роутер, GPS телефон, BLE метка) с защитой от пропадания при ребуте HA (кэширование последнего валидного состояния при `unavailable`/`unknown`) и уведомлением `ClusterManager.touch_user_presence` о том, в каком доме появился человек.

### 6.2. `QuietModeManager` (`quiet_mode.py`)
- Вычисляет активность тихого режима по двум условиям: текущее время внутри ночного интервала (`quiet_mode_start`..`quiet_mode_end`) **ИЛИ/И** статус отслеживаемых датчиков бодрствования (свет в спальне/гостиной, ПК, ТВ — `is_entity_awake`).
- Управляет тремя эффектами: 1) повышает `ww_threshold` на всех онлайн-устройствах (пушит `set_config` с дебаунсом только в момент смены статуса `Active <-> Inactive`), 2) снижает громкость голоса/шиммеров до `quiet_mode_volume` и по опции гасит wake-earcon, 3) включает буферизацию пустых ответов в `main.py` и фильтрацию уведомлений планировщика.

### 6.3. Персистентный `SchedulerEngine` и `bus_watch` (`scheduler.py`)
- Типы триггеров: `once` (`delay_seconds` или локальное время `run_at` с автоконвертацией TZ), `interval` (`every_minutes` + опциональный `jitter_minutes`), `cron` (собственный парсер 5-польного cron с русскими/английскими днями недели), `ha_state` (`entity_id`, `to_state`, числовые пороги `above`/`below`, `attribute`, удержание `for_seconds`, кулдаун и доп. массив `conditions`).
- Типы действий: `direct_tool` (`alarm_chime`, `voice_announce`, `send_to_telegram`, `call_ha_service` и др., таймаут `25 с`) и `ai_prompt` (фоновый агентный цикл до 3 вызовов разрешённых `allowed_tools`, таймаут `90 с`, с эксклюзивным семафором `self._chrome_sem = asyncio.Semaphore(1)` для браузерных тулов маркетплейсов!). После 5 ошибок подряд задача переводится в `paused_error`.
- Голосовая доставка (`notify_channel` = `voice` / `voice:<комната>` / `tg_and_voice`) синтезирует речь через `PhraseManager.synthesize_text` (Live API), масштабирует PCM под `compute_response_voice_gain` целевой колонки (в тихий час с `allow_in_quiet=True` зажимает гейн до мягкого `0.12`) и проигрывает вместе с шиммером.
- **`bus_watch` (`manage_bus_watch`)**: универсальный радар `moscow_transport` — будит интеграцию `wake_up`, каждую минуту опрашивает `get_arrivals` по любой остановке (`entity_id`, `stop_id` или русскому названию с нормализацией `ё/е`), при подходе маршрута `<= lead_minutes` озвучивает голосом и шлёт в TG не только ближайший автобус, но и следующие рейсы (`v0.0.346`), и **остаётся активным** для последующих автобусов до явного `stop` или истечения `duration_minutes` (по умолчанию 30 мин), полностью переживая рестарты контейнера в таблице `scheduled_jobs`!

### 6.4. Умный мониторинг домофона и PTZ-зрение (`intercom_watcher.py`)
- **Два контура открытия двери**:
  1. Мгновенное открытие по событию звонка в HA (`on_ha_event` на сенсор уведомлений домофона), если включён соответствующий режим/активна слежка;
  2. Видео-слежка `intercom_watch` (переживает рестарты контейнера через `kv_store["intercom_active_watch"]`, при `CancelledError` состояние в БД **не очищается**!).
- **Видео-пайплайн низкой задержки (`v0.0.331–347`)**:
  - Приоритет источника потока: 1) прямой `rtkey` `live.mp4` URL (извлекается `ha_api.get_direct_camera_stream_url` из логов HA Core с проверкой срока JWT!), 2) HLS `get_camera_stream_url`, 3) fallback на `get_camera_snapshot`.
  - `ffmpeg` запускается с low-latency флагами и fresh-frame drain (вычитывание всегда только самого свежего кадра без буферного отставания).
  - На **каждом** кадре локально на CPU крутится детектор лиц **YuNet ONNX (`640×640`)** с фильтром геометрии (`0.05 <= cy_norm <= 0.90`, `min_face_pct`) -> аффинное выравнивание лица `112×112` по 5 ключевым точкам -> локальное распознавание **SFace ONNX** по кэшированным эмбеддингам эталонных фото жильцов (`/data/user_photos/<user_id>/`).
  - **Fast-path (`open-before-JPEG`)**: если `intercom_require_gemini == False` и локальный SFace уверенно узнал жильца, замок (`switch`/`button`/`lock` в HA) открывается **мгновенно ДО кодирования JPEG и отправки фото в Telegram**!
  - Если требуется подтверждение Gemini (`intercom_require_gemini == True` или серая зона SFace), запускается **неблокирующая** фоновая задача `_verify_with_gemini` (строго через Gemini Live API с передачей полного кадра + гамма-осветлённого кропа лица + эталонных фото жильца, кулдаун 9 с, лимит 10 проверок в окне, умный backoff когда перед камерой стоит посторонний). Ведётся кольцевой чёрный ящик `/data/intercom_debug/` в режиме отладки.
- **Антигаллюцинационные правила камер и PTZ (`tool_executor.py`, `prompt_builder.py`)**:
  - Строгое разделение домашних PTZ-камер и уличного домофона;
  - Поворот PTZ (`select.select_option` / `button.press`) возвращает `camera_image_received: False`, `previous_preset`, `available_presets` и запрещает модели описывать комнату, пока она не вызовет `inspect_camera(..., delay_seconds=3)`; по запросу поиска человека/питомца выполняется полный обход всех пресетов.

---

## 7. Telegram-экосистема, Система Провайдеров/Плагинов и Внешний MCP

### 7.1. `TelegramBotGateway` (`telegram_gateway.py`), `TelegramApprovalManager` (`tg_approvals.py`) и `TelegramActionManager` (`tg_actions.py`)
- Принимает текст, голосовые сообщения (`voice`), аудиофайлы, кружочки (`video_note`), видео (нарезка кадров + аудиодорожки через `ffmpeg` в `media_utils.extract_video_frames_and_audio`), фото/альбомы и **пересланные голосовые сообщения** (для пересланных чужих голосовух автоматически делает чистую расшифровку `_transcribe_forwarded_voice` с указанием автора пересылки вместо ответа от лица ассистента!).
- Ведёт контекст по `reply_to_message_id` (`db.get_reply_thread`, глубина до 16) + недавнее окно чата (`dialogue_messages`), сериализует обработку внутри одного `chat_id` через `_get_chat_lock(chat_id)`, отдаёт текстовые ответы (пропущенные через гибридный русский ITN `format_reply_text` и очистку HTML до `<b>, <i>, <a>, <code>`) либо голосовые ответы OGG Opus 24 кГц (с подписью до 950 симв.), подавляет дублирующее эхо после тулов, которые сами отправили карточку (`digest_run`, `homelab_diagnose_internet`, `yandex_maps_find_place`, карточки товаров/Циан).
- **11 слэш-команд и интерактивное кнопочное меню**: `/start`, `/menu`, `/status`, `/home` (переключение активного дома Москва/Дача), `/digest` (мгновенный запуск дайджеста), `/quiet` (статус/управление тихим режимом), `/homelab` (диагностика сети/серверов), `/jobs` и `/schedule` (просмотр, запуск, пауза и удаление задач планировщика), `/memory` (списки и память), `/backup` (горячий SQLite-бэкап файлом в чат).
- **`TelegramApprovalManager` (`tg_approvals.py`)**: двухфакторный барьер безопасности (`TTL = 15 мин`, callback `appr:<id>:ok|no`). Срабатывает в двух случаях:
  1. Когда с общей колонки (`yandex_station`, `esp32`, `pc_streamer`) без подтверждённого хозяйского `Voiceprint` пытаются вызвать чувствительный инструмент (`keenetic_*`, `mail_*`, `tg_userbot_*`, удаление расписания, `lock.*` / `alarm_control_panel.*`);
  2. Когда вызывается управляющее действие `homelab_action` (`restart_addon`, `wol`, `resume_job`, `ha_button`) или модификация групп роутера в `keenetic` (при `confirm_mode == "always"` или массовом изменении).
- **`TelegramActionManager` (`tg_actions.py`)**: персистентные inline-кнопки под присланными карточками товаров/результатов (`tg_card_actions` в SQLite, `TTL = 72 ч`, переживают рестарт аддона): `watch_price` (создаёт фоновую задачу мониторинга цены каждые 6 ч в планировщике), `save_memory`, `add_todo`, `remind_later`.

### 7.2. Встроенные плагины (`backend/plugins/*`, 11 провайдеров) и `McpHttpClient` (`mcp_client.py`)
Все плагины наследуют `PorfiriyPlugin` и управляются через таблицу `tool_providers` (+ мультиаккаунтная таблица `provider_accounts` с маскированием секретов `_merge_preserving_secrets`):
1. **`builtin.telegram_bot` (`telegram_bot.py`)**: инструмент `send_to_telegram`, методы `send_message` / `send_photo`, резолв алиасов `denis` / `sveta` / `family`, прямой HTTP POST к `api.telegram.org` (с IPv4/HA фолбэком, авто-деградацией сломанного HTML в plain text на HTTP 400 и авто-обновлением `migrate_to_chat_id` при конвертации группы в супергруппу), автопоиск закэшированной HTML-карточки `db.find_rich_result` когда пользователь говорит голосом «скинь это в Телеграм».
2. **`builtin.telegram_userbot` (`telegram_userbot.py`)**: пул семейных MTProto-клиентов `Telethon` (`StringSession` в `provider_accounts`, авто-отключение по простою `_IDLE_TTL_S`, двухшаговая авторизация из Web UI `start_auth`/`verify_auth`), транслит/нечёткий поиск диалогов, тулы `tg_list_dialogs`, `tg_read_messages`, `tg_search_messages`. Строго `local` в кластере.
3. **`builtin.max_userbot` (`max_userbot.py`)**: мультиаккаунтный read-only клиент мессенджера MAX (`maxapi-python==2.5.0`, сессии в `/data/max_sessions`, рендер QR-кода в PNG без зависимости от Pillow и отправка QR в Telegram для сканирования телефоном, проброс фото-вложений до 8 МБ напрямую в зрение Gemini Live!), тулы `max_start_qr_auth`, `max_list_chats`, `max_read_messages`, `max_search_messages`. Строго `local` в кластере.
4. **`builtin.memory` (`memory.py`)**: долговременная FTS5-память с русским префиксным стеммингом и нормализацией `ё/е`, поддержкой владельцев (`denis`, `sveta`, `family`/общая), типов `fact`, `preference`, `note`, `list_item` (списки покупок/дел), `playbook` (локальные сценарии умного дома, защищённые от вытеснения). Тулы: `remember_info`, `recall_memory`, `manage_list`, `forget_memory`.
5. **`builtin.mail_imap` (`mail_imap.py`)**: мультиаккаунтный read-only IMAP SSL клиент (`asyncio.to_thread`, таймаут 15 с, гарантированный `logout()` в `finally`), обход `INBOX` и папок архива (исключая спам/корзину/черновики), поиск с `CHARSET UTF-8` и двухпроходным фолбэком по заголовкам/телу. Тулы: `mail_list_recent`, `mail_search`, `mail_read_message`.
6. **`builtin.digest` (`digest.py`)**: умный инкрементальный дайджест непрочитанных постов из избранных Telegram/MAX-каналов и важных писем с хранением курсоров прочитанного в `kv_store["digest_cursors"]` (`shared`), валидацией добавляемых каналов и автоотправкой сводной HTML-карточки в Telegram. Тулы: `digest_run`, `digest_configure`.
7. **`builtin.homelab` (`homelab.py`)**: сисадминский плагин — сбор телеметрии устройств/HA Supervisor/MCP/задач (`homelab_status`), честная диагностика интернета и VPN с замером DNS/HTTPS/Gemini/MCP задержек и спидтестом через Cloudflare (`homelab_diagnose_internet`), 4-шаговое read-only расследование проблем через `BigModelPool` (`homelab_investigate`), фоновый `homelab_watchdog_tick` (`kv_store["homelab_watchdog_state"]`) и управляющие действия строго через подтверждение в TG (`homelab_action`: `resume_job`, `restart_addon`, `wol`, `ha_button`). Строго `local`.
8. **`builtin.keenetic` (`keenetic.py`)**: управление маршрутизацией доменов/IPv4 на роутере Keenetic через HA-интеграцию RCI (`/rci/object-group/fqdn`, `/rci/dns-proxy/route`, обязательный `/rci/system/configuration/save` после правок, строго только IPv4 `AF_INET`), встроенные курируемые пулы AI-сервисов (`gemini`, `openai`, `anthropic`) + парсер `v2fly/domain-list-community` GeoSite (с лимитом глубины рекурсии и 200 доменов) + подтверждение через `TelegramApprovalManager`. Тулы: `keenetic_list_groups`, `keenetic_check_domain`, `keenetic_resolve_pool`, `keenetic_add_domains`, `keenetic_remove_domain`. Строго `local`.
9. **`builtin.kinowatch` (`kinowatch.py`)**: интеграция с KinoPub/KinoWatch (OAuth2 Device Flow с авто-рефрешем токена на 401 и за 60 с до истечения, автосинхронизация папок закладок, мягкий фолбэк фильтра года). Тулы: `kinowatch_search`, `kinowatch_get_details`, `kinowatch_list_bookmarks`, `kinowatch_add_to_bookmarks`, `kinowatch_toggle_watching`.
10. **`builtin.yandex_maps` (`yandex_maps.py`)**: поиск организаций и адресов через Yandex Geosuggest (с обязательным строгим `urllib.parse.quote(..., safe='')` для `apikey`, `text`, `types`!) + верификация координат/адреса через Yandex Geocoder + фолбэк на Serper + учёт координат текущего дома (`Москва` или `Дача` из `ClusterManager`) + автоотправка HTML-карточки с прямыми ссылками в Telegram. Тул: `yandex_maps_find_place`.
11. **`builtin.multi_home` (`multi_home.py`)**: управление двухдомным кластером голосом и в чате (`set_active_home`, `get_homes_status`, `delegate_to_home`).
12. **Внешние MCP-провайдеры (`McpHttpClient` в `mcp_client.py`, например `mcp.marketplaces` / `RuMarketplaceMCP`)**: JSON-RPC 2.0 поверх Streamable HTTP и SSE, авто-handshake `initialize` + `notifications/initialized`, регистронезависимое хранение `Mcp-Session-Id` с авто-реконнектом при HTTP 400/404, пагинация `tools/list`, проброс прогресса, автодоставка скриншотов/картинок из MCP `content` (`type="image"`) в зрение Gemini Live (`on_media`), Context Gate через `BigModelPool` и автоотправка HTML-карточек подборок маркетплейсов и Циан (`🏠 Подборка Циан`) в Telegram с интерактивными кнопками `TelegramActionManager`.

---

## 8. Карта технического долга («Что накожено») — Главные мишени будущего рефакторинга

Ниже перечислены реальные архитектурные проблемы текущего кода, выявленные двухпроходным аудитом, которые предстоит вычистить при рефакторинге **без потери ни одной функции и ни одного воркэраунда из разделов 1–7**:

1. **Четыре сверхмонолита (>1500–3600 строк каждый)**:
   - `backend/main.py` (**3599 строк**): внутри одного файла живут точка входа и wiring всего приложения + **4 огромные вложенные функции-обработчика WebSocket** (`handle_client` 718 строк, `handle_pc_streamer` 384 строки, `handle_yandex_station_streamer` 1555 строк, `handle_watch_client` 674 строки) с десятками замыканий и мутабельных словарей состояния (`session_state`, `turn_state`, `station_media_holder`), где дублируются циклы чтения Gemini Live, отправка `FunctionResponse` с медиа-фолбэком, watchdog'и раздумий, earcon-логика и сохранение истории диалога.
   - `backend/db.py` (**3415 строк**): в одном классе `PorfiriyDB` смешаны схема/миграции/сиды, CRUD пользователей, провайдеров, FTS5-памяти, планировщика, карточек, диалогов, KV, движок репликации кластера (`export_sync_delta`/`apply_sync_delta`) и бэкапы. Каждый метод открывает новое соединение `sqlite3.connect` под единым глобальным `threading.RLock` и вызывается синхронно прямо из `asyncio` event loop!
   - `backend/web_server.py` (**2514 строк**): 123 роута всех доменов (устройства, прошивки, Quasar SSH, пользователи/голос/фото, все провайдеры/OAuth/QR, память, планировщик, тихий режим, логи, кластер, камеры) свалены в один класс `WebServer` с 10 позиционными коллбэками в `__init__` и ручной синхронизацией Supervisor options.
   - `backend/telegram_gateway.py` (**1995 строк**): один гигантский класс `TelegramBotGateway` (`_process_message` на 602 строки!) + **прямой баг копипасты**: 6 методов (`_render_cluster_menu`, `_render_quiet_menu`, `_send_tg_document`, `_run_backup_command`, `_run_digest_command`, `_run_homelab_command`) буквально определены в классе **ДВАЖДЫ** (`L652–799` и повторно `L836–983`, перекрывая друг друга!).
2. **Пятая и шестая дублирующиеся реализации цикла Gemini Live**:
   - Помимо 4 циклов в `main.py`, почти такой же цикл приёма аудио/транскрипции/tool_calls реализован в 5-й раз в `openai_service.py` (`_consume_live_session`), в 6-й раз в `telegram_gateway.py` (`_process_message`), в 7-й раз в `cluster_manager.py` (`execute_local_delegated_request`) и в 8-й раз в `phrase_manager.py` / `intercom_watcher.py`! Выделение единого ядра **`LiveSessionRunner`** с адаптерами транспорта (ESP32, Station Native, Station OpenAI/SSH, Wear OS, Telegram, Cluster Delegate) устранит ~2000 строк дублирования и рассинхрон фиксов (вроде ожидания ответа после `tool_call` или медиа-фолбэка).
3. **Монолитный `ToolExecutor.execute` (`backend/tool_executor.py`, 1080 строк одного `if/elif`)**:
   - Все 15 нативных инструментов зашиты в одну простыню `if name == ...`, а их JSON-схемы отдельно продублированы вручную в `GeminiProxyClient._get_config` (`backend/gemini_client.py`, 470 строк схем!). При добавлении/изменении параметра тула приходится править оба файла вручную (что уже приводило к хотфиксам вроде `v0.0.323: hotfix bus_watch_tool schema in gemini_client.py`).
4. **Глобальные синглтоны и скрытые циклические импорты**:
   - Модули связываются через глобальные синглтоны (`db_singleton`, `plugin_registry_singleton`, `quiet_mode_singleton`, `presence_proxy_singleton`, `scheduler_singleton`, `intercom_watcher_singleton`, `cluster_manager_singleton`, `big_model_pool_singleton`, `serper_search_singleton`, `voiceprint_singleton`, `approval_manager`, `action_manager`) и ленивые `try: from ... import ... except ImportError:` внутри тел функций, плюс двухфазную инициализацию `.configure(...)` в произвольном порядке при старте.
5. **Разрозненность хранения конфигурации**:
   - Глобальные настройки лежат в JSON `/data/porfiriy_config.json` (+ `/data/options.json` + зеркало части ключей в `kv_store["cluster_shared_brain_options"]`), устройства — в JSON `/data/devices.json`, провайдеры и остальное — в SQLite `/data/porfiriy.db`, без единой типизированной схемы и валидации.
6. **Утечки/пересоздание HTTP-сессий и тихое глотание ошибок**:
   - В ряде плагинов (`telegram_bot.py`, `tg_approvals.py`, `tg_actions.py`, `keenetic.py`, `kinowatch.py`, `yandex_maps.py`) на каждый вызов создаётся новый `aiohttp.ClientSession()`, а в `quasar_manager.py`, `porfiriy_stationd.py` и `gemini_client.py` массово встречаются `except Exception: pass` и SSH-вызовы с `check=False` без структурного логирования.
   - В `voiceprint.py` кэш центроидов `_centroids_cache` не всегда явно инвалидируется при внешних изменениях файлов; в `tools/test_local_wakeword.py` присутствует BOM `U+FEFF` на первой строке.
