# 06. Дальнейший план (подготовка релиза v1.0.0.1)

> Порядок: сначала полностью доделываем бэкенд и прогоняем все автотесты локально → затем выкатываем релиз `v1.0.0.1` (канарейка Дача → Москва) и тестируем вживую → затем делаем новый Web UI.

## 1. Подготовка бэкенда локально (до деплоя)
- [x] Перенести фикс `v0.0.352` (`7630e43`): защита от `None` в `prompt_builder.py` и `default_media_player` в `ha_music_handlers.py`.
- [x] Заменить устаревший `audioop` в `audio_utils.py` и `scheduler.py` на `numpy` (совместимость с Python 3.13+, 0 предупреждений).
- [x] Добавить Telegram-хук скачивания видео по ссылке (Instagram / TikTok / YouTube Shorts / VK Clips через `yt-dlp`) в `TelegramContentHookRegistry`.
- [x] Вынести общий базовый класс персистентного вотчера (`watchers_base.py` / `PersistentWatcherBase`) и перевести на него `IntercomWatcher`.
- [x] Унифицировать Live-слой `PorfiriyKernel` (`run_single_shot_live` + `execute_live_tool_batch`): перевести `PhraseManager.synthesize_text`, `IntercomWatcher._verify_with_gemini`, `channels/watch_ws.py` и `channels/station_ws.py` на общий контур выполнения инструментов, `chrome_semaphore` и мультимодального `FunctionResponse.parts` + fallback.
- [x] Перевести HTTP-плагины (`yandex_maps`, `kinowatch`, `keenetic`, `homelab`) на общий HTTP-пул `AppContext` (`borrow_http_session`).
- [ ] **Music Assistant MCP:** подключить нативный MCP-сервер Music Assistant (вместо/поверх ручных вызовов HA-сервисов `music_assistant.*`) через `mcp_client` (`mcp.music_assistant`).

## 2. Релиз v1.0.0.1 и живое тестирование
- Поднять версию (`config.yaml` → `1.0.0.1`, cache-buster в `index.html`) → push в `main`.
- Канарейка: сначала Дача (без колонок), затем Москва; проверка логов, Telegram, Станции, часов, планировщика, кластера.
- Откат: старый код под новым номером (`1.0.0.2`) или восстановление HA-бэкапа (схема БД не менялась, бэкапы до рефакторинга сохранены).

## 3. Новый Web UI
- [x] Реализован с нуля в `frontend/` (Vite + Preact + HA-style вертикальная панель + SchemaForm + Self-Check + восстановление бэкапа + светофор банов BigModelPool) и собран в `backend/static/`.
- [ ] После живой проверки `v1.0.0.1` — удалить `backend/api/debug_and_legacy_routes.py` (кроме `POST /api/debug/turn`).
- [ ] Прошивку ESP32 переписать под новую архитектуру, когда появятся микрофоны на Даче.

## Правило
Каждый этап: `pytest tests/` зелёные → `python tools/kb_index.py build` → запись в `02_REFACTORING_LOG.md`.
