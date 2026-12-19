# 03. Ядро и реестр функций (Kernel & Capabilities)

## Единая точка входа: `PorfiriyKernel.run_turn(TurnRequest) -> TurnResult`
Файл: [porfiriy_kernel.py](../../backend/kernel/porfiriy_kernel.py)

- Строго Gemini Live API (WebSocket `bidiGenerateContent`, `response_modalities=["AUDIO"]`).
- Кандидаты моделей: `preferred_model` → `gemini_model` → `gemini_fallback_model`.
- Цепочка отказоустойчивости:
  1. Ошибка квоты → сразу `status="quota_exceeded"` (без перебора моделей).
  2. Сбой многоходового (multi-turn) запроса с историей → повтор одним ходом, история подаётся текстом в промпт (`history_fallback_header`).
  3. Переход на резервную Live-модель.
- Инструменты: `CapabilityRegistry` через `tool_executor.execute(...)`; маркетплейсы — под `chrome_semaphore`.
- Медиа от инструментов (`on_media`) → `FunctionResponse.parts`; если не принято — fallback на `send_client_content`.
- Ключевые поля `TurnRequest`: `channel`, `user_text`, `audio_wav_bytes`/`audio_pcm16_16k`, `media_parts`, `history_messages`, `history_include_sender`, `compact_plugins`, `enable_google_search` (`None` = из опций), `allowed_tools`, `collect_audio_pcm`, `timeout_s`, коллбеки `on_*`, `should_terminate_after_tool` (досрочное завершение, если карточка уже отправлена в чат).
- `TurnResult`: `status`, `reply_text` (после ITN), `raw_reply_text`, `input_transcript`, `audio_pcm_24k`, `executed_tools`, `tool_executed`, `early_terminated`, `model_used`, `error`.

## Кто вызывает ядро
| Канал | Файл |
|---|---|
| Telegram (свободный текст и медиа) | `channels/telegram/gateway.py` |
| Планировщик `ai_prompt` | `scheduler.py` |
| Делегирование между домами | `cluster_manager.py` (`allow_cluster_delegate=False`) |
| Debug HTTP | `api/debug_and_legacy_routes.py` → `POST /api/debug/turn` |
| Станция / часы | `channels/station_ws.py`, `channels/watch_ws.py` (потоковый Live-цикл + `PorfiriyKernel.execute_live_tool_batch` с общим `chrome_semaphore` и `FunctionResponse.parts` fallback) |
| Озвучка фраз / Домофон | `phrase_manager.py`, `intercom_watcher.py` → `PorfiriyKernel.run_single_shot_live` |

## CapabilityRegistry (`backend/capabilities/`)
- `declarations.py` — схемы нативных инструментов.
- `*_handlers.py` — обработчики: HA/музыка, планировщик, поиск/BigModel, зрение/домофон.
- `registry.py` — диспетчер: нативные инструменты + `PluginRegistry` (11 встроенных плагинов + MCP).
- `tool_executor.py` — тонкий фасад для обратной совместимости.

### Как добавить новый инструмент
1. Схема → `capabilities/declarations.py` (или `get_tool_specs()` плагина).
2. Обработчик → подходящий `*_handlers.py` (или `execute_tool` плагина).
3. Тест → `tests/`. Больше ничего регистрировать не нужно.

## BigModelPool — вспомогательный слой, не замена Live
`ask_big_model`, факт-чекинг `web_search`, Context Gate (сжатие ответов >4000 символов), `homelab_investigate`, ITN-фолбэк, vision-фолбэк в Telegram.
