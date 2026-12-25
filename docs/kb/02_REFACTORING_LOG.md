# Журнал рефакторинга (Living Refactoring Ledger)

## Хронология и верификация этапов

### 2026-12-25 — Web UI: вкладки промптов и кнопка «Сбросить к каноническим» (`v1.0.0.76`)
- `frontend/src/schemas/settingsSchemas.js`: `PROMPT_TABS` приведён к реальным ключам бэкенда (`prompt_persona`, `prompt_users`, `prompt_smart_home`, `prompt_general`).
- `frontend/src/App.jsx` + `frontend/src/pages/SystemPage.jsx`: проброс `canonical_prompts` и кнопка «↺ Сбросить к каноническим».
- Пересобран `backend/static/` (`app-DnsOCNPe.js`).

### 2026-12-25 — Инлайн плейбуков + чистка хвостов в системных промптах (`v1.0.0.75`)
- `backend/plugins/memory.py`: все активные плейбуки вставляются целиком (без порога 250 символов).
- `backend/plugin_registry.py`: `builtin.memory` и `agy_agent` исключены из `compact_long` (`compact_plugins=True` на Станции); длинные MCP остаются компактными.
- `backend/config.py`, `backend/prompt_builder.py`, `backend/channels/station_ws.py`: убрана директива «Умолкаю.», робо-штамп «Акустический паттерн не найден.» (заменён на «Ничего не нашёл.»), хардкод Москвы и дубли `CONCISENESS` / `anti_hallucination`.
- `tests/test_07_telegram_plugins_mcp.py`: добавлен тест на инлайн длинных плейбуков, исключение `memory`/`agy_agent` из `compact_long` и отсутствие старых хвостов.

### 2026-12-25 — Надёжность Telegram (`5xx`/таймауты) и автоочистка `arecord` на Станции 2 (`v1.0.0.74`)
- `backend/plugins/telegram_bot.py`: `_send_direct` переведён на `borrow_http_session()` с 1 ретраем на `(asyncio.TimeoutError, aiohttp.ClientError)`; `edit_message` также использует `borrow_http_session()`.
- `backend/plugin_registry.py`: подробное логирование ошибок отправки плашки `agy` (`type(exc_b).__name__` и `b_res.get("error")`).
- `backend/channels/telegram/menus_and_commands.py`: опциональный `parse_mode` в `_send_tg_text` с plain-text fallback при 400.
- `backend/channels/telegram/gateway.py`: безопасный парсинг non-JSON ответов `getUpdates`, эскалация логирования транзиентных 500/502/503/504 (`DEBUG` для 1–2, `WARNING` с 3-й подряд) и сброс `consecutive_net_errors` при восстановлении.
- `backend/station_dist/porfiriy_stationd.py` (`stationd-1.17`): `_stop_arecord_proc` (`wait` 2s + `kill`), `_read_arecord_stderr` при `IncompleteReadError`, `_cleanup_hung_arecord_hw02` после 2+ мгновенных 0-байтных падений, backoff `3 -> 6 -> 12 -> 24 -> 30s`.
- `tests/test_07_telegram_plugins_mcp.py`: добавлены 3 unit-теста (502 HTML/уровни логов, timeout retry, `parse_mode` fallback).

### 2026-12-24 — Бесплатный аудит логов → `agy` (`v1.0.0.73`)
- `backend/plugins/homelab.py`: добавлен `homelab_audit_logs_to_agy` и `_collect_recent_log_issues` (0 токенов при отсутствии ошибок; read-only разбор в локальном репозитории и готовый промпт фикса в Telegram).

### 2026-12-24 — `agy_agent`: `stream-json` прогресс в одном сообщении Telegram (`v1.0.0.72`)
- `tools/agy_bridge/server.py`: `--output-format stream-json` + `_map_step_progress` → `progress_text` / `steps_count`.
- `backend/plugins/telegram_bot.py` + `agy_agent_client.py` + `plugin_registry.py`: `edit_message` + throttled (8s) редактирование стартовой плашки `status_msg_id` в `AgyJobWatcher`.

### 2026-12-24 — Фикс триггеров планировщика + авто-синк `prompt_hint` в `workspace/AGENTS.md` (`v1.0.0.71`)
- `backend/capabilities/scheduler_handlers.py`: авто-переключение `type` (`cron`/`interval`/`once`) и очистка устаревших полей в `_build_schedule_trigger_and_action`.
- `backend/agy_agent_client.py` + `tools/agy_bridge/server.py`: передача `prompt_hint` в `POST /mcp/sync` и авто-генерация `workspace/AGENTS.md` с правилами MCP и хинтами Level.Travel / Travelata.

### 2026-12-24 — `agy_agent`: модели по сложности, `GET /models`, самоупаковка радаров и кнопки (`v1.0.0.70`)
- `tools/agy_bridge/server.py`: добавлен `GET /models` (`agy models`, кэш 600с).
- `backend/agy_agent_client.py` + `plugin_registry.py` + `tg_actions.py` + `api/providers_plugins_routes.py`: `resolve_model_for_complexity`, `extract_agent_suggested_actions`, `agy_watch_prepare`/`select`/`confirm`/`cancel`, `agy_followup`, явный триггер вызова агента для любых задач.
- `frontend/src/pages/PluginsPage.jsx`: выпадающие списки моделей из `GET /api/providers/{id}/models`.

### 2026-12-24 — `agy_agent`: Markdown → Telegram HTML, разбивка сообщений, фикс Reply (`v1.0.0.69`)
- `backend/agy_agent_client.py`: добавлены `markdown_to_telegram_html` и `split_telegram_html_chunks`, отправка всех частей отчёта с привязкой `agy_threads`.
- `backend/channels/telegram/gateway.py`: удалён лишний `parse_mode="HTML"` при вызове `_send_tg_text` в Reply-ветке.

### 2026-12-24 — `agy_agent`: инструмент `agent_get_status()` (`v1.0.0.68`)
- `backend/plugin_registry.py`: добавлен инструмент `agent_get_status()` (health + usage + config_summary + jobs + tracked_local) и упрощён промпт `agy_agent`.

### 2026-12-24 — `agy_agent`: `ACTIVE AGY JOBS` в промпте и системная плашка старта (`v1.0.0.67`)
- `backend/plugin_registry.py`: инжекция живого состояния `AgyJobWatcher.list_active_jobs()` в `get_active_prompt_sections()` и отправка системной плашки `🚀 Агент agy запущен (job_id • model)` при старте задачи из Telegram.

### 2026-12-24 — `agy_agent`: полный MCP, квоты, двойной фолбэк и Telegram Reply-ветки (`v1.0.0.66`)
- `tools/agy_bridge/server.py`: `--mode auto --dangerously-skip-permissions`, выделенный `workspace`, `GET /usage`, `-r <conversation_id>`, двойной фолбэк Gemini → Claude → `429 quota_exhausted`, ночной `agy conversations clean`.
- `backend/agy_agent_client.py` + `plugin_registry.py` + `storage/scopes.py` + `channels/telegram/gateway.py`: `AgyAvailabilityCache`, `agy_threads` (`shared`), `routing_mode` (`live`/`agy_with_fallback`/`agy_only`), прямое продолжение веток по Reply в Telegram, `GET /api/providers/{id}/usage`.
- `frontend/src/pages/PluginsPage.jsx`: выбор `routing_mode`, `fallback_model`, `min_quota_pct`, индикатор квот Gemini/Claude.

### 2026-12-24 — Коннектор `agy_agent` (Antigravity CLI) + `agent_only` MCP (`v1.0.0.65`)
- Добавлен тип провайдера `agy_agent` (`sync_scope="shared"` по умолчанию) + локальный `agy_active_jobs` в `KV_SCOPE_REGISTRY`.
- Реализован Windows-мост `tools/agy_bridge/server.py` (порт `8790`, Bearer auth, `/health`, `/mcp/sync` с префиксом `porfiriy_`, `/jobs`).
- Реализованы `backend/agy_agent_client.py` (`AgyAgentClient`, `AgyJobWatcher` на `PersistentWatcherBase`), маршрутизация в `plugin_registry.py` (`agent_only` MCP скрываются от Gemini Live, `mode="code"` идёт строго через `tg_approvals`), HTTP API в `api/providers_plugins_routes.py` и Web UI в `frontend/src/pages/PluginsPage.jsx` (`npm run build` OK).
- Добавлен `tests/test_12_agy_agent.py`; пересобран `docs/kb/kb_manifest.json`; проверены `py_compile`, AST-гейты и поведенческий smoke-тест (`SMOKE 1/2/3 OK`).

### 2026-12-18 — Подготовка и Аудит `v0.0.351`
- **Двухпроходный аудит кодовой базы**: 100% файлов проекта (56 Python-модулей / 52 класса / 966 функций + прошивки/клиенты) прогнаны в 2 прохода через кластер `mac-offload` (155 вызовов кластера). Артефакты: `docs/CURRENT_ARCHITECTURE.md`, `docs/CURRENT_CONTRACTS_AND_INVENTORY.md`.
- **Горячий бэкап боевых узлов**:
  - **Москва (`Primary`)**: снят горячий дамп `porfiriy.db` (`892 928 B`, `PRAGMA integrity_check = ok`), снимки `api_devices.json` (1 онлайн Яндекс Станция 2 `b8:87:6e:59:fb:38`), `api_global_masked.json`, `api_cluster_status.json` (12 активных провайдеров: все 11 builtin + `mcp.marketplaces`; 3 `fact` + 4 локальных `playbook`).
  - **Дача (`Standby`)**: снят горячий дамп `porfiriy.db` (`684 032 B`, `PRAGMA integrity_check = ok`), `0` колонок, `9` активных провайдеров, `3` синхронизированных `fact` и `0` локальных `playbook` (подтверждена боевая изоляция `local` vs `shared`).
- **Локальное тестовое окружение**: `scratch_venv` (Python 3.11.9) укомплектован всеми боевыми пакетами (`google-genai`, `aiohttp`, `websockets`, `numpy`, `onnxruntime`, `asyncssh`, `telethon`, `maxapi-python==2.5.0`, `paho-mqtt`, `pytest`, `pytest-asyncio`). Базовый тест `tests/test_multi_home.py` — `3 passed in 2.73s`.

### Этап 1 — Автономный стенд самотестирования (`tests/`) на базе `v0.0.351`
- *Статус*: В работе.


---

## Этап 5 — Telegram, WebServer, гигиена кода (2026-12-18)

| Было | Стало |
|---|---|
| `telegram_gateway.py` — 1 995 строк, 6 дублированных (затёртых) методов, свой Live-цикл | `channels/telegram/{gateway 745, menus_and_commands 916, content_hooks 249}` + фасад на 30 строк; дублей нет; диалог идёт через `PorfiriyKernel` |
| `web_server.py` — 2 486 строк | `api/{devices_station 651, users_biometrics 244, providers_plugins 387, system_cluster_schedules 758, debug_and_legacy 326, _deps 59}` + ядро сервера на 336 строк |
| — | `POST /api/debug/turn` → `PorfiriyKernel.run_turn` |
| `PorfiriyKernel` | добавлены квота, повтор одним ходом с историей в промпте, `should_terminate_after_tool`, `on_media` с ref-кадрами, `interaction_status`, таймаут |
| `station_ws.py` / `watch_ws.py` | убраны неиспользуемые импорты (в т.ч. цикл `telegram_gateway`) |
| `voiceprint.py` | `invalidate_cache()` |
| `tools/test_local_wakeword.py` | удалён BOM |
| — | `tests/test_10_architecture_gates.py` (AST-проверка на дубли, отсутствие циклических импортов, удалённые модули, хуки, debug/turn) |
| — | `tools/kb_index.py` → `docs/kb/kb_manifest.json` + `05_HTTP_API_FOR_NEW_WEB_UI.md` |

**Тесты:** `31 passed` (`.\scratch_venv\Scripts\python.exe -m pytest tests/`).
**Деплой:** не выполнялся (ждём команды пользователя; канарейка — сначала Дача).
**Остаток на потом:** Станция и часы пока со своим потоковым Live-циклом (realtime + barge-in) — кандидат на перевод на ядро в streaming-режиме; legacy-маршруты удалить вместе со старым UI.


---

## Этап 5.1 — Фикс `v0.0.352`, отказ от `audioop`, видео-хук Telegram, `PersistentWatcherBase` (2026-12-18)

- Перенесён фикс из `origin/main` `7630e43` (`v0.0.352`):
  - `backend/prompt_builder.py`: защита от `None` в `speaker_volume` / `earcon_volume_scale` с фолбэком на глобальный `earcon_volume_scale`.
  - `backend/capabilities/ha_music_handlers.py`: фолбэк `default_media_player` → `default_music_player`.
- Полностью удалён устаревший `audioop` из `backend/audio_utils.py` (заменён на векторизованный `numpy`) и `backend/scheduler.py` (делегирован в `audio_utils.scale_pcm16`). Добавлен AST-гейт в `tests/test_10_architecture_gates.py`.
- Добавлен хук `social_video_downloader` (`backend/channels/telegram/video_downloader_hook.py`) в `TelegramContentHookRegistry`: скачивание Instagram Reels / TikTok / YouTube Shorts / VK Clips через `yt-dlp` без вызова LLM.
- Добавлен базовый класс персистентного вотчера `PersistentWatcherBase` (`backend/watchers_base.py`).
- **Тесты:** `33 passed`.


---

## Этап 6 — Унификация Live-слоя (`station_ws`, `watch_ws`, `PhraseManager`, `IntercomWatcher`) и общий HTTP-пул (2026-12-18)

- В `PorfiriyKernel` (`backend/kernel/porfiriy_kernel.py`) добавлены два общих Live-примитива:
  - `run_single_shot_live(...)` — единый одноходовый Gemini Live WebSocket с `gemini_model` → `gemini_fallback_model`. Переведены `PhraseManager.synthesize_text` (`-45` строк) и `IntercomWatcher._verify_with_gemini` (`-31` строка).
  - `execute_live_tool_batch(...)` — единый диспетчер `tool_call` с общим `chrome_semaphore`, мультимодальным `FunctionResponse.parts`, фолбэком `send_client_content` и опциональным `send_lock`. Переведены `channels/watch_ws.py` (`-42` строки) и `channels/station_ws.py` (`-40` строк) с полным сохранением realtime-таймингов, barge-in и pre-warm пула.
- `IntercomWatcher` унаследован от `PersistentWatcherBase` (`kv_key = "intercom_active_watch"`).
- В `AppContext` (`backend/app_context.py`) добавлен `borrow_http_session()` (event-loop-safe keep-alive `ManagedHttpPool`); переведены `plugins/yandex_maps.py`, `plugins/kinowatch.py`, `plugins/keenetic.py`, `plugins/homelab.py`.
- **Тесты:** `34 passed`. Готово к релизу `v1.0.0.1` (ждём команду пользователя).


---

## Этап 7 — Новый Web UI (`frontend/` → `backend/static/`) и новые системные эндпоинты (2026-12-19)

- **Новые эндпоинты бэкенда (`backend/api/system_cluster_schedules_routes.py`, `backend/big_models.py`, `backend/web_server.py`):**
  - `GET /api/system/self_check` — быстрая параллельная самодиагностика (HA, Gemini/BigModelPool, Устройства, Кластер, Плагины/MCP, Тихий режим).
  - `GET /api/activity/feed` — лента последних вызовов инструментов.
  - `GET /api/big_models/status` + `POST /api/big_models/unban` — светофор банов `BigModelPool` и ручной разбан.
  - `POST /api/backup/restore` — безопасное восстановление SQLite БД (`.db`/`.db.gz`) с проверкой `PRAGMA integrity_check` и авто-бэкапом текущей БД.
  - `GET /assets/{filename:.*}` — раздача Vite-ассетов под HA Ingress (`base: './'`).
  - Добавлен `yt-dlp>=2025.1.15` в `backend/requirements.txt`.
- **Новый Web UI (`frontend/` на Vite + Preact + HA-style CSS-переменные, gzip 23 KB JS + 2.6 KB CSS):**
  - Вертикальная боковая панель в стиле Home Assistant (сворачиваемая на ПК, выдвижной drawer на телефоне), светлая/тёмная тема, поиск `Ctrl+K`, пакетная липкая панель сохранения (`DirtyBar`), схема-ориентированные формы (`SchemaForm`) со слайдерами `−`/`+`.
  - 5 разделов: `DashboardPage` (Пульт + Self-Check + Песочница `/api/debug/turn` + Лента активности), `DevicesPage` (SSE-карточки, Drawer устройства, Станция SSH/Wi-Fi, Wear OS APK, свёрнутый блок Серверного WakeWord под будущие ESP32 на Даче), `UsersPage` (Жильцы, трекеры, фото домофона, Voiceprint, активный дом), `PluginsPage` (Плагины/MCP + Telegram-хуки + Память + Планировщик), `SystemPage` (Модели + Баны BigModelPool + Тихий режим + Промпты + Кластер + Скачать/Восстановить бэкап + Логи).
- **Тесты:** `35 passed` (включая сквозной тест нового Web UI, `self_check`, `big_models/unban`, `backup/download -> backup/restore`).
