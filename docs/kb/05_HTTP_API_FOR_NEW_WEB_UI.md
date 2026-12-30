# 05. HTTP API (контракт для нового Web UI)

Сгенерировано из кода командой `python tools/kb_index.py build`. Обработчики лежат в `backend/api/*`.

## debug_and_legacy_routes

| Метод | Путь | Handler |
|---|---|---|
| GET | `/api/quasar/config` | `handle_get_quasar_config` |
| POST | `/api/quasar/config` | `handle_save_quasar_config` |
| GET | `/api/quasar/version` | `handle_get_quasar_version` |
| POST | `/api/quasar/update` | `handle_update_quasar` |
| POST | `/api/station/alice_state` | `handle_station_alice_state` |
| GET | `/api/quasar/extract-ha-keywords` | `handle_extract_ha_keywords` |
| POST | `/api/quasar/test-route` | `handle_quasar_test_route` |
| GET | `/api/firmware/info` | `handle_firmware_info` |
| POST | `/api/devices/{mac}/ota` | `handle_device_ota` |
| POST | `/api/devices/bulk_ota` | `handle_bulk_ota` |
| GET | `/api/virtual/{mac}/response.wav` | `handle_virtual_response_wav` |
| POST | `/api/virtual/upload_model` | `handle_upload_ww_model` |
| PATCH | `/api/devices/{mac}/streamer_config` | `handle_streamer_config` |
| POST | `/api/debug/turn` | `handle_debug_turn` |

## devices_station_routes

| Метод | Путь | Handler |
|---|---|---|
| GET | `/api/devices` | `handle_get_devices` |
| POST | `/api/devices/yandex/add` | `handle_add_yandex_station` |
| POST | `/api/quasar/squeezelite` | `handle_quasar_squeezelite` |
| POST | `/api/quasar/airplay` | `handle_quasar_airplay` |
| POST | `/api/station/airplay_state` | `handle_station_airplay_state` |
| DELETE | `/api/devices/{mac}` | `handle_delete_device` |
| POST | `/api/devices/{mac}/config` | `handle_device_config` |
| POST | `/api/devices/bulk_config` | `handle_bulk_config` |
| POST | `/api/devices/{mac}/beep` | `handle_device_beep` |
| POST | `/api/devices/{mac}/reboot` | `handle_device_reboot` |
| POST | `/api/devices/{mac}/wake` | `handle_device_wake` |
| POST | `/api/devices/{mac}/stop` | `handle_device_stop` |
| GET | `/api/areas` | `handle_get_areas` |
| GET | `/api/media_players` | `handle_get_media_players` |
| GET | `/api/watch/apk/info` | `handle_watch_apk_info` |
| GET | `/api/watch/apk/download` | `handle_watch_apk_download` |
| POST | `/api/devices/{mac}/mic_test/start` | `handle_mic_test_start` |
| GET | `/api/devices/{mac}/mic_test/audio` | `handle_mic_test_audio` |
| GET | `/api/devices/{mac}/mic_test/status` | `handle_mic_test_status` |
| GET | `/api/devices/{mac}/last_utterance/audio` | `handle_last_utterance_audio` |
| GET | `/api/devices/{mac}/last_utterance/status` | `handle_last_utterance_status` |
| GET | `/api/events` | `handle_events` |
| GET | `/api/ww_monitor` | `handle_ww_monitor` |
| GET | `/api/ww_captures` | `handle_get_ww_captures` |
| GET | `/api/ww_captures/archive` | `handle_download_ww_captures_archive` |
| GET | `/api/ww_captures/clip/{filename}` | `handle_get_ww_capture_clip` |
| DELETE | `/api/ww_captures/clip/{filename}` | `handle_delete_ww_capture_clip` |
| DELETE | `/api/ww_captures` | `handle_clear_ww_captures` |
| GET | `/api/earcons/catalog` | `handle_earcons_catalog` |
| GET | `/api/earcons/preview/{category}/{preset}` | `handle_earcon_preview` |
| POST | `/api/devices/{mac}/play_earcon` | `handle_device_play_earcon` |
| GET | `/api/station/{mac}/native_status` | `handle_station_native_status` |
| POST | `/api/station/{mac}/toggle_alice` | `handle_station_toggle_alice` |
| POST | `/api/station/{mac}/stationd` | `handle_station_control_stationd` |
| POST | `/api/station/{mac}/upload_model` | `handle_station_upload_model` |
| POST | `/api/station/{mac}/dump_mic` | `handle_station_dump_mic` |
| GET | `/api/station/{mac}/wifi` | `handle_station_wifi_get` |
| POST | `/api/station/{mac}/wifi` | `handle_station_wifi_save` |
| DELETE | `/api/station/{mac}/wifi` | `handle_station_wifi_delete` |

## providers_plugins_routes

| Метод | Путь | Handler |
|---|---|---|
| GET | `/api/providers` | `handle_get_providers` |
| POST | `/api/providers` | `handle_save_provider` |
| POST | `/api/providers/{provider_id}/toggle` | `handle_toggle_provider` |
| POST | `/api/providers/{provider_id}/sync_tools` | `handle_sync_provider_tools` |
| POST | `/api/providers/{provider_id}/sync_mcp` | `handle_sync_provider_mcp` |
| GET | `/api/providers/{provider_id}/usage` | `handle_get_provider_usage` |
| GET | `/api/providers/{provider_id}/models` | `handle_get_provider_models` |
| GET | `/api/agent/jobs` | `handle_get_agent_jobs` |
| POST | `/api/agent/jobs/{job_id}/cancel` | `handle_cancel_agent_job` |
| GET | `/api/providers/{provider_id}/ma_players` | `handle_provider_ma_players` |
| POST | `/api/providers/builtin.telegram_bot/test` | `handle_test_telegram_bot` |
| POST | `/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/start` | `handle_tg_userbot_auth_start` |
| POST | `/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/verify` | `handle_tg_userbot_auth_verify` |
| POST | `/api/providers/builtin.max_userbot/accounts/{account_id}/auth/qr` | `handle_max_account_qr_start` |
| GET | `/api/providers/builtin.max_userbot/accounts/{account_id}/auth/status` | `handle_max_account_auth_status` |
| POST | `/api/providers/builtin.mail_imap/accounts/{account_id}/test` | `handle_mail_imap_test` |
| POST | `/api/providers/builtin.keenetic/test` | `handle_test_keenetic` |
| POST | `/api/providers/builtin.kinowatch/auth/start` | `handle_kinowatch_auth_start` |
| POST | `/api/providers/builtin.kinowatch/auth/poll` | `handle_kinowatch_auth_poll` |
| POST | `/api/providers/builtin.kinowatch/folders` | `handle_kinowatch_folders` |
| POST | `/api/providers/builtin.yandex_maps/test` | `handle_test_yandex_maps` |
| POST | `/api/providers/builtin.homelab/test` | `handle_test_homelab` |
| POST | `/api/providers/{provider_id}/test` | `handle_test_provider` |
| POST | `/api/providers/builtin.max_userbot/qr` | `handle_max_qr_auth` |
| POST | `/api/providers/{provider_id}/accounts` | `handle_save_provider_account` |
| DELETE | `/api/providers/accounts/{account_id}` | `handle_delete_provider_account` |
| DELETE | `/api/providers/{provider_id}` | `handle_delete_provider` |
| GET | `/api/tools/audit` | `handle_get_tools_audit` |
| POST | `/api/big_models/test` | `handle_test_big_model` |
| POST | `/api/web_search/test` | `handle_test_web_search` |

## system_cluster_schedules_routes

| Метод | Путь | Handler |
|---|---|---|
| GET | `/api/global` | `handle_get_global` |
| POST | `/api/global` | `handle_set_global` |
| GET | `/api/intercom_watch` | `handle_get_intercom_watch` |
| POST | `/api/intercom_watch` | `handle_post_intercom_watch` |
| POST | `/api/models/refresh` | `handle_refresh_models` |
| POST | `/api/phrases/regenerate` | `handle_regenerate_phrases` |
| GET | `/api/phrases/status` | `handle_phrases_status` |
| GET | `/api/cluster/status` | `handle_cluster_status` |
| GET | `/api/cluster/ha_location` | `handle_cluster_ha_location` |
| GET | `/api/backup/download` | `handle_backup_download` |
| POST | `/api/backup/restore` | `handle_backup_restore` |
| GET | `/api/system/self_check` | `handle_system_self_check` |
| GET | `/api/activity/feed` | `handle_activity_feed` |
| GET | `/api/big_models/status` | `handle_big_models_status` |
| POST | `/api/big_models/unban` | `handle_big_models_unban` |
| POST | `/api/big_models/auto_pick` | `handle_big_models_auto_pick` |
| POST | `/api/cluster/sync_now` | `handle_cluster_sync_now` |
| POST | `/api/cluster/set_user_home` | `handle_cluster_set_user_home` |
| GET | `/api/cluster/health` | `handle_cluster_p2p_health` |
| POST | `/api/cluster/sync` | `handle_cluster_p2p_sync` |
| POST | `/api/cluster/delegate` | `handle_cluster_p2p_delegate` |
| POST | `/api/cluster/tg_message` | `handle_cluster_p2p_tg_message` |
| GET | `/api/scenarios` | `handle_get_scenarios` |
| POST | `/api/scenarios` | `handle_save_scenario` |
| DELETE | `/api/scenarios/{scenario_id}` | `handle_delete_scenario` |
| GET | `/api/memory` | `handle_get_memory` |
| POST | `/api/memory` | `handle_add_memory` |
| POST | `/api/memory/cleanup` | `handle_cleanup_memory` |
| PATCH | `/api/memory/{item_id}` | `handle_patch_memory` |
| DELETE | `/api/memory/{item_id}` | `handle_delete_memory` |
| GET | `/api/schedules` | `handle_get_schedules` |
| POST | `/api/schedules` | `handle_create_schedule` |
| PATCH | `/api/schedules/{job_id}` | `handle_patch_schedule` |
| DELETE | `/api/schedules/{job_id}` | `handle_delete_schedule` |
| POST | `/api/schedules/{job_id}/toggle` | `handle_toggle_schedule` |
| POST | `/api/schedules/{job_id}/run` | `handle_run_schedule` |
| GET | `/api/schedules/{job_id}/runs` | `handle_get_schedule_runs` |
| GET | `/api/quiet_mode/candidates` | `handle_get_quiet_candidates` |
| GET | `/api/quiet_mode/status` | `handle_get_quiet_status` |
| GET | `/api/logs` | `handle_get_logs` |
| GET | `/api/logs/download` | `handle_download_logs` |
| GET | `/api/camera/snapshot/{entity_id}` | `handle_camera_snapshot` |

## users_biometrics_routes

| Метод | Путь | Handler |
|---|---|---|
| GET | `/api/users` | `handle_get_users` |
| POST | `/api/users` | `handle_save_user` |
| GET | `/api/ha/trackers` | `handle_get_ha_trackers` |
| DELETE | `/api/users/{user_id}` | `handle_delete_user` |
| GET | `/api/users/{user_id}/photos` | `handle_get_user_photos` |
| POST | `/api/users/{user_id}/photos` | `handle_upload_user_photo` |
| GET | `/api/users/{user_id}/photos/{filename}` | `handle_get_user_photo_file` |
| DELETE | `/api/users/{user_id}/photos/{filename}` | `handle_delete_user_photo` |
| GET | `/api/users/{user_id}/face` | `handle_get_user_face_profile` |
| POST | `/api/users/{user_id}/face/scan` | `handle_scan_user_face` |
| DELETE | `/api/users/{user_id}/face` | `handle_delete_user_face_templates` |
| GET | `/api/users/{user_id}/voice` | `handle_get_user_voice` |
| POST | `/api/users/{user_id}/voice` | `handle_upload_user_voice` |
| DELETE | `/api/users/{user_id}/voice/{filename}` | `handle_delete_user_voice` |
| POST | `/api/family/channels` | `handle_save_family_channels` |

## web_server (core)

| Метод | Путь | Handler |
|---|---|---|
| GET | `/` | `handle_index` |
| GET | `/static/{filename:.*}` | `handle_static` |
| GET | `/assets/{filename:.*}` | `handle_static_asset` |

> Модуль `debug_and_legacy_routes` содержит маршруты ESP32 OTA / Quasar / PC-стримера только ради старого UI — удалить вместе с ним.
