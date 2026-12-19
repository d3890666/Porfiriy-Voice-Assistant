# База Знаний проекта «Порфирий» (Porfiriy Living Knowledge Base)

> **Назначение:** Единая точка быстрого входа в архитектуру, модули, протоколы, инварианты и тесты голосового ассистента «Порфирий» (Home Assistant Add-on). Ведётся синхронно с кодом, чтобы любой разработчик или ИИ-агент ориентировался в проекте за секунды без полного перечитывания исходников.

---

## Навигация по Базе Знаний (`docs/kb/`)

1. **[00_INDEX.md](./00_INDEX.md)** — Карта целевой архитектуры (Единая воронка 2-модельного пайплайна), структура пакетов и ключевые точки входа.
2. **[01_ACTIVE_VS_RETIRED_MATRIX.md](./01_ACTIVE_VS_RETIRED_MATRIX.md)** — Матрица всех функций проекта: живой функционал, привязка к автотестам `tests/`, целевые модули и реестр удалённых рудиментов (Quasar Bridge, ESP32/DLNA, PC Streamer).
3. **[02_REFACTORING_LOG.md](./02_REFACTORING_LOG.md)** — Журнал этапов рефакторинга (`old -> new` маппинг модулей и классов, метрики покрытия автотестами, журнал решений).
4. **[../AUDIO_AND_MEDIA_ARCHITECTURE.md](../AUDIO_AND_MEDIA_ARCHITECTURE.md)** — Железные инварианты звука, громкости и разделения каналов ALSA `Master` / `Music` на Яндекс Станции 2.
5. **[../CURRENT_ARCHITECTURE.md](../CURRENT_ARCHITECTURE.md)** и **[../CURRENT_CONTRACTS_AND_INVENTORY.md](../CURRENT_CONTRACTS_AND_INVENTORY.md)** — Полный исторический слепок дорефакторинговой системы `v0.0.351` (все 56 файлов, 966 функций, 131 роут, 15 таблиц БД, 51 инструмент).

---

## Карта архитектуры: Единый 2-модельный пайплайн

1. **Тонкие адаптеры каналов (`Channels / Transports`)** — отвечают *исключительно* за физический транспорт ввода/вывода:
   - **Яндекс Станция 2 (Native `stationd`)** — бинарно-текстовый WS `:8765` (16 кГц вход / 24 кГц выход, локальный ONNX WakeWord + Silero VAD + Barge-in, LED `/dev/fb0`, ALSA `Master=62%` vs `Music 10..100%`) + управление по SSH `:2222` (`AirPlay` ↔ `Squeezelite`, Wi-Fi `wpa_supplicant`, `disable_alice`).
   - **Часы Pixel Watch 2 / Wear OS (`v1.0.5`)** — WS `:8765` (атомарный WAV / потоковый PCM, живые `text_delta` с русским ITN, кнопка `send_to_tg`, профили Москва/Дача, WebSocket OTA APK).
   - **Telegram Gateway** — имеет 3 маршрута:
     1. *Прямой кодовый контур (0 токенов LLM)*: кнопочное меню `/menu`, `/home`, `/jobs`, `/quiet`, `/status`, `/backup`, `/memory` + коллбэки `tg_approvals` и персистентные кнопки карточек `tg_actions`.
     2. *Расширяемый конвейер медиа-хуков (`TelegramAttachmentHooks`)*: чистая транскрибация пересланных чужих голосовых сообщений с автором (и точка расширения под загрузчики видео/Reels).
     3. *Диалоговый контур*: свободный текст, голосовые, кружочки, фото, видео и reply-треды уходят в единую точку входа `PorfiriyKernel`.
   - **Фоновые триггеры (`SchedulerEngine` / `Cluster Delegate` / `Debug HTTP`)** — `ai_prompt`-задачи планировщика и междомовые запросы `delegate_to_home` входят в ту же единую точку `PorfiriyKernel`.

2. **Единая точка входа: `PorfiriyKernel.run_turn(TurnRequest)` (Пул Gemini Live API)**:
   - Строго WebSocket `bidiGenerateContent` (`response_modalities=["AUDIO"]` + `output_audio_transcription`).
   - Свой список доступных Live-моделей (`gemini_model` -> `gemini_fallback_model`, плюс `gemini_dialogue_model` для многоходовой беседы по `set_dialogue_mode` и Pre-Warmed WS пул когда кто-то дома вне тихого режима).
   - Принимает `TurnRequest` из любого канала, видит контекст (спикер по `Voiceprint`/чату, комната, активный дом Москва/Дача, история) и **единый список доступных функций** из `CapabilityRegistry`, самостоятельно ветвя решение задачи.

3. **Единый бездубльный реестр функций (`CapabilityRegistry`) + Пул Больших моделей (`BigModelPool`)**:
   - Каждая функция (системная, Home Assistant / Music Assistant / Камеры PTZ, 11 встроенных плагинов, внешние Streamable HTTP MCP) зарегистрирована **один раз** (схема + хэндлер + политика безопасности `Voiceprint -> TelegramApprovalManager` + доставка медиа `FunctionResponse.parts` / карточек `rich_results`).
   - **`BigModelPool`** (свой приоритетный список больших моделей с ротацией ключей и 4-часовым персистентным health/ban в SQLite) вызывается везде, где задача сложнее простого действия:
     - `ask_big_model` (по решению Live-модели);
     - `web_search` (фактчекинг и вёрстка поверх Serper с фолбэком);
     - `Context Gate` (автосжатие ответов MCP/почты/юзерботов >4000 символов под вопрос);
     - `homelab_investigate` (многошаговый разбор логов);
     - фолбэк сложного склонения русских числительных в `text_formatter.py`.


---

## Документы после рефакторинга
- [03_KERNEL_AND_CAPABILITIES.md](./03_KERNEL_AND_CAPABILITIES.md) — ядро, реестр функций, как добавить инструмент.
- [04_CHANNELS_AND_PROTOCOLS.md](./04_CHANNELS_AND_PROTOCOLS.md) — Станция, часы, Telegram (+ хуки), кластер, порты.
- [05_HTTP_API_FOR_NEW_WEB_UI.md](./05_HTTP_API_FOR_NEW_WEB_UI.md) — все HTTP-маршруты по модулям (генерируется).
- `kb_manifest.json` — машинная карта модулей/классов/функций/маршрутов. Обновить: `python tools/kb_index.py build`.
