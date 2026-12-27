# Журнал изменений (Changelog)

## 1.0.0.85
- **Устойчивость вотчера домофона при таймауте `ffmpeg`**:
  - `backend/intercom_watcher.py`: в `bgr_to_jpeg()` и snapshot-фолбэке `_run_loop()` перехвачен `asyncio.TimeoutError`/ошибки с убийством зависшего `ffmpeg` (`kill()` + `wait()`), защищён вызов `bgr_to_jpeg` на near-miss, а неожиданные ошибки внутри цикла `_run_loop()` логируются со стеком и перезапускаются с backoff (`3..15 с`) без смерти `continuous`-наблюдения.
- **Проброс управления сторонними `media_player.*` (ТВ) напрямую в HA без влияния на музыку**:
  - `backend/capabilities/ha_music_handlers.py` и `backend/playback_watcher.py`: `call_ha_service` перенаправляет `media_player.*` в `playback_watcher` только для известных колонок/MA-зон (или без `entity_id`); сторонние плееры вроде `media_player.hyundai_tv_2` идут напрямую в `ha_api.call_ha_action` (плюс fallback в `execute_media_control`).
  - `backend/ha_api.py`: в лог ошибок `call_service` добавлены `({domain}.{service}, target=...)`.

## 1.0.0.84
- **Фикс громкого ложного `network_error` при `listen_timeout` на Яндекс Станции**:
  - `backend/channels/station_ws.py`: `turn_voice_gain` теперь инициализируется через `compute_ambient_gain(...)` с первой миллисекунды сессии (вместо хардкода `1.0` до `end_of_speech`).
  - `backend/channels/station_ws.py`: `listen_timeout` выставляет `no_eos_timed_out = True`, `_run_single_attempt` не глотает отмену при `not session_active or no_eos_timed_out`, а `elif not ok:` проверяет `session_active and not no_eos_timed_out` перед проигрыванием `network_error`.
  - `backend/channels/station_ws.py`: в `_play_station_fallback_phrase` убран сломанный вызов `compute_response_voice_gain(...)` без `speech_dbfs`, добавлено логирование `vol=...`.
  - **Тесты**: добавлен `test_station_listen_timeout_no_network_error_and_fallback_gain_scaled` в `tests/test_03_station_native_and_ssh.py`.

## 1.0.0.83
- **Hot-reload настроек домофона и защита от ложных срабатываний Gemini**:
  - `backend/intercom_watcher.py`: добавлен `apply_config_update(options)` — изменения порогов SFace/YuNet, размера лица, `require_gemini`, `dry_run` и `debug_tg` мгновенно применяются к уже работающему вотчеру (при смене `camera`/`fps` поток переподключается).
  - `backend/intercom_watcher.py`: сужена серая зона допуска в Gemini (`max(0.32, sf_thr - 0.08)` вместо `max(0.20, sf_thr - 0.12)`), увеличено число эталонов в `_verify_with_gemini` до 2 на жильца, усилен строгий промпт против угадывания и добавлен вывод `SFace cos=...` в TG-уведомления Gemini.
  - `backend/api/system_cluster_schedules_routes.py`: вызов `apply_config_update(...)` при сохранении `intercom_*` в `POST /api/intercom_watch` и `POST /api/global`.

## 1.0.0.82
- **Двухуровневый аудит логов и кнопка «🔧 Исправить и обновить HA» в Telegram**:
  - `backend/plugins/homelab.py`: повторяющиеся `WARNING` (`3–9` раз за 6 ч) тихо накапливаются в локальном `homelab_log_backlog` (SQLite) без запуска `agy` и без спама в Telegram; `ERROR`/`CRITICAL`/`Traceback` или шторм `WARNING` (`≥ 10` раз) запускают `agy` с безопасным `git pull --ff-only` (при чистом дереве) и шлют аларм в Telegram (`job_kind="log_audit"`, `workdir=repo_dir`).
  - `backend/agy_agent_client.py`: в отчёт `log_audit` добавлена кнопка **«🔧 Исправить и обновить HA»** (`mode="code"`, `workdir=repo_dir`, проверка чистого `git status` перед правкой и деплоем); `save_agy_thread` и `AgyJobWatcher.register_job` сохраняют `workdir` и `job_kind`.
  - `backend/tg_actions.py` и `backend/channels/telegram/gateway.py`: поддержка `workdir`, `mode` и стартовой плашки с live-прогрессом в `_handle_agy_followup` и при текстовом Reply в ветку агента.

## 1.0.0.81
- **Менее шумный аудит логов `homelab_audit_logs_to_agy`**:
  - `backend/plugins/homelab.py`: запуск `agy` теперь происходит только при `ERROR`/`CRITICAL`/`Traceback` или если один и тот же `WARNING` повторился **3+ раза** (единичные предупреждения игнорируются и пишутся в `ignored_warnings`).
  - Строки с отступом `  ` больше не подхватываются после обычных `INFO`-записей.

## 1.0.0.80
- **Web UI — убрана кнопка «Запустить 15 мин» с главного экрана**:
  - `frontend/src/pages/DashboardPage.jsx`: в блоке «Слежка за домофоном» оставлена кнопка «Настроить →» и добавлен индикатор `(24/7)` для непрерывного режима; пересобран `backend/static/`.

## 1.0.0.79
- **Фикс сохранения `intercom_auto_watch_mode` в Web UI**:
  - `backend/api/system_cluster_schedules_routes.py`: добавлено поле `intercom_auto_watch_mode` в `allowed_fields` и валидация значений (`off`, `on_leave_30m`, `while_away`, `always`) в `POST /api/global` (раньше отбрасывалось при сохранении из вкладки «Плагины → Домофон»).

## 1.0.0.78
- **Режимы авто-слежки домофона (`off`, `on_leave_30m`, `while_away`, `always`)**:
  - `backend/presence_proxy.py`: добавлены `add_on_change_callback(...)` (вызывается вне `_lock` на реальные переходы, не срабатывает на `sync_all()` и `unavailable`) и `is_anyone_away()`.
  - `backend/intercom_watcher.py`: добавлена поддержка непрерывного режима (`continuous`, `auto_started`, восстановление после рестарта, пауза 30 с после открытия двери вместо остановки, без лишнего TG-сообщения «таймер истёк») и методы `reconcile_auto_watch(...)` / `on_user_presence_changed(...)` для 4 режимов (`off`, `on_leave_30m`, `while_away`, `always`).
  - `backend/main.py` и `backend/api/system_cluster_schedules_routes.py`: авто-синхронизация слежки при старте аддона (после `presence_proxy.sync_all()`), при смене присутствия жильцов и мгновенно при сохранении `intercom_auto_watch_mode` через `POST /api/intercom_watch` или `POST /api/global`.
  - **Web UI** (`frontend/src/schemas/settingsSchemas.js`, `frontend/src/pages/PluginsPage.jsx`): селект **«Режим авто-слежки домофона»** во вкладке «Плагины → Домофон» с индикатором `(24/7)` для непрерывного режима, пересобран фронтенд `backend/static/`.
  - **Тесты**: `test_intercom_auto_watch_modes` в `tests/test_06_scheduler_watchers_presence.py` (все 4 режима, продление, авто-стоп при возврате всех домой, `always` без авто-выключения).

## 1.0.0.77
- **Устранение ложных 15-секундных таймаутов Thinking watchdog на часах (Wear OS)**:
  - `backend/channels/watch_ws.py`: при пустом `end_of_speech` (0 байт) ход сразу сбрасывается в `idle` с сообщением «Не расслышал, попробуй ещё раз» без отправки бесполезного `__EOS__` и ожидания watchdog.
  - `backend/channels/watch_ws.py`: при пустом `turn_complete` после `end_of_speech` (без транскрипций и `tool_call`) watchdog отменяется и часы сразу возвращаются в `idle`.
  - `backend/channels/watch_ws.py`: перед отправкой атомарного WAV в `end_of_speech` проверяется и при необходимости перезапускается `_run_watch_gemini_session()`, удалена лишняя постановка сырых PCM-чанков в `audio_queue` и мёртвый stage1 WAV-fallback в `_start_thinking_watchdog`.
- **Компактное однострочное логирование `tool_call` на Яндекс Станции**:
  - `backend/channels/station_ws.py`: многострочный `repr` `LiveServerToolCall` заменён на компактный однострочный формат `name(args_json)`.
- **Тесты**: добавлены `test_watch_ws_empty_end_of_speech_resets_immediately` и `test_watch_ws_empty_turn_complete_resets_immediately` в `tests/test_04_wear_os_watch.py`.

## 1.0.0.76
- **Web UI — вкладки промптов и кнопка сброса к каноническим**:
  - `frontend/src/schemas/settingsSchemas.js`: исправлен `PROMPT_TABS` на реальные 4 ключа бэкенда (`prompt_persona`, `prompt_users`, `prompt_smart_home`, `prompt_general`).
  - `frontend/src/App.jsx` и `frontend/src/pages/SystemPage.jsx`: передача `canonical_prompts` из `api/global` и новая кнопка **«↺ Сбросить к каноническим»** во вкладке «Система → Промпты».
  - Пересобран бандл `backend/static/assets/app-DnsOCNPe.js`.

## 1.0.0.75
- **Плейбуки всегда целиком в системном промпте (на Станции и в Telegram)**:
  - `backend/plugins/memory.py`: убрана обрезка плейбуков по 250 символам — все активные плейбуки вставляются в промпт целиком (`Active Playbooks / Rules`), рецепты по-прежнему остаются заголовками.
  - `backend/plugin_registry.py`: `builtin.memory` и `kind="agy_agent"` исключены из `compact_long` (`compact_plugins=True` на Станции), чтобы правила/плейбуки и `ACTIVE AGY JOBS RIGHT NOW` никогда не прятались за `get_domain_instructions(...)`, а большие MCP по-прежнему оставались компактными.
- **Чистка устаревших хвостов и дублей в промптах**:
  - `backend/config.py`: удалена жёсткая директива «Умолкаю.», захардкоженная строка Москвы и дубль `CONCISENESS`; «Акустический паттерн не найден.» заменён на «Ничего не нашёл.».
  - `backend/prompt_builder.py` и `backend/channels/station_ws.py`: объединён дублирующий блок `anti_hallucination` в один `STRICT HONESTY & ANTI-HALLUCINATION`, убрано жёсткое ограничение `1-2 concise spoken sentences` в контексте Станции.

## 1.0.0.74
- **Telegram: устойчивость к транзиентным 5xx и таймаутам**:
  - `backend/channels/telegram/gateway.py`: безопасный парсинг тела `getUpdates` (try/except на JSON с фолбэком на короткий `resp.text()`), для транзиентных HTTP `500/502/503/504` первые 2 подряд попытки логируются как `DEBUG`, с 3-й — как `WARNING`, при восстановлении счётчик сбрасывается.
  - `backend/plugins/telegram_bot.py`: `borrow_http_session()` в `_send_direct` и `edit_message`, ретрай 1× при `(asyncio.TimeoutError, aiohttp.ClientError)` с понятным возвратом `error`.
  - `backend/plugin_registry.py`: логирование типа исключения и текста `b_res.get("error")` при ошибке отправки стартовой плашки `agy`.
  - `backend/channels/telegram/menus_and_commands.py`: опциональный `parse_mode` в `_send_tg_text` с plain-text fallback при HTTP 400.
- **Яндекс Станция 2 (`stationd-1.17`): надёжная очистка `arecord` на `hw:0,2`**:
  - `backend/station_dist/porfiriy_stationd.py`: корректный `wait(2s)` + `kill()` в `finally:`, чтение и логирование `stderr` при `IncompleteReadError`, безопасная очистка зависших `arecord` только на `hw:0,2` (без `hw:0,1`/`S40adc`) после 2+ мгновенных 0-байтных падений, экспоненциальный backoff `3 → 6 → 12 → 24 → 30 с`.
- **Тесты**: добавлены unit-тесты в `tests/test_07_telegram_plugins_mcp.py`.

## 1.0.0.73
- **Бесплатный аудит логов раз в 6 часов → `agy` с готовым промптом для исправления**:
  - Новый инструмент `homelab_audit_logs_to_agy` (`backend/plugins/homelab.py`): сканирует `/data/logs/porfiriy.log` (0 токенов LLM), группирует `ERROR`/`CRITICAL`/`Traceback`/`WARNING` за последние N ч и отправляет их в `agy` **только при наличии проблем** (read-only в локальном репозитории `Porfiriy-Voice-Assistant`, с живым прогрессом в Telegram и готовым промптом в блоке кода для копирования одним тапом).

## 1.0.0.72
- **`agy_agent`: живой прогресс выполнения в одном редактируемом сообщении Telegram**:
  - `PorfiriyAgyBridge`: переведён с `--output-format json` на `--output-format stream-json`, маппинг `step_update` в понятный русский статус (`progress_text`, `steps_count`).
  - `TelegramBotPlugin.edit_message` + `AgyJobWatcher.poll_once()`: плашка запуска `🚀 Агент agy запущен` автоматически обновляется (не чаще 1 раза в 8 сек) с текущим этапом, временем и шагом, а по завершении меняется на `✅ Агент agy завершил задачу`.

## 1.0.0.71
- **Авто-переключение типа триггера в `schedule_manage(operation="update")`**:
  - При передаче `cron_expr` тип автоматически переключается на `cron` (устаревшие `every_minutes`/`run_at` очищаются), при передаче `every_minutes` — на `interval`, при `run_at`/`delay_seconds` — на `once`.
- **Авто-синхронизация `prompt_hint` всех MCP в `workspace/AGENTS.md` для `agy`**:
  - `build_managed_mcps_for_agent` передаёт `prompt_hint` в `POST /mcp/sync`; `PorfiriyAgyBridge` автоматически генерирует `workspace/AGENTS.md` с правилами `mcp.marketplaces`, `mcp.travel` и экспертными хинтами Level.Travel / Travelata.

## 1.0.0.70
- **`agy_agent`: выбор моделей по сложности (`fast`/`balanced`/`deep`) из живого списка `agy models`, самоупаковка отслеживания и умные кнопки в Telegram**:
  - `PorfiriyAgyBridge`: добавлен эндпоинт `GET /models` (живой список из `agy models`, кэш 600с).
  - Бэкенд: `complexity` (`fast` / `balanced` / `deep`) + `model_override` + `require_approval` в `agent_run_task`, явный триггер «вызови агента / попроси агента» для любых задач, `GET /api/providers/{id}/models`.
  - Персистентные кнопки под успешными отчётами `agy`: `🔔 В отслеживание` (сам `agy` в той же ветке на быстрой модели упаковывает находки в 1–3 конкретных варианта с точным `self_prompt`, затем выбор варианта и режима `Порфирий эконом 2×/день` / `Быстрый agy Hydrogen 1×/день`), `📌 В память`, плюс до 2 контекстных кнопок продолжения `agy_followup` из `<!-- ACTIONS: [...] -->`.
  - Web UI (`PluginsPage.jsx`): выпадающие списки моделей (`model_fast`, `model_balanced`, `model_deep`, `fallback_model`) из `GET /api/providers/{id}/models`.

## 1.0.0.69
- **`agy_agent`: красивый рендер Markdown → Telegram HTML, авто-разбивка длинных отчётов и фикс Reply**:
  - `backend/agy_agent_client.py`: конвертер `markdown_to_telegram_html` (заголовки, жирный/курсив, `code`/`pre`, кликабельные ссылки, цитаты, преобразование Markdown-таблиц в мобильные списки) + `split_telegram_html_chunks` без потери конца отчёта.
  - `backend/channels/telegram/gateway.py`: убран лишний `parse_mode` в `_send_tg_text` при мгновенном подтверждении Reply-ветки агента.

## 1.0.0.68
- **`agy_agent`: инструмент `agent_get_status()` (полная карточка агента для Порфирия)**:
  - Возвращает в одном вызове доступность моста, версию `agy`, подключённые MCP, живые квоты Gemini/Claude (5ч, неделя, время сброса), `model`/`fallback_model`/`min_quota_pct`, активные и последние задачи.

## 1.0.0.67
- **`agy_agent`: живой статус активных задач в промпте + системная плашка запуска в Telegram**:
  - В `PluginRegistry.get_active_prompt_sections()` инжектится `ACTIVE AGY JOBS RIGHT NOW` напрямую из `AgyJobWatcher` (`NONE (0)` или список `job_id`, время и превью), чтобы Gemini Live не гадал по истории чата.
  - При реальном запуске `agent_run_task` из Telegram бэкенд сразу отправляет системное подтверждение `🚀 Агент agy запущен (<code>job_id</code> • model)` и ставит `card_sent_in_same_chat=True`.

## 1.0.0.66
- **`agy_agent`: полный доступ к MCP, мониторинг квот, двойной фолбэк (Gemini → Claude → классический Порфирий) и ветки Telegram Reply**:
  - `PorfiriyAgyBridge` (`tools/agy_bridge/server.py`): запуск с `--mode auto --dangerously-skip-permissions` в выделенной песочнице `%LOCALAPPDATA%\PorfiriyAgyBridge\workspace`, поддержка `-r <conversation_id>`, эндпоинт `GET /usage` (`agy usage --json`, кэш 120с), авто-переключение на `fallback_model` (Claude) при лимите Gemini и HTTP `429` `quota_exhausted` при исчерпании обоих пулов, ночная очистка `agy conversations clean` в `04:00`.
  - Умная маршрутизация `mcp_http` (`routing_mode`: `live` | `agy_with_fallback` | `agy_only`): при `agy_with_fallback` MCP скрыт от Gemini Live пока `agy` доступен и с квотой, и автоматически возвращается в классического Порфирия при исчерпании лимитов/офлайне.
  - Ветки диалогов в Telegram (`agy_threads` в `KV_SCOPE_REGISTRY` как `shared`): Reply на отчёт агента продолжает ту же ветку `agy -r <conversation_id>` напрямую.
  - Web UI (`PluginsPage.jsx`): селектор `routing_mode`, поля `fallback_model`/`min_quota_pct`, отображение живых квот Gemini/Claude.

## 1.0.0.65
- **Коннектор к автономному агенту Antigravity CLI (`agy_agent`) и единое управление MCP (Москва + Дача)**:
  - Новый тип провайдера `agy_agent` (`backend/storage/providers_repo.py`, `backend/storage/scopes.py`, `sync_scope="shared"` по умолчанию для авто-синхронизации между Москвой и Дачей).
  - Новый сервис-мост `tools/agy_bridge/server.py` (порт `8790`, Bearer-авторизация, `/health`, `/mcp/sync` с защитой ручных MCP префиксом `porfiriy_`, асинхронная очередь задач `/jobs` с `Semaphore(2)`, `/jobs/{id}/cancel`, автозапуск `install_windows_task.ps1`).
  - Новый клиент и персистентный вотчер `backend/agy_agent_client.py` (`AgyJobWatcher` на `PersistentWatcherBase`, локальный ключ `agy_active_jobs` в `KV_SCOPE_REGISTRY`, восстановление при старте в `backend/main.py`, HTML-отчёты в Telegram).
  - Опция `agent_only` у `mcp_http` провайдеров: такие MCP не грузятся в Gemini Live (`get_active_tool_specs`, `get_active_prompt_sections`, `get_domain_instructions`), но выгружаются в `agy` при синхронизации.
  - Инструменты `agent_run_task` (`research`/`plan` сразу; `code` строго через `tg_approvals`), `agent_task_status`, `agent_cancel_task`.
  - HTTP API: `POST /api/providers/{id}/test`, `POST /api/providers/{id}/sync_mcp`, `GET /api/agent/jobs`, `POST /api/agent/jobs/{id}/cancel` и авто-синк MCP при сохранении.
  - Обновлён Web UI (`frontend/src/pages/PluginsPage.jsx` → `backend/static/`): кнопка `+ Добавить Агента (agy)`, чекбоксы привязки MCP к агенту, тумблер «Только для агента agy», селектор `sync_scope`, проверка связи, синхронизация MCP и список задач агента.
  - Добавлен тест `tests/test_12_agy_agent.py`.

## 0.0.270
- **Исправление `[WARM]` прогрева и точный триггер фраз уточнения (`backend/main.py`)**:
  - Синхронизированы `station_ctx` и `dev` между `_prewarm_session` и `_run_gemini_session` — теперь хэш промпта совпадает и прогретая сессия подхватывается как `[WARM]` (`connect=0.00s`).
  - Убран общий таймер `_start_thinking_filler()` после отправки аудио: фраза уточнения в интернете теперь проигрывается строго при реальном вызове сетевого/долгого инструмента.
- Синхронизация версий до `0.0.270`.

## 0.0.269
- **Умное поддержание прогретой Gemini Live WS-сессии (`presence_proxy.py`, `main.py`)**:
  - Добавлен метод `PresenceProxyManager.is_anyone_home()` и фоновый цикл `_warm_keeper_loop()` для Яндекс Станции.
  - Пока хотя бы один пользователь дома и не активен ночной тихий режим, прогретая сессия Gemini Live автоматически обновляется в фоне; в ночном режиме или когда никого нет дома — прогрев закрывается и не тратит ресурсы.
- Синхронизация версий до `0.0.269`.

## 0.0.268
- **Сжатие и фильтрация `get_data_actions_prompt()` в `ha_api.py`**:
  - Исключены дубли собственных тулзов (`music_assistant`, `keenetic*`, `camera`, `telegram*`, `script`, `weather`, `todo`, системные домены); оставлены только `moscow_transport` и data-сервисы реально расшаренных в Assist доменов в компактном 1-строчном формате.
- Синхронизация версий до `0.0.268`.

## 0.0.266
- **Естественные фразы уточнения в интернете и сокращение ожидания (`phrase_manager.py`, `config.py`, `main.py`)**:
  - Фразы `thinking` заменены на короткие естественные формулировки про уточнение в интернете («Надо уточнить», «Сейчас уточню», «Посмотрю в интернете», «Секунду, проверю в сети» и др.) без кринжа, с автоматической перегенерацией кэша фраз (`v2_net_lookup`).
  - Таймаут ожидания `thinking_timeout_s` сокращён с `5.0с` до `2.5с`, а при вызове интернет/долгих инструментов (`web_search`, `ask_big_model`, `compare_prices`, `cian_*`, `mail_search`, `yandex_maps_*`, `kinowatch_*`) фраза уточнения проигрывается мгновенно без ожидания таймера.
- Синхронизация версий до `0.0.266`.

## 0.0.263
- **Ускорение отклика Яндекс Станции: Progressive Disclosure + кэш промпта + прогретая Gemini Live WS-сессия**:
  - **Progressive Disclosure (`plugin_registry.py`, `prompt_builder.py`, `gemini_client.py`, `tool_executor.py`)**: длинные инструкции плагинов (>450 символов) вынесены из базового системного промпта и подгружаются моделью по требованию через `get_domain_instructions(domain)`.
  - **TTL-кэш промпта (30с)** в `build_system_prompt()` с вынесением метки времени `CURRENT LOCAL DATE & TIME` в конец / в текущую реплику.
  - **Прогретая WS-сессия (`main.py`)**: в фоне держится 1 чистая открытая сессия Gemini Live (`[WARM]`, TTL 240с), что убирает `0.7–0.95с` задержки на установку соединения при обращении к Станции.
- Синхронизация версий до `0.0.263`.

## 0.0.262
- **Полное разделение громкости голоса и музыки на Яндекс Станции (`audio_utils.py`, `web_server.py`, `app.js`)**:
  - Ползунок `🗣️ Громкость голоса` (`speaker_volume`) на карточке Станции полностью отвязан от музыкального плеера HA и `ALSA Master`, и теперь масштабирует исключительно голос Порфирия и earcons в `compute_response_voice_gain()`.
- Синхронизация версий до `0.0.262`.

## 0.0.261
- **Совместимость 64-битного `shairport-sync` и голоса Порфирия (`porfiriy_stationd.py`, `stationd-1.14`)**:
  - Устранён конфликт 32-бит/64-бит ALSA `dmix` shared memory (`unable to create IPC shm instance`): `NonBlockingAudioPlayer` автоматически использует 64-битный `/data/opt/shairport-sync/bin/aplay64` поверх общего `sps_dmix_spk` (при наличии), с fallback на системный `aplay -D default`.
- Синхронизация версий до `0.0.261`.

## 0.0.260
- **Защита от само-остановки AirPlay в Music Assistant и прямое WS-управление громкостью `ALSA Master`**:
  - В `station_ducking.py`, `web_server.py`, `tool_executor.py` и `fast_commands.py` отключена взаимная остановка `[MUTUAL PLAYBACK]`, если к Станции привязан AirPlay-плеер MA (`"airplay" in entity_id`).
  - В `porfiriy_stationd.py` (`stationd-1.13`) добавлена WS-команда `set_volume` для прямого управления `ALSA Master`, а `tool_executor.py` отправляет её на Станцию при изменении громкости (работает даже когда музыка играет напрямую с iPhone по AirPlay).
- Синхронизация версий до `0.0.260`.

## 0.0.259
- **Надёжный автозапуск AirPlay после перезагрузки Станции (`backend/station_dist/station_airplay_service.sh`)**:
  - Ожидание сети `wait_network` увеличено с 20 до 90 секунд с проверкой наличия IPv4-адреса на целевом интерфейсе (`wlan0`).
  - Добавлены 3 попытки preflight-проверки `-check` с паузой 2 секунды, чтобы AirPlay не падал из-за гонки с получением IP при холодном старте.
- Синхронизация версий до `0.0.259`.

## 0.0.258
- **Точечный откат нестабильных изменений аудио/LED/перезагрузок с сохранением всех фич `v0.0.236–v0.0.253`**:
  - Откачен рефакторинг `stationd-2.0..2.2` (`v0.0.254–v0.0.257`: `LED diff`, `led_enabled`, `zero-fork audio/arecord`, `pre-fork shell helper`, `ALSA idle-flush`, `SY6045S`, `chrt`/`renice` для watchdog) — возвращена стабильная база `v0.0.253` (`stationd-1.12`) с нормальным LED.
  - Откачен прямой реалтайм PCM-стриминг в `backend/main.py` и адаптивное укорачивание паузы VAD (`eff_sil_s`) в `porfiriy_stationd.py` (`v0.0.235`): Станция снова отправляет речь атомарным `audio/wav` с фильтром тишины и честной паузой `sil_s` из настроек.
  - Полностью сохранены все остальные доработки: промпт, инструкции, камеры/картинки, Voiceprint, Wear OS, трекеры присутствия, AirPlay↔Squeezelite, фиксы планировщика и Live tool loop.
- Синхронизация версий до `0.0.258`.

## 0.0.229
- **Исправление записи микрофона на Wear OS (`wear_os_app`, `v1.0.2`) и OTA-сборка (`backend/device_manager.py`, `backend/firmware/porfiriy-watch.apk`)**:
  - В `MicRecorder.kt` приоритет источника переключён с `VOICE_RECOGNITION` на `AudioSource.MIC` → `DEFAULT` → `VOICE_RECOGNITION`, подключён аппаратный `AutomaticGainControl` (если доступен), добавлен мягкий программный буст `2.5×` с мягким лимитером (`tanh` выше `24000`) и логарифмическая шкала уровня (`-58..-14 dBFS`).
  - В `PorfiriyViewModel.kt` счётчик `speechChunksCount` переведён на потокобезопасный `AtomicInteger`, порог защиты от тишины снижен до `0.04f` (≈ `-56 dBFS`), чтобы тихая речь не отменялась локально надписью «Ничего не услышал».
  - Собран подписанный релизным ключом APK `v1.0.2` (`versionCode = 3`) и обновлён `TARGET_WATCH_VERSION = "1.0.2"`.
- Синхронизация версий до `0.0.229`.

## 0.0.228
- **Тонкая настройка VAD-пауз речи на Яндекс Станции и мягкие звуковые сигналы (`audio_utils.py`, `main.py`, `config.py`, `web_server.py`, `index.html`, `app.js`, `station_dist/`)**:
  - В карточку Яндекс Станции добавлены слайдеры `silence_timeout_ms`, `max_utterance_s`, `listen_timeout_s` с живым применением через `set_config` (потолок `vad_silence_duration_ms` расширен до `3000` мс).
  - Добавлены мягкие синтезируемые биперы окончания речи (`eos`: `google_done`, `apple_drop`, `soft_tuck`) и таймаута (`timeout`: `soft_fade`) с автоматическим отключением в тихом режиме.
  - Демон Станции обновлён до `stationd-1.7`.
- Синхронизация версий до `0.0.228`.

## 0.0.227
- **Гибридный нормализатор чисел, резервная Live-модель и полировка UI (`backend/text_formatter.py`, `plugin_registry.py`, `config.py`, `main.py`, `index.html`, `style.css`, `app.js`)**:
  - Добавлен `text_formatter.py` (`normalize_numbers_enabled`): Python ITN + фолбэк `BigModelPool` для преобразования числительных прописью в цифры в ответах Telegram и Wear OS.
  - Добавлена настройка резервной голосовой Live-модели (`gemini_fallback_model`, строго Live API) для Яндекс Станции, Telegram, часов и ESP32.
  - Настройки во вкладке «Мозг & Вейкворд» переведены в сворачиваемые секции (`settings-accordion`), добавлен переключатель `ww_server_enabled`, убраны устаревшие поля; добавлены промпт-подсказки и отдельная Telegram-карточка Циан (`🏠 Подборка Циан`).
- Синхронизация версий до `0.0.227`.

## 0.0.226
- **Исправление Telegram-уведомлений Яндекс Карт, фактчекинг `web_search` и миграция групп Telegram (`backend/plugins/yandex_maps.py`, `serper_search.py`, `tool_executor.py`, `prompt_builder.py`, `telegram_gateway.py`)**:
  - Исправлено чтение `mac` из словаря устройства и проверка `tg_res["status"] == "ok"` в `YandexMapsPlugin`.
  - В `web_search` (`serper_search.py` `num=8` + домены + `has_answer_box`) добавлен пост-фактчекинг через `BigModelPool` с опорой на текущую дату и универсальное правило `FACTUAL VERIFICATION & TEMPORAL ACCURACY` в `prompt_builder.py`.
  - В `TelegramBotGateway` добавлена автообработка `migrate_to_chat_id` при конвертации группы в супергруппу и быстрый выход после отправки текстовой карточки (с сохранением голосовых ответов на голосовые запросы).
- Синхронизация версий до `0.0.226`.

## 0.0.224–0.0.225
- **Встроенный плагин `builtin.yandex_maps` и универсальный 5-сек таймер раздумья (`backend/plugins/yandex_maps.py`, `phrase_manager.py`, `main.py`, `web_server.py`, `app.js`)**:
  - Реализован `YandexMapsPlugin` (Geosuggest с явным percent-encoding `%2C`/`%20` в обход `yarl` + Geocoder) для выдачи проверенных ссылок/координат и авто-отправки карточек в Telegram.
  - На Яндекс Станции и ESP32 добавлен единый 5-секундный таймер раздумья и 10 не повторяющихся фраз `thinking` (шаффл-бэг, синтез через Live API).
- Синхронизация версий до `0.0.225`.

## 0.0.220–0.0.223
- **Нативный клиент Wear OS (Pixel Watch 2), единая история диалогов и умный тихий режим (`wear_os_app/`, `backend/main.py`, `backend/db.py`, `backend/telegram_gateway.py`, `backend/quiet_mode.py`)**:
  - Запущено Wear OS приложение (`ru.porfiriy.watch`, к `v1.0.1` добавлены кнопка отмены, watchdog раздумья, WebSocket APK OTA и R8-сборка).
  - Внедрена единая таблица `dialogue_messages`, Telegram Reply-треды глубиной до 16 сообщений, умный ночной тихий режим (`quiet_mode.py`, расписание + сущности HA + runtime-порог WW) и адаптивная громкость по говорящему.
- Синхронизация версий до `0.0.223`.

## 0.0.210–0.0.219
- **MCP-интеграция маркетплейсов, `SchedulerEngine`, нативное меню Telegram и кэш `rich_results`**:
  - Добавлен полноценный Streamable HTTP клиент `mcp_client.py` с синхронизацией инструментов, Context Gate и авто-отправкой Telegram HTML-карточек для `mcp.marketplaces`.
  - Внедрён SQLite `SchedulerEngine` (`scheduler.py`) с HA-триггерами, пользовательскими трекерами и анти-галлюцинационными проверками; добавлено нативное меню Telegram (`/jobs`, `/menu`) и кэш `rich_results` на 72 часа с подмешиванием в промпт и коктейлями `edim.tv`.
- Синхронизация версий до `0.0.219`.

## 0.0.205–0.0.209
- **Веб-поиск через `Serper.dev` и плагин `builtin.kinowatch` (`backend/serper_search.py`, `backend/plugins/kinowatch.py`)**:
  - Добавлен быстрый веб-поиск `Serper.dev` с фолбэком на `BigModelPool` и гарантированной доступностью `web_search`.
  - Добавлен плагин KinoWatch / KinoPub с авторизацией OAuth2 Device Flow и управлением закладками/папками.
- Синхронизация версий до `0.0.209`.

## 0.0.196–0.0.204
- **Нативный WakeWord на Яндекс Станции 2, плагин Keenetic и расширенное мышление Live `3.8` (`backend/quasar_manager.py`, `backend/plugins/keenetic.py`, `backend/tg_approvals.py`, `backend/big_models.py`)**:
  - Добавлены автодетект и запуск `LiveKit WakeWord v2` (stateful ONNX) на Яндекс Станции 2 и захват near-miss аудио вейкворда.
  - Реализован `builtin.keenetic` для маршрутизации FQDN/IPv4/CIDR с inline-подтверждениями в Telegram (`tg_approvals.py`), полировка тёмной темы/мобильной вёрстки Web UI.
  - Добавлена авто-поддержка `gemini-3.8-live-extended-thinking` (`ThinkingConfig` + `interaction_status`), выделена отдельная `web_search_model` и API `v1beta` для Google Search grounding в `BigModelPool`.
- Синхронизация версий до `0.0.204`.

## 0.0.195
- **Инструмент `web_search` через пул больших моделей (`backend/big_models.py`, `backend/gemini_client.py`, `backend/tool_executor.py`)**:
  - В `BigModelPool` добавлена поддержка `enable_google_search=True` (`GoogleSearch` grounding на текстовых моделях пула с ротацией ключей и приоритетами).
  - При включённом пуле больших моделей Live-модель получает инструмент `web_search(query)`, что позволяет искать в интернете даже на `3+` Live-моделях, где нативный Live Search Grounding имеет нулевую квоту.
- Синхронизация версий до `0.0.195`.

## 0.0.194
- **Голосовое подтверждение ожидания на колонках при поиске и работе большой модели (`backend/main.py`, `backend/plugin_registry.py`)**:
  - При вызове тяжёлых read-инструментов (`mail_search`, `tg_read_messages`, `tg_search_messages`, `ask_big_model`) колонки (Яндекс Станция 2 и ESP32) теперь сразу проигрывают кешированную фразу раздумья Порфирия (`phrase_manager.get_phrase("thinking")`), чтобы не было паузы тишины.
  - В Telegram также сразу показывается временное статус-сообщение при старте поиска по почте/чатам и удаляется после ответа.
  - Таймаут ожидания ответа на Яндекс Станции увеличен с `45 с` до `90 с` для сложных многопапочных поисков.
- Синхронизация версий до `0.0.194`.

## 0.0.193
- **Поиск почты по всему ящику (включая Архив и все папки) + серверный `CHARSET UTF-8` (`backend/plugins/mail_imap.py`, `backend/telegram_gateway.py`)**:
  - `mail_search` теперь получает список папок через `imap.list()` и ищет не только в `INBOX`, но и в `Archive` / `Архив` / `All Mail` / пользовательских папках (исключая Спам, Корзину и Черновики).
  - Для кириллицы добавлен быстрый серверный `UID SEARCH CHARSET UTF-8` по всему ящику за все годы (вместо перебора только последних 80 писем), с fallback на заголовки при отказе сервера.
  - Таймаут обработки запроса в `TelegramBotGateway` увеличен до `100 с` для сложных многопапочных поисков.
- Синхронизация версий до `0.0.193`.

## 0.0.192
- **Улучшение поиска писем по нескольким словам и добор за всё время (`backend/plugins/mail_imap.py`)**:
  - В `mail_search` многословные ASCII-запросы (например, `"root Hostkey"`, `"Access details Hostkey"`) теперь передаются в IMAP как отдельные критерии `TEXT "word1" TEXT "word2"` (AND по всему письму), а не как точная фраза.
  - Прогрессивный поиск при `len < limit` за 30 дней автоматически добирает старые письма из всего ящика (`ALL`), не останавливаясь на 5 свежих уведомлениях.
- Синхронизация версий до `0.0.192`.

## 0.0.191
- **Прогрессивный двухэтапный поиск в `mail_search` (`backend/plugins/mail_imap.py`)**:
  - Если `days` не задан, `mail_search` сначала быстро ищет по последним 30 дням, а если ничего не найдено — автоматически расширяет поиск на весь ящик за всё время (`ALL`).
- Синхронизация версий до `0.0.191`.

## 0.0.190
- **Исправлен поиск старых и длинных писем в `mail_search` (`backend/plugins/mail_imap.py`)**:
  - `days` по умолчанию изменён с `14` на `0` (поиск за всё время на стороне IMAP-сервера, чтобы находились старые письма с паролями и доступами).
  - Увеличен размер фрагмента тела письма в результатах `mail_search` с `650` до `2500` символов (чтобы пароли и реквизиты в середине/конце письма не обрезались перед передачей в `BigModelPool`).
- Синхронизация версий до `0.0.190`.

## 0.0.189
- **Пул больших моделей (`BigModelPool` + `Context Gate`), временное сообщение в Telegram и снятие лимита 60 дней в `mail_search` (`backend/big_models.py`, `plugin_registry.py`, `tool_executor.py`, `gemini_client.py`, `telegram_gateway.py`, `mail_imap.py`, `web_server.py`, `index.html`, `app.js`)**:
  - Добавлен единый серверный пул больших моделей Google Gemini (`big_models_pool`) во вкладке **«Мозг & Вейкворд»** с выбором из загруженных моделей API, приоритетами, порогом символов (`big_models_threshold_chars`), ротацией всех API-ключей при `429/Quota`, фолбэком по приоритету и живым статусом здоровья (`🟢 Работает` / `🔴 Ошибка` + кнопка `🧪 Тест`).
  - Реализован `Context Gate` в `PluginRegistry` и явный инструмент `ask_big_model`: если read-инструмент возвращает больше порога символов, данные автоматически сжимаются большой моделью под исходный вопрос пользователя.
  - В Telegram при обращении к большой модели отправляется временное сообщение (*«🔍 ... скоро вернусь...»*), которое удаляется (`deleteMessage`) перед отправкой финального ответа.
  - В `mail_search` снят жёсткий потолок 60 дней (`days=0` теперь ищет за всё время, вплоть до 3650 дней).
- Синхронизация версий до `0.0.189`.

## 0.0.188
- **Плагин `builtin.mail_imap`: чтение почты и поиск кодов по IMAP (read-only) (`backend/plugins/mail_imap.py`, `web_server.py`, `app.js`)**:
  - Реализованы read-only (`readonly=True`, `BODY.PEEK`) инструменты Gemini Live: `mail_list_recent` (лёгкие заголовки за N дней), `mail_search` (гибридный поиск по серверу + заголовкам/телам с поддержкой кириллицы) и `mail_read_message` (чтение текста письма без HTML-мусора и вложений).
  - Поддержка нескольких семейных ящиков (Денис, Света, общий) с доступом для всех жильцов дома.
  - Добавлен эндпоинт `POST /api/providers/builtin.mail_imap/accounts/{account_id}/test` и кнопка **`🔌 Проверить`** в карточке почтового аккаунта.
- Синхронизация версий до `0.0.188`.

## 0.0.187
- **Умное чтение чатов по дням (`days`) и токен-поиск диалогов (`backend/plugins/telegram_userbot.py`, `backend/plugin_registry.py`)**:
  - В `tg_read_messages` добавлен параметр `days` (1 — сегодня, 3 — три дня, 7 — неделя, до 60 дней; потолок сообщений с `days` расширен до 250). Модель сама выбирает нужное число дней из контекста запроса.
  - В `_find_dialog` добавлен токен-поиск по словам (например, запрос `"Вольный общий"` сразу находит `"Вольный | Общий"` без лишнего вызова `tg_list_dialogs`).
  - В `PluginRegistry` и `logger.info` добавлено логирование количества прочитанных сообщений (`message_count`).
- Синхронизация версий до `0.0.187`.

## 0.0.186
- **Стерео-голос в Telegram, расшифровка пересланных голосовух и плагин `builtin.telegram_userbot` (`backend/telegram_gateway.py`, `backend/plugins/telegram_userbot.py`, `backend/gemini_client.py`, `backend/db.py`, `web_server.py`, `app.js`, `requirements.txt`)**:
  - Ответные голосовые сообщения в Telegram теперь кодируются в стерео (`-ac 2`, `48k` Opus), чтобы звук шёл равномерно в оба наушника.
  - Пересланные голосовые сообщения в чат с Порфирием автоматически распознаются (`forward_origin`/`forward_from`/...) и только транскрибируются в чистый текст через Gemini Live API без запуска инструментов и диалоговых ответов.
  - Реализован `TelegramUserbotPlugin` на базе `telethon>=1.36.0` (StringSession в SQLite, поддержка нескольких семейных аккаунтов Дениса/Светы): инструменты `tg_list_dialogs`, `tg_read_messages`, `tg_search_messages` + пошаговый мастер входа с кодом и 2FA прямо в Web UI (`🔐 Войти`).
- Синхронизация версий до `0.0.186`.

## 0.0.185
- **Исправлена ошибка `1008` при обработке голосовых сообщений в Telegram (`backend/telegram_gateway.py`)**:
  - Перекодировка входящей голосовой заметки переведена с потокового `ffmpeg -f wav pipe:1` (записывавшего `0xFFFFFFFF` в RIFF-заголовок из-за несикаемого pipe) на сырой PCM (`-f s16le`) + `pcm16_to_wav(raw_pcm, sample_rate=16000)` с валидным 44-байтным заголовком, идентичным Станции.
  - Краткая история диалога перенесена в `extra_context`, чтобы `send_client_content` для `gemini-3.8-live` всегда получал чистый одиночный ход `[current_turn]`.
  - Лог неизвестного `chat_id` переведён на уровень `INFO`.
- Синхронизация версий до `0.0.185`.

## 0.0.184
- **Двусторонний шлюз Telegram (текст и голосовые команды) (`backend/telegram_gateway.py`, `backend/main.py`, `Dockerfile`, `app.js`)**:
  - Добавлен `TelegramBotGateway` (Long Polling `getUpdates`), обрабатывающий текстовые и голосовые (`.ogg`/Opus -> `ffmpeg` -> 16kHz WAV -> Gemini Live API -> текст и `sendVoice` 24kHz PCM16 -> Opus) команды строго через выбранную модель Gemini Live API с полной поддержкой всех инструментов (умный дом, музыка, таймеры, память, списки, плагины).
  - Белый список чатов: сообщения принимаются **только** от `telegram_chat_id` активных жильцов и общего чата дома (`user_channels`), посторонние чаты игнорируются; в семейном чате автор определяется по `from.id`.
  - Контекстная маршрутизация ответа: по умолчанию ответ возвращается в тот же чат, откуда пришёл запрос; отправка в другой чат выполняется через `send_to_telegram` по явному запросу.
  - В `Dockerfile` добавлен `ffmpeg`, в UI добавлены опции `polling_enabled` и `reply_voice_to_voice`.
- Синхронизация версий до `0.0.184`.

## 0.0.183
- **Плагин `builtin.memory`: долговременная память, списки и умная очистка (`backend/db.py`, `backend/plugins/memory.py`, `backend/main.py`, `web_server.py`, `index.html`, `app.js`)**:
  - Добавлены инструменты Gemini Live: `remember_info` (факты, предпочтения, заметки с дедупликацией и TTL), `recall_memory` (поиск по `FTS5` с поддержкой русской морфологии/префиксов и `py_lower`), `manage_list` (`get`/`add`/`done`/`clear`/`lists` для покупок и дел) и `forget_memory`.
  - В `get_prompt_snippet` подмешиваются активные списки и до 8 закреплённых (`is_pinned=1`) фактов дома.
  - Реализована умная авто-очистка `run_memory_cleanup` (просроченный TTL, затухание неиспользуемых заметок, удаление старых `done`-элементов, лимит активных записей при полной сохранности `is_pinned=1`) + фоновый цикл каждые 6 часов в `main.py`.
  - Добавлены REST API `/api/memory*` и модальное окно **`🧠 Память и списки`** во вкладке «Плагины».
- Синхронизация версий до `0.0.183`.

## 0.0.182
- **Плагин `builtin.telegram_bot` и инструмент `send_to_telegram` (`backend/plugins/telegram_bot.py`, `plugin_registry.py`, `web_server.py`, `app.js`)**:
  - Реализована отправка сообщений, рецептов, ссылок и списков в личные чаты жильцов и общий чат дома через Home Assistant (`notify.*` / `telegram_bot`) или прямой Telegram Bot API (`https://api.telegram.org/bot.../sendMessage` с авто-фолбэком при наличии `bot_token`).
  - Добавлено разрешение получателя по `user_id`, русскому имени в падежах («Денису», «Свете»), ключевым словам общего чата (`family`, `дом`, `общий`) и числовому `chat_id`.
  - Добавлен эндпоинт `POST /api/providers/builtin.telegram_bot/test` и кнопка **`✈️ Отправить тест`** в настройках плагина.
- Синхронизация версий до `0.0.182`.

## 0.0.181
- **Фундамент Porfiriy 2.0: SQLite DB v2, Пользователи, Реестр плагинов / MCP и Web UI (`backend/db.py`, `backend/plugin_registry.py`, `web_server.py`, `index.html`, `app.js`)**:
  - Добавлена единая локальная SQLite БД (`/data/porfiriy.db`, режим WAL + FTS5) с таблицами `users`, `user_channels`, `tool_providers` (`builtin` / `mcp_http` / `mcp_stdio` / `llm_delegate`), `provider_accounts` (с привязкой `owner_user_id`), `memory_items` + `memory_fts`, `memory_cleanup_log`, `scheduled_jobs` и `tool_audit_log`.
  - Реализована автогенерация секции жильцов (`db.build_users_prompt_section()`) в `prompt_builder.py` для определения говорящего по голосу/полу и передачи контекста семьи в Gemini Live API.
  - Создан `PluginRegistry` и базовый `PorfiriyPlugin` с интеграцией в `gemini_client.py` (с сохранением `behavior=BLOCKING` на `gemini-3.8*`) и `tool_executor.py`.
  - Добавлены новые вкладки Web UI **`👥 Пользователи`** (карточки жильцов + общий чат дома в Telegram) и **`🧩 Плагины`** (управление встроенными плагинами, аккаунтами с выбором владельца, внешними MCP-серверами / LLM-делегатами и журналом вызовов).
- Синхронизация версий до `0.0.181`.

## 0.0.180
- **Галка `💬 Follow-up (диалог)` (по умолчанию выкл.) и кнопка `⏹ Стоп` на карточке Станции (`main.py`, `web_server.py`, `porfiriy_stationd.py`, `app.js`)**:
  - 5-секундное окно продолжения беседы теперь управляется галкой `follow_up_enabled` на карточке Станции (по умолчанию выключено, чтобы колонка не завязывала беседу с телевизором).
  - Добавлена кнопка **`⏹ Стоп`** (`POST /api/devices/{mac}/stop` ➔ `{"type": "stop"}` в `porfiriy-stationd`), мгновенно обрывающая `aplay`, отменяющая активную сессию Gemini и возвращающая Станцию в `idle`.
- Синхронизация версий до `0.0.180`.

## 0.0.179
- **Завершение follow-up по стоп-фразам и телеметрия barge-in (`backend/main.py`, `porfiriy_stationd.py`)**:
  - Если ответ Порфирия содержит прощание/остановку (`умолкаю`, `замолкаю`, `молчу`, `до свидания`, `спокойной ночи`, `отключаюсь`, `отбой`), окно `follow_up` не открывается — сессия сразу закрывается в `idle`.
  - В режиме `speaking` при включённом Barge-in отправляется живая телеметрия `ww_telemetry` для контроля score поверх AEC.
- Синхронизация версий до `0.0.179`.

## 0.0.178
- **Опциональное перебивание по вейкворду (Barge-in) на Яндекс Станции 2 (`porfiriy_stationd.py`, `main.py`, `app.js`)**:
  - В карточку Яндекс Станции добавлена галка **`⚡ Перебивание (Barge-in)`** (`barge_in_enabled`, по умолчанию выключена, сохраняется в `config.json` Станции).
  - При включённой галке во время речи Порфирия (`speaking`) в фоне поверх AEC продолжает работать `openWakeWord`: по слову «Порфирий» мгновенно останавливается `aplay`, отменяется старый ход Gemini (с изоляцией по `session_seq`) и сразу начинается прослушивание новой команды.
- Синхронизация версий до `0.0.178`.

## 0.0.177
- **Follow-up окно после любого голосового ответа и фикс ретрая на `listen_timeout` (`backend/main.py`)**:
  - 5-секундное окно продолжения беседы (`follow_up`) теперь открывается после любого голосового ответа Порфирия (не только при `?` в конце), при этом команды умного дома с earcon по-прежнему закрываются мгновенно.
  - Исправлен баг, при котором `listen_timeout` (молчание без речи) выставлял `session_active = False` слишком поздно и запускал лишний `[RETRY]` с пустым буфером.
- Синхронизация версий до `0.0.177`.

## 0.0.176
- **Отложенные команды умного дома и таймеры (`gemini_client.py`, `tool_executor.py`, `main.py`)**:
  - Добавлен инструмент `schedule_ha_action` для отложенного включения/выключения устройств и музыки («выключи свет на кухне через 5 минут», «включи пончик через 30 секунд», «выключи музыку через полчаса») и обычных таймеров со звуковым сигналом (`domain="alarm"`).
  - Добавлен инструмент `manage_timers` для просмотра активных таймеров и отмены одного или всех таймеров («какие таймеры стоят», «отмени таймер на кухне», «отмени все таймеры»).
- Синхронизация версий до `0.0.176`.

## 0.0.175
- **Исправлена команда принудительного вызова для нативной Яндекс Станции (`backend/device_manager.py`)**:
  - В `trigger_wake()` для подключённой по WebSocket `yandex_station` теперь отправляется `{"type": "wake"}` в `porfiriy-stationd` (вместо старого локального переключения статуса без отправки команды на колонку).
- Синхронизация версий до `0.0.175`.

## 0.0.174
- **Кнопка «⚡ Принудительный вызов» на карточке Яндекс Станции 2 (`backend/static/app.js`)**:
  - Добавлена кнопка ручной активации прослушивания (эмуляция вейкворда через `/api/devices/{mac}/wake` ➔ `porfiriy-stationd`) прямо в карточку нативной Станции.
- Синхронизация версий до `0.0.174`.

## 0.0.173
- **Исправлено `Read-only file system` при записи в `/etc/init.d/` на Яндекс Станции 2 (`quasar_manager.py`)**:
  - В `set_alice_disabled()` и `deploy_stationd_files()` добавлено временное перемонтирование корня `mount -o remount,rw /` → `sync; mount -o remount,ro /`, чтобы патчи `/etc/init.d/S99quasar`, `/etc/init.d/S96quasar-bridge` и установка `/etc/init.d/S99porfiriy-stationd` гарантированно записывались на флеш и сохранялись после перезагрузки.
- Синхронизация версий до `0.0.173`.

## 0.0.172
- **Гарантированное отключение Алисы и Quasar Bridge после перезагрузки Станции (`quasar_manager.py`, `porfiriy_stationd_service.sh`)**:
  - `set_alice_disabled(True)` теперь патчит оба init-скрипта (`/etc/init.d/S99quasar` и `/etc/init.d/S96quasar-bridge` с бэкапами в `/data/opt/backup/`), чтобы при наличии `/data/opt/disable_alice` ни Алиса (`maind`), ни `quasar-bridge` не запускались после ребута.
  - В `porfiriy_stationd_service.sh` добавлена автоматическая страховка при старте (`killall quasar_launcher2 maind quasar-bridge` при `/data/opt/disable_alice`).
- Синхронизация версий до `0.0.172`.

## 0.0.171
- **Защита пользовательской модели вейкворда от перезатирания и атомарный деплой (`quasar_manager.py`, `web_server.py`, `porfiriy_stationd.py`)**:
  - Загружаемая через Web UI модель `.onnx` теперь сохраняется под уникальным именем (`custom_<name>_<YYYYMMDD_HHMMSS>.onnx`) атомарно через `.tmp` → `mv` (проверка размера > 1 КБ исключает обнуление файла до 0 байт при обрыве связи).
  - Имя активной модели (`ww_model`) сохраняется в `/data/opt/porfiriy-stationd/config.json` на Станции и в конфиге устройства в бэкенде; при повторном деплое `porfiriy-stationd` пользовательская модель и её имя больше никогда не перезатираются, а дефолтный `porfiriy.onnx` копируется только если он отсутствует/пустой.
- **Атомарная отправка аудио в Gemini Live API (`v0.0.170`)**:
  - В `handle_yandex_station_streamer` передача записанной фразы после Silero VAD переведена на атомарный `send_client_content(audio/wav, turn_complete=True)` через `v1beta` (устранены случайные залипы `ActivityEnd` на `gemini-3.8-live`; отклик `0.7–1.0с`).
- Синхронизация версий до `0.0.171`.

## 0.0.167
- **Архитектура по мотивам `ha-gemini-live` + неблокирующий плеер и follow-up диалог на Яндекс Станции 2 (`gemini_client.py`, `main.py`, `porfiriy_stationd.py`)**:
  - **Специфика `gemini-3.8`**: во все `FunctionDeclaration` добавлен `behavior="BLOCKING"` (устраняет нестабильность асинхронных tool calls по умолчанию на `gemini-3.8*`), а в Manual VAD `realtime_input_config` добавлены `activity_handling="NO_INTERRUPTION"` и `turn_coverage="TURN_INCLUDES_ONLY_ACTIVITY"`.
  - **Ленивый `ActivityStart` + авто-продолжение беседы (follow-up)**: `ActivityStart` отправляется перед первым реальным аудио-чанком; после команд умного дома (earcon) сессия закрывается сразу, а если Порфирий закончил голосовой ответ вопросом (`?`), Станция автоматически открывает 5-секундное окно `Silero VAD` в той же сессии Gemini (до 4 уточнений без вейкворда).
  - **Неблокирующий `NonBlockingAudioPlayer` в `porfiriy_stationd.py` (`stationd-1.4`)**: запись в `aplay` вынесена в отдельный поток с `queue.Queue` — event loop Станции больше никогда не блокируется на длинных ответах (устранён `keepalive ping timeout` и обрыв речи через 3с), а переход в `idle`/`follow_up` происходит строго после фактического доигрывания звука.
- Синхронизация версий до `0.0.167`.

## 0.0.166
- **Авто-ретрай при подвисании Gemini Live после `ActivityEnd` и быстрое завершение по `generation_complete` (`backend/main.py`)**:
  - Если Gemini Live не отвечает в течение `3.5с` после `ActivityEnd` (редкий немой залип на стороне API), бэкенд автоматически повторяет запрос на свежей сессии с уже записанным буфером `utterance_chunks` вместо 12-секундного молчания.
  - Голосовой ход теперь завершается сразу по `generation_complete` (без лишнего 6-секундного ожидания `turn_complete`, пока LED остаётся зелёным, а музыка приглушена).
- Синхронизация версий до `0.0.166`.

## 0.0.164
- **Текущие дата/время в системном промпте и диагностика событий Gemini Live (`prompt_builder.py`, `main.py`)**:
  - В `build_system_prompt()` добавлена актуальная локальная дата и время (`CURRENT LOCAL DATE & TIME`), чтобы Порфирий мгновенно отвечал на «сколько сейчас времени?» даже при отключённом Google Search.
  - В `_receive_from_gemini` (Яндекс Станция 2) добавлено компактное логирование входящих пакетов `RX#` (тип частей `model_turn`, `thought`, `turn_complete`, `go_away`) для отладки голосовых ответов.
- Синхронизация версий до `0.0.164`.

## 0.0.163
- **Детерминированный Manual VAD (`ActivityStart` / `ActivityEnd`) для нативной Яндекс Станции 2 и защита от съедания первых слов (`gemini_client.py`, `main.py`, `porfiriy_stationd.py`)**:
  - Для сессий Станции 2 с локальным Silero VAD v5 включён `AutomaticActivityDetection(disabled=True)` + явные `ActivityStart` / `ActivityEnd`: Gemini Live API больше не гадает о начале/конце речи по тишине (устранены зависания после 1.5с паузы перед командой) и мгновенно отвечает по сигналу Silero VAD.
  - Громкость сигнала активации (`earcon_wake_preset`) снижена с `1.0` до `0.30`, а `SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE` в `porfiriy_stationd.py` смягчён с `-25 дБ` до `-12 дБ`, чтобы одновременный голос поверх сигнала активации («включи свет») не глушился эхоподавителем.
- Синхронизация версий до `0.0.163`.

## 0.0.162
- **Исправление молчания Gemini Live API после `end_of_speech` на Яндекс Станции 2 (`backend/main.py`)**:
  - Убран вызов `audio_stream_end=True`, который на выбранной модели Gemini Live API сбрасывал буфер VAD вместо завершения реплики (приводил к 12-секундному таймауту при коротких командах, когда `end_of_speech` приходил раньше серверного VAD).
  - Добавлен плавный пейсинг при догонке очереди (`15 мс`) и отправке чанков тишины (`20 мс`), чтобы серверный VAD Gemini стабильно фиксировал конец речи, а также логирование таймингов `prompt`, `connect` и `backlog`.
- Синхронизация версий до `0.0.162`.

## 0.0.161
- **Нейросетевой Silero VAD v5 (ONNX) на Яндекс Станции 2 для точного определения конца речи среди шума (`porfiriy_stationd.py`, `quasar_manager.py`, `main.py`, `gemini_client.py`)**:
  - В комплект `backend/models/silero_vad.onnx` добавлена официальная модель **Silero VAD v5** (2.1 МБ, `3.9 мс`/фрейм на CPU Станции 2, запускается только в фазе `listening` — нулевая нагрузка в простое).
  - В `porfiriy_stationd.py` (`stationd-1.3`) детектор конца фразы переведён с энергии RMS на вероятность человеческой речи Silero VAD с гистерезисом (`start >= 0.50` за 2 фрейма после `0.35с` grace-периода, `continue >= 0.35`, закрытие фразы через `0.75с` без речи, `4.5с` no-speech timeout): стук посуды, вода и бытовые шумы больше не держат запись открытой.
  - В `quasar_manager.py` модель `silero_vad.onnx` добавлена в авто-деплой `deploy_stationd_files`.
  - В `gemini_client.py` включена `input_audio_transcription`, а в `main.py` при `end_of_speech` дополнительно отправляется `audio_stream_end=True` для мгновенного сброса VAD Gemini Live API.
- Синхронизация версий до `0.0.161`.

## 0.0.160
- **Расширен диапазон ползунка порога вейкворда (`ww_threshold`) до `0.01–1.00`**:
  - В карточке Яндекс Станции, стримеров, ESP32 и массовых настройках (`app.js`, `index.html`) шкала `🎯 Порог WW` расширена с `0.30–0.99` до `0.01–1.00` (шаг `0.01`) для поддержки как малообученных моделей с низким score, так и строгого порога `1.00`.
- Синхронизация версий до `0.0.160`.

## 0.0.159
- **Исправление захвата речи после вейкворда и запись реплик для нативной Яндекс Станции 2 (`porfiriy_stationd.py`, `backend/main.py`, `app.js`)**:
  - Устранена гонка (`race condition`) по флагу `session_active` в `handle_yandex_station_streamer`: флаг и `audio_queue` теперь инициализируются синхронно до `create_task`, благодаря чему `pre-roll` и первые слова слитной речи больше не теряются.
  - В `porfiriy_stationd.py` (`stationd-1.2`) заменён жёсткий порог VAD `rms > 220` на адаптивный порог от фонового шума комнаты (`noise_floor_rms * 2.2`, от `350` до `2500`), добавлен grace-период `0.40с` после вейкворда (хвост слова «Порфирий» и earcon больше не обрывают запись при паузе перед командой), подтверждение речи по 2 фреймам (`160мс`) и чистый `listen_timeout` (5.5с без речи).
  - В `handle_yandex_station_streamer` добавлено сохранение последней отправленной в Gemini реплики (`save_last_utterance`), кнопка **«💬 Реплика»** в карточке Станции, логирование `input_transcription` / `output_transcription`, расчёт тишины под `vad_silence_duration_ms` и 12-секундный watchdog после `end_of_speech` (устраняет 45-секундное молчание).
- Синхронизация версий до `0.0.159`.

## 0.0.158
- **Автономное локальное хранение настроек на Яндекс Станции 2 и менеджер известных Wi-Fi сетей (Дом / Дача)**:
  - В `porfiriy_stationd.py` добавлено атомарное сохранение всех параметров колонки (`ww_threshold`, `pdm_gain`, `mic_gain`, `dc_blocker_enabled`, `aec_enabled`, все `led_*`) в `/data/opt/porfiriy-stationd/config.json` на флеше Станции. При холодном старте параметры (включая аппаратный `PDM Gain` и LED) применяются сразу, до подключения к серверу, и передаются новому серверу при регистрации.
  - Добавлен авто-выбор IP сервера Порфирия и Squeezelite по текущему Wi-Fi SSID через `/data/opt/porfiriy-stationd/wifi_servers.json` (`wpa_cli -i wlan0 status`).
  - В `quasar_manager.py`, `web_server.py` и карточке Станции (`app.js`) добавлен блок **«📶 Известные Wi-Fi сети и серверы (Дом / Дача)»** для просмотра, добавления и удаления сетей в `/bkupgrade/data/wpa_supplicant.conf` с привязкой IP сервера для каждой сети (с бэкапом и защитой от удаления активной/единственной сети).
  - В `set_alice_disabled(True)` добавлена остановка ненужных в нативном режиме `quasar-bridge` и `alice-watcher`.
- Синхронизация версий до `0.0.158`.

## 0.0.157
- **Профессиональный 2-канальный C-эхоподавитель SpeexDSP AEC + Residual Echo Suppressor (`porfiriy_stationd.py`)**:
  - Заменён базовый Python NLMS на нативный 64-битный `libspeexdsp.so.1` (`speex_echo_state_init_mc` с 2 стерео-каналами аппаратного feedback `ch 8` и `ch 9`, длина хвоста 128 мс + `speex_preprocess_run` с Residual Echo Suppression и шумодавом).
  - На реальной музыке Squeezelite достигнуто подавление **29.0 дБ** (`15.2 дБ` линейный AEC + `13.8 дБ` RES/NS, с `-40.5 dBFS` до `-69.6 dBFS`) за `10.8 мс` на 80 мс блок.
- Синхронизация версий до `0.0.157`.

## 0.0.156
- **Студийный звуковой дизайн Earcons в стиле Apple HomePod / macOS / Google Nest (`backend/audio_utils.py`, `index.html`)**:
  - Заменён примитивный синусоидальный синтез на физико-модельный DSP-синтез: многослойные гармоники с разной скоростью затухания, лёгкий детюн/хорус, мягкий FM-окрас (Rhodes/вибрафон), молоточковая атака, ранние отражения комнаты (multi-tap room reverb), тёплый LPF-фильтр и аналоговая сатурация (`tanh`).
  - Новые пресеты: `Apple Taptic`, `Google Nest`, `Studio Woodblock`, `macOS Glass` (громкость); `Google Home`, `Apple HomePod`, `macOS Bloom (maj7)`, `Sonos Marimba` (умный дом); `Google Listen`, `Apple Siri`, `Warm Halo` (активация).
- Синхронизация версий до `0.0.156`.

## 0.0.155
- **Устранён спам логов `MQTT Command received: porfiriy/.../media/state -> idle` (`backend/mqtt_discovery.py`)**:
  - Подписка MQTT сужена с `porfiriy/+/media/#` до `porfiriy/+/media/command`, чтобы аддон не получал собственные публикации `media/state`.
  - В `_on_device_event` отфильтрована высокочастотная телеметрия `ww_score` (в MQTT публикуются только реальные события `registered`, `state_changed`, `config_updated`, `offline`, `heartbeat`).
- Синхронизация версий до `0.0.155`.

## 0.0.154
- **Аппаратное и программное усиление микрофона Яндекс Станции 2 (`porfiriy_stationd.py`, `app.js`)**:
  - В карточку Яндекс Станции добавлен ползунок аппаратного усилителя **`🎛️ PDM Gain (АЦП)` (`0..48`)**, который на лету управляет ALSA `numid=42` (`PDM Gain`) на Станции.
  - Диапазон программного усиления **`🎙️ Усиление (DSP)`** расширен до `0.5x..15.0x` с добавлением мягкого лимитера (`soft-knee tanh`) для защиты от клиппинга.
  - В `porfiriy_stationd.py` добавлено логирование применяемых на лету настроек (`set_config`).
- Синхронизация версий до `0.0.154`.

## 0.0.153
- **Хотфикс `dump_mic` / `play_earcon` и сопоставления карточки Яндекс Станции**:
  - В `backend/web_server.py` исправлено обращение к словарю активных WebSocket-подключений (`device_manager.active_sockets` вместо несуществующего `.connections`, что вызывало `500 Internal Server Error` при нажатии «Прослушать 3с»).
  - В `backend/main.py` добавлено автоматическое сопоставление подключаемого `porfiriy-stationd` с существующей карточкой `yandex_station` по IP-адресу (чтобы не создавался дубль карточки при кастомном MAC вроде `denis`).
  - В `porfiriy_stationd.py` добавлена поддержка `PORFIRIY_MAC`.
- Синхронизация версий до `0.0.153`.

## 0.0.152
- **Хотфикс деплоя `porfiriy-stationd` на Dropbear SSH (`backend/quasar_manager.py`)**:
  - Заменена передача файлов в `deploy_stationd_files` с `start_sftp_client()` (на Dropbear Яндекс Станции 2 отсутствует `sftp-server`, что вызывало `0 bytes read on a total of 4 expected bytes`) на прямой SSH-пайп `cat > ...` с автоматической нормализацией `CRLF -> LF` для `.sh`/`.py` скриптов.
- Синхронизация версий до `0.0.152`.

## 0.0.151
- **Нативный режим Порфирия на Яндекс Станции 2 (локальный `openWakeWord` ONNX, LED-панель и тихие звуки Earcons)**:
  - **Библиотека звуковых сигналов (`backend/audio_utils.py`, `backend/config.py`, `backend/web_server.py`)**:
    - Добавлены настраиваемые пресеты 24 кГц PCM-звуков: 4 щелчка для громкости (`alice_click`, `wood_tick`, `crystal_tap`, `soft_pop`), 4 «тудуна» для простого умного дома (`marimba_tudun`, `warm_chord`, `short_ding`, `cyber_ping`) и 3 сигнала активации (`soft_chime`, `subtle_bloop`, `double_tap`, `none`).
    - При изменении громкости и простых командах УД (`light`, `switch`, `cover`, `fan`, `scene`, `script` — вкл/выкл) проигрывается выбранный звук вместо голосового ответа (`tool_executor.py`, `openai_service.py`, `main.py`).
    - Добавлены эндпоинты предпрослушивания `/api/earcons/preview/{category}/{preset}` и блок выбора звуков с кнопками `▶` в Web UI.
  - **Локальный демон `porfiriy-stationd` (`backend/station_dist/porfiriy_stationd.py`, `service`/`init` скрипты) и управление в `backend/quasar_manager.py`**:
    - Захват 16-канального PDM-потока `hw:0,2` (48 кГц ➔ 16 кГц) с DC-блокером, программным NLMS AEC по аппаратному feedback (`ch 8, 9`), локальным `openWakeWord` ONNX (1 поток, ~42 мс/блок), локальным дакингом `Music` и управлением LED-панелью `/dev/fb0` (`89x1 @ 32bpp`).
    - Добавлены SSH-команды `set_alice_disabled` (безопасный тумблер отключения/возврата `S99quasar` с резервной копией), `deploy_stationd_files`, `control_stationd`, `upload_station_ww_model`.
  - **Контекстный Web UI карточки Яндекс Станции (`backend/static/app.js`, `index.html`)**:
    - Тумблер «Отключить Алису (локальный openWakeWord на Станции)»: при включённой Алисе видны настройки Quasar Bridge; при выключенной — Quasar скрывается, а прямо в карточке появляются настройки `openWakeWord` (порог, усиление, DC-блокер, AEC, загрузка `.onnx`), встроенная живая мини-отладка (`score`, `peak`, `RMS dBFS`, `infer_ms`, кнопка «Прослушать 3с после AEC») и блок LED-подсветки.
- **Документация (`AGENTS.md`)**: зафиксирована подтверждённая SSH-разведкой аппаратная архитектура Яндекс Станции 2.
- Синхронизация версий до `0.0.151` (`station_dist` `v1.2.4-porfiriy.20`).

## 0.0.150
- **Исправление обрыва длинных ответов (`TimeoutError` на `ssh_proc.stdin.drain()`) в `backend/openai_service.py`**:
  - Переведена запись PCM-чанков в SSH `aplay` на неблокирующую очередь `asyncio.Queue` и фоновую задачу `_ssh_writer_loop`: цикл чтения WebSocket Gemini Live больше не тормозится скоростью реального времени воспроизведения `aplay` (48 КБ/с) и не падает по 25-секундному `TimeoutError`.
  - Увеличен таймаут `_consume_live_session` с 25с до 60с (на случай длинных многошаговых ответов с инструментами вроде `assist_search_google`).
  - Для длинных ответов HTTP-ответ `sil <[50]>` отдаётся в `quasar-bridge` без ожидания конца минутной речи (защита от HTTP-таймаута на Станции), при этом музыка возобновляется строго после фактического окончания воспроизведения `aplay`.
  - Добавлены `keepalive_interval=5` / `keepalive_count_max=2` в `asyncssh.connect` для быстрого детектирования обрыва связи с колонкой, а также мгновенная отмена предыдущей фоновой речи при новом запросе или команде «стоп/пауза».
- Синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.150`.

## 0.0.149
- **Второй этап рефакторинга (декомпозиция и оптимизация бэкенда и фронтенда)**:
  - **`backend/fast_commands.py`**: вынесены быстрые голосовые перехватчики управления воспроизведением и громкостью из `openai_service.py` (сокращён на ~120 строк).
  - **`backend/ha_api.py`**: добавлен переиспользуемый `aiohttp.ClientSession` (пул соединений вместо создания новой сессии на каждый REST-запрос) и единый helper `_ws_authenticate(ws)` вместо 3 копий WS-авторизации.
  - **`backend/quasar_manager.py`**: объединены 3 дублирующихся установщика служб (`squeezelite`, `station-airplay`, `alice-watcher`) и 2 контроллера (`control_squeezelite`, `control_station_airplay`) в единые `_install_station_service` / `_control_station_service` / `_is_process_running` (минус ~100 строк копипасты).
  - **Фронтенд (`backend/static/`)**: вынесено 443 строки инлайн-CSS из `index.html` в `style.css`, удалён дублирующийся инлайн-блок `CANONICAL_PROMPTS`/`restoreDefaultPrompt` (`index.html` сократился с 1496 до 961 строки); в `app.js` объединены дубли переключения видимости паролей и заполнения списков плееров, удалён мёртвый `setupSelectAll`.
- Синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.149`.

## 0.0.148
- **Хотфикс пропущенных импортов после рефакторинга `0.0.147`**:
  - `backend/openai_service.py`: восстановлен импорт `pcm16_to_wav` из `audio_utils` (исправляет `NameError` при сохранении ответа в `_stream_live_audio_direct`).
  - `backend/web_server.py`: восстановлен `import re` для `handle_index` (исправляет `NameError` при открытии веб-интерфейса).
- Проведена AST-проверка всех 17 модулей бэкенда на отсутствие неопределённых имён (0 ошибок).
- Синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.148`.

## 0.0.147
- **Крупный рефакторинг, зачистка мусора и исправление найденных багов (100% сохранение всего функционала)**:
  - **Зачистка репозитория**:
    - Удалён случайно закоммиченный `scratch_venv/` (2 441 файл) из git-индекса.
    - Удалён устаревший прототип `esp32_ww_test/` с захардкоженными путями и дубликатом `model.h`.
    - Убран дубликат `porfiriy.onnx` из корня репозитория и двойное копирование в `Dockerfile`.
    - Разгружен `AGENTS.md` (убрано дублирование старой истории из `CHANGELOG.md`).
  - **Выделено единое ядро бэкенда (устранено 3–5× дублирование)**:
    - `backend/config.py`: единый источник опций, эталонных промптов `CANONICAL_PROMPTS`, дефолтной модели Gemini, версии аддона и round-robin ротации API-ключей.
    - `backend/audio_utils.py`: единые PCM/WAV DSP утилиты (`scale_pcm16`, `calculate_pcm_rms`, `rms_to_dbfs`, `filter_pcm16_highpass`, `pcm16_to_wav`, `analyze_pcm16`, earcons).
    - `backend/net_utils.py`: единые утилиты нормализации MAC/IP и автоопределения базового URL аддона.
    - `backend/prompt_builder.py` и `backend/tool_executor.py`: единая сборка системного промпта и выполнение инструментов HA / Music Assistant для ESP32, PC Streamer, Яндекс Станции WS и OpenAI Gateway.
    - Единый синглтон `HomeAssistantAPI` вместо создания нового экземпляра на каждое WebSocket-подключение.
  - **Исправлены реальные баги в рантайме**:
    - `phrase_manager.py`: исправлен `AttributeError` в `regenerate()` (`_generate_all`), убран REST `generate_content` (переведено строго на Gemini Live API), кэш не помечается готовым при 0 синтезированных файлов.
    - `openai_service.py`: исправлен `AttributeError` на несуществующем `_extract_ip(request)`.
    - `main.py`: добавлен `nonlocal streamer_state, last_session_end_time` в `handle_pc_streamer`, добавлен `await` к `update_device_config`, подключён полный `ToolExecutor` в `handle_yandex_station_streamer`, убран хардкод `http://homeassistant:8099`.
    - `mqtt_discovery.py`: исправлена сигнатура `_on_disconnect` для `paho-mqtt` v2, убран хардкод модели ESP32 для всех устройств, добавлен корректный `stop()`.
    - `ha_api.py`: защита `start_state_listener` от `new_state`/`old_state = None`, корректный возврат ошибок в `call_service_ws`.
    - `dlna_player.py`: добавлен отсутствующий `import re`, SSDP ограничен ESP32-устройствами.
    - `quasar_manager.py` и `station_dist/*.sh`: убрана тройная перезапись `set_volume.sh` и сброс порта в `runtime.env`, исправлена проверка `pcm.music_duck` в `station_airplay_service.sh`, убран хардкод IP `192.168.1.50` и порта `8000`, добавлен трекинг PID фонового цикла в `alice_watcher_service.sh`.
    - `backend/static/`: исправлен `ReferenceError` (`renderDevices()` → `renderDevicesGrid()`), устранён дубль `id="chk-ww-mode"`, объединены `controlSqueezelite`/`controlAirplay`, синхронизированы `CANONICAL_PROMPTS` и версии с бэкендом, добавлены недостающие CSS-анимации и `.badge`.
    - `client/debug_client.py`: исправлен размер чанка тишины (640 байт int16) и опциональный импорт `webrtcvad`.
- Синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.147`.

## 0.0.146
- **Синхронизация шагов громкости Алисы (1..10 ➔ 10%..100%) и защита от перегрузок**:
  - **Устранение рассогласования шкалы громкости (когда Алиса ставит 5%, а сама орет на 100%)**:
    - Выявлено, что при голосовой команде «Алиса, громкость 5» демон `maind` передавал шаг `5` (из шкалы 1..10). Предыдущий скрипт `set_volume.sh` воспринимал это как `5%` мощности ALSA Master, делая музыку еле слышной, в то время как внутренний синтез Алисы (`last_vendor_volume`) оставался на максимальном уровне 10 (100%).
    - В `set_volume.sh` добавлено авто-распознавание дискретной шкалы: аргументы от 1 до 10 автоматически переводятся в 10%..100% мастер-громкости ALSA, а соответствующий шаг записывается в `/data/quasar/data/last_vendor_volume`. Громкость музыки и речи Алисы/Порфирия теперь всегда синхронизирована.
  - **Поддержка отключения дакинга (`disable_ducking`)**:
    - В `alice_watcher_service.sh` добавлена проверка наличия флага отключения дакинга. Если дакинг отключен в веб-интерфейсе, громкость музыки вообще не изменяется.
- Синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.146`.

## 0.0.145
- **Единая архитектура ALSA Master и устранение крика / перегрузки Порфирия**:
  - **Устранение орания Порфирия и просадки питания (`cold_boot`)**:
    - Выявлено, что в v0.0.143 множитель `audioop.mul(chunk, 2, 1.8)` в сочетании с прямым выводом в `dmix_spk_plug` (в обход Master регулятора) вводил ЦАП в режим клиппинга (прямоугольные импульсы на 180% мощности). Из-за пикового броска тока на усилителе происходил сброс PMIC (`cold_boot`), отчего колонка уходила в циклическую перезагрузку, а Squeezelite терял соединение с Music Assistant.
    - В `OpenAIService._stream_chunk` полностью убран искусственный множитель 1.8x. Передается чистый, неискаженный 16-bit PCM поток с регуляцией по `speaker_volume` (по умолчанию 1.0).
  - **Единая древовидная топология ALSA (Алиса — главный хозяин громкости)**:
    - В `/etc/asound.conf` и `QuasarManager.ensure_asound_music_duck` выстроена строгая сквозная иерархия:
      - `dmix_spk_plug` ➔ `soft_volume` (регулятор `Master`, управляемый Алисой, кольцом и плеером).
      - `pcm.!default` (голос Алисы и Порфирия) выводит напрямую в `soft_volume`.
      - `pcm.music_duck` (Squeezelite и AirPlay) выводит в `soft_volume` через регулятор `Music` (только для авто-дакинга -75%).
    - Теперь ВСЕ источники звука (Алиса, Порфирий, Squeezelite/Music Assistant, AirPlay) масштабируются абсолютно синхронно через общий `Master`. Невозможно обойти мастер-громкость: уровень голоса Порфирия 1:1 совпадает с громкостью Алисы.
- **Дистрибутив Станции `v1.2.4-porfiriy.19`** и синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.145`.

## 0.0.144
- **Устранение остановки музыки при дакинге (`mmap_commit error` в Squeezelite)**:
  - Выявлена истинная причина зависания воспроизведения музыки за 2–3 минуты до перезагрузки: в момент срабатывания вейкворда Алисы скрипт авто-дакинга менял громкость виртуального микшера ALSA `softvol` (`amixer set 'Music' 25%`). Из-за использования режима `mmap` по умолчанию в Squeezelite происходила инвалидация указателей буфера (`_write_frames:615 mmap_commit error`), после чего аудио-поток плеера аварийно останавливался.
  - В `squeezelite_service.sh` добавлен параметр `-a :::0`, принудительно переключающий вывод на стандартный безопасный interleaved I/O (`snd_pcm_writei`). Теперь смена уровня громкости и аппаратный дакинг в ALSA происходят абсолютно прозрачно без сбоев потока.
- **Дистрибутив Станции `v1.2.4-porfiriy.18`** и синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.144`.

## 0.0.143
- **Устранение эффекта «Алиса орет во всю громкость» и балансировка громкости**:
  - **Цифровое усиление голоса Порфирия (+5.1 dB / x1.8)**: в `OpenAIService._stream_chunk` через быстрый модуль `audioop.mul` добавлено цифровое усиление чанков Gemini Live с автоматическим лимитером. Несжатый разговорный голос Gemini Live (-20 dBFS RMS) приведен к стандартной коммерческой громкости речи (-14 dBFS RMS), что идеально согласуется с громкостью треков и нативного TTS. Пользователю больше не требуется выкручивать усилитель на 80–100%, чтобы расслышать Порфирия.
  - **Синхронизация внутреннего уровня Алисы (`last_vendor_volume`)**: в `QuasarManager._station_volume_worker` добавлена авто-синхронизация целевой шкалы громкости в `/data/quasar/data/last_vendor_volume` (уровни 1..10), предотвращающая сброс внутренней громкости Алисы в максимальный уровень 11 (100%).
  - **Устранение преждевременного отключения авто-дакинга в `alice_watcher_service.sh`**: увеличен аварийный таймаут сторожа с 8 до 25 секунд и внедрена функция гарантированной отмены `cancel_watchdog()`. Ранее при ответах Алисы дольше 8 секунд музыка внезапно подскакивала на 100% прямо во время её фразы. Теперь громкость музыки восстанавливается строго по событию завершения речи (`state=0`).
- **Единый дистрибутив Станции `v1.2.4-porfiriy.17`** и синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.143`.

## 0.0.142
- **Прямая привязка аппаратного микшера ALSA Master к ползунку плеера Squeezelite**:
  - Устранено цифровое перемножение (software digital attenuation) в Squeezelite при регулировке громкости через интерфейс Home Assistant / Music Assistant.
  - В `squeezelite_service.sh` добавлены параметры `-O default -V Master`, связывающие Slimproto-команды громкости плеера (`audg`) с аппаратным микшером усилителя колонки (`Master`).
  - Теперь при перемещении ползунка громкости в плеере Home Assistant или Music Assistant меняется истинный общий звук усилителя, сохраняя динамический диапазон треков и обеспечивая полную синхронность со всеми источниками звука на Станции.
  - В `QuasarManager.ensure_server_host_synced` обеспечено автоматическое прописывание `SQUEEZELITE_VOLUME_CONTROL="Master"` и `SQUEEZELITE_MIXER_DEVICE="default"` в `squeezelite.env`.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.16`** и синхронизация версий в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) до `0.0.142`.

## 0.0.141
- **Устранение сбоя слушателя состояния Home Assistant (`AttributeError: 'DeviceManager' object has no attribute 'get_devices'`)**:
  - В `DeviceManager` добавлен метод-псевдоним `get_devices()`, ссылающийся на `get_all_devices()`.
  - В `WebServer._on_ha_state_changed` и `StationDuckingManager.find_station_by_ip` вызовы переключены на `get_all_devices()`.
  - Фоновый слушатель событий плееров Music Assistant больше не падает с ошибкой при смене состояния треков.
- **Повышение надежности SSH-воркера громкости Станции**:
  - В `QuasarManager._station_volume_worker` добавлен повтор (retry) при кратковременном сетевом сбое или всплеске задержки Wi-Fi (Errno 113 / timeout).
- **Синхронизация версий**:
  - Версия в `config.yaml`, `CHANGELOG.md` и `index.html` (кэш-бастеры) поднята до `0.0.141`.

## 0.0.140
- **Аппаратный усилитель ALSA Master как единый хозяин громкости и точное разделение команд**:
  - **Команды громкости ➔ Нативная Алиса (ALSA Master)**: команды «громче», «тише», «потише», «погромче», «громкость 5», «звук 3» и физическое сенсорное кольцо на колонке теперь маршрутизируются в нативную Алису (`route: "yandex"` в `config.json`). Алиса нативно регулирует аппаратный микшер усилителя SY6045S (`Master`). Поскольку усилитель является общим для всех источников, уровень звука AirPlay (iPhone), Squeezelite (Music Assistant), голоса Алисы и голоса Порфирия масштабируется абсолютно синхронно и предсказуемо.
  - **Команды воспроизведения ➔ Порфирий (`route: "llm"`)**: слова «пауза», «стоп», «хватит», «продолжи», «плей», «следующий», «переключи», «дальше», «назад» исключены из `yandex_system_controls`. Нативный плеер Алисы больше не отвечает «Сейчас ничего не играет», а Порфирий в `OpenAIService._handle_direct_playback_command` мгновенно управляет как плеером Music Assistant в Home Assistant, так и сессией AirPlay на Станции (`stop_station_airplay_if_playing`).
- **Восстановление аппаратного дакинга (-75%) для Squeezelite**:
  - Обнаружен и устранен критический баг в `squeezelite_service.sh` и `squeezelite.env`: устройство `music_duck` не определялось через `aplay -L` (так как ALSA требует наличия `hint.description`), из-за чего Squeezelite запускался с `-o default` в обход микшера `Music` и не приглушался во время речи.
  - В `squeezelite_service.sh` проверка заменена на прямой поиск в `/etc/asound.conf`, в `asound.conf` добавлен блок `hint`, а в `QuasarManager.ensure_server_host_synced` обеспечено автоматическое назначение `SQUEEZELITE_OUTPUT="music_duck"`.
- **Исправление синтаксической ошибки в `/system/vendor/quasar/set_volume.sh`**:
  - Заменена генерация через `printf` со знаком `%` на чистую запись через `cat << 'EOF'`, предотвращающая сбой ALSA (`unterminated quoted string`) при вызове скрипта громкости.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.15`** и синхронизация версий в `config.yaml`, `CHANGELOG.md`, `index.html` (кэш-бастеры) до `0.0.140`.

## 0.0.139
- **Взаимное исключение воспроизведения AirPlay и Squeezelite (Music Assistant)**:
  - **AirPlay ➔ Пауза Squeezelite**: при запуске потока с iPhone (`playing=true` / `RTSP RECORD` в логе `station-airplay`) наблюдатель `alice_watcher_service.sh` мгновенно отправляет событие в аддон (`POST /api/station/airplay_state`), а `StationDuckingManager` через Home Assistant API ставит привязанный плеер Squeezelite (`mass_player`) на паузу (`media_player.media_pause`).
  - **Squeezelite ➔ Остановка AirPlay**:
    - При старте музыки через Порфирия (голосовые команды «плей», «включи музыку», вызов `play_music_assistant`) или внешний запуск в Home Assistant / Music Assistant (через WebSocket подписку на `state_changed`) вызывается `stop_station_airplay_if_playing`.
    - Локальный сторож в `alice_watcher_service.sh` также отслеживает одновременную активность дескриптора `pcmC0D0p` и процесса `station-pcm`, мгновенно перезапуская службу AirPlay.
  - В `station_airplay_service.sh` реализован быстрый перезапуск (`usleep 100000` / `200000`), сокративший время перезапуска с 3.6 сек до 0.3 сек.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.14`** и синхронизация версий в `config.yaml`, `CHANGELOG.md`, `index.html` (кэш-бастеры) до `0.0.139`.

## 0.0.138
- **Устранение сбоя прямого ALSA вывода голоса `BrokenPipeError: Channel not open for sending`**:
  - **Исправление синтаксиса `/etc/asound.conf` на Станции**: при генерации блока `pcm.music_duck` экранированные кавычки `\"` попадали в файл буквально, из-за чего ALSA парсер отвергал весь конфигурационный файл (`Unexpected char ... audio open error: Invalid argument`), приводя к мгновенному аварийному завершению `aplay`.
  - В `QuasarManager.ensure_asound_music_duck` внедрена автоматическая очистка битых кавычек `sed -i 's/\\"/\"/g' /etc/asound.conf` и запись чистого блока через heredoc `cat << 'EOF'`.
  - **Защита потока в `OpenAIService._stream_chunk`**: ошибка записи в пайп SSH (`BrokenPipeError`) перехватывается без падения сессии Gemini Live, предотвращая срыв генерации и ложный откат на Алису.
  - В тестовых вызовах `aplay /dev/zero` добавлен корректный формат `-f S16_LE -c 2 -r 48000`.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.13`** и синхронизация версий в `config.yaml`, `CHANGELOG.md`, `index.html` (кэш-бастеры) до `0.0.138`.

## 0.0.137
- **Устранение ошибки обновления Quasar и обновление карточки в реальном времени**:
  - В `DeviceManager` добавлен публичный метод `save_devices()`, предотвращающий `AttributeError: 'DeviceManager' object has no attribute 'save_devices'` при завершении обновления Станции.
  - В `WebServer` методы `handle_update_quasar` и `handle_get_quasar_version` теперь используют прямой `_save()` и мгновенно отправляют SSE-нотификацию (`_notify("registered", dev)`), обновляя карточки устройств во всех открытых браузерах без перезагрузки страницы.
  - В `app.js` добавлен живой таймер и статус на кнопке обновления (`⏳ Подключение по SSH (Xс)...` ➔ `⏳ Установка пакета...` ➔ `⏳ Перезапуск служб...`), а по завершении карточка мгновенно обновляет бейдж на зеленый `✓ Quasar vX.X.X` и сбрасывает статус необходимости обновления.
- **Синхронизация версий**:
  - Версия в `config.yaml` и кэш-бастеры в `index.html` подняты до `0.0.137`.

## 0.0.136
- **Исправление синтаксиса шаблона карточки Яндекс Станции в `app.js`**:
  - Устранена ошибка синтаксиса вложенного шаблонного литерала (`Unexpected token ':'`), из-за которой браузер не мог загрузить `app.js` и веб-интерфейс отображался пустым.
  - Синтаксис валидирован встроенным движком JavaScriptCore.
- **Синхронизация версий**:
  - Версия в `config.yaml` и кэш-бастеры в `index.html` подняты до `0.0.136`.

## 0.0.135
- **Умная кнопка обновления Яндекс Станции со сравнением версий и динамическим статусом**:
  - **Сравнение версий в реальном времени**: карточка Станции автоматически сопоставляет версию, установленную на колонке, с актуальным бандлом в аддоне (`1.2.4-porfiriy.12`).
  - **Заметная кнопка обновления (`quasar-update-btn-needed`)**: если версия отличается или пакет устарел, кнопка подсвечивается ярким янтарно-оранжевым градиентом с пульсацией `⚡ Обновить (v1.2.4-porfiriy.12)`. Если пакет актуален — отображается спокойная кнопка `✓ Quasar vX.X.X`.
  - **Динамическое обновление блока карточки без перезагрузки**: после завершения обновления по SSH карточка мгновенно перерисовывается, сменяя бейджи на зеленые (`✓ актуальная`) и возвращая кнопку в спокойное состояние с тостом подтверждения.
  - **Отображение версии в метаданных колонки**: в блоке метаданных Станции добавлен индикатор `Пакет Станции: vX.X.X ➔ vTarget`.
- **Синхронизация версий**:
  - Версия в `config.yaml` и кэш-бастеры в `index.html` подняты до `0.0.135`.

## 0.0.134
- **Универсальный аппаратный авто-дакинг музыки через виртуальный ALSA микшер `pcm.music_duck` (AirPlay + Music Assistant)**:
  - **Виртуальное ALSA устройство `pcm.music_duck` (softvol)**: в `/etc/asound.conf` Станции создается отдельный независимый микшер `Music`. Потоки музыки (прямой AirPlay с iPhone через `station-airplay` и Music Assistant через `squeezelite`) выводятся в `music_duck`, в то время как голос Алисы (TTS), системные звуки и прямой поток Порфирия выводятся напрямую в `dmix_spk_plug` и на усилитель `Master`.
  - **Мгновенный локальный дакинг без задержек сети (0 мс)**: служба `alice_watcher_service.sh` на Станции при обнаружении вейкворда «Алиса» мгновенно опускает громкость музыки `amixer set 'Music' 25%` и запускает 8-секундный сторожевой таймер. При переходе в `idle` громкость `Music` сразу возвращается на 100%.
  - **Работает везде**: музыка теперь надежно и плавно приглушается как при стриминге с iPhone по AirPlay, так и при воспроизведении через Music Assistant/Squeezelite, а голос Алисы и Порфирия всегда звучит четко и громко без двойного ослабления.
  - **Единый дистрибутив Станции `v1.2.4-porfiriy.12`**.
- **Синхронизация версий**:
  - Версия в `config.yaml` и кэш-бастеры в `index.html` подняты до `0.0.134`.

## 0.0.133
- **Расширение распознавания команд громкости («голос 2», «громкость голоса», «тихо»)**:
  - В `OpenAIService._handle_direct_volume_command` добавлен прямой разбор фраз: «громкость голоса 3», «голос 2», «голос потише», «голос погромче», «тихо», «говори потише», «голос на ноль» для мгновенного снижения громкости как музыки, так и аппаратного голоса колонки.
- **Синхронизация версий**:
  - Версия в `config.yaml` и кэш-бастеры в `index.html` обновлены до `0.0.133`.

## 0.0.132
- **Синхронное изменение громкости музыки и голоса (Hardware Voice Volume Sync)**:
  - **Синхронизация аппаратного усилителя Станции (ALSA Master)**: при изменении громкости музыки как голосом («Алиса, громкость 4», «потише», «погромче»), так и ползунком в карточке Станции в Web UI, бэкенд одновременно выставляет громкость усилителя Станции (`/system/vendor/quasar/set_volume.sh <target>` и `amixer set 'Master' <target>%`) ровно в тот же процент.
  - **Асинхронный фоновый воркер с дебаунсингом (`QuasarManager.set_station_hw_volume`)**: команды отправляются на Станцию в фоновой неблокирующей задаче без задержек в ответе Алисы (`sil <[50]>`) и защищены от спама параллельных SSH-соединений при быстром перемещении ползунка.
  - **Гармония с серверным авто-дакингом**: во время диалога сервер приглушает только цифровой поток в Music Assistant (-60%), в то время как аппаратный усилитель Станции остается на установленном уровне, гарантируя четкую и комфортную слышимость голоса Алисы и Порфирия.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.132`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.132`.
  - Подпись ползунка в карточке Станции в веб-панели переименована в «🔊 Громкость:».
- **Автоматическая синхронизация и перепривязка IP сервера в env-файлах Станции (Auto Server Host Sync)**:
  - **Авто-привязка IP сервера в Quasar Bridge (`runtime.env` & `config.json`)**: При обновлении единого пакета Станции (`update_station`) аддон автоматически определяет актуальный локальный IP сервера Home Assistant / Porfiriy и обновляет переменные `LLM_BASE_URL` и `llm_base_url` в `/data/opt/quasar-bridge/runtime.env`, а также секцию `llm.base_url` в `config.json`. При смене подсети роутера Станция сразу переключается на новый адрес сервера без ручной правки файлов.
  - **Авто-привязка IP в Squeezelite (`squeezelite.env`)**: Параметр `SQUEEZELITE_SERVER` автоматически обновляется на актуальный IP сервера. В `squeezelite_service.sh` добавлено динамическое чтение дефолтного хоста из `/data/opt/porfiriy_host` вместо зашитого статического адреса.
  - **Синхронизация `/data/opt/porfiriy_host`**: Актуальный IP адрес гарантированно обновляется для корректной работы `alice-watcher` и обратной связи.
  - **Быстрое редактирование IP Станции в веб-интерфейсе**: В карточке Яндекс Станции рядом с IP добавлена кнопка `✏️` для мгновенной смены IP-адреса устройства без его пересоздания.
  - **Индикатор привязанного сервера в окне маршрутизации**: В модальное окно «🎛️ Маршрутизация Quasar Bridge» добавлен индикатор привязанного IP-адреса сервера Porfiriy (`bound_server_ip`).
- **Единый дистрибутив Станции `v1.2.4-porfiriy.11`**:
  - Внедрена авто-синхронизация хоста в `QuasarManager.ensure_server_host_synced`.
  - Обновлен скрипт `squeezelite_service.sh` с динамическим определением сервера.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.131`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.131`.

## 0.0.130
- **Новая архитектура серверного Auto-Ducking (-60%) и тихого управления громкостью через Home Assistant**:
  - **Серверный контроллер [`StationDuckingManager`](backend/station_ducking.py)**: при получении события пробуждения Алисы (`POST /api/station/alice_state` с `listening`) снижает громкость привязанного плеера из карточки колонки через `media_player.volume_set` на **60%** (остается 40% от исходной) и запускает **8-секундный таймер** на сервере. Если слова с колонки не дошли до Порфирия — громкость возвращается по `idle` или через 8 секунд.
  - **Пауза на время ответа и точный возврат громкости**: когда слова доходят до Порфирия, 8-секундный таймер отменяется; перед ответом в `ssh_stream` громкость плеера возвращается к исходной до дакинга, музыка ставится на паузу (`media_pause`), ответ звучит на нормальной громкости, а после ответа музыка возобновляется (`media_play`) с исходной громкостью.
  - **Тихое голосовое управление громкостью**: в [`OpenAIService._handle_direct_volume_command`](backend/openai_service.py) добавлен мгновенный разбор команд («громкость 4», «громкость 40%», «потише», «погромче», «выключи звук») с изменением громкости плеера через HA и тихим ответом `sil <[50]>`. В [`QuasarManager._route_volume_to_llm`](backend/quasar_manager.py) слова громкости автоматически убираются из `yandex_system_controls` при обновлении по SSH.
  - **Регулировка громкости плеера прямо из карточки колонки**: ползунок «🔊 Громкость плеера» (0–100%) в карточке Яндекс Станции теперь управляет привязанным плеером Music Assistant через `media_player.volume_set` и синхронизируется с его текущим уровнем в HA.
  - **Легкий наблюдатель [`alice_watcher_service.sh`](backend/station_dist/alice_watcher_service.sh)**: на Станции работает только отправка событий `listening`/`idle` (без `amixer` и без вмешательства в ALSA).
- **Единый дистрибутив Станции `v1.2.4-porfiriy.10`**, версии в `config.yaml` и `index.html` обновлены до `0.0.130`.

## 0.0.129
- **Полное удаление блока Auto-Ducking / `set_volume.sh` / `volume_sync` / `-V Master` (возврат к чистой базе для новой реализации с нуля)**:
  - Удалены скрипты `ducking_service.sh`, `ducking_init.sh`, `set_volume.sh` из `backend/station_dist/`, а также эндпоинты `/api/quasar/ducking`, `/api/station/volume_sync` и интерфейс `Auto-Ducking` из веб-панели.
  - В [`squeezelite_service.sh`](backend/station_dist/squeezelite_service.sh) возвращен вывод `default` без аппаратного микшера `-V Master`.
  - В [`QuasarManager.update_station`](backend/quasar_manager.py) добавлена автоматическая очистка старого блока на Станции (`_cleanup_legacy_volume_ducking`: остановка и удаление `/data/opt/station-ducking`, `/etc/init.d/S96ducking`, `/data/opt/porfiriy_host`, возврат `dmix_spk_plug` в `/etc/asound.conf` и чистого `set_volume.sh` без дакинга и `volume_sync`).
- **Единый дистрибутив Станции `v1.2.4-porfiriy.9`**, версии в `config.yaml` и `index.html` подняты до `0.0.129`.

## 0.0.128
- **Устранение таймаута Gemini Live (`TimeoutError` 25s) и повторного запуска альбомов**:
  - **Неблокирующая отправка `play_music_assistant`**: В [`HomeAssistantAPI.play_music_assistant`](backend/ha_api.py) ожидание ответа `music_assistant.play_media` ограничено `1.5s` (`asyncio.shield`), после чего буферизация Apple Music / провайдера продолжается в фоне, а Gemini Live сразу получает подтверждение и не зависает в ожидании ~10 секунд на открытом WebSocket.
  - **Защита от дублирования при фолбэке**: В [`OpenAIService._stream_live_audio_direct`](backend/openai_service.py) добавлен флаг `tool_executed` — если инструмент уже выполнен, фолбэк больше не вызывает `_generate_text_response` повторно.
  - **Быстрые фразы для продолжения**: В `_handle_direct_playback_command` добавлены «нажми на play», «нажми play», «нажми плей», «плей», «возобнови музыку».
- **Синхронизация версий**: `config.yaml` и `index.html` обновлены до `0.0.128`.

## 0.0.127
- **Исправление обрыва ответа после вызова `search_music_assistant` и поиск `name` + `artist`**:
  - **Внешний цикл чтения `session.receive()` в `OpenAIService._consume_live_session`**: Исправлен критический баг в `openai_service.py`, из-за которого `async for response in session.receive():` завершался сразу после первого `tool_call` (`search_music_assistant`), не дожидаясь следующего шага от Gemini (`play_music_assistant` и голосового ответа). Теперь используется общий цикл `while not turn_done:` с таймаутом `25s` и подробным логированием результатов инструментов.
  - **Таймаут HA WebSocket и умный фолбэк поиска (`artist` + название)**: В `HomeAssistantAPI._ws_send_and_receive` добавлен таймаут `8s` (защита от зависаний WS), а в `search_music_assistant` добавлен параметр `artist` для раздельного поиска названия и исполнителя (например, `name='Сила ума', artist='Кирпичи'`), автоматическая сортировка совпадений по артисту и фолбэк-поиск без первого слова, если модель склеила артиста и название в одном запросе.
- **Синхронизация версий**: `config.yaml` и `index.html` обновлены до `0.0.127`.

## 0.0.126
- **Умный поиск и воспроизведение музыки в Music Assistant**:
  - **Убрана слепая подстановка сырого текста в JSON**: В `OpenAIService` удален перехват `_is_music_request`, который отрезал только префикс («включи») и отправлял ненормализованную строку («артиста боба марли») с жестким `media_type="track"` в `play_media`. Теперь все запросы на поиск музыки проходят через Gemini Live с инструментами `search_music_assistant` и `play_music_assistant` (а мгновенные команды «пауза/стоп/дальше/назад/включи музыку» по-прежнему исполняются без задержек).
  - **Единый поиск и запуск в `HomeAssistantAPI`**: Добавлены общие методы [`search_music_assistant`](backend/ha_api.py) и [`play_music_assistant`](backend/ha_api.py) для `OpenAIService` и `main.py`. Поиск теперь возвращает не только название и URI, но и `artists` и `album`, а при пустом ответе с фильтром `media_type` автоматически повторяет поиск по всем категориям. Запуск поддерживает `radio_mode` и `enqueue="replace"`.
  - **Улучшенные описания инструментов и промпты**: В `gemini_client.py`, `openai_service.py`, `main.py` и дефолтных промптах UI добавлены правила нормализации запросов (именительный падеж, латиница для зарубежных артистов, удаление слов-паразитов вроде «артиста/песню/трек»), выбора точного `media_type` и фильтрации каверов/караоке.
  - **Защита от возобновления старого трека**: В `_stream_live_audio_direct` музыка, поставленная на паузу на время ответа Порфирия, не возобновляется поверх нового трека, если за время хода вызывался инструмент управления музыкой.
- **Синхронизация версий**: `config.yaml` и `index.html` обновлены до `0.0.126`.

## 0.0.125
- **Упрощение синхронизации громкости (использование плеера из карточки колонки без лишних эвристик)**:
  - В [`QuasarManager._resolve_porfiriy_host`](backend/quasar_manager.py) оставлен компактный и надежный поиск реального LAN IP (`$SSH_CLIENT`, не-Docker `sockname`, `SQUEEZELITE_SERVER`) без записи Docker-адреса `172.30.x.x` в `/data/opt/porfiriy_host`.
  - В [`WebServer.handle_station_volume_sync`](backend/web_server.py) убрано сканирование и подбор плееров по `player_name` — громкость синхронизируется напрямую с тем `media_player`, который выбран в карточке Станции (`mass_player` / `airplay_player`), по точному IP колонки.
  - Скрипты `set_volume.sh` и `ducking_service.sh` упрощены с сохранением защиты от Docker NAT IP и гонки при выходе из дакинга.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.8`**, версии в `config.yaml` и `index.html` подняты до `0.0.125`.

## 0.0.124
- **Исправление обратной синхронизации громкости в Music Assistant (устранение отката громкости после голосовой команды Алисе)**:
  - **Реальный LAN IP вместо Docker NAT IP (`172.30.33.x`)**: Исправлена ошибка в `QuasarManager.ensure_set_volume_wrapped`, из-за которой `conn.get_extra_info('sockname')` внутри Docker-контейнера аддона записывал в `/data/opt/porfiriy_host` внутренний NAT-адрес `172.30.x.x`, недоступный со Станции. Внедрено надежное определение реального LAN-адреса (из конфигурации Quasar Bridge, `$SSH_CLIENT`, Supervisor `/network/info` и `SQUEEZELITE_SERVER`) и сохранение порта `openai_api_port` в `/data/opt/porfiriy_port`.
  - **Устранение гонки (race condition) между `ducking_service.sh` и `set_volume.sh`**: При изменении громкости во время активного дакинга выставляется флаг `/tmp/station_ducking_vol_changed`, а синхронизация с HA/MASS выполняется однократно при выходе Алисы из диалога (`state=0`). В обычных запросах без изменения громкости `ducking_service` больше не отправляет лишний `volume_sync`, который мог перебивать новое значение.
  - **Улучшенное сопоставление плеера в `/api/station/volume_sync`**: Заменено неточное совпадение подстроки IP на точное сравнение IP-адреса, добавлена фильтрация IPv4-mapped IPv6 (`::ffff:`) и дополнительный поиск активного плеера Music Assistant / Squeezelite по `player_name`.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.7`**:
  - Обновлены `set_volume.sh` (добавлен маркер `porfiriy_set_volume_v2` для гарантированного обновления при нажатии «Обновить Quasar») и `ducking_service.sh`.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.124`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.124`.

## 0.0.123
- **Быстрый сторож ожидания речи дакинга (8 секунд) и расширенное голосовое управление плеером**:
  - **Уменьшение таймаута авто-дакинга до 8 секунд**: В службе `ducking_service.sh` таймаут сторожа `MAX_DUCK_DURATION` сокращен с 45 до 8 секунд. При случайном ложном срабатывании вейкворда «Алиса» или зависании диалога громкость музыки автоматически восстанавливается ровно через 8 секунд без длительного приглушения.
  - **Автоматическая синхронизация громкости по таймауту**: При срабатывании защитного таймаута исходный уровень громкости мгновенно транслируется в Home Assistant / Music Assistant.
  - **Расширенный словарь управления воспроизведением**: В `_handle_direct_playback_command` добавлены дополнительные короткие формы команд («следующий», «следующая», «дальше», «пропусти», «скип», «паузу», «замри», «играй», «включи музыку»), благодаря чему переключение треков и пауза срабатывают мгновенно и надежно.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.6`**:
  - Обновлен сторож службы `ducking_service.sh` с таймаутом 8с и авто-синхронизацией.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.123`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.123`.

## 0.0.122
- **Двусторонняя синхронизация громкости Squeezelite/AirPlay с Music Assistant (MASS)**:
  - **Единая общая громкость колонки**: В Squeezelite зафиксирован аппаратный микшер `-V Master` при выводе в `soft_volume`. Поток воспроизведения идет без двойного затухания, а шкала 0–100% в Music Assistant строго соответствует физической громкости Станции.
  - **Обратная связь от Алисы и кольца Станции**: В скрипт `/system/vendor/quasar/set_volume.sh` внедрена асинхронная отправка события громкости в Home Assistant через API аддона (`POST /api/station/volume_sync`). Любая команда изменения громкости голосом («Алиса, громкость 4») или кольцом мгновенно обновляет ползунок плеера в веб-интерфейсе Music Assistant через `media_player.volume_set`.
  - **Согласование с авто-дакингом**: При изменении громкости во время активного дакинга новое значение сохраняется и применяется при выходе Алисы из диалога, после чего сразу синхронизируется в Music Assistant.
- **Единый дистрибутив Станции `v1.2.4-porfiriy.5`**:
  - Обновлены скрипты `set_volume.sh` и `ducking_service.sh` в пакете дистрибутива.
  - В `QuasarManager` добавлено автоматическое определение хоста Porfiriy и сохранение в `/data/opt/porfiriy_host` для надежной обратной связи.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.122`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.122`.

## 0.0.121
- **Аппаратный авто-дакинг музыки при вызове Алисы (Station Auto-Ducking)**:
  - **Мгновенное приглушение без задержек сети**: Разработана легковесная служба `/data/opt/station-ducking/service` с автозапуском в `/etc/init.d/S96ducking`. Служба локально на колонке отслеживает события IPC Алисы (`alice_ipc_state` на 127.0.0.1:9875 через небуферизованный лог `station-airplay`).
  - **Логика дакинга**: При обнаружении вейкворда «Алиса» (`state=1`) текущий уровень громкости сохраняется, а ALSA `Master` мгновенно понижается до 15% (дакинг). При завершении реплики Алисы (`state=0`) исходный уровень громкости мгновенно восстанавливается. Музыка не прерывается, Алиса отлично слышит микрофон, а пользователь отчетливо слышит ответ.
  - **Защитный сторож (Safety Watchdog)**: Если диалог с Алисой завис или завершение не получено в течение 45 секунд, громкость восстанавливается автоматически.
- **Синхронизация голосового управления громкостью с Squeezelite (Music Assistant)**:
  - **Маршрутизация через `soft_volume`**: Устранена проблема, когда Squeezelite игнорировал голосовые команды изменения громкости ("Алиса, сделай громче", "громкость 3"). Ранее `pcm.!default` вел напрямую в `dmix_spk_plug`, минуя ALSA плагин громкости. В `/etc/asound.conf` добавлено сопоставление контроллера `ctl.soft_volume` и маршрутизация через `soft_volume`.
  - **Привязка Squeezelite к Master**: В вызов Squeezelite добавлен флаг аппаратного микшера `-V Master` и устройство вывода `soft_volume`. Любое изменение громкости через Алису или слайдер в Music Assistant мгновенно синхронизирует фактическое звучание колонки.
  - **Координация в `set_volume.sh`**: Создана обертка `/system/vendor/quasar/set_volume.sh`. Если пользователь голосом просит изменить громкость во время активного дакинга ("Алиса, сделай громкость 4"), целевая громкость запоминается и применяется при выходе Алисы из диалога.
- **Единый пакет обновления Яндекс Станции (Unified Distribution `v1.2.4-porfiriy.4`)**:
  - Все компоненты колонки (Quasar Bridge, Squeezelite, Station AirPlay, Station Ducking, конфигурация ALSA и обертка set_volume) объединены в единый дистрибутив с собственной версионностью.
  - Метод `QuasarManager.update_station` выполняет атомарное развертывание и валидацию всех четырех компонентов в один клик.
- **Интеграция в Web API и интерфейс**:
  - Добавлен эндпоинт `POST /api/quasar/ducking` (`start`, `stop`, `restart`, `status`).
  - В карточку Яндекс Станции и в окно «🎛️ Маршрутизация Quasar» добавлен индикатор `🦆 Auto-Ducking` со статусом активности и кнопкой перезапуска.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.121`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.121`.
- **Восстановление и гарантированный автозапуск Station AirPlay (Music Assistant)**:
  - **Автозагрузка в `/etc/init.d/S98station-airplay`**: Устранена проблема видимости колонки по AirPlay: ранее служба `station-airplay` была остановлена и не имела собственного скрипта автозапуска в системе. Создан хук автозагрузки, запускающийся в фоновом режиме без блокировки `rcS`.
  - **Надежный скрипт службы с ожиданием сети**: В `/data/opt/station-airplay/service` добавлена процедура ожидания сетевого маршрута `wait_network` (до 20 сек), строгая валидация числового PID и авто-очистка устаревших PID-файлов.
  - **Бесконфликтная работа с Squeezelite**: В состоянии ожидания AirPlay освобождает ALSA-устройство (`closed`), позволяя свободно делить вывод звука с Squeezelite и прямым голосовым стримингом Порфирия.
- **Интеграция AirPlay в QuasarManager и Web API**:
  - В `QuasarManager` добавлены методы `ensure_station_airplay_installed` и `control_station_airplay(action)` (`start`, `stop`, `restart`, `status`).
  - В `update_station` добавлено автоматическое развертывание и перезапуск службы AirPlay с контролем активности процесса.
  - В `web_server.py` добавлен эндпоинт `POST /api/quasar/airplay`.
- **Веб-интерфейс Яндекс Станции**:
  - В карточке ноды добавлен блок `📻 Station AirPlay` со статусом (В сети / Остановлен) и кнопкой `🔄 Рестарт`.
  - В окно «🎛️ Маршрутизация Quasar» добавлен информационный баннер AirPlay с кнопкой перезапуска.
  - Дистрибутив обновлен до `v1.2.4-porfiriy.3`.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.120`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.120`.


## 0.0.119
- **Надежный автозапуск и восстановление Squeezelite (Music Assistant) после ребута и обновлений**:
  - **Устранение бага ложного запуска**: В `/data/opt/squeezelite/service` исправлена критическая ошибка функции `running()`. При пустом или зависшем `squeezelite.pid` команда `kill -0 ""` в `ash` посылала сигнал собственной группе процессов и всегда возвращала 0 (успех), из-за чего скрипт считал службу работающей («Squeezelite already running ()») и никогда не запускал бинарник при загрузке системы.
  - **Проверка реального процесса и авто-очистка PID**: Внедрена проверка `/proc/$pid/cmdline` на совпадение с процессом `squeezelite`. Любые битые, нечисловые или устаревшие PID-файлы теперь автоматически удаляются.
  - **Ожидание сети и повторная попытка**: Добавлена функция `wait_network` (до 20 сек ожидания маршрута по умолчанию и сетевого адреса), а также автоматическая повторная попытка запуска через 2 секунды при занятости ALSA звуковой карты во время старта колонки.
  - **Неблокирующий автозапуск в `/etc/init.d/S97squeezelite`**: Вызов `start` переведен в фоновый режим, благодаря чему `rcS` не блокирует старт Dropbear SSH и системных служб Яндекс Станции.
- **Интеграция управления Squeezelite в Quasar Bridge Manager и Web API**:
  - В `QuasarManager.update_station` добавлено автоматическое развертывание надежного скрипта службы, установка init-хука в `/etc/init.d/S97squeezelite` (с временным перемонтированием `/` в rw) и перезапуск плеера.
  - Добавлен метод `QuasarManager.control_squeezelite(action)` и эндпоинт `POST /api/quasar/squeezelite` (`start`, `stop`, `restart`, `status`).
- **Улучшение веб-интерфейса Яндекс Станции**:
  - В карточку ноды добавлен блок статуса `🎵 Squeezelite (MA)` со статусом (В сети / Остановлен) и кнопкой быстрой перезагрузки службы (`🔄 Рестарт`).
  - В модальном окне «🎛️ Маршрутизация Quasar» добавлен баннер Squeezelite с динамической индикацией активности и кнопкой перезапуска.
  - Версия встроенного дистрибутива повышена до `v1.2.4-porfiriy.2`.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.119`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.119`.


## 0.0.118
- **Исправление импорта Tuple в OpenAIService**:
  - Устранена ошибка запуска контейнера `NameError: name 'Tuple' is not defined` в `backend/openai_service.py` при определении метода `_build_dialogue_turns`.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.118`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.118`.


## 0.0.117
- **Непрерывный режим диалога (Multi-turn Context & Dialogue Continuity)**:
  - В `OpenAIService` реализована трансляция всей цепочки сообщений `messages` из формата OpenAI в список ходов Gemini Live (`types.Content` role `user`/`model`).
  - Внедрен кэш истории диалога `dialogue_history` со скользящим окном памяти и настраиваемым таймаутом удержания контекста `dialogue_timeout_s` (по умолчанию 60 секунд). Даже при потере истории клиентом Gemini помнит нить разговора между последовательными фразами без повторения вейкворда.
  - В `_stream_live_audio_direct` реализован параллельный сбор аудио-транскрипции (`output_transcription.text`), автоматически сохраняющий синтезированные голосовые ответы Порфирия в контекст следующих реплик.
- **Поддержка прямого WebSocket аудио-стриминга для Яндекс Станции (Live Mic Stream)**:
  - В основной WebSocket сервер на порту `8765` добавлен специализированный обработчик `handle_yandex_station_streamer` для устройств типа `yandex_station`.
  - Прием сырого 16kHz PCM звука напрямую с микрофонов Станции в Gemini Live WebSocket (`bidiGenerateContent`), полностью минуя текстовое распознавание Яндекса.
  - Модель слышит живой голос, улавливает тон, паузы и отвечает мгновенно нативным 24kHz аудио.
- **Дистрибутив «Родной Квазар» (Quasar Bridge Porfiriy Edition)**:
  - Создана инфраструктура дистрибутива `backend/station_dist/` с версионированием префикса `v1.2.4-porfiriy.1`.
  - В `QuasarManager` и `web_server.py` добавлены методы `get_version_info` (`GET /api/quasar/version`) и `update_station` (`POST /api/quasar/update`) для удаленного One-Click обновления компонентов по SSH с сохранением пользовательских правил маршрутизации.
- **Обновление веб-интерфейса и карточки Яндекс Станции**:
  - В карточку ноды добавлен переключатель канала связи `📡 Канал связи`: `WebSocket (Живое аудио 16kHz)` / `HTTP REST (Текст ASR)`.
  - Добавлен селектор времени удержания контекста диалога `⏱️ Диалог` (60 сек / 30 сек / Выкл).
  - Отображение бейджа версии `v1.2.4-porfiriy.1` и кнопка `⚡ Обновить Quasar` прямо в карточке устройства и в окне маршрутизации.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.117`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.117`.

## 0.0.116
- **Синхронизация синонимов и сущностей умного дома из Home Assistant в Quasar Bridge**:
  - Реализован метод `HomeAssistantAPI.extract_smart_home_keywords()`: автоматически опрашивает реестры комнат (`area_registry`), устройств (`entity_registry`, `states`) и пользовательские алиасы (`aliases`, `aliases_v2`) для света, выключателей, климата, штор, пылесосов, телевизоров и датчиков.
  - Формирует расширенный оптимизированный словарь ключевых слов с корнями слов для покрытия всех падежей русского языка.
- **Веб-интерфейс управления маршрутизацией Quasar Bridge**:
  - В карточку Яндекс Станции добавлена кнопка «🎛️ Маршрутизация Quasar».
  - Модальное окно позволяет редактировать список ключевых слов умного дома, таймеров, системных команд и исключений музыки.
  - Кнопка «🔄 Собрать из Home Assistant» в один клик дополняет правила актуальными сущностями из HA.
  - Встроен инструмент «🧪 Экспресс-проверка фразы» для мгновенного тестирования маршрутизации фразы прямо на Станции (`quasar-bridge -route`).
  - Кнопка «💾 Применить в колонку» выполняет валидацию конфига (`-check-config`), сохраняет `/data/opt/quasar-bridge/config.json` и перезапускает службу Quasar Bridge.
- **Исправление прямого аудио-стриминга Live API и Function Calling**:
  - В команду `aplay` добавлен флаг `-t raw`, устраняющий ошибку `exit status 1: read error` при паузах и передаче PCM чанков.
  - В `_stream_live_audio_direct` и `_generate_text_response` исправлен цикл обработки `tool_call`: соединение больше не прерывается преждевременно по `turn_complete`, а ожидает отправки `send_tool_response` и завершения голосового ответа модели.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.116`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.116`.

## 0.0.115
- **Прямой нативный вывод голоса Порфирия в динамик Станции (SSH Direct ALSA Stream)**:
  - Полностью устранены задержки и блокировки AirPlay. При получении аудиопотока от Gemini Live аддон мгновенно передаёт PCM-чанки по SSH (`asyncssh`) напрямую в `/usr/bin/aplay -D default -r 24000 -f S16_LE -c 1` на Яндекс Станции.
  - Порфирий начинает говорить нативным голосом с первой секунды.
  - В Quasar Bridge возвращается маркер тишины `sil <[50]>`, предотвращая ненужные реплики Алисы («Команда выполнена»).
- **Интеграция Squeezelite (Slimproto) для Music Assistant и маршрутизация музыки**:
  - На Яндекс Станции развернута служба Squeezelite для протокола Slimproto (автозапуск `/etc/init.d/S97squeezelite`), обеспечивающая идеальное воспроизведение музыки через Music Assistant без ограничений и конфликтов AirPlay.
  - Остановлена устаревшая однопоточная служба `station-airplay`.
  - В правилах Quasar Bridge (`config.json`) запросы на воспроизведение музыки исключены из облака Яндекса и автоматически перенаправляются в Music Assistant (`mass.play_media`).
  - Автоматическая пауза музыки при вопросе к Порфирию и возобновление после завершения ответа.
- **Обновление веб-интерфейса Порфирия**:
  - В карточке Яндекс Станции удалена неработающая кнопка теста, добавлен селектор плеера Music Assistant, статус прямого канала SSH и очищены устаревшие элементы AirPlay.
- **Синхронизация версий**:
  - Версия аддона в `config.yaml` поднята до `0.0.115`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.115`.

## 0.0.114
- **Извлечение текста для Alice TTS через `output_audio_transcription` в Live API WebSocket**:
  - Устранена ошибка `1007 (invalid frame payload data) The requested combination of response modalities (TEXT) is not supported by the model` при работе с `models/gemini-3.8-live`. Live-модели Gemini поддерживают исключительно режим `response_modalities=["AUDIO"]`.
  - В конфигурацию Live API (`LiveConnectConfig`) добавлен параметр `output_audio_transcription=types.AudioTranscriptionConfig()`, благодаря которому Gemini Live одновременно с аудио генерирует точную пословную транскрипцию ответа (`server_content.output_transcription.text`).
  - Текст ответа для Алисы собирается в реальном времени из потока транскрипции WebSocket сессии без изменения модели и без нарушения архитектуры Live API.
- **Корректные методы обмена сообщениями и вызова инструментов в Live API**:
  - Использован метод `session.send_client_content(turns=[types.Content(...)], turn_complete=True)` для отправки пользовательского контекста в сессию.
  - Использован метод `session.send_tool_response(function_responses=...)` для передачи результатов вызова функций умного дома (`call_ha_service`, `get_ha_state`, `google_search` и др.).
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.114`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.114`.

## 0.0.113
- **Исправление формата отправки текста в Live API (`session.send(input=user_text)`)**:
  - Устранена ошибка `ValueError: Unsupported input type "<class 'google.genai.types.Content'>"`. В методах `_generate_text_response` и `_generate_airplay_audio_response` пользовательский текст передаётся напрямую в виде строки `session.send(input=user_text, end_of_turn=True)`, что корректно формирует turn в WebSocket Gemini Live API.
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.113`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.113`.

## 0.0.112
- **Строгий перевод всех запросов на Gemini Live WebSocket API (`bidiGenerateContent`)**:
  - Полностью исключены REST-вызовы `generate_content` и любые подмены моделей. И текстовые ответы для Алисы (`response_modalities=["TEXT"]`), и аудиоответы для AirPlay (`response_modalities=["AUDIO"]`) генерируются через единый сессионный Live WebSocket с выбранной в настройках моделью (`gemini-3.8-live`).
  - Сохранены все оригинальные инструменты Home Assistant и Music Assistant без изменений.
- **Увеличение лимита WebSocket Home Assistant (`max_size=16MB`)**:
  - В `ha_api.py` для соединений WebSocket установлен лимит `16*1024*1024` байт, устранив ошибку `1009 message too big` при передаче больших реестров устройств.
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.112`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.112`.

## 0.0.111
- **Устранение сбоя генерации текста (Live Models REST Compatibility & HA Entities Prompt)**:
  - **Автоматическая адаптация моделей для REST эндпоинта OpenAI (`_resolve_text_models`)**: Устранена ошибка `400 INVALID_ARGUMENT (models/gemini-3.8-live only supports real-time bidirectional streaming via WebSocket bidiGenerateContent)`. При генерации текстовых ответов для режима Alice TTS сервер проверяет модель и при использовании чисто Live-моделей прозрачно подставляет совместимые текстовые модели Gemini Flash (`gemini-2.5-flash`, `gemini-2.0-flash`, `gemini-1.5-flash`), сохраняя работу WebSocket Live API для колонок и AirPlay без изменения настроек пользователя.
  - **Добавление метода `ha_api.get_entities_prompt()`**: Устранено предупреждение `'HomeAssistantAPI' object has no attribute 'get_entities_prompt'`. Системный промпт теперь бесшовно получает список exposed-устройств умного дома и доступных действий Home Assistant.
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.111`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.111`.

## 0.0.110
- **Совместимость с мастером настройки Quasar Bridge и JSON Mode**:
  - **Устранение ошибки «LLM compatibility check did not return a JSON object»**: В `OpenAIService` реализован перехват и мгновенный ответ на проверочные запросы Quasar Bridge при интерактивном мастере настройки (`Reply with one word: ok`, `Reply only with this JSON object: {"ok":true}` и `Ответь одним словом: связь`).
  - **Поддержка JSON Mode**: Обработка параметра `response_format: {"type": "json_object"}`. Если клиент запрашивает JSON, текстовый ответ Gemini генерируется с `response_mime_type: "application/json"` без очистки речевым санитайзером, сохраняя валидный JSON.
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.110`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.110`.

## 0.0.109
- **Интеграция с Яндекс Станцией 2 (Quasar Bridge) через OpenAI API Gateway**:
  - **OpenAI-совместимый эндпоинт (`POST /v1/chat/completions`)**: Реализован сервис `backend/openai_service.py`, принимающий запросы от Quasar Bridge (рутованная Яндекс Станция 2). Поддерживает `POST /v1/chat/completions`, `POST /chat/completions`, `GET /v1/models` и CORS.
  - **Интеллектуальная идентификация ноды**: Сервер распознает источник запроса по URL (`?device=...`), заголовкам (`X-Device-Id`), персональному Bearer токену, имени модели или клиентскому IP адресу, а также автоматически регистрирует новые Яндекс Станции при первом обращении.
  - **Переключатель режима вывода на ноде (Dual Output Mode)**:
    - **Режим «🗣️ Голос Алисы (возврат текста)» (`alice_tts`)**: Gemini выполняет команды умного дома или поиск через Google Search, очищает текст от Markdown, эмодзи и спецсимволов (`sanitize_text_for_speech`) и возвращает лаконичный ответ в JSON OpenAI для озвучки Алисой.
    - **Режим «🎵 Голос Порфирия (AirPlay)» (`airplay`)**: Gemini синтезирует нативный аудиоответ Порфирия (голос Zephyr/Charon), аддон транслирует WAV-поток на настроенный AirPlay-плеер Станции (`media_player.station_2_airplay`), а в ответ Quasar Bridge отдается пустой текст, чтобы Алиса не перебивала голос Порфирия.
  - **Управление музыкой через Music Assistant**: По запросу пользователя модель или быстрый перехват команд вызывает службу `mass.play_media` (с фолбэком на `media_player.play_media`) с направлением звука на AirPlay-плеер Станции. Команды паузы, продолжения, стопа и переключения треков отрабатывают мгновенно.
  - **Глобальные настройки и порт LAN**: В `config.yaml` открыт порт `8000/tcp: 8000`. Вкладка «Мозг & Вейкворд» дополнена блоком настроек OpenAI API (включение, выбор порта, общий API-ключ, дефолтный AirPlay-плеер и памятка по URL для Quasar Bridge).
  - **Карточка Яндекс Станции и ручное добавление в Web UI**: Во вкладку «Флот колонок» добавлена фиолетовая карточка ноды Яндекс Станции с переключателем режима ответа, выбором плеера, персональным токеном и кнопкой тестового вызова. Добавлена кнопка «🟣 + Яндекс Станция» с модальным окном.
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.109`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.109`.
- **Быстрая сборка, нативный MQTT Media Player и оптимизация Docker**:
  - **Восстановление мгновенной сборки (Docker Cache Restore)**: Удалена тяжелая системная зависимость `ffmpeg` из `apt-get` в `Dockerfile`. Это восстановило 100% совпадение слоев кэша Docker в Home Assistant — сборка и обновление аддона теперь снова занимают считанные секунды вместо 20+ минут.
  - **Нативный MQTT Media Player в Home Assistant**: В `mqtt_discovery.py` добавлена авто-регистрация стандартного компонента `media_player` для каждой подключенной колонки. Плеер автоматически появляется в карточке устройства Home Assistant рядом с громкостью и микрофоном, поддерживает команды управления (Play/Pause/Stop) и регулировку громкости без необходимости ручной настройки DLNA/UPnP.
  - **Команда Stop в прошивке ESP32**: В `onMessageCallback` добавлена обработка команды `{"type":"stop"}`, мгновенно возвращающая колонку в `STATE_IDLE`.
- **Синхронизация прошивки и версий**:
  - Прошивка ESP32 обновлена до версии `0.0.108` (бинарник скомпилирован в `.pio/build/esp32-s3-devkitc-1/firmware.bin` и скопирован в `backend/firmware/firmware.bin`).
  - Версия в `config.yaml` и `device_manager.py` синхронизирована до `0.0.108`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.108`.

## 0.0.107
- **Энергетический VAD окончания речи, DLNA Media Player и Тонкая настройка звука**:
  - **Устранение затягивания диалога и самоперебивания (Server VAD & Cooldown)**: В `handle_pc_streamer` и серверный режим вейкворда внедрен энергетический детектор паузы речи (VAD) с автоматической инъекцией пакетов тишины в Gemini Live при фиксации паузы после фразы пользователя. Звуковой поток микрофона временно отсекается во время обработки (`thinking`) и воспроизведения речи (`speaking`), предотвращая акустическое самоперебивание. Введен 2-секундный кулдаун и обязательный сброс буфера `ww_engine.reset(client_mac)`.
  - **Тумблер авто-выравнивания микрофона (WebRTC Peak Limiter / AGC)**: В карточку ESP32 и локальный Web UI добавлен переключатель `mic_limiter_enabled` (Вкл/Выкл), сохраняемый в NVS-памяти ESP32 (`limiter_en`). Позволяет тестировать микрофон как с мягкой DSP-компрессией пиков, так и с чистым линейным усилением.
  - **Настройки звука в карточке ESP32**: В аккордеон тонкой настройки вынесены параметры: «Пауза конца фразы» (`silence_timeout_ms`: 300–2000 мс), «Порог голоса RMS» (`silence_threshold_energy`: 50–800) и «Ожидание команды» (`listen_timeout_s`: 3–15 с). Светодиоды оставлены только в групповых настройках, сетевые настройки — только в локальном Web UI платы.
  - **Интеграция DLNA Media Player (Music & Stream Bridge)**: Создан модуль `backend/dlna_player.py`, реализующий стандартный DLNA DMR (Digital Media Renderer) с авто-обнаружением через SSDP и ручным подключением по URL (`/dmr/<mac>/description.xml`). Позволяет проигрывать музыку, интернет-радио, подкасты и треки из Music Assistant на динамиках ESP32 через фоновое транскодирование в `ffmpeg` с автоматической приостановкой при вызове Порфирия. В `Dockerfile` добавлен `ffmpeg`.
- **Синхронизация прошивки и версий**:
  - Прошивка ESP32 обновлена до версии `0.0.107` (файл скомпилирован в `.pio/build/esp32-s3-devkitc-1/firmware.bin` и скопирован в `backend/firmware/firmware.bin`).
  - Версия в `config.yaml` и `device_manager.py` синхронизирована до `0.0.107`.
  - Кэш-бастеры в `index.html` обновлены до `?v=0.0.107`.

## 0.0.106
- **Удаление устройств и очистка карточек (Device Removal & Card Clean-up)**:
  - **Удаление устройств из веб-интерфейса и хранилища**: Добавлена кнопка корзины (🗑️) в шапку карточки каждого устройства с подтверждением удаления. При подтверждении устройство полностью удаляется из памяти сервера, закрывается активный сокет (если был подключен), очищаются кэши тестов и ответов, удаляется запись из `devices.json`, а карточка плавно убирается из интерфейса с пересчетом статистики.
  - **Единый источник версии (Single Source of Truth из `config.yaml`)**: Устранена проблема устаревшей захардкоженной версии в шапке (`v0.0.89`). Сервер динамически считывает версию из `config.yaml` (`get_addon_version()`), автоматически подставляет её в шапку страницы, кэш-бастеры скриптов/стилей и API `/api/global`. `config.yaml` включен в Docker-образ.
  - **Исправление выбора плеера для PC Streamer**: При выборе Home Assistant медиаплеера в карточке стримера теперь автоматически переключается `audio_output_mode = "external_player"` (и обратно в `"stream"` при сбросе), гарантируя воспроизведение звука на выбранной акустике вместо динамиков ПК.
  - **Очистка карточек ПК-клиентов от лишнего**: Скрыта фейковая строка прошивки `v0.0.52 ✓ актуальная` для `pc_streamer` и `pc_debug` (отображается только для аппаратных плат ESP32), удалена дублирующая нижняя кнопка вызова в карточке стримера, скрыта неработающая для ПК кнопка «⏺ Тест 5 сек» (кнопка «💬 Реплика» сохранена).
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.106`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.106`.

## 0.0.105
- **Универсальный шлюз действий Home Assistant (Universal HA Actions & Live Data Responses)**:
  - **Автоматическая поддержка сервисов с возвратом данных**: Порфирий теперь автоматически опрашивает реестр сервисов Home Assistant (`get_services`) и находит все действия, возвращающие данные (`response`, например `moscow_transport.get_arrivals`, прогноз погоды, события календаря и др.).
  - **Динамическое информирование модели**: В системный промпт Gemini автоматически передается секция `AVAILABLE HOME ASSISTANT DATA ACTIONS` с точным списком доступных действий, их описанием и входными параметрами (например `stop_id`, `routes`).
  - **Универсальный вызов `call_ha_action`**: `ha_api.call_ha_action` интеллектуально запрашивает ответ через WebSocket (`return_response=True`), извлекает payload и передает его в Gemini. Если действие является обычной командой без возврата данных (например `light.turn_on`), вызов прозрачно выполняется в стандартном режиме.
  - **Естественная озвучка без ложных щелчков реле**: При вызове действий, вернувших живые данные (например, время прибытия автобусов), звук щелчка реле (`SUCCESS_CHIME`) автоматически отключается, давая Gemini плавно и без помех озвучить результат голосом.
  - **Поддержка инструментов в сателлитах ПК**: В `handle_pc_streamer` добавлен полноценный цикл обработки `response.tool_call`, благодаря чему управление умным домом и запрос расписания работают как с колонок ESP32, так и с ПК-клиентов.
  - **Снято ограничение на обязательный `entity_id`**: В схеме `call_ha_service` параметр `entity_id` стал опциональным, добавлен универсальный контейнер `parameters` для произвольных аргументов.
- **Синхронизация версий и кэш-бастеров**:
  - Версия аддона в `config.yaml` поднята до `0.0.105`.
  - Кэш-бастеры скриптов и стилей в `index.html` обновлены до `?v=0.0.105`.

## 0.0.104
- **Устранение зависания ESP32 в THINKING (моргание жёлтым) и сбоя повторного вызова**:
  - **Сброс состояния после выполнения Tool Call**: после отправки ответа Home Assistant в Gemini сбрасывается флаг `first_audio_sent = False`, благодаря чему при ответе модели плата гарантированно получает команду `speaking` и включает яркий светодиод речи.
  - **Устранение зависания при внешнем медиаплеере**: если аудио выводится на Яндекс Станцию / HA медиаплеер, плата корректно переводится в `speaking` и возвращается в `idle` по завершении фразы, исключая застревание в янтарно-жёлтой пульсации.
  - **Устранение ложного отсечения речи длиннее 3.5 секунд**: сторожевой таймер воспроизведения на ESP32 теперь проверяет время последнего принятого аудиопакета (`millis() - last_audio_packet_time > 2500`) вместо времени входа в состояние. Длинные фразы больше не обрываются на середине.
  - **Разблокировка приема аудио в IDLE**: в `onMessageCallback` снята блокировка входящего PCM звука в режиме ожидания. При получении аудио от сервера колонка мгновенно активирует воспроизведение.
  - **Защита от аппаратного WDT-зависания I2S**: в `i2s_write` задан таймаут `pdMS_TO_TICKS(200)` вместо `portMAX_DELAY`.
  - **Защита от ложного перехода в офлайн при реконнекте**: в `DeviceManager` завершающийся сокет не помечает устройство как офлайн, если к серверу уже подключился новый сокет.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.104`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.104`.

## 0.0.103
- **Исправление регулировки громкости стримера (Dynamic Volume & Sync Fix)**:
  - **Устранена принудительная перезапись громкости на 1.0**: в `DeviceManager` логика сброса `speaker_volume = 1.0` (аппаратный pass-through для I2S ESP32) ограничена исключительно устройствами `device_type == 'esp32'`. Для `pc_streamer` передаётся точное значение громкости из слайдера Web UI.
  - **Динамическое считывание громкости в сессии стримера**: при отправке чанков ответа Gemini Live и сигнала chime уровень громкости теперь считывается на лету из `device_manager.get_device_config(client_mac)`, а не из статического снимка при подключении сокета.
  - **Синхронизация громкости в `client/streamer.py`**: клиент стримера сохраняет `self.speaker_volume` при получении `set_config` от сервера.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.103`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.103`.

## 0.0.102
- **Принудительный вызов ассистента (Force Wake) в Web UI**:
  - **Кнопка «⚡ Принудительный вызов» в карточке стримера**: позволяет мгновенно активировать диалог с Порфирием в один клик без необходимости произносить голосовой вейкворд. Стример проигрывает сигнал вызова (chime), переходит в режим `listening` и начинает трансляцию микрофона в Gemini Live.
  - **Кнопка «⚡ Вызов» в карточках устройств и мониторе вейкворда**: единый эндпоинт `/api/devices/{mac}/wake` поддерживает принудительную активацию как для виртуальных стримеров (`pc_streamer`), так и для колонок ESP32.
  - **Обработка события `listen` в `streamer.py`**: консольный клиент логирует активацию режима прослушивания.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.102`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.102`.

## 0.0.101
- **Устранение акустического самоперебивания и фикс воспроизведения стримера**:
  - **Защита от акустического эха (AEC / Feedback Lock)**: при воспроизведении ответа Gemini через динамики ПК микрофон временно не передает аудио в Gemini Live, исключая самоперебивание на первом слове.
  - **Контроль жизненного цикла воспроизведения**: в `client/streamer.py` добавлена проверка активности потока `stream.is_active()` и отмена `playback_task` при сбросе соединения, исключающая ошибку `[Errno -9988] Stream closed`.
  - **Сброс буфера вейкворда**: при детекции вызов `ww_engine.reset(mac)` гарантирует отсутствие залипания слова.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.101`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.101`.

## 0.0.100
- **Непрерывный реалтайм-стриминг голоса в Gemini Live для PC Streamer**:
  - **Устранение зависания сессии после сработки вейкворда**: ранее стример после обнаружения «Порфирий» отправлял только преролл вейкворда, а голос пользователя с вопросом накапливался в отключенном буфере и не передавался в открытую сессию Gemini Live. Из-за этого Gemini не получал вопрос и ожидал бесконечно.
  - **Асинхронная очередь стриминга (`asyncio.Queue`)**: реализована непрерывная асинхронная передача всех входящих аудиочанков с микрофона напрямую в сокет Gemini Live в реальном времени.
  - **Автоматическое завершение хода по VAD (Voice Activity Detection)**: как только пользователь замолкает, встроенный VAD Gemini детектирует паузу (`turn_complete`), синтезирует аудиоответ и возвращает сателлит в режим прослушивания вейкворда.
  - **Предохранительный таймаут молчания (Safety Watchdog)**: добавлен таймаут 35 секунд, гарантирующий автоматический сброс сессии и возврат в `listening`, если пользователь не задал вопрос после вейкворда.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.100`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.100`.

## 0.0.99
- **Включение базовых моделей openWakeWord (melspectrogram.onnx и embedding_model.onnx) в Docker-образ**:
  - **Устранение критической ошибки `[ONNXRuntimeError] : 3 : NO_SUCHFILE : melspectrogram.onnx`**: openWakeWord на Linux не содержит предварительно загруженных весов аудио-эмбеддингов в стандартном PyPI-пакете. Модели `melspectrogram.onnx` (1.0 МБ) и `embedding_model.onnx` (1.3 МБ) скопированы напрямую в `backend/models/` и предзагружаются в образ Docker при сборке.
  - **Многоуровневый механизм поиска и фолбэка**: `WakeWordEngine` теперь автоматически проверяет наличие и пути к `melspec_model_path` и `embedding_model_path`, копирует их в каталог пакета `openwakeword/resources/models/` и при необходимости подтягивает через `openwakeword.utils.download_models()`.
  - **Прозрачный статус готовности нейросети в UI**: в эндпоинт `/api/ww_monitor` и интерфейс монитора вейкворда добавлен динамический бейдж статуса (`🟢 Модель: porfiriy активна` или детальная ошибка `🔴`), исключающий скрытые сбои инференса.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.99`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.99`.

## 0.0.98
- **Устранение буферизации Ingress NGINX и гарантированный поллинг-фолбэк монитора**:
  - **Отключение буферизации NGINX (`X-Accel-Buffering: no`)**: в заголовки SSE стрима добавлены `X-Accel-Buffering: no` и `Cache-Control: no-transform`, а также принудительный сброс буфера `await response.drain()`. Устранено зависание событий телеметрии во внутреннем прокси Home Assistant Ingress.
  - **Гарантированный поллинг-фолбэк (`/api/ww_monitor`)**: добавлен быстрый REST-эндпоинт и автоматический опрос (4 раза в секунду) при нахождении на вкладке вейкворда. Даже при обрыве или задержках SSE данные RMS и скора гарантированно обновляются в реальном времени.
  - **Аппаратный фолбэк RMS в реальном времени**: если нейросеть временно недоступна, уровень микрофона вычисляется напрямую из сырого PCM потока (`calculate_pcm_rms`), исключая застывание на `-60 dBFS`.
  - **Защита сериализации JSON**: все числовые поля строго приводятся к чистым типам Python `float` во избежание сбоев `np.float64`.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.98`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.98`.

## 0.0.97
- **Критическое исправление серверного вейкворда (openWakeWord ONNX)**:
  - **Включение нейросетевой модели в контейнер аддона**: обнаружено, что файл вейкворда `porfiriy.onnx` находился в корне репозитория и не копировался в Docker-образ аддона, из-за чего движок вейкворда отключался при запуске (`Server-side wake word DISABLED`). Файл включен в `/backend/porfiriy.onnx` и прописан в `Dockerfile`.
  - **Надежный поиск путей к модели**: добавлены резервные пути поиска модели (`/backend/porfiriy.onnx`, `/porfiriy.onnx`, `/data/porfiriy.onnx`).
  - **Локальный инструмент отладки для ПК**: добавлен скрипт `tools/test_local_wakeword.py` и батник `tools/run_wakeword_test.bat` для мгновенной проверки микрофона и отклика модели на компьютере без Home Assistant.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.97`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.97`.

## 0.0.96
- **Восстановление и улучшение монитора серверного вейкворда**:
  - **Плавная телеметрия без зависания**: устранён баг фильтрации в `device_manager.py`, из-за которого при нормальной речи или тишине (когда скор < 0.15) SSE-события блокировались. Теперь телеметрия RMS dBFS, живого отклика и пиков транслируется с частотой 4 раза в секунду при наличии звука.
  - **Автоматическое появление устройств в селекторе**: выпадающий список источников звука на мониторе теперь динамически подхватывает любые активные клиенты (включая `pc_streamer`), а также обновляется при клике/фокусе на выпадающий список и при переключении на вкладку.
  - **Очистка карточки микрофона**: удалён бесполезный текст со ссылкой на несуществующую вкладку из карточки `pc_streamer`.
  - **Четкое наименование вкладки**: вкладка переименована в **«🧠 Мозг & Вейкворд»**, чтобы её назначение и расположение монитора отладки были очевидны.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.96`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.96`.

## 0.0.95
- **Централизованный монитор отладки вейкворда (вкладка «🧠 Интеллект»)**:
  - Интерактивный Live-монитор вейкворда вынесен из карточек устройств в профильный раздел «🎙️ Серверный вейкворд» на вкладке «Интеллект».
  - Монитор отображает текущий отклик нейросети (Live Score), удержание пика (Peak Hold с 3-секундным временем затухания), точный уровень громкости микрофона в dBFS с оценкой качества слышимости, наглядную шкалу с положением порога и журнал событий детекции в реальном времени.
  - Добавлен селектор источника аудио («Авто» либо конкретная колонка/ПК-клиент).
- **Очистка карточек колонок и ПК-клиентов**:
  - Из карточек устройств убраны громоздкие и дергающиеся шкалы скора, визуальный шум устранен.
  - В блоке настроек серверного режима вейкворда размещена аккуратная ссылка для перехода к центральному монитору на вкладку Интеллект.
- **Устранение бага с разрывами и заполнением нулями в openWakeWord**:
  - Реализован непрерывный накопительный буфер сэмплов (Sample Accumulator). Аудиопакеты любого размера (512 сэмплов по 32 мс от ESP32 или 1024 сэмпла от ПК) теперь объединяются в непрерывный поток и скармливаются нейросети блоками строго по 1280 сэмплов без искусственного разбавления 60% нулями.
- **Синхронизация прошивки и кэш-бастеров**:
  - Прошивка ESP32 обновлена до версии `0.0.95`.
  - Кэш-бастеры скриптов и стилей обновлены до `?v=0.0.95`.

## 0.0.94
- **Гарантированное сворачивание/разворачивание «⚙️ Тонкая настройка»**:
  - Стили аккордеона встроены напрямую в разметку страницы (`index.html`), предотвращая сбои из-за кэширования внешнего CSS в браузере.
  - Управление видимостью переведено на прямое переключение `style.display` и вращение стрелочки в DOM (`toggleCardAdvanced`), что гарантирует моментальное скрытие и открытие блока при клике.
  - Обновлены кэш-бастеры скриптов и стилей (`?v=0.0.94`).
  - Синхронизирована прошивка ESP32 до версии `0.0.94`.

## 0.0.93
- **Редизайн карточки устройства и исправление визуальных багов**:
  - **Сворачиваемый блок «⚙️ Тонкая настройка»**: вторичные параметры (режим и порог вейкворда, порог перебивания RMS, приглушение медиа ducking, выбор внешнего медиаплеера) вынесены в аккуратный аккордеон. Карточка стала компактной и удобной.
  - **Сохранение состояния аккордеона**: состояние открытых карточек запоминается и не схлопывается при получении данных телеметрии по SSE.
  - **Удобный слайдер Gain**: чувствительность микрофона теперь регулируется удобным плавным ползунком с шагом 0.1x (от 0.5x до 10.0x).
  - **Устранено наложение аудиоплеера и бейджей**: вертикальный стек плеера и метрик в CSS зафиксирован принудительно (`display: flex !important; flex-direction: column !important`), исключая сжатие и наезжание элементов.
  - **Устранено ложное предложение даунгрейда прошивки**: в бэкенд внедрено семантическое сравнение версий (SemVer). Платы с актуальной версией получают аккуратный бейдж «✓ актуальная».
  - **Устранено зависание полосы OTA**: при переподключении плата автоматически сбрасывает статус перезагрузки.
  - **Широкое поле RMS**: текст-подсказка порога перебивания больше не обрезается.
- **Аппаратная оптимизация Wi-Fi TX Power и устранение просадок питания (ESP32 v0.0.93)**:
  - **Снижение импульсных токов Wi-Fi**: мощность передатчика ограничена до комфортных 11 dBm (вместо 19.5 dBm), включен адаптивный режим модема `WIFI_PS_MIN_MODEM`. Это устранило 400 мА импульсные провалы на шине 3.3V, от которых возникал циклический пулеметный треск на микрофоне INMP441 при передаче пакетов.
  - **WebRTC Peak Limiter**: в аудиопоток ESP32 встроен классический DSP пиковый лимитер с быстрой атакой (2 мс), плавным релизом (200 мс) и порогом сжатия 26000 (-2 dBFS). Шепот и речь на расстоянии усиливаются до максимума, а громкий голос вблизи мягко компрессируется без цифрового клиппинга и хрипа.
  - **Оптимальный сдвиг шины I2S (`>> 12`)**: сигнал берется с оптимальным соотношением динамического диапазона и низкого уровня шума.

## 0.0.92
- **Универсальная поддержка частот дискретизации и авто-ресемплинг в Streamer (`streamer.py`)**:
  - **Автоматическая адаптация к частоте микрофона**: устранена ошибка `[Errno -9997] Invalid sample rate`. Если звуковой драйвер (WASAPI / WDM-KS / DirectSound) не поддерживает 16000 Гц напрямую, стример автоматически открывает поток на нативной частоте устройства (48000 Гц / 44100 Гц) и на лету конвертирует звук в 16000 Гц перед отправкой на сервер.
  - **Автоматическая адаптация вывода звука**: при воспроизведении через динамики ПК поток 24000 Гц от Gemini автоматически адаптируется под нативную частоту звуковой карты (48000 / 44100 Гц).
  - **Защита от бесконечного быстрого рестарта**: при сбоях захвата микрофона добавлена пауза перед повторным подключением.

## 0.0.91
- **Тестирование микрофона и реплик для PC Streamer**:
  - **Запись тестового аудио для ПК**: в `handle_pc_streamer` добавлена поддержка тестовой 5-секундной записи микрофона (`start_mic_test`) — теперь можно слушать качество звука с веб-камеры и микрофона ПК прямо из карточки веб-интерфейса.
  - **Прослушивание боевых реплик («💬 Реплика»)**: буфер распознанных голосовых команд с ПК теперь кэшируется и доступен для мгновенного прослушивания.
  - **Информативные подсказки**: если на ПК выбран неверный номер микрофона (0 байт), веб-интерфейс теперь выводит подсказку о проверке `--input-device`, а не ложное сообщение об OTA-обновлении ESP32.

## 0.0.90
- **Готовый клиент-стример для Windows и ПК (`streamer.py`, `run_streamer.bat`)**:
  - **Автоматический запуск на Windows**: добавлен скрипт `client/run_streamer.bat`, который автоматически разворачивает виртуальное окружение `.venv`, подтягивает зависимости из `client/requirements.txt` и запускает стример без ручной настройки.
  - **Корректные русские имена устройств**: исправлен вывод русских названий микрофонов и динамиков Realtek/PortAudio на Windows, устранено падение с ошибкой кодировки `UnicodeEncodeError (cp1251)`.
  - **Поиск по имени**: устройства ввода и вывода теперь можно выбирать не только по индексу, но и по фрагменту названия на русском языке (например, `--input-device "микрофон"`).

## 0.0.89
- **Плотная громкость речи и расширенный диапазон усиления (ESP32 v0.0.89)**:
  - **Базовая калибровка чувствительности ($\times 3.5$)**: сигнал чистого 16-битного захвата микрофона INMP441 масштабируется с нормализующим множителем, возвращая уровень громкости речи к студийным стандартам (-14 dBFS) при полном сохранении кристальной чистоты без клиппинга и треска.
  - **Расширение диапазона Gain до 15.0**: в карточках колонок и групповой настройке верхняя граница ползунка «Усиление (Gain)» увеличена с 5.0 до 15.0, позволяя легко настроить идеальную слышимость даже для колонок, расположенных далеко от пользователя.
  - **Синхронизация OTA**: скомпилирован бинарник `0.0.89` для обновления по воздуху.

## 0.0.88
- **Полное устранение цифрового треска INMP441 (ESP32 v0.0.88)**:
  - **Аппаратная подтяжка к земле (`INPUT_PULLDOWN`)**: на пине `I2S_MIC_DIN` (GPIO 10) включен внутренний резистор pull-down. Линия данных микрофона больше никогда не висит в воздухе (High-Z) во время паузы между словами и не ловит наводки от соседних тактовых линий BCLK/Wi-Fi.
  - **Чистый срез 16 бит (`>> 16`)**: исправлена битовая математика распаковки 24-битного I2S-потока. Сдвиг на 16 бит полностью отсекает 8 плавающих мусорных бит, устраняя до 100 ложных выбросов в секунду.
  - **Студийный DC-блок (Leaky Integrator)**: биквадратный фильтр заменен на стабильный фильтр 1-го порядка ($R=0.985$). Устранен резонансный звон и отрицательные выбросы на фронтах звуков.
  - **Синхронизация OTA**: скомпилирован бинарник `0.0.88` для мгновенного обновления колонок по воздуху.

## 0.0.87
- **Восстановление веб-интерфейса и отображения колонок**:
  - Исправлен синтаксический сбой JavaScript в обработчике SSE `ww_score` (`app.js`), блокировавший рендер карточек колонок при загрузке страницы.
  - Обновлен номер версии в шапке веб-интерфейса до актуального `v0.0.87`.
  - Сброшен кэш браузера (`?v=0.0.87`).

## 0.0.86
- **Отладка серверного вейкворда и шкала от 30%**:
  - **Шкала чувствительности от 30%**: диапазон настройки порогов вейкворда (`ww_threshold` и `wake_word_threshold`) расширен вниз с 50% до 30% (`0.30 - 1.00`), что позволяет гибко подстроить детект под любые микрофоны и обстановку.
  - **Окно живой отладки (Live Score Window)**: при включенной отладке прямо рядом со шкалой настройки чувствительности в карточке каждого устройства отображается виджет с реальным откликом нейросети (`🎯 Live Score`) и динамической цветовой шкалой в реальном времени.
  - **Серверный лог отладки**: в консоль и логи аддона выводится скор отклика при появлении речи (`[WW-DEBUG] Score: X.XXX | Порог: X.XX | Сработка: True/False`).
  - **Пакетная настройка серверного порога**: в групповую настройку добавлен ползунок серверного порога с диапазоном 0.30 - 1.00.

## 0.0.85
- **Аппаратная и программная очистка микрофона INMP441 (ESP32 v0.0.85)**:
  - **Цифровой Biquad High-Pass фильтр 2-го порядка (100 Гц)**: встроен прямо в цикл захвата I2S сэмплов на ESP32. Подавляет сетевой гул 50 Гц более чем на 12 dB, срезает 100 Гц гармоники и полностью убирает постоянное смещение (DC offset).
  - **Плавный аудиопоток (32 мс батчинг)**: размер буфера передачи снижен с 4096 байт (128 мс) до 1024 байт (32 мс). Звук транслируется на сервер равномерно и без дерганья.
  - **Повышение чувствительности по умолчанию (`mic_gain = 2.0`)**: голос звучит громко, разборчиво и уверенно без необходимости говорить в упор к микрофону.
  - **Серверный High-Pass фильтр**: бэкенд аддона дополнительно фильтрует низкочастотные шумы при записи тестов микрофона и сохранении голосовых команд.

## 0.0.84
- **Ускорение сборки и установки аддона в 10 раз**:
  - `python3-numpy` и `python3-scipy` теперь устанавливаются через системные пакеты Debian (`apt-get`), что исключает долгую компиляцию и скачивание огромных архивов на ARM/x86.
  - Оптимизировано кэширование слоев Docker: зависимости Python (`requirements.txt`) теперь кэшируются и не переустанавливаются заново при каждом изменении кода или прошивки.
  - Убрано медленное китайское зеркало Aliyun, пакеты загружаются напрямую с высокой скоростью.
- **Интеграция CHANGELOG.md**: теперь Home Assistant отображает список изменений прямо в окне обновления аддона.

## 0.0.83
- **Универсальная маршрутизация аудио ответа (`audio_output_mode` & `response_player`)**:
  - В карточку устройства («Флот колонок») и в пакетную настройку добавлен выбор режима вывода звука ответа: «Встроенный / В стрим» (динамик платы или стримера) либо «Внешний медиаплеер HA» с выбором любого плеера из Home Assistant.
  - Gemini отвечает голосом в выбранный медиаплеер Home Assistant.
- **Режимы вейкворда (`wake_word_mode`)**:
  - Добавлено переключение между локальным детектом (TFLite Micro на ESP32) и серверным (openWakeWord ONNX на сервере аддона).
- **Автономный клиент-стример (`client/streamer.py`)**:
  - Новый консольный скрипт для ПК/Raspberry Pi с ключами `--list-devices`, `--input-device` и `--output-device` для создания сателлитов из любых микрофонов и динамиков.
- **Обновление прошивки ESP32**:
  - Поддержка фонового аудиопотока в IDLE для серверного вейкворда и активация по команде `listen`.

## 0.0.82
- **Переход на Debian Bookworm в Docker**:
  - Базовый образ обновлен для нативной поддержки ONNX Runtime и библиотеки openWakeWord на архитектурах amd64 и aarch64.

## 0.0.81
- **Серверный вейкворд (openWakeWord)**:
  - Интеграция нейросетевого детектора кодовой фразы «Порфирий» на стороне сервера аддона с использованием ONNX Runtime.

## 0.0.77
- **Синхронизация версий и форсированное обновление**:
  - Обновление прошивки ESP32 и очистка кэша браузера в Ingress Web UI.

## 0.0.76
- **Улучшение тестирования микрофона**:
  - Исправлен таймер обратного отсчета при тесте микрофона, добавлен сторожевой таймер на сервере и подсказка об обновлении OTA.

## 0.0.75
- **Тестовая запись и акустические метрики**:
  - Запись 5-секундного аудиоклипа с микрофона для быстрой калибровки чувствительности `mic_gain`.
  - Отображение уровня RMS, пиковой амплитуды и детекция клиппинга звука.
  - Возможность прослушать последнюю распознанную реплику пользователя.

## 0.0.73
- **Полная тишина в режиме покоя (IDLE)**:
  - Устранены любые спонтанные реплики и системные звуки при обрывах сетевых сессий в режиме ожидания.
