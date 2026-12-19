# Porfiriy Voice Assistant (`v0.0.351`) — Полный реестр контрактов, таблиц, роутов, тулов и функций (Zero-Loss Checklist)

> Автоматически верифицированный слепок всех внешних и внутренних контрактов проекта (без `backend/static/*`) для контроля 100% сохранности функционала при рефакторинге.

# Deterministic Ground-Truth Registries (100% Exact from Source)

## 1. Add-on Packaging (`config.yaml`)
```yaml
name: "Porfiriy Voice Assistant"
description: "Voice Assistant proxy bridge for Gemini Live API and Home Assistant Assist Pipeline"
version: "0.0.351"

slug: "porfiriy_voice_assistant"
init: false
arch:
  - aarch64
  - amd64
startup: application
boot: auto
hassio_api: true
homeassistant_api: true
ingress: true
ingress_port: 8099
panel_icon: "mdi:microphone-message"
panel_title: "Порфирий"
services:
  - "mqtt:want"
map:
  - share:rw
  - config:rw
options:
  mqtt_host: ""
  mqtt_port: 1883
  mqtt_username: ""
  mqtt_password: ""
  debug_mode: true
  debug_audio: false
schema:
  mqtt_host: "str?"
  mqtt_port: "int?"
  mqtt_username: "str?"
  mqtt_password: "str?"
  debug_mode: bool
  debug_audio: bool
ports:
  8765/tcp: 8765
  8000/tcp: 8000
ports_description:
  8765/tcp: "WebSocket Audio Server"
  8000/tcp: "OpenAI API Gateway (Quasar Bridge)"
```

## 2. Database Tables, Sync Constants & `KV_SCOPE_REGISTRY` (`backend/db.py`)
- `SYNC_PROTOCOL_VERSION = 1`
- `SEED_EPOCH = "1970-01-01T00:00:00+00:00"`

### `KV_SCOPE_REGISTRY`
- `"digest_cursors": "shared",`
- `"cluster_user_homes": "shared",`
- `"cluster_desired_primary": "shared",`
- `"cluster_shared_brain_options": "shared",`
- `"big_models_health_v1": "local",`
- `"homelab_watchdog_state": "local",`
- `"cluster_sync_cursors": "local",`
- `"intercom_active_watch": "local",`

### SQLite `CREATE TABLE` Statements
- **`schema_migrations`**: `version INTEGER PRIMARY KEY`; `applied_at TEXT NOT NULL`
- **`users`**: `id TEXT PRIMARY KEY`; `name TEXT NOT NULL`; `gender TEXT DEFAULT 'unknown'`; `voice_notes TEXT DEFAULT ''`; `persona_notes TEXT DEFAULT ''`; `voice_embedding BLOB DEFAULT NULL`; `is_active INTEGER DEFAULT 1`; `created_at TEXT NOT NULL`; `updated_at TEXT NOT NULL`
- **`user_channels`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `user_id TEXT REFERENCES users(id) ON DELETE CASCADE`; `channel_type TEXT NOT NULL`; `channel_value TEXT NOT NULL`; `label TEXT DEFAULT ''`; `is_primary INTEGER DEFAULT 1`; `UNIQUE(user_id, channel_type, channel_value)`
- **`tool_providers`**: `id TEXT PRIMARY KEY`; `kind TEXT NOT NULL`; `title TEXT NOT NULL`; `description TEXT DEFAULT ''`; `enabled INTEGER DEFAULT 0`; `config_json TEXT DEFAULT '{}'`; `cached_tools_json TEXT DEFAULT '[]'`; `last_sync_at TEXT`; `status TEXT DEFAULT 'idle'`; `last_error TEXT DEFAULT ''`; `created_at TEXT NOT NULL`; `updated_at TEXT NOT NULL`
- **`provider_accounts`**: `id TEXT PRIMARY KEY`; `provider_id TEXT NOT NULL REFERENCES tool_providers(id) ON DELETE CASCADE`; `owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL`; `label TEXT NOT NULL`; `credentials_json TEXT DEFAULT '{}'`; `settings_json TEXT DEFAULT '{}'`; `enabled INTEGER DEFAULT 1`; `status TEXT DEFAULT 'idle'`; `last_error TEXT DEFAULT ''`; `created_at TEXT NOT NULL`; `updated_at TEXT NOT NULL`
- **`memory_items`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL`; `kind TEXT NOT NULL`; `list_name TEXT DEFAULT ''`; `title TEXT DEFAULT ''`; `content TEXT NOT NULL`; `tags TEXT DEFAULT ''`; `priority INTEGER DEFAULT 1`; `is_pinned INTEGER DEFAULT 0`; `status TEXT DEFAULT 'active'`; `expires_at TEXT`; `created_at TEXT NOT NULL`; `updated_at TEXT NOT NULL`; `last_accessed_at TEXT`; `access_count INTEGER DEFAULT 0`
- **`memory_cleanup_log`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `run_at TEXT NOT NULL`; `expired_count INTEGER DEFAULT 0`; `archived_count INTEGER DEFAULT 0`; `merged_count INTEGER DEFAULT 0`; `summary TEXT DEFAULT ''`
- **`scheduled_jobs`**: `id TEXT PRIMARY KEY`; `job_type TEXT NOT NULL`; `title TEXT DEFAULT ''`; `owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL`; `cron_or_run_at TEXT NOT NULL`; `payload_json TEXT DEFAULT '{}'`; `trigger_json TEXT DEFAULT '{}'`; `action_json TEXT DEFAULT '{}'`; `state_json TEXT DEFAULT '{}'`; `notify_channel TEXT DEFAULT ''`; `quiet_hours TEXT DEFAULT ''`; `one_shot INTEGER DEFAULT 0`; `enabled INTEGER DEFAULT 1`; `status TEXT DEFAULT 'active'`; `last_run_at TEXT`; `next_run_at TEXT`; `last_status TEXT DEFAULT ''`; `last_error TEXT DEFAULT ''`; `consecutive_errors INTEGER DEFAULT 0`; `created_at TEXT DEFAULT ''`; `updated_at TEXT DEFAULT ''`
- **`job_runs`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `job_id TEXT NOT NULL REFERENCES scheduled_jobs(id) ON DELETE CASCADE`; `started_at TEXT NOT NULL`; `duration_ms INTEGER DEFAULT 0`; `status TEXT NOT NULL`; `summary TEXT DEFAULT ''`; `error TEXT DEFAULT ''`
- **`tool_audit_log`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `ts TEXT NOT NULL`; `provider_id TEXT`; `tool_name TEXT NOT NULL`; `speaker_user_id TEXT`; `device_mac TEXT`; `args_preview TEXT DEFAULT ''`; `status TEXT NOT NULL`; `duration_ms INTEGER DEFAULT 0`; `error TEXT DEFAULT ''`
- **`rich_results`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `kind TEXT NOT NULL`; `topic TEXT DEFAULT ''`; `query TEXT DEFAULT ''`; `html_text TEXT NOT NULL`; `plain_text TEXT DEFAULT ''`; `device_mac TEXT DEFAULT ''`; `created_at TEXT NOT NULL`
- **`tg_card_actions`**: `id TEXT PRIMARY KEY`; `action_type TEXT NOT NULL`; `payload_json TEXT NOT NULL`; `owner_user_id TEXT DEFAULT 'family'`; `chat_id TEXT DEFAULT ''`; `status TEXT DEFAULT 'active'`; `created_at TEXT NOT NULL`; `expires_at TEXT NOT NULL`
- **`dialogue_messages`**: `id INTEGER PRIMARY KEY AUTOINCREMENT`; `channel TEXT NOT NULL`; `scope_id TEXT NOT NULL`; `external_msg_id INTEGER`; `reply_to_msg_id INTEGER`; `role TEXT NOT NULL`; `sender_name TEXT DEFAULT ''`; `text TEXT NOT NULL`; `is_ephemeral INTEGER DEFAULT 0`; `created_at TEXT NOT NULL`
- **`kv_store`**: `key TEXT PRIMARY KEY`; `value_json TEXT NOT NULL`; `updated_at TEXT NOT NULL`

## 3. HTTP & WebSocket Routes (`backend/web_server.py` & `backend/openai_service.py`)
- `web_server.py:L116`: `self.app.router.add_get("/", self.handle_index)`
- `web_server.py:L117`: `self.app.router.add_get("/api/devices", self.handle_get_devices)`
- `web_server.py:L118`: `self.app.router.add_post("/api/devices/yandex/add", self.handle_add_yandex_station)`
- `web_server.py:L119`: `self.app.router.add_get("/api/quasar/config", self.handle_get_quasar_config)`
- `web_server.py:L120`: `self.app.router.add_post("/api/quasar/config", self.handle_save_quasar_config)`
- `web_server.py:L121`: `self.app.router.add_get("/api/quasar/version", self.handle_get_quasar_version)`
- `web_server.py:L122`: `self.app.router.add_post("/api/quasar/update", self.handle_update_quasar)`
- `web_server.py:L123`: `self.app.router.add_post("/api/quasar/squeezelite", self.handle_quasar_squeezelite)`
- `web_server.py:L124`: `self.app.router.add_post("/api/quasar/airplay", self.handle_quasar_airplay)`
- `web_server.py:L125`: `self.app.router.add_post("/api/station/alice_state", self.handle_station_alice_state)`
- `web_server.py:L126`: `self.app.router.add_post("/api/station/airplay_state", self.handle_station_airplay_state)`
- `web_server.py:L127`: `self.app.router.add_get("/api/quasar/extract-ha-keywords", self.handle_extract_ha_keywords)`
- `web_server.py:L128`: `self.app.router.add_post("/api/quasar/test-route", self.handle_quasar_test_route)`
- `web_server.py:L129`: `self.app.router.add_delete("/api/devices/{mac}", self.handle_delete_device)`
- `web_server.py:L130`: `self.app.router.add_post("/api/devices/{mac}/config", self.handle_device_config)`
- `web_server.py:L131`: `self.app.router.add_post("/api/devices/bulk_config", self.handle_bulk_config)`
- `web_server.py:L132`: `self.app.router.add_post("/api/devices/{mac}/beep", self.handle_device_beep)`
- `web_server.py:L133`: `self.app.router.add_post("/api/devices/{mac}/reboot", self.handle_device_reboot)`
- `web_server.py:L134`: `self.app.router.add_post("/api/devices/{mac}/wake", self.handle_device_wake)`
- `web_server.py:L135`: `self.app.router.add_post("/api/devices/{mac}/stop", self.handle_device_stop)`
- `web_server.py:L136`: `self.app.router.add_get("/api/areas", self.handle_get_areas)`
- `web_server.py:L137`: `self.app.router.add_get("/api/media_players", self.handle_get_media_players)`
- `web_server.py:L138`: `self.app.router.add_get("/api/global", self.handle_get_global)`
- `web_server.py:L139`: `self.app.router.add_post("/api/global", self.handle_set_global)`
- `web_server.py:L140`: `self.app.router.add_get("/api/intercom_watch", self.handle_get_intercom_watch)`
- `web_server.py:L141`: `self.app.router.add_post("/api/intercom_watch", self.handle_post_intercom_watch)`
- `web_server.py:L142`: `self.app.router.add_post("/api/models/refresh", self.handle_refresh_models)`
- `web_server.py:L143`: `self.app.router.add_post("/api/phrases/regenerate", self.handle_regenerate_phrases)`
- `web_server.py:L144`: `self.app.router.add_get("/api/phrases/status", self.handle_phrases_status)`
- `web_server.py:L145`: `self.app.router.add_get("/api/firmware/info", self.handle_firmware_info)`
- `web_server.py:L146`: `self.app.router.add_get("/api/watch/apk/info", self.handle_watch_apk_info)`
- `web_server.py:L147`: `self.app.router.add_get("/api/watch/apk/download", self.handle_watch_apk_download)`
- `web_server.py:L148`: `self.app.router.add_post("/api/devices/{mac}/ota", self.handle_device_ota)`
- `web_server.py:L149`: `self.app.router.add_post("/api/devices/bulk_ota", self.handle_bulk_ota)`
- `web_server.py:L150`: `self.app.router.add_post("/api/devices/{mac}/mic_test/start", self.handle_mic_test_start)`
- `web_server.py:L151`: `self.app.router.add_get("/api/devices/{mac}/mic_test/audio", self.handle_mic_test_audio)`
- `web_server.py:L152`: `self.app.router.add_get("/api/devices/{mac}/mic_test/status", self.handle_mic_test_status)`
- `web_server.py:L153`: `self.app.router.add_get("/api/devices/{mac}/last_utterance/audio", self.handle_last_utterance_audio)`
- `web_server.py:L154`: `self.app.router.add_get("/api/devices/{mac}/last_utterance/status", self.handle_last_utterance_status)`
- `web_server.py:L155`: `self.app.router.add_get("/api/events", self.handle_events)`
- `web_server.py:L156`: `self.app.router.add_get("/api/ww_monitor", self.handle_ww_monitor)`
- `web_server.py:L157`: `self.app.router.add_get("/api/ww_captures", self.handle_get_ww_captures)`
- `web_server.py:L158`: `self.app.router.add_get("/api/ww_captures/archive", self.handle_download_ww_captures_archive)`
- `web_server.py:L159`: `self.app.router.add_get("/api/ww_captures/clip/{filename}", self.handle_get_ww_capture_clip)`
- `web_server.py:L160`: `self.app.router.add_delete("/api/ww_captures/clip/{filename}", self.handle_delete_ww_capture_clip)`
- `web_server.py:L161`: `self.app.router.add_delete("/api/ww_captures", self.handle_clear_ww_captures)`
- `web_server.py:L162`: `self.app.router.add_get("/static/{filename:.*}", self.handle_static)`
- `web_server.py:L164`: `self.app.router.add_get("/api/virtual/{mac}/response.wav", self.handle_virtual_response_wav)`
- `web_server.py:L165`: `self.app.router.add_post("/api/virtual/upload_model", self.handle_upload_ww_model)`
- `web_server.py:L166`: `self.app.router.add_patch("/api/devices/{mac}/streamer_config", self.handle_streamer_config)`
- `web_server.py:L168`: `self.app.router.add_get("/api/earcons/catalog", self.handle_earcons_catalog)`
- `web_server.py:L169`: `self.app.router.add_get("/api/earcons/preview/{category}/{preset}", self.handle_earcon_preview)`
- `web_server.py:L170`: `self.app.router.add_post("/api/devices/{mac}/play_earcon", self.handle_device_play_earcon)`
- `web_server.py:L171`: `self.app.router.add_get("/api/station/{mac}/native_status", self.handle_station_native_status)`
- `web_server.py:L172`: `self.app.router.add_post("/api/station/{mac}/toggle_alice", self.handle_station_toggle_alice)`
- `web_server.py:L173`: `self.app.router.add_post("/api/station/{mac}/stationd", self.handle_station_control_stationd)`
- `web_server.py:L174`: `self.app.router.add_post("/api/station/{mac}/upload_model", self.handle_station_upload_model)`
- `web_server.py:L175`: `self.app.router.add_post("/api/station/{mac}/dump_mic", self.handle_station_dump_mic)`
- `web_server.py:L176`: `self.app.router.add_get("/api/station/{mac}/wifi", self.handle_station_wifi_get)`
- `web_server.py:L177`: `self.app.router.add_post("/api/station/{mac}/wifi", self.handle_station_wifi_save)`
- `web_server.py:L178`: `self.app.router.add_delete("/api/station/{mac}/wifi", self.handle_station_wifi_delete)`
- `web_server.py:L180`: `self.app.router.add_get("/api/users", self.handle_get_users)`
- `web_server.py:L182`: `self.app.router.add_get("/api/cluster/status", self.handle_cluster_status)`
- `web_server.py:L183`: `self.app.router.add_get("/api/cluster/ha_location", self.handle_cluster_ha_location)`
- `web_server.py:L184`: `self.app.router.add_get("/api/backup/download", self.handle_backup_download)`
- `web_server.py:L185`: `self.app.router.add_post("/api/cluster/sync_now", self.handle_cluster_sync_now)`
- `web_server.py:L186`: `self.app.router.add_post("/api/cluster/set_user_home", self.handle_cluster_set_user_home)`
- `web_server.py:L187`: `self.app.router.add_get("/api/cluster/health", self.handle_cluster_p2p_health)`
- `web_server.py:L188`: `self.app.router.add_post("/api/cluster/sync", self.handle_cluster_p2p_sync)`
- `web_server.py:L189`: `self.app.router.add_post("/api/cluster/delegate", self.handle_cluster_p2p_delegate)`
- `web_server.py:L190`: `self.app.router.add_post("/api/cluster/tg_message", self.handle_cluster_p2p_tg_message)`
- `web_server.py:L191`: `self.app.router.add_post("/api/users", self.handle_save_user)`
- `web_server.py:L192`: `self.app.router.add_get("/api/ha/trackers", self.handle_get_ha_trackers)`
- `web_server.py:L193`: `self.app.router.add_delete("/api/users/{user_id}", self.handle_delete_user)`
- `web_server.py:L194`: `self.app.router.add_get("/api/users/{user_id}/photos", self.handle_get_user_photos)`
- `web_server.py:L195`: `self.app.router.add_post("/api/users/{user_id}/photos", self.handle_upload_user_photo)`
- `web_server.py:L196`: `self.app.router.add_get("/api/users/{user_id}/photos/{filename}", self.handle_get_user_photo_file)`
- `web_server.py:L197`: `self.app.router.add_delete("/api/users/{user_id}/photos/{filename}", self.handle_delete_user_photo)`
- `web_server.py:L198`: `self.app.router.add_get("/api/users/{user_id}/voice", self.handle_get_user_voice)`
- `web_server.py:L199`: `self.app.router.add_post("/api/users/{user_id}/voice", self.handle_upload_user_voice)`
- `web_server.py:L200`: `self.app.router.add_delete("/api/users/{user_id}/voice/{filename}", self.handle_delete_user_voice)`
- `web_server.py:L201`: `self.app.router.add_post("/api/family/channels", self.handle_save_family_channels)`
- `web_server.py:L202`: `self.app.router.add_get("/api/providers", self.handle_get_providers)`
- `web_server.py:L203`: `self.app.router.add_post("/api/providers", self.handle_save_provider)`
- `web_server.py:L204`: `self.app.router.add_post("/api/providers/{provider_id}/toggle", self.handle_toggle_provider)`
- `web_server.py:L205`: `self.app.router.add_post("/api/providers/{provider_id}/sync_tools", self.handle_sync_provider_tools)`
- `web_server.py:L206`: `self.app.router.add_post("/api/providers/builtin.telegram_bot/test", self.handle_test_telegram_bot)`
- `web_server.py:L207`: `self.app.router.add_post("/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/start", self.handle_tg_userbot_auth_start)`
- `web_server.py:L208`: `self.app.router.add_post("/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/verify", self.handle_tg_userbot_auth_verify)`
- `web_server.py:L209`: `self.app.router.add_post("/api/providers/builtin.max_userbot/accounts/{account_id}/auth/qr", self.handle_max_account_qr_start)`
- `web_server.py:L210`: `self.app.router.add_get("/api/providers/builtin.max_userbot/accounts/{account_id}/auth/status", self.handle_max_account_auth_status)`
- `web_server.py:L211`: `self.app.router.add_post("/api/providers/builtin.mail_imap/accounts/{account_id}/test", self.handle_mail_imap_test)`
- `web_server.py:L212`: `self.app.router.add_post("/api/providers/builtin.keenetic/test", self.handle_test_keenetic)`
- `web_server.py:L213`: `self.app.router.add_post("/api/providers/builtin.kinowatch/auth/start", self.handle_kinowatch_auth_start)`
- `web_server.py:L214`: `self.app.router.add_post("/api/providers/builtin.kinowatch/auth/poll", self.handle_kinowatch_auth_poll)`
- `web_server.py:L215`: `self.app.router.add_post("/api/providers/builtin.kinowatch/folders", self.handle_kinowatch_folders)`
- `web_server.py:L216`: `self.app.router.add_post("/api/providers/builtin.yandex_maps/test", self.handle_test_yandex_maps)`
- `web_server.py:L217`: `self.app.router.add_post("/api/providers/builtin.homelab/test", self.handle_test_homelab)`
- `web_server.py:L218`: `self.app.router.add_post("/api/providers/builtin.max_userbot/qr", self.handle_max_qr_auth)`
- `web_server.py:L219`: `self.app.router.add_post("/api/providers/{provider_id}/accounts", self.handle_save_provider_account)`
- `web_server.py:L220`: `self.app.router.add_delete("/api/providers/accounts/{account_id}", self.handle_delete_provider_account)`
- `web_server.py:L221`: `self.app.router.add_delete("/api/providers/{provider_id}", self.handle_delete_provider)`
- `web_server.py:L222`: `self.app.router.add_get("/api/tools/audit", self.handle_get_tools_audit)`
- `web_server.py:L223`: `self.app.router.add_post("/api/big_models/test", self.handle_test_big_model)`
- `web_server.py:L224`: `self.app.router.add_post("/api/web_search/test", self.handle_test_web_search)`
- `web_server.py:L225`: `self.app.router.add_get("/api/memory", self.handle_get_memory)`
- `web_server.py:L226`: `self.app.router.add_post("/api/memory", self.handle_add_memory)`
- `web_server.py:L227`: `self.app.router.add_post("/api/memory/cleanup", self.handle_cleanup_memory)`
- `web_server.py:L228`: `self.app.router.add_patch("/api/memory/{item_id}", self.handle_patch_memory)`
- `web_server.py:L229`: `self.app.router.add_delete("/api/memory/{item_id}", self.handle_delete_memory)`
- `web_server.py:L231`: `self.app.router.add_get("/api/schedules", self.handle_get_schedules)`
- `web_server.py:L232`: `self.app.router.add_post("/api/schedules", self.handle_create_schedule)`
- `web_server.py:L233`: `self.app.router.add_patch("/api/schedules/{job_id}", self.handle_patch_schedule)`
- `web_server.py:L234`: `self.app.router.add_delete("/api/schedules/{job_id}", self.handle_delete_schedule)`
- `web_server.py:L235`: `self.app.router.add_post("/api/schedules/{job_id}/toggle", self.handle_toggle_schedule)`
- `web_server.py:L236`: `self.app.router.add_post("/api/schedules/{job_id}/run", self.handle_run_schedule)`
- `web_server.py:L237`: `self.app.router.add_get("/api/schedules/{job_id}/runs", self.handle_get_schedule_runs)`
- `web_server.py:L239`: `self.app.router.add_get("/api/quiet_mode/candidates", self.handle_get_quiet_candidates)`
- `web_server.py:L240`: `self.app.router.add_get("/api/quiet_mode/status", self.handle_get_quiet_status)`
- `web_server.py:L241`: `self.app.router.add_get("/api/logs", self.handle_get_logs)`
- `web_server.py:L242`: `self.app.router.add_get("/api/logs/download", self.handle_download_logs)`
- `web_server.py:L243`: `self.app.router.add_get("/api/camera/snapshot/{entity_id}", self.handle_camera_snapshot)`
- `openai_service.py:L195`: `app.router.add_options("/v1/chat/completions", self.handle_options)`
- `openai_service.py:L196`: `app.router.add_post("/v1/chat/completions", self.handle_chat_completions)`
- `openai_service.py:L197`: `app.router.add_options("/chat/completions", self.handle_options)`
- `openai_service.py:L198`: `app.router.add_post("/chat/completions", self.handle_chat_completions)`
- `openai_service.py:L200`: `app.router.add_options("/v1/models", self.handle_options)`
- `openai_service.py:L201`: `app.router.add_get("/v1/models", self.handle_get_models)`
- `openai_service.py:L202`: `app.router.add_options("/models", self.handle_options)`
- `openai_service.py:L203`: `app.router.add_get("/models", self.handle_get_models)`

## 4. Native Gemini Live Tool Declarations (`backend/gemini_client.py`)
1. **`call_ha_service`** (`L280`): Control Home Assistant entities (`domain`, `service`, `entity_id`, `parameters`, `position`, `temperature`, `hvac_mode`, `percentage`, `volume_level`). Includes `moscow_transport.get_arrivals` / `wake_up`, PTZ `select.select_option` / `button.press`.
2. **`get_ha_state`** (`L302`): Read live state & attributes of an HA entity (`entity_id`).
3. **`search_music_assistant`** (`L313`): Search Music Assistant catalog (`name`, `artist`, `media_type` in `artist|album|track|playlist|radio`).
4. **`play_music_assistant`** (`L341`): Start playback on MA player (`uri`, `media_type`, `radio_mode`, `player`).
5. **`schedule_create`** (`L356`): Create persistent timer/reminder/cron/HA-trigger job (`title`, `trigger_type`, `action_type`, `delay_seconds`, `run_at`, `every_minutes`, `cron_expr`, `entity_id`, `to_state`, `above`, `below`, `attribute`, `for_seconds`, `conditions_json`, `tool_name` in `alarm_chime|voice_announce|send_to_telegram|call_ha_service`, `voice_text`, `telegram_target`, `telegram_text`, `ha_domain`, `ha_service`, `ha_entity_id`, `tool_args_json`, `prompt`, `allowed_tools`, `owner_user_id`, `notify_channel`, `quiet_hours`, `one_shot`).
6. **`schedule_list`** (`L415`): List persistent scheduled jobs/radars/timers (`status` in `active|paused|paused_error|completed`).
7. **`schedule_manage`** (`L426`): Manage existing scheduled job (`operation` in `pause|resume|delete|run_now|update`, `query`, plus optional updated fields).
8. **`bus_watch`** (`L447`): Universal on-demand `moscow_transport` arrival watcher (`action` in `start|extend|stop|status`, `stop`, `route`, `lead_minutes`=4, `duration_minutes`=30, `allow_in_quiet`=True).
9. **`set_assistant_audio`** (`L469`): Adjust Porfiriy's own voice or earcon/shimmer volume (`target` in `voice|earcons`, `action` in `up|down|set`, `level`), decoupled from music volume.
10. **`inspect_camera`** (`L495`): Capture 1–5 frames from HA camera (`entity_id`, `question`, `frames`, `delay_seconds`, `send_to_tg`, `tg_target`, `identify_people`) and pass JPEGs natively via `FunctionResponse.parts`.
11. **`intercom_watch`** (`L529`): Smart intercom stream face watcher (`action` in `start|stop|status`, `duration_minutes`=15, `delay_seconds`, `target_person`, `dry_run`).
12. **`set_dialogue_mode`** (`L551`): Multi-turn follow-up control (`mode` in `conversation|clarify_once|end`).
13. **`ask_big_model`** (`L578`, conditional on `big_models_enabled`): Delegate complex reasoning/summarization to `BigModelPool` (`task`, `context`).
14. **`get_domain_instructions`** (`L600`): Progressive Disclosure loader for full plugin/MCP instructions (`domain`, e.g., `mcp.marketplaces`, `builtin.mail_imap`, `builtin.kinowatch`, `builtin.keenetic`, `builtin.yandex_maps`).
15. **`web_search`** (`L618`, conditional on `serper_api_key` / `web_search_model` / `big_models_enabled`): Web search & fact-checking (`query`, `mode` in `fact|recipe|cocktail`) with HTML card caching/delivery.
*(Plus dynamic tools from `plugin_registry_singleton.get_active_tool_specs()` and optional `types.GoogleSearch()` grounding).*


## 5. Builtin Plugins & Their Tools (`backend/plugins/*.py`)
- **`backend/plugins/digest.py`** (provider_id=['builtin.digest']): tools=['digest_run', 'digest_configure']
- **`backend/plugins/homelab.py`** (provider_id=['builtin.homelab']): tools=['homelab_status', 'homelab_diagnose_internet', 'homelab_investigate', 'homelab_action', 'homelab_watchdog_tick']
- **`backend/plugins/keenetic.py`** (provider_id=['builtin.keenetic']): tools=['keenetic_list_groups', 'keenetic_check_domain', 'keenetic_resolve_pool', 'keenetic_add_domains', 'keenetic_remove_domain']
- **`backend/plugins/kinowatch.py`** (provider_id=['builtin.kinowatch']): tools=['kinowatch_search', 'kinowatch_get_details', 'kinowatch_list_bookmarks', 'kinowatch_add_to_bookmarks', 'kinowatch_toggle_watching']
- **`backend/plugins/mail_imap.py`** (provider_id=['builtin.mail_imap']): tools=['mail_list_recent', 'mail_search', 'mail_read_message']
- **`backend/plugins/max_userbot.py`** (provider_id=['builtin.max_userbot']): tools=['max_start_qr_auth', 'max_list_chats', 'max_read_messages', 'max_search_messages']
- **`backend/plugins/memory.py`** (provider_id=['builtin.memory']): tools=['remember_info', 'recall_memory', 'manage_list', 'forget_memory']
- **`backend/plugins/multi_home.py`** (provider_id=['builtin.multi_home']): tools=['set_active_home', 'get_homes_status', 'delegate_to_home']
- **`backend/plugins/telegram_bot.py`** (provider_id=['builtin.telegram_bot']): tools=['send_to_telegram']
- **`backend/plugins/telegram_userbot.py`** (provider_id=['builtin.telegram_userbot']): tools=['tg_list_dialogs', 'tg_read_messages', 'tg_search_messages']
- **`backend/plugins/yandex_maps.py`** (provider_id=['builtin.yandex_maps']): tools=['yandex_maps_find_place']

## 6. WebSocket Message `type` Values
- **`backend/main.py`**: `apk_end`, `apk_error`, `apk_start`, `barge_in_wake`, `cancel`, `download_apk`, `end_of_speech`, `error`, `follow_up`, `force_eos`, `heartbeat`, `input_transcript`, `interrupted`, `listen`, `listen_timeout`, `media_state`, `mic_dump_wav`, `mic_test_complete`, `new_turn`, `pc_streamer`, `ping`, `pong`, `ready`, `register`, `send_to_tg`, `set_config`, `sleep`, `speaking`, `state`, `text_delta`, `tg_sent`, `thinking`, `timeout`, `tool_call`, `turn_complete`, `update_config`, `wake_word_detected`, `wear_os`, `ww_telemetry`, `ww_trigger_clip`, `yandex_station`
- **`backend/device_manager.py`**: `listen`, `ota_end`, `ota_start`, `set_config`, `start_mic_test`, `update_available`, `wake`
- **`backend/station_dist/porfiriy_stationd.py`**: `barge_in_wake`, `dump_mic`, `end_of_speech`, `follow_up`, `force_eos`, `listen_timeout`, `media_state`, `mic_dump_wav`, `register`, `set_config`, `set_volume`, `start_mic_test`, `state`, `stop`, `turn_complete`, `wake`, `wake_word_detected`, `ww_telemetry`, `ww_trigger_clip`
- **`esp32_firmware/src/main.cpp`**: `register`, `heartbeat`, `wake_word_detected`, `mic_test_complete`, `ota_start`, `ota_end`, `ota_abort`, `sleep`, `thinking`, `listen`, `speaking`, `done_speaking`, `stop`, `beep`, `reboot`, `start_mic_test`, `set_config`
- **`wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyWebSocketClient.kt`**: `apk_end`, `apk_start`, `cancel`, `download_apk`, `end_of_speech`, `error`, `input_transcript`, `new_turn`, `ping`, `pong`, `ready`, `register`, `send_to_tg`, `set_config`, `state`, `text_delta`, `tg_sent`, `tool_call`, `turn_complete`, `update_available`
- **`client/streamer.py`**: `beep`, `heartbeat`, `interrupted`, `listen`, `register`, `set_config`, `sleep`, `thinking`

## 7. Telegram Bot Commands (`backend/telegram_gateway.py`)
- Commands: `/backup`, `/digest`, `/home`, `/homelab`, `/jobs`, `/memory`, `/menu`, `/quiet`, `/schedule`, `/start`, `/status`

---

# Deterministic Project Code Inventory (Tracked Files, excl. backend/static/)
Tracked Python files: 56 | Classes: 52 | Functions/Methods: 966 | Other non-static files: 54

## `backend/audio_utils.py` (620 lines)
- **Constants**: `ADAPTIVE_VOLUME_MODES` (L53), `SUCCESS_CHIME` (L194), `ERROR_CHIME` (L195), `EARCON_CATALOG` (L203), `_LEGACY_PRESET_ALIAS` (L234), `_EARCON_CACHE` (L248), `_SIMPLE_SMARTHOME_DOMAINS` (L516), `_SIMPLE_SMARTHOME_SERVICES` (L520)
- `def calculate_pcm_rms(pcm_data)` [L11-L23]
- `def rms_to_dbfs(rms)` [L26-L28]
- `def scale_pcm16(pcm_data, volume)` [L31-L50]
- `def measure_speech_dbfs(pcm_data, sample_rate)` [L60-L72]
- `def compute_adaptive_voice_gain(speech_dbfs, mode, ambient_dbfs)` [L75-L94]
- `def compute_response_voice_gain(speech_dbfs, dev_cfg, options, quiet_active, ambient_dbfs)` [L97-L122]
- `def compute_ambient_gain(ambient_dbfs, dev_cfg, options, quiet_active)` [L125-L150]
- `def compute_earcon_volume(voice_gain, dev_cfg, options, quiet_active, base_mult)` [L153-L173]
- `def generate_beep(freq, duration_ms, sample_rate, volume)` [L176-L190]
- `def _apply_warm_reverb_and_lpf(buf, sample_rate, wet, lpf_alpha)` [L251-L278]
- `def _synth_rich_tone(freq_start, freq_end, duration_ms, sample_rate, amp, attack_ms, decay_tau_ms, partials, detune_hz, fm_index, fm_ratio, mallet_ms)` [L281-L344]
- `def _mix_studio(layers, total_ms, sample_rate, reverb_wet, lpf_alpha)` [L347-L368]
- `def _build_earcon_pcm(category, preset, sample_rate)` [L371-L494]
- `def get_earcon_pcm(category, preset, sample_rate, volume)` [L497-L503]
- `def get_earcon_wav(category, preset, sample_rate)` [L506-L509]
- `def list_earcon_presets()` [L512-L513]
- `def is_simple_smarthome_action(domain, service)` [L528-L532]
- `def filter_pcm16_highpass(pcm_data, cutoff_hz, sample_rate)` [L535-L551]
- `def pcm16_to_wav(pcm_data, sample_rate)` [L554-L562]
- `def analyze_pcm16(pcm_data, sample_rate)` [L565-L620]

## `backend/big_models.py` (590 lines)
- `def _now_iso()` [L19-L20]
- `def _is_quota_or_rate_error(err_text)` [L23-L28]
- `def _is_model_not_found_error(err_text)` [L31-L33]
- `def _is_live_model(model_id)` [L36-L38]
- **class `BigModelPool`** [L41-L587]
  - `def __init__()` [L49-L55]
  - `def configure_db(db)` [L57-L83]
  - `def _persist_state()` [L85-L100]
  - `def get_health_map()` [L102-L116]
  - `def _record_health(model_id, ok, latency_ms, error)` [L118-L145]
  - `def get_api_keys(api_key_str)` [L147-L153]
  - `async def _call_live_model(model_id, api_key, prompt)` [L155-L224]
  - `async def _call_single_model(model_id, api_key, prompt)` [L226-L280]
  - `async def test_model(model_id, api_key_str)` [L282-L341]
  - `async def run_text_task(prompt, options)` [L343-L432]
  - `async def run_vision_task(prompt, images, options)` [L434-L519]
  - `async def run_health_check_once(options, refresh_models_cb)` [L521-L566]
  - `async def start_periodic_health_check(options_cb, refresh_models_cb, interval_s)` [L568-L587]

## `backend/cluster_manager.py` (649 lines)
- **Constants**: `SHARED_BRAIN_OPTION_KEYS` (L22)
- **class `ClusterManager`** [L42-L646]
  - `def __init__(db)` [L45-L83]
  - `def configure()` [L85-L107]
  - `def reload_config()` [L109-L134]
  - `def site_id()` [L137-L138]
  - `def site_title()` [L141-L142]
  - `def peer_site_id()` [L145-L146]
  - `def peer_site_title()` [L149-L150]
  - `def is_configured_cluster()` [L152-L153]
  - `def is_peer_online()` [L155-L156]
  - `def is_primary()` [L158-L161]
  - `def should_poll_telegram()` [L163-L164]
  - `def verify_token(token)` [L166-L169]
  - `async def start()` [L171-L183]
  - `def stop()` [L185-L189]
  - `def trigger_sync_soon()` [L191-L193]
  - `def _desired_primary_site()` [L195-L199]
  - `async def _heartbeat_loop()` [L201-L211]
  - `async def check_peer_health()` [L213-L234]
  - `def _recompute_role()` [L236-L270]
  - `async def _sync_loop()` [L272-L289]
  - `def ensure_shared_brain_seeded()` [L291-L302]
  - `def apply_shared_brain_if_newer()` [L304-L320]
  - `async def sync_with_peer()` [L322-L373]
  - `def get_user_homes()` [L378-L380]
  - `def get_user_active_home(user_id)` [L382-L390]
  - `def set_user_active_home(user_ids, target_site_id)` [L392-L421]
  - `def touch_user_presence(user_id, source)` [L423-L428]
  - `def resolve_home_alias(raw_home)` [L433-L445]
  - `async def delegate_command(target_home, request_text)` [L447-L488]
  - `async def execute_local_delegated_request(request_text)` [L490-L603]
  - `async def forward_tg_message_to_peer(msg)` [L605-L622]
  - `def get_status_snapshot()` [L624-L646]

## `backend/config.py` (297 lines)
- **Constants**: `SYSTEM_OPTIONS_PATH` (L11), `USER_CONFIG_PATH` (L12), `DEFAULT_GEMINI_MODEL` (L18), `DEFAULT_PERSONA` (L20), `DEFAULT_USERS` (L41), `DEFAULT_SMART_HOME` (L55), `DEFAULT_GENERAL` (L83), `CANONICAL_PROMPTS` (L117)
- `def get_addon_version()` [L130-L153]
- `def get_active_api_key(api_key_str)` [L156-L165]
- `def get_available_models()` [L168-L169]
- `async def refresh_available_models()` [L172-L185]
- `def get_options()` [L188-L274]
- `def save_options(new_options)` [L277-L297]

## `backend/db.py` (3415 lines)
- **Constants**: `SECRET_KEY_MARKERS` (L19), `MASK_VALUE` (L20), `SEED_EPOCH` (L21), `SYNC_PROTOCOL_VERSION` (L22), `KV_SCOPE_REGISTRY` (L24), `KV_SCOPE_PREFIXES` (L35), `_LOCAL_BUILTIN_PROVIDERS` (L43), `_SHARED_BUILTIN_PROVIDERS` (L51), `_LOCAL_JOB_TOOLS` (L60), `_CYRILLIC_MAP` (L140)
- `def resolve_kv_scope(key, explicit_scope)` [L71-L86]
- `def resolve_provider_sync_scope(provider_id, kind, config)` [L89-L98]
- `def resolve_memory_sync_scope(kind, explicit_scope)` [L101-L106]
- `def resolve_job_sync_scope(trigger, action, notify_channel, explicit_scope)` [L109-L138]
- `def _now_iso()` [L149-L150]
- `def _default_db_path()` [L153-L156]
- `def _is_secret_key(key)` [L159-L161]
- `def _mask_dict(data)` [L164-L175]
- `def _merge_preserving_secrets(existing, incoming)` [L178-L187]
- `def _slugify(text, prefix)` [L190-L196]
- **class `PorfiriyDB`** [L199-L3412]
  - `def __init__(db_path, site_id)` [L202-L211]
  - `def set_site_id(site_id)` [L213-L216]
  - `def _load_site_id_from_db()` [L218-L226]
  - `def _restore_shared_from_backup_if_present()` [L228-L266]
  - `def _connect()` [L268-L275]
  - `def _init_schema()` [L277-L527]
  - `def _ensure_column(conn, table, col_name, col_def)` [L530-L533]
  - `def _run_migration_v2(conn, now)` [L535-L652]
  - `def _seed_defaults(conn, now)` [L654-L835]
  - `def sanitize_presence_slug(user_id)` [L841-L843]
  - `def _row_to_user(conn, row)` [L845-L882]
  - `def list_users(active_only)` [L884-L895]
  - `def get_user(user_id)` [L897-L907]
  - `def upsert_user()` [L909-L1013]
  - `def delete_user(user_id)` [L1015-L1034]
  - `def get_family_channels()` [L1036-L1045]
  - `def set_family_channel(channel_type, channel_value, label)` [L1047-L1070]
  - `def build_users_prompt_section(compact)` [L1072-L1129]
  - `def _row_to_provider(conn, row)` [L1134-L1185]
  - `def list_providers()` [L1187-L1198]
  - `def get_provider(provider_id)` [L1200-L1210]
  - `def upsert_provider()` [L1212-L1293]
  - `def set_provider_enabled(provider_id, enabled)` [L1295-L1310]
  - `def delete_provider(provider_id)` [L1312-L1328]
  - `def upsert_provider_account()` [L1330-L1433]
  - `def delete_provider_account(account_id)` [L1435-L1450]
  - `def get_provider_account(account_id)` [L1452-L1486]
  - `def update_provider_account_status(account_id, status, last_error, extra_credentials)` [L1488-L1519]
  - `def log_tool_call()` [L1524-L1569]
  - `def list_audit_log(limit)` [L1571-L1582]
  - `def _row_to_memory(row)` [L1588-L1609]
  - `def add_memory_item()` [L1611-L1786]
  - `def _russian_stem_prefix(word)` [L1789-L1797]
  - `def _build_fts_query(cls, raw_query)` [L1800-L1815]
  - `def search_memory()` [L1817-L1932]
  - `def list_memory_lists()` [L1934-L1960]
  - `def update_memory_item(item_id)` [L1962-L2005]
  - `def complete_list_items()` [L2007-L2066]
  - `def delete_memory_item(item_id)` [L2068-L2080]
  - `def run_memory_cleanup()` [L2082-L2178]
  - `def get_memory_stats()` [L2180-L2203]
  - `def _row_to_scheduled_job(row)` [L2209-L2240]
  - `def list_scheduled_jobs()` [L2242-L2259]
  - `def get_scheduled_job(job_id)` [L2261-L2271]
  - `def upsert_scheduled_job()` [L2273-L2389]
  - `def delete_scheduled_job(job_id)` [L2391-L2406]
  - `def record_job_run(job_id)` [L2408-L2486]
  - `def list_job_runs(job_id, limit)` [L2488-L2498]
  - `def cleanup_scheduler_data()` [L2500-L2540]
  - `def save_rich_result()` [L2542-L2582]
  - `def create_tg_card_action()` [L2584-L2632]
  - `def get_tg_card_action(action_id)` [L2634-L2661]
  - `def mark_tg_card_action_done(action_id)` [L2663-L2675]
  - `def cleanup_expired_tg_card_actions()` [L2677-L2686]
  - `def list_recent_rich_results()` [L2688-L2709]
  - `def find_rich_result()` [L2711-L2772]
  - `def cleanup_rich_results()` [L2774-L2794]
  - `def save_dialogue_message()` [L2796-L2859]
  - `def get_reply_thread()` [L2861-L2909]
  - `def get_recent_dialogue()` [L2911-L2944]
  - `def cleanup_dialogue_messages()` [L2946-L2966]
  - `def get_kv(key, default)` [L2968-L2982]
  - `def set_kv(key, value)` [L2984-L3003]
  - `def export_sync_delta(since_iso, exclude_origin)` [L3009-L3124]
  - `def apply_sync_delta(payload)` [L3126-L3382]
  - `def create_backup(backup_dir, keep_last)` [L3385-L3412]
- **SQL Tables**: `schema_migrations`, `users`, `user_channels`, `tool_providers`, `provider_accounts`, `memory_items`, `memory_fts`, `memory_cleanup_log`, `scheduled_jobs`, `job_runs`, `tool_audit_log`, `rich_results`, `tg_card_actions`, `dialogue_messages`, `kv_store`

## `backend/device_manager.py` (895 lines)
- **Constants**: `TARGET_FIRMWARE_VERSION` (L13), `TARGET_WATCH_VERSION` (L14), `DEFAULT_DEVICE_CONFIG` (L31)
- `def is_newer_version(target, current)` [L16-L29]
- **class `DeviceManager`** [L72-L895]
  - `def __init__(storage_path)` [L73-L91]
  - `def _load()` [L93-L106]
  - `def _save()` [L108-L121]
  - `def save_devices()` [L123-L125]
  - `def notify_device_updated(event_type, device_data)` [L127-L130]
  - `def _resolve_mac(mac, require_online)` [L132-L142]
  - `def add_subscriber(callback)` [L144-L146]
  - `def _notify(event_type, device_data)` [L148-L156]
  - `def register_device(mac, info, ws)` [L158-L244]
  - `def update_heartbeat(mac, rssi, uptime, state)` [L246-L257]
  - `def set_device_state(mac, state)` [L259-L267]
  - `def update_device_runtime(mac, data)` [L269-L275]
  - `def set_device_offline(mac, ws)` [L277-L291]
  - `def delete_device(mac)` [L293-L333]
  - `def get_device(mac)` [L335-L336]
  - `def get_firmware_path()` [L338-L349]
  - `def get_firmware_info()` [L351-L363]
  - `def get_outdated_devices()` [L365-L372]
  - `def get_watch_apk_path()` [L374-L385]
  - `def get_watch_apk_info()` [L387-L409]
  - `def get_all_devices()` [L411-L430]
  - `def get_devices()` [L432-L434]
  - `async def send_command(mac, command)` [L436-L466]
  - `def register_wake_handler(mac, handler)` [L468-L471]
  - `def unregister_wake_handler(mac, handler)` [L473-L478]
  - `async def trigger_wake(mac)` [L480-L512]
  - `async def update_device_config(mac, new_config)` [L514-L542]
  - `async def bulk_update_config(target_macs, field_mask_config)` [L544-L572]
  - `def set_device_area(mac, area_name)` [L574-L577]
  - `def get_device_config(mac)` [L579-L585]
  - `def get_device_area(mac)` [L587-L593]
  - `async def start_ota_update(mac)` [L595-L623]
  - `async def _ota_worker(mac, ws, fw_path)` [L625-L700]
  - `async def start_bulk_ota(target_macs)` [L702-L718]
  - `async def start_mic_test(mac, duration_s)` [L720-L749]
  - `async def _auto_finish_mic_test(mac, duration_s)` [L751-L758]
  - `def is_mic_test_active(mac)` [L760-L768]
  - `def get_mic_test_end_time(mac)` [L770-L773]
  - `def append_mic_test_chunk(mac, chunk)` [L775-L779]
  - `def finish_mic_test(mac)` [L781-L806]
  - `def get_mic_test_result(mac)` [L808-L810]
  - `def save_last_utterance(mac, pcm_data)` [L812-L830]
  - `def get_last_utterance_result(mac)` [L832-L834]
  - `def update_ww_score(mac, score, peak_score, rms_dbfs, infer_ms)` [L840-L883]
  - `def save_response_wav(mac, wav_bytes)` [L886-L890]
  - `def get_response_wav(mac)` [L892-L895]

## `backend/dlna_player.py` (674 lines)
- **Constants**: `SSDP_ADDR` (L21), `SSDP_PORT` (L22), `AVT_SCPD` (L25), `RC_SCPD` (L113), `CM_SCPD` (L154)
- **class `AudioPlayerSession`** [L197-L376]
  - `def __init__(mac, device_manager)` [L199-L209]
  - `def get_position_sec()` [L211-L214]
  - `def format_time(seconds)` [L216-L220]
  - `async def play(uri)` [L222-L249]
  - `async def _ffmpeg_stream_worker()` [L251-L326]
  - `async def pause()` [L328-L348]
  - `async def stop(silent)` [L350-L370]
  - `def set_volume(volume)` [L372-L376]
- **class `DLNAMediaManager`** [L379-L674]
  - `def __init__(device_manager, port)` [L381-L385]
  - `def get_player(mac)` [L387-L391]
  - `def get_host_ip()` [L393-L402]
  - `def register_routes(app)` [L405-L418]
  - `async def handle_description_xml(request)` [L420-L465]
  - `async def handle_avt_scpd(request)` [L467-L468]
  - `async def handle_rc_scpd(request)` [L470-L471]
  - `async def handle_cm_scpd(request)` [L473-L474]
  - `def _soap_response(action, service, body_xml)` [L476-L485]
  - `async def handle_avt_control(request)` [L487-L541]
  - `async def handle_rc_control(request)` [L543-L570]
  - `async def handle_cm_control(request)` [L572-L580]
  - `async def handle_rest_play(request)` [L583-L594]
  - `async def handle_rest_stop(request)` [L596-L600]
  - `async def handle_rest_pause(request)` [L602-L606]
  - `async def handle_rest_status(request)` [L608-L618]
  - `async def start_ssdp()` [L621-L674]

## `backend/fast_commands.py` (206 lines)
- `async def handle_direct_playback_command(user_text, music_player)` [L11-L96]
- `async def handle_direct_volume_command(user_text, mac, music_player)` [L99-L206]

## `backend/gemini_client.py` (742 lines)
- **Constants**: `DEFAULT_LIVE_MODELS` (L155)
- `def build_function_response_with_media(call_id, call_name, response, frames_list, ref_list)` [L18-L50]
- `async def send_live_media_via_client_content(session, frames_list, ref_list, tag)` [L53-L77]
- `def _json_schema_to_genai(schema_dict, root_defs)` [L80-L153]
- `async def fetch_available_gemini_models(api_key)` [L161-L234]
- **class `GeminiProxyClient`** [L236-L742]
  - `def __init__(api_key, system_prompt, ha_api, voice_name, model, enable_google_search, vad_silence_duration_ms, response_modalities, manual_vad, enable_tools, thinking_level)` [L237-L260]
  - `def _get_config()` [L262-L738]
  - `def connect()` [L740-L742]

## `backend/ha_api.py` (1042 lines)
- **class `HomeAssistantAPI`** [L13-L1040]
  - `def __init__(fallback_url, fallback_token)` [L14-L42]
  - `def _get_session()` [L44-L48]
  - `async def _ws_authenticate(ws)` [L50-L55]
  - `async def get_states()` [L57-L66]
  - `async def get_entity_state(entity_id)` [L68-L78]
  - `async def get_playing_media_players()` [L80-L92]
  - `async def get_media_players()` [L94-L108]
  - `async def call_service(domain, service, service_data)` [L110-L127]
  - `async def call_service_ws(domain, service, service_data, return_response)` [L129-L150]
  - `async def get_config_entries(domain)` [L152-L160]
  - `async def get_services(force_refresh)` [L162-L174]
  - `async def get_data_actions_prompt()` [L176-L226]
  - `async def call_ha_action(domain, service, service_data)` [L228-L279]
  - `async def get_music_assistant_entry_id()` [L281-L298]
  - `async def _run_ma_search(name, media_type, limit)` [L300-L325]
  - `def _simplify_ma_results(result, limit, artist_hint)` [L328-L364]
  - `async def search_music_assistant(name, media_type, limit, artist)` [L366-L416]
  - `async def play_music_assistant(entity_id, uri_or_query, media_type, radio_mode, enqueue)` [L418-L501]
  - `async def _ws_send_and_receive(payload, timeout)` [L503-L526]
  - `async def get_exposed_entities_metadata()` [L528-L600]
  - `async def get_filtered_entities(allowed_domains)` [L602-L674]
  - `async def get_entities_prompt()` [L676-L683]
  - `async def get_areas()` [L685-L691]
  - `async def get_devices()` [L693-L699]
  - `async def get_device_area_name(mac)` [L701-L736]
  - `async def get_media_player_areas()` [L738-L765]
  - `async def extract_smart_home_keywords()` [L767-L825]
  - `def _add_phrase_keywords(target_set, phrase)` [L827-L854]
  - `async def start_state_listener(on_state_changed, on_connected)` [L856-L928]
  - `async def get_camera_snapshot(entity_id, timeout_s)` [L930-L956]
  - `async def get_camera_frames(entity_id, count, interval_s)` [L958-L968]
  - `async def get_camera_stream_url(entity_id, timeout_s)` [L970-L985]
  - `async def get_direct_camera_stream_url(entity_id, timeout_s)` [L987-L1040]

## `backend/intercom_watcher.py` (1347 lines)
- **Constants**: `YUNET_W` (L15), `YUNET_H` (L16), `STRIDES` (L17), `SFACE_MODEL_NAME` (L18), `SFACE_MODEL_URL` (L19), `SFACE_MODEL_DIR` (L20), `INTERCOM_DEBUG_DIR` (L25), `_SFACE_REF_PTS` (L256)
- `def _save_debug_jpeg(jpeg_bytes, tag)` [L32-L55]
- `def _default_yunet_path()` [L58-L63]
- **class `YuNetFaceDetector`** [L66-L190]
  - `def __init__(model_path)` [L69-L77]
  - `def _load()` [L79-L107]
  - `def detect(bgr, score_thr, nms_thr)` [L109-L110]
  - `def detect_with_kps(bgr, score_thr, nms_thr)` [L112-L190]
- `def enhance_face_crop_bgr(bgr, box)` [L193-L218]
- `async def bgr_to_jpeg(bgr, quality)` [L221-L241]
- `def _parse_json_safe(text)` [L244-L253]
- `def align_face_112_bgr(bgr, kps, box)` [L268-L347]
- `async def jpeg_to_bgr(jpeg_bytes, w, h)` [L350-L371]
- **class `SFaceRecognizer`** [L374-L507]
  - `def __init__(model_path)` [L377-L385]
  - `def ref_count()` [L388-L389]
  - `def _load_sync()` [L391-L410]
  - `async def ensure_model()` [L412-L446]
  - `def get_embedding(face_112_bgr)` [L448-L457]
  - `async def sync_reference_embeddings(db, yunet)` [L459-L488]
  - `def match(face_112_bgr, target_person)` [L490-L507]
- **class `IntercomWatcher`** [L510-L1344]
  - `def __init__()` [L513-L546]
  - `def get_config(options)` [L548-L562]
  - `def get_status(options)` [L564-L584]
  - `async def stop(reason)` [L586-L617]
  - `def _save_persisted_state()` [L619-L634]
  - `def _clear_persisted_state()` [L636-L641]
  - `async def restore_if_active(ha_api, options)` [L643-L672]
  - `async def start(ha_api, options, duration_minutes, delay_seconds, target_person, dry_run, debug_tg, notify_target)` [L674-L723]
  - `async def on_ha_event(entity_id, new_state)` [L725-L780]
  - `async def _send_tg_notice(ha_api, text, photo_bytes)` [L782-L807]
  - `async def _verify_with_gemini(full_bgr, face_box, options)` [L809-L933]
  - `async def _run_loop(ha_api, options, cfg)` [L935-L1126]
  - `async def _process_frame(bgr, ha_api, options, sw_eid, min_face_pct, yunet_thr, min_conf, gemini_window, last_gemini_ts_ref, last_nm_ref, prev_gray_ref, backoff_state, best_cand)` [L1128-L1344]

## `backend/main.py` (3599 lines)
- **Constants**: `_WW_MODEL_PATH` (L64), `_WW_DEFAULT_THRESHOLD` (L65), `LOG_DIR` (L70)
- `async def handle_client(websocket)` [L85-L803]
- `async def handle_pc_streamer(websocket, client_mac, reg_data)` [L805-L1189]
- `async def handle_yandex_station_streamer(websocket, client_mac, reg_data)` [L1192-L2747]
- `async def handle_watch_client(websocket, client_mac, reg_data)` [L2750-L3424]
- `async def _memory_cleanup_loop()` [L3427-L3453]
- `def sync_ww_engine(opts)` [L3456-L3498]
- `async def main()` [L3501-L3596]

## `backend/mcp_client.py` (335 lines)
- **Constants**: `MCP_PROTOCOL_VERSION` (L13)
- **class `McpHttpClient`** [L16-L332]
  - `def __init__()` [L19-L22]
  - `def _next_id()` [L24-L26]
  - `async def _get_http_session()` [L28-L32]
  - `async def close()` [L34-L38]
  - `def _build_headers(api_token, session_id, extra_headers)` [L41-L55]
  - `async def _parse_jsonrpc_response(resp, expected_id)` [L58-L102]
  - `async def _initialize(url, api_token, timeout_s, extra_headers)` [L104-L153]
  - `async def _rpc_call(url, method, params)` [L155-L201]
  - `async def list_tools(url)` [L203-L256]
  - `async def call_tool(url, tool_name, arguments)` [L258-L332]

## `backend/media_utils.py` (203 lines)
- **Constants**: `USER_PHOTOS_DIR` (L16), `MAX_USER_PHOTOS` (L21)
- `def _safe_user_id(user_id)` [L24-L26]
- `async def _run_ffmpeg_cmd(args, input_bytes, timeout_s)` [L29-L48]
- `async def resize_image_jpeg(raw_bytes, max_dim, quality)` [L51-L63]
- `async def extract_video_frames_and_audio(video_bytes, max_frames, max_dim)` [L66-L107]
- `def list_user_photos(user_id)` [L112-L131]
- `async def save_user_photo(user_id, raw_bytes)` [L134-L156]
- `def get_user_photo_path(user_id, filename)` [L159-L165]
- `def delete_user_photo(user_id, filename)` [L168-L176]
- `def load_all_user_reference_photos(db, max_per_user)` [L179-L203]

## `backend/mqtt_discovery.py` (360 lines)
- **class `MQTTDiscoveryManager`** [L12-L360]
  - `def __init__(device_manager, options)` [L13-L22]
  - `def add_on_connect_callback(cb)` [L24-L26]
  - `def publish_raw(topic, payload, retain)` [L28-L36]
  - `def _resolve_broker_config()` [L38-L49]
  - `async def start()` [L51-L84]
  - `def stop()` [L86-L93]
  - `def _on_connect(client, userdata, flags, rc, properties)` [L95-L112]
  - `def _on_disconnect(client, userdata)` [L114-L116]
  - `def _find_target_mac(dev_id)` [L118-L123]
  - `def _on_message(client, userdata, msg)` [L125-L180]
  - `def _on_device_event(event_type, device)` [L182-L194]
  - `async def publish_device_discovery(device)` [L196-L332]
  - `async def publish_device_state(device)` [L334-L360]

## `backend/net_utils.py` (81 lines)
- `def normalize_mac(mac)` [L6-L10]
- `def clean_ip(ip)` [L13-L20]
- `def is_valid_lan_ip(ip)` [L23-L30]
- `def get_device_ip(device)` [L33-L41]
- `def extract_client_ip(request)` [L44-L62]
- `def get_local_addon_base_url(port)` [L65-L81]

## `backend/openai_service.py` (898 lines)
- `def sanitize_text_for_speech(text)` [L38-L58]
- **class `OpenAIService`** [L60-L898]
  - `def __init__(device_manager, ha_api, options_callback, default_port, ducking_manager, quasar_manager)` [L61-L69]
  - `async def play_earcon_ssh(dev, category, preset, volume)` [L71-L114]
  - `async def _cancel_active_playback(mac)` [L116-L124]
  - `def _build_dialogue_turns(messages, mac, timeout_s)` [L126-L170]
  - `def _save_dialogue_turn(mac, user_text, reply_text)` [L172-L191]
  - `def register_routes(app)` [L193-L203]
  - `def _cors_headers()` [L205-L210]
  - `async def handle_options(request)` [L212-L214]
  - `async def handle_get_models(request)` [L216-L229]
  - `def _get_active_gemini_key(keys_str)` [L231-L232]
  - `def _resolve_device(request, body)` [L234-L309]
  - `async def _handle_direct_playback_command(user_text, music_player, dev)` [L311-L319]
  - `async def _handle_direct_volume_command(user_text, mac, music_player)` [L321-L331]
  - `def _resolve_target_player(dev, options)` [L334-L336]
  - `async def _execute_tool(name, args, dev, options, turn_state)` [L338-L354]
  - `async def _build_system_prompt(dev, options)` [L356-L358]
  - `async def _consume_live_session(session, dev, options, turn_state, on_audio_chunk)` [L360-L443]
  - `async def _generate_text_response(turns, user_text, dev, options, is_json_mode)` [L445-L481]
  - `async def _stream_live_audio_direct(turns, user_text, dev, options, request)` [L483-L710]
  - `async def handle_chat_completions(request)` [L712-L874]
  - `def _make_openai_response(text, model)` [L876-L898]

## `backend/phrase_manager.py` (477 lines)
- **Constants**: `FALLBACK_PHRASE_CATALOG` (L17)
- `def build_generation_prompt(persona_text)` [L36-L63]
- **class `PhraseManager`** [L66-L474]
  - `def __init__(cache_dir)` [L67-L87]
  - `def _hash_persona(persona, voice_name)` [L89-L91]
  - `def load_from_cache()` [L93-L127]
  - `async def initialize(options)` [L129-L161]
  - `async def generate_phrases(api_key, persona, voice_name, model_name)` [L163-L307]
  - `def get_phrase(category)` [L309-L329]
  - `async def play_phrase(websocket, phrase_bytes, volume, cancel_check, send_speaking_event)` [L331-L357]
  - `def get_status()` [L359-L369]
  - `async def regenerate(options)` [L371-L403]
  - `async def synthesize_text(text, options, timeout_s)` [L405-L474]

## `backend/plugin_registry.py` (650 lines)
- **Constants**: `CONTEXT_GATE_TOOLS` (L19)
- **class `PorfiriyPlugin`** [L22-L78]
  - `def get_tool_specs(db, provider)` [L27-L29]
  - `def get_prompt_snippet(db, provider, options)` [L31-L33]
  - `async def _deliver_tool_images(res, ctx_dict)` [L35-L74]
  - `async def execute_tool(tool_name, args, ctx)` [L76-L78]
- `def _safe_args_preview(args)` [L81-L94]
- **class `PluginRegistry`** [L97-L636]
  - `def __init__(db)` [L100-L103]
  - `def register_builtin(plugin)` [L105-L110]
  - `def get_builtin(provider_id)` [L112-L113]
  - `def get_active_tool_specs()` [L115-L156]
  - `def get_active_prompt_sections(options, compact_long, max_inline_chars)` [L158-L219]
  - `def get_domain_instructions(domain, options)` [L221-L261]
  - `def handles_tool(tool_name)` [L263-L268]
  - `async def _deliver_tool_images(res, ctx_dict)` [L270-L309]
  - `async def execute_tool(tool_name, args, ctx)` [L311-L636]

## `backend/plugins/__init__.py` (42 lines)
- `def register_builtin_plugins(registry)` [L20-L26]

## `backend/plugins/digest.py` (520 lines)
- **Constants**: `CURSORS_KV_KEY` (L25)
- **class `DigestPlugin(PorfiriyPlugin)`** [L28-L520]
  - `def get_tool_specs(db, provider)` [L33-L95]
  - `def get_prompt_snippet(db, provider, options)` [L97-L107]
  - `def _load_cursors(db)` [L110-L123]
  - `def _save_cursors(db, cursors)` [L126-L131]
  - `async def execute_tool(tool_name, args, ctx)` [L133-L520]

## `backend/plugins/homelab.py` (651 lines)
- **Constants**: `WATCHDOG_KV_KEY` (L30), `ALLOWED_ACTIONS` (L31)
- `async def _tcp_probe(host, port, timeout_s)` [L34-L46]
- `def _send_wol_packet(mac_str)` [L49-L56]
- **class `HomelabPlugin(PorfiriyPlugin)`** [L59-L651]
  - `def get_tool_specs(db, provider)` [L64-L158]
  - `def get_prompt_snippet(db, provider, options)` [L160-L167]
  - `async def _supervisor_get(path, timeout_s)` [L170-L186]
  - `async def _collect_status(scope, db, ctx)` [L188-L257]
  - `async def _diagnose_internet(db)` [L259-L413]
  - `async def execute_tool(tool_name, args, ctx)` [L415-L651]

## `backend/plugins/keenetic.py` (901 lines)
- **Constants**: `DEFAULT_GEOSITE_URL` (L24), `DEFAULT_GEOIP_URL` (L25), `_GEMINI_AI_DOMAINS` (L28), `_OPENAI_DOMAINS` (L41), `_ANTHROPIC_DOMAINS` (L51), `CURATED_AI_POOLS` (L58), `TWO_PART_SUFFIXES` (L78), `HOST_RE` (L92)
- **class `GeoSiteNotFoundError(RuntimeError)`** [L73-L75]
- `def _is_ip(value)` [L95-L100]
- `def _as_ipv4_net(value)` [L103-L113]
- `def normalize_ipv4_or_cidr(raw)` [L116-L135]
- `def normalize_domain(raw, keep_subdomain)` [L138-L184]
- `def normalize_entry(raw, keep_subdomain)` [L187-L196]
- `def check_domain_in_list(domain, existing)` [L199-L243]
- `def _parse_fqdn_groups_meta(rci_payload)` [L246-L287]
- `def _parse_fqdn_groups(rci_payload)` [L290-L293]
- **class `KeeneticPlugin(PorfiriyPlugin)`** [L296-L901]
  - `async def resolve_entry_id(ha_api, cfg)` [L302-L311]
  - `async def rci_call(ha_api, entry_id, method, endpoint, data_json)` [L314-L341]
  - `async def fetch_fqdn_groups_meta(cls, ha_api, entry_id)` [L344-L367]
  - `async def fetch_fqdn_groups(cls, ha_api, entry_id)` [L370-L372]
  - `async def apply_add_domains(cls, ha_api, entry_id, group_name, domains)` [L375-L379]
  - `async def apply_remove_domain(cls, ha_api, entry_id, group_name, domain)` [L382-L386]
  - `async def test_connection(cls, db, ha_api)` [L389-L437]
  - `async def _fetch_geosite_domains(url_template, name, depth, visited)` [L440-L504]
  - `def _dns_resolve(host)` [L507-L513]
  - `def get_tool_specs(db, provider)` [L515-L590]
  - `def get_prompt_snippet(db, provider, options)` [L592-L611]
  - `async def execute_tool(tool_name, args, ctx)` [L613-L901]

## `backend/plugins/kinowatch.py` (608 lines)
- **Constants**: `DEFAULT_API_BASE` (L19)
- `def _quality_sort_key(q)` [L22-L24]
- `def _extract_media_summary(item)` [L27-L119]
- **class `KinoWatchPlugin(PorfiriyPlugin)`** [L122-L608]
  - `def _save_cfg(cls, db, prov, cfg)` [L128-L136]
  - `async def _oauth_post(cls, api_base, path, payload)` [L139-L148]
  - `async def start_device_auth(cls, db)` [L151-L191]
  - `async def poll_device_auth(cls, db)` [L194-L246]
  - `async def refresh_access_token(cls, db)` [L249-L282]
  - `async def api_request(cls, db, method, path, params, data)` [L285-L329]
  - `async def sync_folders(cls, db)` [L332-L359]
  - `def get_tool_specs(db, provider)` [L361-L438]
  - `def get_prompt_snippet(db, provider, options)` [L440-L452]
  - `async def execute_tool(tool_name, args, ctx)` [L454-L608]

## `backend/plugins/mail_imap.py` (603 lines)
- **Constants**: `_IMAP_MONTHS` (L21)
- `def _format_imap_date(dt)` [L24-L25]
- `def _decode_mime_header(raw_val)` [L28-L41]
- `def _html_to_text(raw_html)` [L44-L51]
- `def _extract_text_body(msg, max_len)` [L54-L97]
- `def _format_msg_date(raw_date)` [L100-L107]
- `def _extract_bytes_from_fetch(fetch_data)` [L110-L116]
- **class `MailImapPlugin(PorfiriyPlugin)`** [L119-L603]
  - `def get_tool_specs(db, provider)` [L124-L203]
  - `def get_prompt_snippet(db, provider, options)` [L205-L217]
  - `def _select_accounts(provider, owner, account_id)` [L220-L253]
  - `def _open_imap(acc)` [L256-L265]
  - `def _sync_test_account(cls, acc)` [L268-L282]
  - `async def test_connection(cls, db, account_id)` [L285-L294]
  - `def _sync_list_recent(cls, acc, days, limit, unread_only)` [L297-L342]
  - `def _list_searchable_folders(imap)` [L345-L391]
  - `def _run_imap_search_pass(cls, imap, q_clean, q_tokens, days, limit)` [L394-L462]
  - `def _sync_search(cls, acc, query, days, limit)` [L465-L524]
  - `def _sync_read_message(cls, acc, uid)` [L527-L554]
  - `async def execute_tool(tool_name, args, ctx)` [L556-L603]

## `backend/plugins/max_userbot.py` (773 lines)
- **Constants**: `MAX_SESSIONS_DIR` (L28)
- `def _render_qr_png(qr_link, scale)` [L35-L54]
- **class `MaxUserbotPlugin(PorfiriyPlugin)`** [L57-L773]
  - `def get_tool_specs(db, provider)` [L65-L118]
  - `def _session_path_for(owner_id)` [L121-L124]
  - `def _session_path_for_account(cls, acc)` [L127-L137]
  - `def sync_accounts_from_sessions(cls, db)` [L140-L174]
  - `def delete_account_session(cls, acc, db)` [L177-L199]
  - `def _resolve_user(cls, db, raw_owner, ctx)` [L202-L236]
  - `def _list_authorized_owners(cls, db)` [L239-L255]
  - `def _select_targets(db, raw_owner, ctx)` [L257-L287]
  - `def get_prompt_snippet(db, provider, options)` [L289-L312]
  - `async def _with_client(owner_or_path, fn)` [L314-L339]
  - `async def _load_all_chats(client)` [L342-L372]
  - `def _norm_title(text)` [L375-L379]
  - `def _find_chat(cls, chats, chat_q)` [L382-L411]
  - `async def resolve_chat(db, chat_query, owner, ctx)` [L413-L434]
  - `def _chat_title(c)` [L437-L438]
  - `def _msg_to_dict(m)` [L441-L484]
  - `async def _send_qr_photo_to_tg(cls, db, target, qr_link)` [L487-L515]
  - `async def start_qr_auth_for_account(cls, db, account_id, ha_api)` [L518-L616]
  - `def get_auth_status(cls, db, account_id)` [L619-L628]
  - `async def execute_tool(tool_name, args, ctx)` [L630-L773]

## `backend/plugins/memory.py` (271 lines)
- **Constants**: `_SHARED_OWNER_WORDS` (L13)
- `def _resolve_owner_user_id(db, raw_owner)` [L16-L26]
- **class `MemoryPlugin(PorfiriyPlugin)`** [L29-L271]
  - `def get_tool_specs(db, provider)` [L34-L117]
  - `def get_prompt_snippet(db, provider, options)` [L119-L155]
  - `async def execute_tool(tool_name, args, ctx)` [L157-L271]

## `backend/plugins/multi_home.py` (139 lines)
- **class `MultiHomePlugin(PorfiriyPlugin)`** [L16-L139]
  - `def get_tool_specs(db, provider)` [L21-L73]
  - `def get_prompt_snippet(db, provider, options)` [L75-L85]
  - `async def execute_tool(tool_name, args, ctx)` [L87-L139]

## `backend/plugins/telegram_bot.py` (394 lines)
- **Constants**: `_FAMILY_KEYWORDS` (L16)
- `def _is_numeric_chat_id(val)` [L19-L20]
- **class `TelegramBotPlugin(PorfiriyPlugin)`** [L23-L394]
  - `def get_tool_specs(db, provider)` [L28-L63]
  - `def get_prompt_snippet(db, provider, options)` [L65-L82]
  - `def _resolve_chat_id(db, target)` [L85-L114]
  - `async def send_message(cls)` [L117-L267]
  - `async def send_photo(cls)` [L270-L349]
  - `async def execute_tool(tool_name, args, ctx)` [L351-L394]

## `backend/plugins/telegram_userbot.py` (642 lines)
- **class `TelegramUserbotPlugin(PorfiriyPlugin)`** [L28-L642]
  - `def get_tool_specs(db, provider)` [L39-L123]
  - `def get_prompt_snippet(db, provider, options)` [L125-L139]
  - `async def _cleanup_pending(cls)` [L142-L151]
  - `async def start_auth(cls, db, account_id)` [L154-L203]
  - `async def verify_auth(cls, db, account_id, code, password)` [L206-L261]
  - `def _select_accounts(db, provider, owner)` [L264-L288]
  - `def _schedule_idle_disconnect(cls, acc_id, entry)` [L291-L318]
  - `async def _drop_pooled_client(cls, acc_id)` [L321-L333]
  - `async def _with_client(cls, acc, db, fn)` [L336-L384]
  - `def _ru_to_lat(cls, text)` [L395-L396]
  - `def _dialog_matches(cls, title, uname, q, q_tokens)` [L399-L413]
  - `async def _find_dialog(cls, client, chat_query)` [L416-L453]
  - `async def resolve_chat(db, provider, chat_query, owner)` [L455-L486]
  - `async def execute_tool(tool_name, args, ctx)` [L488-L642]

## `backend/plugins/yandex_maps.py` (560 lines)
- **Constants**: `GEOCODER_URL` (L22), `GEOSUGGEST_URL` (L23), `DEFAULT_CITY` (L24), `DEFAULT_LL` (L25)
- `def _extract_oid(uri)` [L28-L30]
- `def _build_org_url(oid)` [L33-L34]
- `def _build_point_url(lon, lat)` [L37-L38]
- `def _query_contains_city(query, city)` [L41-L54]
- `def _build_place_card_html(query, places)` [L57-L97]
- **class `YandexMapsPlugin(PorfiriyPlugin)`** [L100-L560]
  - `def get_tool_specs(db, provider)` [L105-L135]
  - `def get_prompt_snippet(db, provider, options)` [L137-L155]
  - `async def _search_geosuggest(cls, api_key, query, city, default_city, default_ll, types_filter, results)` [L158-L223]
  - `async def _search_geocoder(cls, api_key, query, city, results)` [L226-L288]
  - `async def _search_serper_fallback(cls, serper_key, query, city)` [L291-L322]
  - `async def test_connection(cls, db)` [L325-L386]
  - `async def execute_tool(tool_name, args, ctx)` [L388-L560]

## `backend/presence_proxy.py` (240 lines)
- `def normalize_source_state(raw_state)` [L12-L25]
- **class `PresenceProxyManager`** [L28-L237]
  - `def __init__()` [L37-L45]
  - `def configure(db, ha_api, mqtt_manager)` [L47-L52]
  - `async def _on_mqtt_connect()` [L54-L55]
  - `def _now_iso()` [L58-L59]
  - `def _user_slug(user_id)` [L61-L64]
  - `def publish_user_discovery(user)` [L66-L95]
  - `def remove_user_discovery(user_id)` [L97-L104]
  - `def _compute_user_state(user)` [L106-L125]
  - `def compute_and_publish_user(user, force_publish)` [L127-L157]
  - `def _rebuild_source_map(users)` [L159-L167]
  - `async def sync_all(force_publish)` [L169-L190]
  - `async def on_ha_state_changed(entity_id, new_state, old_state)` [L192-L211]
  - `def get_user_presence(user)` [L213-L221]
  - `def is_anyone_home()` [L223-L237]

## `backend/prompt_builder.py` (358 lines)
- **Constants**: `_PROMPT_CACHE` (L24), `_PROMPT_CACHE_TTL_S` (L25)
- `def resolve_target_player(dev, options)` [L28-L39]
- `def format_dialogue_context_block(messages)` [L42-L67]
- `def build_live_history_turns(messages, current_turn)` [L70-L111]
- `async def build_system_prompt(options, ha_api)` [L114-L358]

## `backend/quasar_manager.py` (1489 lines)
- **Constants**: `DEFAULT_SSH_PORT` (L16), `QUASAR_CONFIG_PATH` (L17), `QUASAR_DIR` (L18), `SQUEEZELITE_DIR` (L19), `SQUEEZELITE_SERVICE_PATH` (L20), `SQUEEZELITE_INIT_PATH` (L21), `STATION_AIRPLAY_DIR` (L22), `STATION_AIRPLAY_SERVICE_PATH` (L23), `STATION_AIRPLAY_INIT_PATH` (L24), `STATION_DUCKING_DIR` (L25), `STATION_DUCKING_SERVICE_PATH` (L26), `STATION_DUCKING_INIT_PATH` (L27), `ALICE_WATCHER_DIR` (L28), `ALICE_WATCHER_SERVICE_PATH` (L29), `ALICE_WATCHER_INIT_PATH` (L30), `STATIOND_DIR` (L31), `STATIOND_SERVICE_PATH` (L32), `STATIOND_INIT_PATH` (L33), `STATIOND_WIFI_SERVERS_PATH` (L34), `WPA_SUPPLICANT_PATH` (L35), `DISABLE_ALICE_FLAG` (L36), `SET_VOLUME_PATH` (L37), `ASOUND_CONF_PATH` (L38), `STATION_DIST_DIR` (L39)
- **class `QuasarManager`** [L41-L1488]
  - `def __init__()` [L44-L46]
  - `def set_station_hw_volume(dev, volume_percent)` [L48-L64]
  - `async def _station_volume_worker(dev, mac)` [L66-L113]
  - `async def _open_ssh_connection(ip, port, timeout)` [L115-L127]
  - `async def get_config(ip, port)` [L129-L176]
  - `async def save_config(ip, port, payload)` [L178-L272]
  - `async def test_route(ip, port, phrase)` [L274-L305]
  - `def get_bundled_version_info()` [L307-L320]
  - `async def get_version_info(ip, port)` [L322-L394]
  - `async def _is_process_running(conn, pattern)` [L396-L399]
  - `async def _install_station_service(conn)` [L401-L456]
  - `async def _control_station_service(ip, port, action)` [L458-L501]
  - `async def ensure_squeezelite_installed(conn)` [L503-L514]
  - `async def control_squeezelite(ip, port, action)` [L516-L525]
  - `async def ensure_station_airplay_installed(conn)` [L527-L540]
  - `async def control_station_airplay(ip, port, action)` [L542-L551]
  - `async def stop_station_airplay_if_playing(ip, port)` [L553-L576]
  - `async def _cleanup_legacy_volume_ducking(conn)` [L578-L595]
  - `async def ensure_asound_music_duck(conn)` [L597-L653]
  - `def _is_routable_lan_ip(host)` [L656-L658]
  - `async def _resolve_porfiriy_host(conn)` [L660-L683]
  - `async def ensure_server_host_synced(conn, server_ip, openai_port)` [L685-L823]
  - `async def ensure_alice_watcher_installed(conn, sync_host)` [L825-L855]
  - `async def _configure_routing_rules(conn)` [L857-L896]
  - `async def update_station(ip, port, server_ip, openai_port)` [L898-L999]
  - `async def get_native_station_status(ip, port)` [L1005-L1034]
  - `async def set_alice_disabled(ip, disabled, port)` [L1036-L1091]
  - `async def deploy_stationd_files(ip, port, server_ip)` [L1093-L1145]
  - `async def control_stationd(ip, action, port)` [L1147-L1161]
  - `async def upload_station_ww_model(ip, model_bytes, filename, port)` [L1163-L1231]
  - `def _parse_wpa_supplicant(content)` [L1238-L1280]
  - `def _render_wpa_supplicant(header_lines, networks)` [L1283-L1303]
  - `async def get_station_wifi_networks(ip, port)` [L1305-L1359]
  - `async def save_station_wifi_network(ip, ssid, password, server_ip, priority, ws_port, port)` [L1361-L1440]
  - `async def delete_station_wifi_network(ip, ssid, port)` [L1442-L1488]

## `backend/quiet_mode.py` (289 lines)
- **Constants**: `_TRACKABLE_SENSOR_CLASSES` (L9)
- `def is_in_time_window(start_hm, end_hm, now_local)` [L12-L28]
- `def is_entity_awake(entity_id, state)` [L31-L41]
- **class `QuietModeManager`** [L44-L286]
  - `def __init__()` [L47-L56]
  - `def configure()` [L58-L67]
  - `def _get_options()` [L69-L70]
  - `async def start()` [L72-L76]
  - `async def _hydrate_states()` [L78-L92]
  - `async def _clock_loop()` [L94-L102]
  - `def _schedule_debounced_sync(delay_s)` [L104-L115]
  - `def record_pushed_threshold(mac, thr)` [L117-L120]
  - `async def on_ha_state_changed(entity_id, new_state, old_state)` [L122-L128]
  - `async def on_config_changed()` [L130-L133]
  - `def get_status(options)` [L135-L188]
  - `def is_active(options)` [L190-L191]
  - `def get_effective_ww_threshold(dev_cfg, options)` [L193-L199]
  - `async def sync_devices_threshold(force)` [L201-L230]
  - `async def get_candidates()` [L232-L286]

## `backend/scheduler.py` (1492 lines)
- **Constants**: `_DOW_MAP` (L27)
- `def _parse_cron_field(expr, min_v, max_v, is_dow)` [L32-L77]
- `def compute_next_cron_utc(expr, after_utc)` [L80-L130]
- `def _parse_iso_utc(raw)` [L133-L143]
- `def _parse_user_run_at_utc(raw)` [L146-L159]
- `def format_iso_local(raw)` [L162-L169]
- `def _is_in_quiet_hours(quiet_hours, now_local)` [L172-L186]
- `def _matches_ha_trigger(trig, new_state, old_state)` [L189-L212]
- `def _format_minutes_ru(mins)` [L215-L225]
- `def _scale_pcm16(pcm, factor)` [L228-L240]
- `async def _fetch_moscow_transport_arrivals(ha_api, stop, route)` [L243-L263]
- **class `SchedulerEngine`** [L266-L1489]
  - `def __init__()` [L269-L280]
  - `def configure()` [L282-L296]
  - `async def start()` [L298-L304]
  - `def stop()` [L306-L312]
  - `def validate_and_prepare()` [L317-L487]
  - `def _compute_following_run(trigger, from_utc)` [L489-L501]
  - `async def create_job()` [L506-L551]
  - `def find_jobs_by_query(query)` [L553-L566]
  - `async def _reconcile_on_startup()` [L571-L621]
  - `async def _tick_loop()` [L623-L651]
  - `async def on_ha_state_changed(entity_id, new_state, old_state)` [L656-L705]
  - `async def run_job_now(job_id)` [L710-L717]
  - `async def _check_conditions(job)` [L719-L743]
  - `async def _run_job_safe(job)` [L745-L852]
  - `async def _execute_action(job)` [L854-L1088]
  - `async def _call_scheduler_tool(tool_name, args, opts)` [L1090-L1099]
  - `def _describe_allowed_tools(allowed)` [L1102-L1119]
  - `def _extract_json_object(raw)` [L1122-L1142]
  - `async def _deliver_notification(job)` [L1144-L1241]
  - `async def manage_bus_watch()` [L1244-L1489]

## `backend/serper_search.py` (219 lines)
- **Constants**: `SERPER_API_URL` (L12)
- **class `SerperSearchClient`** [L15-L216]
  - `def __init__()` [L18-L19]
  - `async def _get_session()` [L21-L25]
  - `async def close()` [L27-L30]
  - `def _format_results(data, num)` [L33-L90]
  - `async def search(query, api_key)` [L92-L169]
  - `async def fetch_page_text(url)` [L171-L216]

## `backend/station_dist/porfiriy_stationd.py` (1604 lines)
- **Constants**: `CHUNK_SAMPLES_16K` (L42), `CHUNK_FRAMES_48K` (L43), `NUM_CHANNELS_HW` (L44), `BYTES_PER_BLOCK_48K` (L45), `STATIOND_BASE` (L47), `LOCAL_CONFIG_PATH` (L48), `LOCAL_CONFIG_BAK_PATH` (L49), `WIFI_SERVERS_PATH` (L50), `_SYSTEM_ONNX_FILES` (L52), `_TS_RE` (L53), `PERSISTED_KEYS` (L55), `MASTER_VOICE_BASE_PCT` (L767), `MUSIC_VOL_STATE_PATH` (L768)
- `def _compute_eos_gate_dbfs(bg_dbfs, ref_dbfs, margin_db)` [L86-L92]
- `def _atomic_write_json(path, payload)` [L95-L101]
- `def _fsync_dir(dir_path)` [L104-L112]
- `def pick_latest_ww_model(models_dir, fallback)` [L115-L141]
- `def load_local_config()` [L144-L157]
- `def save_local_config(cfg, force)` [L160-L176]
- `def get_current_ssid()` [L179-L192]
- `def resolve_server_for_ssid(ssid, fallback_host, fallback_port)` [L195-L209]
- `def sync_squeezelite_server(server_ip)` [L212-L237]
- **class `StationLEDController`** [L240-L340]
  - `def __init__()` [L247-L262]
  - `def update_config(new_cfg)` [L264-L268]
  - `def set_state(state)` [L270-L272]
  - `def _parse_hex(hex_str)` [L275-L282]
  - `def _write_frame(r, g, b, brightness)` [L284-L297]
  - `def _loop()` [L299-L329]
  - `def start()` [L331-L336]
  - `def stop()` [L338-L340]
- **class `Speex2ChAEC`** [L343-L408]
  - `def __init__(lib_path)` [L350-L389]
  - `def process(mic_i16, fb_l_i16, fb_r_i16)` [L391-L408]
- **class `DSPProcessor`** [L411-L484]
  - `def __init__()` [L414-L422]
  - `def _dc_block(x, key)` [L424-L439]
  - `def process_48k_16ch(raw_bytes)` [L441-L484]
- **class `LocalOWW`** [L487-L608]
  - `def __init__(models_dir, ww_model, threads)` [L494-L503]
  - `def _load()` [L505-L560]
  - `def reset()` [L562-L572]
  - `def predict(samples_i16)` [L574-L608]
- **class `LocalSileroVAD`** [L611-L665]
  - `def __init__(models_dir, model_name, threads)` [L619-L638]
  - `def reset()` [L640-L643]
  - `def process_chunk(samples_i16)` [L645-L665]
- **class `NonBlockingAudioPlayer`** [L668-L764]
  - `def __init__()` [L673-L679]
  - `def is_playing()` [L682-L684]
  - `def write(pcm_bytes)` [L686-L691]
  - `def finish_turn(loop, on_done)` [L693-L694]
  - `def stop_now()` [L696-L715]
  - `def _ensure_proc()` [L717-L728]
  - `def _close_proc_graceful()` [L730-L742]
  - `def _worker()` [L744-L764]
- `def _load_music_vol()` [L772-L779]
- `def _save_music_vol(pct)` [L782-L787]
- `def _ensure_master_voice_baseline()` [L790-L795]
- `def duck_music(enable)` [L798-L804]
- `def pcm16_to_wav_bytes(pcm, sr)` [L807-L814]
- `def get_station_mac()` [L817-L828]
- `def get_station_ip()` [L831-L838]
- `def _apply_music_volume(level, delta)` [L841-L863]
- `def _is_airplay_playing(player_obj)` [L866-L873]
- `async def run_daemon()` [L876-L1599]

## `backend/station_ducking.py` (230 lines)
- **class `StationDuckingManager`** [L11-L230]
  - `def __init__(device_manager, ha_api)` [L21-L25]
  - `def resolve_station_player(dev, options)` [L28-L29]
  - `def find_station_by_ip(client_ip)` [L31-L38]
  - `def _cancel_watchdog(mac)` [L40-L47]
  - `def get_saved_volume(mac)` [L49-L53]
  - `def set_explicit_volume(mac, volume_level)` [L55-L62]
  - `async def _restore_volume(mac, reason)` [L64-L87]
  - `async def _watchdog_restore(mac, timeout_s)` [L89-L96]
  - `async def on_alice_state(client_ip, state, options)` [L98-L167]
  - `async def on_speech_arrived(mac, restore_immediately)` [L169-L184]
  - `async def finish_speech(mac)` [L186-L190]
  - `def is_airplay_player(entity_id)` [L193-L194]
  - `async def on_airplay_state(client_ip, state, options)` [L196-L230]

## `backend/telegram_gateway.py` (1995 lines)
- **class `TelegramBotGateway`** [L37-L1995]
  - `def __init__(ha_api, tool_executor, options_callback, device_manager)` [L44-L60]
  - `def is_actively_polling()` [L63-L64]
  - `def _get_chat_lock(chat_id)` [L66-L71]
  - `def get_allowed_chats(db)` [L74-L106]
  - `def _get_history_for_chat(chat_id, ttl_s)` [L108-L118]
  - `def _save_turn(chat_id, user_text, reply_text)` [L120-L126]
  - `async def start()` [L128-L229]
  - `async def handle_forwarded_peer_message(msg)` [L231-L237]
  - `async def _dispatch_message(bot_token, cfg, msg)` [L239-L301]
  - `async def _run_ffmpeg(args, input_bytes)` [L304-L323]
  - `async def _register_bot_commands(bot_token)` [L325-L358]
  - `async def _send_or_edit_html(session, bot_token, chat_id, text)` [L360-L391]
  - `async def _answer_callback(session, bot_token, cb_id, text)` [L393-L404]
  - `async def _delete_message(session, bot_token, chat_id, message_id)` [L406-L420]
  - `def _render_main_menu()` [L423-L449]
  - `def _render_jobs_menu()` [L452-L511]
  - `def _render_job_detail(jid)` [L514-L624]
  - `def _render_memory_menu()` [L627-L649]
  - `def _render_cluster_menu()` [L652-L686]
  - `def _render_quiet_menu()` [L688-L713]
  - `async def _send_tg_document(session, bot_token, chat_id, file_path, caption)` [L715-L735]
  - `async def _run_backup_command(session, bot_token, chat_id)` [L737-L749]
  - `async def _run_digest_command(session, bot_token, chat_id, speaker_id)` [L751-L774]
  - `async def _run_homelab_command(session, bot_token, chat_id, speaker_id)` [L776-L799]
  - `def _render_status_menu()` [L801-L833]
  - `def _render_cluster_menu()` [L836-L870]
  - `def _render_quiet_menu()` [L872-L897]
  - `async def _send_tg_document(session, bot_token, chat_id, file_path, caption)` [L899-L919]
  - `async def _run_backup_command(session, bot_token, chat_id)` [L921-L933]
  - `async def _run_digest_command(session, bot_token, chat_id, speaker_id)` [L935-L958]
  - `async def _run_homelab_command(session, bot_token, chat_id, speaker_id)` [L960-L983]
  - `async def _handle_menu_callback(bot_token, cb)` [L985-L1135]
  - `async def _download_tg_file(session, bot_token, file_id)` [L1137-L1158]
  - `async def _send_chat_action(session, bot_token, chat_id, action)` [L1160-L1168]
  - `async def _send_tg_text(session, bot_token, chat_id, text)` [L1170-L1219]
  - `async def _delete_tg_msg(session, bot_token, chat_id, msg_id)` [L1221-L1231]
  - `async def _send_tg_voice(session, bot_token, chat_id, ogg_bytes, caption)` [L1233-L1287]
  - `def is_forwarded_message(msg)` [L1290-L1297]
  - `def _extract_forward_author(msg)` [L1300-L1319]
  - `async def _transcribe_forwarded_voice(http_sess, bot_token, chat_id, wav_bytes, msg, options, api_key)` [L1321-L1391]
  - `async def _process_message(bot_token, cfg, msg, chat_id, chat_meta, speaker_id, speaker_name)` [L1393-L1995]

## `backend/text_formatter.py` (505 lines)
- **Constants**: `_ONES` (L11), `_TEENS` (L24), `_TENS` (L37), `_HUNDREDS` (L48), `_ORD_EXACT` (L61), `_ORD_STEMS` (L62), `_ORD_ENDINGS` (L72), `_SCALES` (L78), `_ALL_NUM_WORDS` (L84), `_MONTHS_GEN` (L86), `_SCALE_RE_PART` (L90), `_NUM_PHRASE_RE` (L147), `_NUM_NO_SCALES_RE` (L148), `_DECIMAL_RE` (L151), `_HALF_RE` (L157), `_COMPLEX_REMAINDER_RE` (L434)
- `def _word_to_int(w)` [L93-L110]
- `def parse_russian_int_phrase(phrase)` [L113-L136]
- `def _num_phrase_pattern(include_scales)` [L139-L144]
- `def _format_num_token(raw)` [L163-L169]
- `def _replace_decimals(text)` [L172-L191]
- `def normalize_ru_numbers_python(text)` [L194-L430]
- `def has_complex_number_words(text)` [L450-L454]
- `async def format_reply_text(text, options)` [L457-L505]

## `backend/tg_actions.py` (248 lines)
- **class `TelegramActionManager`** [L20-L245]
  - `def __init__()` [L26-L31]
  - `def register_handler(action_type, handler)` [L33-L36]
  - `def build_keyboard(rows)` [L38-L73]
  - `async def _handle_watch_price(payload, ctx)` [L75-L99]
  - `async def _handle_save_memory(payload, ctx)` [L101-L114]
  - `async def _handle_add_todo(payload, ctx)` [L116-L129]
  - `async def _handle_remind_later(payload, ctx)` [L131-L149]
  - `async def handle_callback(bot_token, cb)` [L151-L212]
  - `async def _answer_cb(bot_token, cb_id, text, show_alert)` [L215-L227]
  - `async def _send_reply(bot_token, chat_id, text)` [L230-L245]

## `backend/tg_approvals.py` (265 lines)
- **Constants**: `APPROVAL_TTL_S` (L18)
- **class `TelegramApprovalManager`** [L21-L262]
  - `def __init__()` [L28-L29]
  - `def _cleanup_expired()` [L31-L35]
  - `def _get_bot_token(db)` [L38-L41]
  - `def _resolve_target_chat(db, target_user_id)` [L44-L61]
  - `async def request_approval(title, details_text, on_approve, target_user_id, confirm_label, cancel_label, db)` [L63-L134]
  - `async def handle_callback(bot_token, cb)` [L136-L217]
  - `async def _answer_cb(bot_token, cb_id, text, show_alert)` [L219-L231]
  - `async def _edit_message(bot_token, chat_id, message_id, text)` [L233-L250]
  - `async def _clear_markup(bot_token, chat_id, message_id)` [L252-L262]

## `backend/tool_executor.py` (1252 lines)
- `def _format_fact_html(topic, answer, items)` [L25-L38]
- `def _build_schedule_trigger_and_action(args)` [L41-L159]
- **class `ToolExecutor`** [L162-L1252]
  - `def __init__(ha_api, quasar_manager, ducking_manager, device_manager)` [L165-L169]
  - `async def execute(name, raw_args, options)` [L171-L1252]

## `backend/voiceprint.py` (384 lines)
- **Constants**: `VOICEPRINT_DIR` (L18), `MODEL_NAME` (L23), `MODEL_URL` (L24), `MAX_VOICE_SAMPLES` (L25), `_MEL_FB` (L54)
- `def _safe_user_id(user_id)` [L28-L29]
- `def _hz_to_mel(hz)` [L32-L33]
- `def _mel_to_hz(mel)` [L36-L37]
- `def _build_mel_filterbank(sr, n_fft, n_mels, f_min, f_max)` [L40-L51]
- `def compute_fbank_80(pcm16_bytes, sr)` [L57-L108]
- **class `VoiceprintEngine`** [L111-L381]
  - `def __init__(base_dir)` [L114-L124]
  - `def is_model_ready()` [L126-L127]
  - `async def ensure_model(timeout_s)` [L129-L163]
  - `def _get_session()` [L165-L183]
  - `def extract_embedding(pcm16_bytes)` [L185-L201]
  - `def _profile_dir(user_id)` [L203-L204]
  - `def _load_profile_meta(user_id)` [L206-L216]
  - `def _save_profile_meta(user_id, meta)` [L218-L236]
  - `def has_enrolled_users()` [L238-L245]
  - `def list_user_samples(user_id)` [L247-L256]
  - `async def enroll_pcm(user_id, pcm16_bytes)` [L258-L299]
  - `async def enroll_audio_bytes(user_id, raw_bytes)` [L301-L316]
  - `def delete_sample(user_id, filename)` [L318-L336]
  - `def _get_centroids()` [L338-L352]
  - `def identify(pcm16_bytes, threshold, margin)` [L354-L381]

## `backend/wakeword_engine.py` (509 lines)
- **Constants**: `CHUNK_SAMPLES` (L16), `DEFAULT_COOLDOWN_S` (L17), `PREROLL_CHUNKS` (L18), `DEBUG_RING_CHUNKS` (L19), `VAD_WINDOW` (L20), `VAD_CONTEXT` (L21)
- **class `WakeWordEngine`** [L24-L509]
  - `def __init__(model_path, threshold, cooldown_s, vad_threshold, patience, capture_enabled, capture_threshold)` [L25-L61]
  - `def _resolve_file(rel_or_abs, extra_dirs)` [L63-L84]
  - `def _load_silero_vad(ort, so)` [L86-L98]
  - `def _load_model()` [L100-L185]
  - `def is_ready()` [L188-L189]
  - `def model_name()` [L192-L193]
  - `def _get_source(device_id)` [L195-L226]
  - `def _predict_chunk(src, samples_i16)` [L228-L262]
  - `def _vad_chunk(src, samples_i16)` [L264-L285]
  - `def _ww_gate(src, score, vad_p, now, thresh)` [L287-L314]
  - `def _save_capture(src, device_id, device_name, kind, score, thresh, rms_dbfs)` [L316-L353]
  - `def process_chunk(pcm_bytes, device_id, custom_threshold, device_name)` [L355-L457]
  - `def is_triggered(device_id)` [L459-L461]
  - `def consume_preroll(device_id)` [L463-L470]
  - `def reset(device_id)` [L472-L474]
  - `def reload_model(new_model_path)` [L476-L486]
  - `def set_threshold(new_threshold)` [L488-L490]
  - `def update_settings(threshold, vad_threshold, patience, capture_enabled, capture_threshold)` [L492-L509]

## `backend/web_server.py` (2514 lines)
- **class `WebServer`** [L73-L2511]
  - `def __init__(device_manager, ha_api, options_callback, options_save_callback, phrase_manager, models_callback, refresh_models_callback, ww_engine_callback, ww_engine_sync_callback, port)` [L74-L113]
  - `def _setup_routes()` [L115-L243]
  - `def _on_device_event(event_type, device)` [L245-L252]
  - `async def handle_index(request)` [L254-L293]
  - `async def handle_static(request)` [L295-L315]
  - `async def handle_get_devices(request)` [L317-L345]
  - `async def handle_delete_device(request)` [L347-L356]
  - `async def handle_device_config(request)` [L358-L370]
  - `async def handle_bulk_config(request)` [L372-L384]
  - `async def handle_device_beep(request)` [L386-L389]
  - `async def handle_device_reboot(request)` [L391-L394]
  - `async def handle_device_wake(request)` [L396-L399]
  - `async def handle_device_stop(request)` [L401-L405]
  - `async def handle_firmware_info(request)` [L407-L409]
  - `async def handle_watch_apk_info(request)` [L411-L414]
  - `async def handle_watch_apk_download(request)` [L416-L427]
  - `async def handle_device_ota(request)` [L429-L432]
  - `async def handle_bulk_ota(request)` [L434-L441]
  - `async def handle_get_areas(request)` [L443-L447]
  - `async def handle_get_media_players(request)` [L449-L453]
  - `def _safe_options(opts)` [L455-L477]
  - `async def handle_get_intercom_watch(request)` [L479-L483]
  - `async def handle_post_intercom_watch(request)` [L485-L528]
  - `async def handle_get_global(request)` [L530-L548]
  - `async def handle_refresh_models(request)` [L550-L558]
  - `async def handle_set_global(request)` [L560-L738]
  - `async def handle_regenerate_phrases(request)` [L740-L746]
  - `async def handle_phrases_status(request)` [L748-L751]
  - `async def handle_mic_test_start(request)` [L753-L766]
  - `async def handle_mic_test_audio(request)` [L768-L781]
  - `async def handle_mic_test_status(request)` [L783-L793]
  - `async def handle_last_utterance_audio(request)` [L795-L808]
  - `async def handle_last_utterance_status(request)` [L810-L818]
  - `async def handle_events(request)` [L820-L853]
  - `async def handle_ww_monitor(request)` [L855-L894]
  - `async def handle_add_yandex_station(request)` [L896-L929]
  - `def _resolve_quasar_target(param_mac, param_ip)` [L931-L940]
  - `async def handle_get_quasar_config(request)` [L942-L952]
  - `async def handle_save_quasar_config(request)` [L954-L969]
  - `async def handle_extract_ha_keywords(request)` [L971-L982]
  - `async def handle_quasar_test_route(request)` [L984-L1003]
  - `def _sync_quasar_device_metadata(mac)` [L1005-L1035]
  - `async def handle_get_quasar_version(request)` [L1037-L1061]
  - `async def handle_update_quasar(request)` [L1063-L1093]
  - `async def handle_quasar_squeezelite(request)` [L1095-L1113]
  - `async def handle_quasar_airplay(request)` [L1115-L1133]
  - `async def handle_station_alice_state(request)` [L1135-L1148]
  - `async def handle_station_airplay_state(request)` [L1150-L1165]
  - `async def _on_ha_state_changed(entity_id, new_state, old_state)` [L1167-L1198]
  - `async def start()` [L1200-L1229]
  - `async def handle_virtual_response_wav(request)` [L1235-L1249]
  - `async def handle_upload_ww_model(request)` [L1251-L1291]
  - `async def handle_streamer_config(request)` [L1293-L1317]
  - `async def handle_earcons_catalog(request)` [L1323-L1324]
  - `async def handle_earcon_preview(request)` [L1326-L1334]
  - `async def handle_device_play_earcon(request)` [L1336-L1365]
  - `def _resolve_station_ssh(mac)` [L1367-L1374]
  - `async def handle_station_native_status(request)` [L1376-L1382]
  - `async def handle_station_toggle_alice(request)` [L1384-L1397]
  - `async def handle_station_control_stationd(request)` [L1399-L1414]
  - `async def handle_station_upload_model(request)` [L1416-L1442]
  - `async def handle_station_dump_mic(request)` [L1444-L1453]
  - `async def handle_station_wifi_get(request)` [L1455-L1461]
  - `async def handle_station_wifi_save(request)` [L1463-L1481]
  - `async def handle_station_wifi_delete(request)` [L1483-L1493]
  - `async def handle_get_ha_trackers(request)` [L1498-L1528]
  - `async def handle_get_users(request)` [L1530-L1545]
  - `async def handle_save_user(request)` [L1547-L1573]
  - `async def handle_delete_user(request)` [L1575-L1585]
  - `async def handle_get_user_photos(request)` [L1587-L1590]
  - `async def handle_upload_user_photo(request)` [L1592-L1620]
  - `async def handle_get_user_photo_file(request)` [L1622-L1629]
  - `async def handle_delete_user_photo(request)` [L1631-L1636]
  - `async def handle_get_user_voice(request)` [L1638-L1646]
  - `async def handle_upload_user_voice(request)` [L1648-L1678]
  - `async def handle_delete_user_voice(request)` [L1680-L1685]
  - `async def handle_save_family_channels(request)` [L1687-L1699]
  - `async def handle_get_providers(request)` [L1701-L1713]
  - `async def handle_save_provider(request)` [L1715-L1740]
  - `async def handle_toggle_provider(request)` [L1742-L1758]
  - `async def handle_sync_provider_tools(request)` [L1760-L1790]
  - `async def handle_delete_provider(request)` [L1792-L1802]
  - `async def handle_save_provider_account(request)` [L1804-L1826]
  - `async def handle_delete_provider_account(request)` [L1828-L1846]
  - `async def handle_get_tools_audit(request)` [L1848-L1853]
  - `async def handle_test_telegram_bot(request)` [L1855-L1891]
  - `async def handle_get_memory(request)` [L1893-L1917]
  - `async def handle_add_memory(request)` [L1919-L1940]
  - `async def handle_patch_memory(request)` [L1942-L1951]
  - `async def handle_delete_memory(request)` [L1953-L1961]
  - `async def handle_cleanup_memory(request)` [L1963-L1971]
  - `async def handle_tg_userbot_auth_start(request)` [L1973-L1976]
  - `async def handle_tg_userbot_auth_verify(request)` [L1978-L1990]
  - `async def handle_mail_imap_test(request)` [L1992-L1995]
  - `async def handle_test_keenetic(request)` [L1997-L1999]
  - `async def handle_kinowatch_auth_start(request)` [L2001-L2003]
  - `async def handle_kinowatch_auth_poll(request)` [L2005-L2007]
  - `async def handle_kinowatch_folders(request)` [L2009-L2011]
  - `async def handle_test_yandex_maps(request)` [L2013-L2015]
  - `async def handle_test_homelab(request)` [L2017-L2053]
  - `async def handle_max_account_qr_start(request)` [L2055-L2062]
  - `async def handle_max_account_auth_status(request)` [L2064-L2071]
  - `async def handle_max_qr_auth(request)` [L2073-L2089]
  - `async def handle_test_big_model(request)` [L2091-L2104]
  - `async def handle_test_web_search(request)` [L2106-L2125]
  - `async def handle_get_schedules(request)` [L2130-L2135]
  - `async def handle_create_schedule(request)` [L2137-L2158]
  - `async def handle_patch_schedule(request)` [L2160-L2185]
  - `async def handle_delete_schedule(request)` [L2187-L2192]
  - `async def handle_toggle_schedule(request)` [L2194-L2222]
  - `async def handle_run_schedule(request)` [L2224-L2227]
  - `async def handle_get_schedule_runs(request)` [L2229-L2235]
  - `async def handle_get_ww_captures(request)` [L2237-L2244]
  - `async def handle_get_ww_capture_clip(request)` [L2246-L2251]
  - `async def handle_delete_ww_capture_clip(request)` [L2253-L2256]
  - `async def handle_clear_ww_captures(request)` [L2258-L2261]
  - `async def handle_download_ww_captures_archive(request)` [L2263-L2276]
  - `async def handle_get_quiet_candidates(request)` [L2278-L2284]
  - `async def handle_get_quiet_status(request)` [L2286-L2290]
  - `def _get_log_dir()` [L2293-L2294]
  - `async def handle_get_logs(request)` [L2296-L2330]
  - `async def handle_download_logs(request)` [L2332-L2368]
  - `async def handle_cluster_status(request)` [L2373-L2375]
  - `async def handle_cluster_ha_location(request)` [L2377-L2394]
  - `async def handle_backup_download(request)` [L2396-L2409]
  - `async def handle_cluster_sync_now(request)` [L2411-L2421]
  - `async def handle_cluster_set_user_home(request)` [L2423-L2434]
  - `def _check_cluster_token(request)` [L2437-L2440]
  - `async def handle_cluster_p2p_health(request)` [L2442-L2446]
  - `async def handle_cluster_p2p_sync(request)` [L2448-L2469]
  - `async def handle_cluster_p2p_delegate(request)` [L2471-L2487]
  - `async def handle_cluster_p2p_tg_message(request)` [L2489-L2502]
  - `async def handle_camera_snapshot(request)` [L2504-L2511]
- **HTTP/WS Routes**:
  - `GET "/"` -> `self.handle_index`
  - `GET "/api/devices"` -> `self.handle_get_devices`
  - `POST "/api/devices/yandex/add"` -> `self.handle_add_yandex_station`
  - `GET "/api/quasar/config"` -> `self.handle_get_quasar_config`
  - `POST "/api/quasar/config"` -> `self.handle_save_quasar_config`
  - `GET "/api/quasar/version"` -> `self.handle_get_quasar_version`
  - `POST "/api/quasar/update"` -> `self.handle_update_quasar`
  - `POST "/api/quasar/squeezelite"` -> `self.handle_quasar_squeezelite`
  - `POST "/api/quasar/airplay"` -> `self.handle_quasar_airplay`
  - `POST "/api/station/alice_state"` -> `self.handle_station_alice_state`
  - `POST "/api/station/airplay_state"` -> `self.handle_station_airplay_state`
  - `GET "/api/quasar/extract-ha-keywords"` -> `self.handle_extract_ha_keywords`
  - `POST "/api/quasar/test-route"` -> `self.handle_quasar_test_route`
  - `DELETE "/api/devices/{mac}"` -> `self.handle_delete_device`
  - `POST "/api/devices/{mac}/config"` -> `self.handle_device_config`
  - `POST "/api/devices/bulk_config"` -> `self.handle_bulk_config`
  - `POST "/api/devices/{mac}/beep"` -> `self.handle_device_beep`
  - `POST "/api/devices/{mac}/reboot"` -> `self.handle_device_reboot`
  - `POST "/api/devices/{mac}/wake"` -> `self.handle_device_wake`
  - `POST "/api/devices/{mac}/stop"` -> `self.handle_device_stop`
  - `GET "/api/areas"` -> `self.handle_get_areas`
  - `GET "/api/media_players"` -> `self.handle_get_media_players`
  - `GET "/api/global"` -> `self.handle_get_global`
  - `POST "/api/global"` -> `self.handle_set_global`
  - `GET "/api/intercom_watch"` -> `self.handle_get_intercom_watch`
  - `POST "/api/intercom_watch"` -> `self.handle_post_intercom_watch`
  - `POST "/api/models/refresh"` -> `self.handle_refresh_models`
  - `POST "/api/phrases/regenerate"` -> `self.handle_regenerate_phrases`
  - `GET "/api/phrases/status"` -> `self.handle_phrases_status`
  - `GET "/api/firmware/info"` -> `self.handle_firmware_info`
  - `GET "/api/watch/apk/info"` -> `self.handle_watch_apk_info`
  - `GET "/api/watch/apk/download"` -> `self.handle_watch_apk_download`
  - `POST "/api/devices/{mac}/ota"` -> `self.handle_device_ota`
  - `POST "/api/devices/bulk_ota"` -> `self.handle_bulk_ota`
  - `POST "/api/devices/{mac}/mic_test/start"` -> `self.handle_mic_test_start`
  - `GET "/api/devices/{mac}/mic_test/audio"` -> `self.handle_mic_test_audio`
  - `GET "/api/devices/{mac}/mic_test/status"` -> `self.handle_mic_test_status`
  - `GET "/api/devices/{mac}/last_utterance/audio"` -> `self.handle_last_utterance_audio`
  - `GET "/api/devices/{mac}/last_utterance/status"` -> `self.handle_last_utterance_status`
  - `GET "/api/events"` -> `self.handle_events`
  - `GET "/api/ww_monitor"` -> `self.handle_ww_monitor`
  - `GET "/api/ww_captures"` -> `self.handle_get_ww_captures`
  - `GET "/api/ww_captures/archive"` -> `self.handle_download_ww_captures_archive`
  - `GET "/api/ww_captures/clip/{filename}"` -> `self.handle_get_ww_capture_clip`
  - `DELETE "/api/ww_captures/clip/{filename}"` -> `self.handle_delete_ww_capture_clip`
  - `DELETE "/api/ww_captures"` -> `self.handle_clear_ww_captures`
  - `GET "/static/{filename:.*}"` -> `self.handle_static`
  - `GET "/api/virtual/{mac}/response.wav"` -> `self.handle_virtual_response_wav`
  - `POST "/api/virtual/upload_model"` -> `self.handle_upload_ww_model`
  - `PATCH "/api/devices/{mac}/streamer_config"` -> `self.handle_streamer_config`
  - `GET "/api/earcons/catalog"` -> `self.handle_earcons_catalog`
  - `GET "/api/earcons/preview/{category}/{preset}"` -> `self.handle_earcon_preview`
  - `POST "/api/devices/{mac}/play_earcon"` -> `self.handle_device_play_earcon`
  - `GET "/api/station/{mac}/native_status"` -> `self.handle_station_native_status`
  - `POST "/api/station/{mac}/toggle_alice"` -> `self.handle_station_toggle_alice`
  - `POST "/api/station/{mac}/stationd"` -> `self.handle_station_control_stationd`
  - `POST "/api/station/{mac}/upload_model"` -> `self.handle_station_upload_model`
  - `POST "/api/station/{mac}/dump_mic"` -> `self.handle_station_dump_mic`
  - `GET "/api/station/{mac}/wifi"` -> `self.handle_station_wifi_get`
  - `POST "/api/station/{mac}/wifi"` -> `self.handle_station_wifi_save`
  - `DELETE "/api/station/{mac}/wifi"` -> `self.handle_station_wifi_delete`
  - `GET "/api/users"` -> `self.handle_get_users`
  - `GET "/api/cluster/status"` -> `self.handle_cluster_status`
  - `GET "/api/cluster/ha_location"` -> `self.handle_cluster_ha_location`
  - `GET "/api/backup/download"` -> `self.handle_backup_download`
  - `POST "/api/cluster/sync_now"` -> `self.handle_cluster_sync_now`
  - `POST "/api/cluster/set_user_home"` -> `self.handle_cluster_set_user_home`
  - `GET "/api/cluster/health"` -> `self.handle_cluster_p2p_health`
  - `POST "/api/cluster/sync"` -> `self.handle_cluster_p2p_sync`
  - `POST "/api/cluster/delegate"` -> `self.handle_cluster_p2p_delegate`
  - `POST "/api/cluster/tg_message"` -> `self.handle_cluster_p2p_tg_message`
  - `POST "/api/users"` -> `self.handle_save_user`
  - `GET "/api/ha/trackers"` -> `self.handle_get_ha_trackers`
  - `DELETE "/api/users/{user_id}"` -> `self.handle_delete_user`
  - `GET "/api/users/{user_id}/photos"` -> `self.handle_get_user_photos`
  - `POST "/api/users/{user_id}/photos"` -> `self.handle_upload_user_photo`
  - `GET "/api/users/{user_id}/photos/{filename}"` -> `self.handle_get_user_photo_file`
  - `DELETE "/api/users/{user_id}/photos/{filename}"` -> `self.handle_delete_user_photo`
  - `GET "/api/users/{user_id}/voice"` -> `self.handle_get_user_voice`
  - `POST "/api/users/{user_id}/voice"` -> `self.handle_upload_user_voice`
  - `DELETE "/api/users/{user_id}/voice/{filename}"` -> `self.handle_delete_user_voice`
  - `POST "/api/family/channels"` -> `self.handle_save_family_channels`
  - `GET "/api/providers"` -> `self.handle_get_providers`
  - `POST "/api/providers"` -> `self.handle_save_provider`
  - `POST "/api/providers/{provider_id}/toggle"` -> `self.handle_toggle_provider`
  - `POST "/api/providers/{provider_id}/sync_tools"` -> `self.handle_sync_provider_tools`
  - `POST "/api/providers/builtin.telegram_bot/test"` -> `self.handle_test_telegram_bot`
  - `POST "/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/start"` -> `self.handle_tg_userbot_auth_start`
  - `POST "/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/verify"` -> `self.handle_tg_userbot_auth_verify`
  - `POST "/api/providers/builtin.max_userbot/accounts/{account_id}/auth/qr"` -> `self.handle_max_account_qr_start`
  - `GET "/api/providers/builtin.max_userbot/accounts/{account_id}/auth/status"` -> `self.handle_max_account_auth_status`
  - `POST "/api/providers/builtin.mail_imap/accounts/{account_id}/test"` -> `self.handle_mail_imap_test`
  - `POST "/api/providers/builtin.keenetic/test"` -> `self.handle_test_keenetic`
  - `POST "/api/providers/builtin.kinowatch/auth/start"` -> `self.handle_kinowatch_auth_start`
  - `POST "/api/providers/builtin.kinowatch/auth/poll"` -> `self.handle_kinowatch_auth_poll`
  - `POST "/api/providers/builtin.kinowatch/folders"` -> `self.handle_kinowatch_folders`
  - `POST "/api/providers/builtin.yandex_maps/test"` -> `self.handle_test_yandex_maps`
  - `POST "/api/providers/builtin.homelab/test"` -> `self.handle_test_homelab`
  - `POST "/api/providers/builtin.max_userbot/qr"` -> `self.handle_max_qr_auth`
  - `POST "/api/providers/{provider_id}/accounts"` -> `self.handle_save_provider_account`
  - `DELETE "/api/providers/accounts/{account_id}"` -> `self.handle_delete_provider_account`
  - `DELETE "/api/providers/{provider_id}"` -> `self.handle_delete_provider`
  - `GET "/api/tools/audit"` -> `self.handle_get_tools_audit`
  - `POST "/api/big_models/test"` -> `self.handle_test_big_model`
  - `POST "/api/web_search/test"` -> `self.handle_test_web_search`
  - `GET "/api/memory"` -> `self.handle_get_memory`
  - `POST "/api/memory"` -> `self.handle_add_memory`
  - `POST "/api/memory/cleanup"` -> `self.handle_cleanup_memory`
  - `PATCH "/api/memory/{item_id}"` -> `self.handle_patch_memory`
  - `DELETE "/api/memory/{item_id}"` -> `self.handle_delete_memory`
  - `GET "/api/schedules"` -> `self.handle_get_schedules`
  - `POST "/api/schedules"` -> `self.handle_create_schedule`
  - `PATCH "/api/schedules/{job_id}"` -> `self.handle_patch_schedule`
  - `DELETE "/api/schedules/{job_id}"` -> `self.handle_delete_schedule`
  - `POST "/api/schedules/{job_id}/toggle"` -> `self.handle_toggle_schedule`
  - `POST "/api/schedules/{job_id}/run"` -> `self.handle_run_schedule`
  - `GET "/api/schedules/{job_id}/runs"` -> `self.handle_get_schedule_runs`
  - `GET "/api/quiet_mode/candidates"` -> `self.handle_get_quiet_candidates`
  - `GET "/api/quiet_mode/status"` -> `self.handle_get_quiet_status`
  - `GET "/api/logs"` -> `self.handle_get_logs`
  - `GET "/api/logs/download"` -> `self.handle_download_logs`
  - `GET "/api/camera/snapshot/{entity_id}"` -> `self.handle_camera_snapshot`

## `backend/ww_capture.py` (278 lines)
- **Constants**: `DEFAULT_CAPTURE_DIR` (L17), `MAX_CAPTURES` (L22), `CSV_COLUMNS` (L23)
- **class `WakeWordCaptureStore`** [L40-L275]
  - `def __init__(base_dir, max_files)` [L43-L50]
  - `def _load()` [L52-L70]
  - `def _persist_locked()` [L72-L78]
  - `def _prune_locked()` [L80-L94]
  - `def save_clip(mac, device_name, wav_bytes, score, threshold, capture_threshold, rms_dbfs, model, kind, mode)` [L96-L160]
  - `def update_outcome(clip_id, outcome, transcript)` [L162-L179]
  - `def list_clips(mac, limit)` [L181-L196]
  - `def get_clip_path(filename)` [L198-L205]
  - `def delete_clip(filename)` [L207-L225]
  - `def clear_clips(mac)` [L227-L248]
  - `def build_zip_bytes(mac)` [L250-L275]

## `client/debug_client.py` (208 lines)
- **Constants**: `FORMAT` (L17), `CHANNELS` (L18), `SEND_RATE` (L19), `RECEIVE_RATE` (L20), `CHUNK` (L21)
- **class `DebugClient`** [L23-L194]
  - `def __init__(ws_url, device_id, name, no_register)` [L24-L33]
  - `async def _heartbeat_loop(ws)` [L35-L48]
  - `async def _read_mic_and_send(ws)` [L50-L83]
  - `async def _receive_and_play(ws)` [L85-L144]
  - `async def _read_console_and_send(ws)` [L146-L156]
  - `async def run()` [L158-L194]

## `client/streamer.py` (538 lines)
- **Constants**: `SAMPLE_RATE_INPUT` (L56), `SAMPLE_RATE_OUTPUT` (L57), `AUDIO_CHANNELS` (L58), `AUDIO_FORMAT` (L59), `CHUNK_SIZE` (L60)
- `def clean_device_name(name)` [L63-L75]
- `def resample_pcm(pcm_bytes, in_rate, out_rate)` [L78-L100]
- `def list_audio_devices()` [L103-L149]
- `def resolve_device_index(p, identifier, is_input)` [L152-L184]
- **class `StreamerClient`** [L187-L497]
  - `def __init__(ws_url, mac, name, input_id, output_id, enable_playback)` [L188-L205]
  - `def _log_selected_devices()` [L207-L229]
  - `async def _send_mic_stream(ws)` [L231-L300]
  - `async def _receive_and_play(ws)` [L302-L393]
  - `def _handle_json_message(text)` [L395-L427]
  - `async def _heartbeat_loop(ws)` [L429-L442]
  - `async def run()` [L444-L490]
  - `def close()` [L492-L497]
- `def main()` [L500-L534]

## `client/test_text.py` (43 lines)
- `async def send_text(ip, text)` [L7-L29]

## `client/watch_emulator.py` (98 lines)
- `async def run_emulator(url, mac, name, api_key, wav_path, send_tg)` [L8-L79]
- `def main()` [L82-L94]

## `convert_model.py` (30 lines)
- `def convert_tflite_to_c_array(tflite_path, header_path)` [L3-L21]

## `tests/test_multi_home.py` (253 lines)
- **Constants**: `BACKEND_DIR` (L14)
- **class `TestMultiHomeCluster(unittest.TestCase)`** [L22-L249]
  - `def test_01_kv_scope_registry_mandatory()` [L23-L32]
  - `def test_02_legacy_v1_to_v2_migration_and_fts()` [L34-L119]
  - `def test_03_two_node_live_cluster_sync_failover_and_delegation()` [L121-L122]
  - `async def _async_two_node_test()` [L124-L249]

## `tools/mic_diagnostic.py` (304 lines)
- **Constants**: `RECORDINGS_DIR` (L24)
- `def find_esp_port()` [L27-L37]
- `def send_and_wait(ser, cmd, wait_sec)` [L39-L49]
- `def analyze_audio_samples(samples, sample_rate)` [L51-L87]
- `def record_wav(ser, duration_sec, filename)` [L89-L185]
- `def main()` [L187-L301]

## `tools/test_local_wakeword.py` (44 lines)
- SYNTAX ERROR: invalid non-printable character U+FEFF (tools/test_local_wakeword.py, line 1)

## Non-Python Tracked Code & Config Files
- `.gitignore` (42 lines)
- `AGENTS.md` (141 lines)
- `CHANGELOG.md` (1091 lines)
- `Dockerfile` (37 lines)
- `README.md` (267 lines)
- `backend/requirements.txt` (11 lines)
- `backend/station_dist/alice_watcher_init.sh` (19 lines)
- `backend/station_dist/alice_watcher_service.sh` (272 lines)
- `backend/station_dist/porfiriy_stationd_init.sh` (18 lines)
- `backend/station_dist/porfiriy_stationd_service.sh` (107 lines)
- `backend/station_dist/squeezelite_init.sh` (21 lines)
- `backend/station_dist/squeezelite_service.sh` (141 lines)
- `backend/station_dist/station_airplay_init.sh` (20 lines)
- `backend/station_dist/station_airplay_service.sh` (89 lines)
- `backend/station_dist/version.json` (29 lines)
- `build.yaml` (4 lines)
- `client/requirements.txt` (2 lines)
- `client/run_streamer.bat` (14 lines)
- `config.yaml` (42 lines)
- `docs/AUDIO_AND_MEDIA_ARCHITECTURE.md` (29 lines)
- `esp32_firmware/platformio.ini` (47 lines)
- `esp32_firmware/src/diagnostic_main.cpp` (444 lines)
- `esp32_firmware/src/main.cpp` (1420 lines)
- `porfiriy.json` (15 lines)
- `repository.yaml` (3 lines)
- `run.sh` (15 lines)
- `tools/run_diagnostic.bat` (17 lines)
- `tools/run_wakeword_test.bat` (6 lines)
- `translations/en.yaml` (20 lines)
- `translations/ru.yaml` (20 lines)
- `wear_os_app/app/build.gradle.kts` (91 lines)
- `wear_os_app/app/proguard-rules.pro` (10 lines)
- `wear_os_app/app/src/main/AndroidManifest.xml` (94 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/MainActivity.kt` (174 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/MicRecorder.kt` (227 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyAssistService.kt` (28 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyComplicationService.kt` (67 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyOrbCanvas.kt` (206 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyScreen.kt` (594 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyViewModel.kt` (524 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/PorfiriyWebSocketClient.kt` (658 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/SettingsScreen.kt` (378 lines)
- `wear_os_app/app/src/main/java/ru/porfiriy/watch/SettingsStore.kt` (278 lines)
- `wear_os_app/app/src/main/res/drawable/ic_porfiriy_watch.xml` (20 lines)
- `wear_os_app/app/src/main/res/values/strings.xml` (5 lines)
- `wear_os_app/app/src/main/res/xml/assist_service.xml` (5 lines)
- `wear_os_app/app/src/main/res/xml/file_paths.xml` (4 lines)
- `wear_os_app/app/src/main/res/xml/network_security_config.xml` (8 lines)
- `wear_os_app/build.gradle.kts` (4 lines)
- `wear_os_app/gradle.properties` (4 lines)
- `wear_os_app/gradle/wrapper/gradle-wrapper.properties` (7 lines)
- `wear_os_app/gradlew` (249 lines)
- `wear_os_app/gradlew.bat` (92 lines)
- `wear_os_app/settings.gradle.kts` (18 lines)