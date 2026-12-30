"""Global Options, Phrases, Memory, Persistent Schedules, Intercom Watch, Quiet Mode, Logs, Camera, Backup & Multi-Home Cluster P2P Routes."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web

from api._deps import (
    get_big_models,
    get_db,
    get_mcp_client,
    get_presence_proxy,
    get_quiet_mode,
    get_scheduler,
    get_serper,
    get_ww_captures,
)
from audio_utils import (
    compute_ambient_gain,
    compute_earcon_volume,
    get_earcon_pcm,
    get_earcon_wav,
    list_earcon_presets,
)
from config import CANONICAL_PROMPTS, get_addon_version
from plugins.keenetic import KeeneticPlugin
from plugins.kinowatch import KinoWatchPlugin
from plugins.mail_imap import MailImapPlugin
from plugins.telegram_bot import TelegramBotPlugin
from plugins.telegram_userbot import TelegramUserbotPlugin
from plugins.yandex_maps import YandexMapsPlugin

logger = logging.getLogger("web_server")


class SystemClusterSchedulesRoutesMixin:
    def _safe_options(self, opts: Dict[str, Any]) -> Dict[str, Any]:
        safe = dict(opts)
        key = safe.get("gemini_api_key", "")
        safe["has_api_key"] = bool(key)
        if key:
            keys = [k.strip() for k in key.split(",") if k.strip()]
            safe["gemini_api_key"] = ",".join([k[:4] + "..." + k[-4:] if len(k) >= 8 else "********" for k in keys])

        ma_key = safe.get("ma_api_key", "")
        safe["has_ma_api_key"] = bool(ma_key)
        if ma_key:
            safe["ma_api_key"] = ma_key[:4] + "..." + ma_key[-4:] if len(ma_key) >= 8 else "********"

        op_key = safe.get("openai_api_key", "")
        safe["has_openai_api_key"] = bool(op_key)
        if op_key:
            safe["openai_api_key"] = op_key[:3] + "..." + op_key[-3:] if len(op_key) >= 6 else "******"

        serper_key = safe.get("serper_api_key", "")
        safe["has_serper_api_key"] = bool(serper_key)
        if serper_key:
            safe["serper_api_key"] = serper_key[:4] + "..." + serper_key[-4:] if len(serper_key) >= 8 else "********"
        return safe

    async def handle_get_intercom_watch(self, request):
        from intercom_watcher import intercom_watcher_singleton

        opts = self.options_callback() if self.options_callback else {}
        return web.json_response(intercom_watcher_singleton.get_status(opts))

    async def handle_post_intercom_watch(self, request):
        from intercom_watcher import intercom_watcher_singleton

        opts = self.options_callback() if self.options_callback else {}
        data = await request.json()
        changed = {}
        for k in (
            "intercom_camera_entity",
            "intercom_switch_entity",
            "intercom_min_face_pct",
            "intercom_yunet_score",
            "intercom_gemini_confidence",
            "intercom_fps",
            "intercom_debug_tg",
            "intercom_dry_run",
            "intercom_ring_sensor",
            "intercom_open_on_ring",
            "intercom_auto_watch_mode",
            "intercom_require_gemini",
            "intercom_sface_threshold",
            "intercom_face_model",
            "intercom_security_profile",
            "intercom_consensus_frames",
            "intercom_liveness_enabled",
            "intercom_liveness_threshold",
        ):
            if k in data:
                opts[k] = data[k]
                changed[k] = data[k]
        if changed and self.options_save_callback:
            _save_res = self.options_save_callback(changed)
            if asyncio.iscoroutine(_save_res):
                await _save_res
            intercom_watcher_singleton.apply_config_update(opts)

        act = str(data.get("action") or "").strip().lower()
        if "intercom_auto_watch_mode" in changed and not act:
            await intercom_watcher_singleton.reconcile_auto_watch(get_presence_proxy(), self.ha_api, opts)
        if act == "start":
            st = await intercom_watcher_singleton.start(
                self.ha_api,
                opts,
                duration_minutes=float(data.get("duration_minutes") or 15.0),
                delay_seconds=float(data.get("delay_seconds") or 0.0),
                target_person=str(data.get("target_person") or "").strip(),
                dry_run=data.get("dry_run"),
                debug_tg=data.get("debug_tg"),
            )
            return web.json_response(st)
        if act == "stop":
            st = await intercom_watcher_singleton.stop("webui_stopped")
            return web.json_response(st)
        return web.json_response(intercom_watcher_singleton.get_status(opts))

    async def handle_get_global(self, request):
        opts = self.options_callback() if self.options_callback else {}
        models = self.models_callback() if self.models_callback else []
        media_players = []
        if self.ha_api:
            try:
                media_players = await self.ha_api.get_media_players()
            except Exception as e:
                logger.warning(f"Error fetching media players for global settings: {e}")
        return web.json_response({
            "version": get_addon_version(),
            "options": self._safe_options(opts),
            "models": models,
            "big_models_health": get_big_models().get_health_map(),
            "media_players": media_players,
            "addon_version": get_addon_version(),
            "bundled_quasar_version": self.quasar_manager.get_bundled_version_info().get("version", ""),
            "canonical_prompts": CANONICAL_PROMPTS,
        })

    async def handle_refresh_models(self, request):
        if self.refresh_models_callback:
            try:
                models = await self.refresh_models_callback()
                return web.json_response({"success": True, "models": models})
            except Exception as e:
                logger.error(f"Error refreshing models via API: {e}")
                return web.json_response({"success": False, "error": str(e)}, status=500)
        return web.json_response({"success": False, "error": "Model refresher not configured"}, status=400)

    async def handle_set_global(self, request):
        try:
            data = await request.json()
            current_opts = self.options_callback() if self.options_callback else {}
            updated_opts = dict(current_opts)
            
            allowed_fields = [
                "gemini_api_key", "gemini_model", "gemini_fallback_model",
                "gemini_dialogue_model", "gemini_dialogue_thinking_level", "normalize_numbers_enabled",
                "ww_server_enabled", "big_models_enabled", "big_models_threshold_chars", "big_models_pool",
                "web_search_model", "serper_api_key",
                "voice_name", "temperature",
                "thinking_timeout_s", "enable_google_search", "vad_silence_duration_ms",
                "enable_barge_in", "barge_in_threshold_rms", "prompt_persona", "prompt_users",
                "prompt_smart_home", "prompt_general",
                "ducking_mode", "enable_media_ducking", "ducking_volume_factor", "default_media_player",
                "ma_api_key", "regenerate_phrases",
                "ww_server_threshold", "ww_server_model_path", "ww_server_vad_threshold",
                "ww_server_patience", "ww_server_capture_enabled", "ww_server_capture_threshold",
                "openai_api_enabled", "openai_api_port", "openai_api_key", "default_airplay_player",
                "earcon_volume_enabled", "earcon_volume_preset",
                "earcon_smarthome_enabled", "earcon_smarthome_preset", "earcon_wake_preset",
                "earcon_eos_enabled", "earcon_eos_preset", "earcon_volume_scale",
                "quiet_mode_enabled", "quiet_mode_start", "quiet_mode_end",
                "quiet_mode_entities", "quiet_mode_ww_threshold",
                "quiet_mode_mute_wake_earcon", "quiet_mode_volume",
                "quiet_mode_silence_dbfs", "quiet_mode_force",
                "intercom_camera_entity", "intercom_switch_entity", "intercom_ring_sensor",
                "intercom_min_face_pct", "intercom_yunet_score", "intercom_gemini_confidence",
                "intercom_fps", "intercom_sface_threshold",
                "intercom_debug_tg", "intercom_dry_run", "intercom_open_on_ring", "intercom_auto_watch_mode", "intercom_require_gemini",
            ]
            
            for field in allowed_fields:
                if field in data:
                    val = data[field]
                    if field == "gemini_api_key":
                        # Если передан пустой или маскированный ключ — оставляем прежний
                        if val and "..." not in str(val) and "*" not in str(val):
                            updated_opts[field] = str(val).strip()
                    elif field in ("ma_api_key", "serper_api_key"):
                        if val is not None:
                            sval = str(val).strip()
                            if "..." not in sval and "*" not in sval:
                                updated_opts[field] = sval
                    elif field == "ducking_mode":
                        if str(val) in ["same_area", "all", "disabled"]:
                            updated_opts[field] = str(val)
                            updated_opts["enable_media_ducking"] = (str(val) != "disabled")
                    elif field == "enable_media_ducking":
                        bval = bool(val)
                        updated_opts[field] = bval
                        if not bval:
                            updated_opts["ducking_mode"] = "disabled"
                        elif updated_opts.get("ducking_mode") == "disabled":
                            updated_opts["ducking_mode"] = "same_area"
                    elif field in ["thinking_timeout_s", "vad_silence_duration_ms", "barge_in_threshold_rms", "openai_api_port"]:
                        try:
                            updated_opts[field] = int(val)
                        except (ValueError, TypeError):
                            pass
                    elif field == "earcon_volume_scale":
                        try:
                            updated_opts[field] = round(max(0.15, min(1.50, float(val))), 2)
                        except (ValueError, TypeError):
                            pass
                    elif field in ["temperature", "ducking_volume_factor"]:
                        try:
                            updated_opts[field] = float(val)
                        except (ValueError, TypeError):
                            pass
                    elif field == "ww_server_threshold":
                        try:
                            new_thr = max(0.05, min(1.0, float(val)))
                            updated_opts[field] = new_thr
                        except (ValueError, TypeError):
                            pass
                    elif field == "ww_server_vad_threshold":
                        try:
                            updated_opts[field] = max(0.0, min(0.9, float(val)))
                        except (ValueError, TypeError):
                            pass
                    elif field == "ww_server_patience":
                        try:
                            updated_opts[field] = max(1, min(6, int(val)))
                        except (ValueError, TypeError):
                            pass
                    elif field == "ww_server_capture_threshold":
                        try:
                            updated_opts[field] = max(0.05, min(0.99, float(val)))
                        except (ValueError, TypeError):
                            pass
                    elif field == "ww_server_model_path":
                        updated_opts[field] = str(val or "porfiriy.onnx").strip() or "porfiriy.onnx"
                    elif field in ["enable_google_search", "enable_barge_in", "regenerate_phrases", "openai_api_enabled", "big_models_enabled", "earcon_volume_enabled", "earcon_smarthome_enabled", "earcon_eos_enabled", "quiet_mode_enabled", "quiet_mode_mute_wake_earcon", "normalize_numbers_enabled", "ww_server_enabled", "ww_server_capture_enabled", "intercom_debug_tg", "intercom_dry_run", "intercom_open_on_ring", "intercom_require_gemini"]:
                        updated_opts[field] = bool(val)
                    elif field in ["intercom_min_face_pct", "intercom_yunet_score", "intercom_gemini_confidence", "intercom_fps", "intercom_sface_threshold"]:
                        try:
                            updated_opts[field] = float(val)
                        except (ValueError, TypeError):
                            pass
                    elif field == "quiet_mode_entities":
                        if isinstance(val, list):
                            updated_opts[field] = [str(x).strip() for x in val if str(x).strip()]
                    elif field in ["quiet_mode_ww_threshold", "quiet_mode_volume", "quiet_mode_silence_dbfs"]:
                        try:
                            fval = float(val)
                            if field == "quiet_mode_ww_threshold":
                                fval = max(0.05, min(0.98, fval))
                            elif field == "quiet_mode_volume":
                                fval = max(0.0, min(1.0, fval))
                            else:
                                fval = max(-70.0, min(-15.0, fval))
                            updated_opts[field] = fval
                        except (ValueError, TypeError):
                            pass
                    elif field == "quiet_mode_force":
                        if str(val).strip().lower() in ("auto", "on", "off"):
                            updated_opts[field] = str(val).strip().lower()
                    elif field == "intercom_auto_watch_mode":
                        mval = str(val or "off").strip().lower()
                        if mval in ("off", "on_leave_30m", "while_away", "always"):
                            updated_opts[field] = mval
                    elif field == "big_models_threshold_chars":
                        try:
                            updated_opts[field] = max(500, min(100000, int(val)))
                        except (ValueError, TypeError):
                            pass
                    elif field == "big_models_pool":
                        if isinstance(val, list):
                            cleaned_pool = []
                            for idx, item in enumerate(val):
                                if isinstance(item, dict) and str(item.get("model") or "").strip():
                                    cleaned_pool.append({
                                        "model": str(item["model"]).strip(),
                                        "priority": int(item.get("priority", idx + 1)),
                                        "enabled": bool(item.get("enabled", True)),
                                    })
                            updated_opts[field] = cleaned_pool
                    elif field in ["openai_api_key", "default_airplay_player"]:
                        sval = str(val).strip()
                        if field == "openai_api_key" and ("..." in sval or "*" in sval):
                            pass
                        else:
                            updated_opts[field] = sval
                    else:
                        updated_opts[field] = str(val)

            # 1. Мгновенно сохраняем в памяти бэкенда (Hot Reload) и локальный файл
            if self.options_save_callback:
                self.options_save_callback(updated_opts)

            if self.ww_engine_sync_callback and any(k.startswith("ww_server_") for k in data):
                try:
                    self.ww_engine_sync_callback(updated_opts)
                except Exception as e_ww_sync:
                    logger.warning(f"[WW] Engine sync error: {e_ww_sync}")
            asyncio.create_task(get_quiet_mode().on_config_changed())
            if any(k.startswith("intercom_") for k in data):
                from intercom_watcher import intercom_watcher_singleton
                intercom_watcher_singleton.apply_config_update(updated_opts)
            if "intercom_auto_watch_mode" in data:
                from intercom_watcher import intercom_watcher_singleton
                asyncio.create_task(
                    intercom_watcher_singleton.reconcile_auto_watch(get_presence_proxy(), self.ha_api, updated_opts)
                )
            
            # 2. Синхронизируем с Home Assistant Supervisor API только те поля, что объявлены в schema config.yaml
            supervisor_token = os.environ.get("SUPERVISOR_TOKEN")
            if supervisor_token:
                try:
                    ha_allowed = {
                        "mqtt_host", "mqtt_port", "mqtt_username", "mqtt_password",
                        "debug_mode", "debug_audio"
                    }
                    ha_opts = {k: v for k, v in updated_opts.items() if k in ha_allowed}
                    if ha_opts:
                        async with aiohttp.ClientSession() as session:
                            url = "http://supervisor/addons/self/options"
                            async with session.post(
                                url,
                                headers={
                                    "Authorization": f"Bearer {supervisor_token}",
                                    "Content-Type": "application/json"
                                },
                                json={"options": ha_opts},
                                timeout=aiohttp.ClientTimeout(total=5)
                            ) as resp:
                                if resp.status == 200:
                                    logger.info("Synchronized options with Home Assistant Supervisor.")
                                else:
                                    text_err = await resp.text()
                                    logger.warning(f"Supervisor options sync returned HTTP {resp.status}: {text_err}")
                except Exception as se:
                    logger.warning(f"Failed to sync options with Supervisor: {se}")

            return web.json_response({"success": True, "options": self._safe_options(updated_opts)})
        except Exception as e:
            logger.error(f"Error updating global options: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_regenerate_phrases(self, request):
        if not self.phrase_manager:
            return web.json_response({"success": False, "error": "PhraseManager is not configured"}, status=503)
            
        opts = self.options_callback() if self.options_callback else {}
        asyncio.create_task(self.phrase_manager.regenerate(opts))
        return web.json_response({"success": True, "message": "Phrase regeneration started in background"})

    async def handle_phrases_status(self, request):
        if not self.phrase_manager:
            return web.json_response({"is_ready": False, "total_phrases": 0, "categories": {}, "is_generating": False})
        return web.json_response(self.phrase_manager.get_status())

    async def handle_get_memory(self, request):
        q = request.query.get("q", "").strip()
        kind = request.query.get("kind", "").strip() or None
        list_name = request.query.get("list_name", "").strip() or None
        status = request.query.get("status", "active").strip()
        if status == "all":
            status = None
        try:
            limit = int(request.query.get("limit", "100"))
        except Exception:
            limit = 100
        items = get_db().search_memory(
            query=q,
            kind=kind,
            list_name=list_name,
            status=status,
            limit=limit,
            touch_access=False,
        )
        return web.json_response({
            "success": True,
            "items": items,
            "lists": get_db().list_memory_lists(),
            "stats": get_db().get_memory_stats(),
        })

    async def handle_add_memory(self, request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            ttl_raw = data.get("ttl_days")
            item = get_db().add_memory_item(
                kind=str(data.get("kind") or "fact"),
                content=str(data.get("content") or ""),
                owner_user_id=(str(data.get("owner_user_id")).strip() if data.get("owner_user_id") else None),
                list_name=str(data.get("list_name") or ""),
                title=str(data.get("title") or ""),
                tags=str(data.get("tags") or ""),
                is_pinned=bool(data.get("is_pinned", False)),
                ttl_days=int(ttl_raw) if ttl_raw else None,
            )
            return web.json_response({"success": True, "item": item})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_patch_memory(self, request):
        try:
            item_id = int(request.match_info.get("item_id", "0"))
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid request"}, status=400)
        updated = get_db().update_memory_item(item_id, **(data if isinstance(data, dict) else {}))
        if not updated:
            return web.json_response({"success": False, "error": "Запись не найдена"}, status=404)
        return web.json_response({"success": True, "item": updated})

    async def handle_delete_memory(self, request):
        try:
            item_id = int(request.match_info.get("item_id", "0"))
        except Exception:
            return web.json_response({"success": False, "error": "Invalid id"}, status=400)
        deleted = get_db().delete_memory_item(item_id)
        if not deleted:
            return web.json_response({"success": False, "error": "Запись не найдена"}, status=404)
        return web.json_response({"success": True})

    async def handle_cleanup_memory(self, request):
        prov = get_db().get_provider("builtin.memory", mask_secrets=False) or {}
        cfg = prov.get("config") or {}
        res = get_db().run_memory_cleanup(
            auto_cleanup_days=int(cfg.get("auto_cleanup_days") or 30),
            archive_days=int(cfg.get("archive_days") or 14),
            max_active_items=int(cfg.get("max_active_items") or 500),
        )
        return web.json_response({"success": True, **res, "stats": get_db().get_memory_stats()})

    async def handle_get_schedules(self, request):
        status = request.query.get("status", "").strip() or None
        return web.json_response({
            "success": True,
            "jobs": get_db().list_scheduled_jobs(status=status),
        })

    async def handle_create_schedule(self, request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            job = await get_scheduler().create_job(
                job_id=data.get("id"),
                title=str(data.get("title") or "").strip(),
                trigger=data.get("trigger") if isinstance(data.get("trigger"), dict) else {},
                action=data.get("action") if isinstance(data.get("action"), dict) else {},
                owner_user_id=str(data.get("owner_user_id") or "family"),
                notify_channel=str(data.get("notify_channel") or ""),
                quiet_hours=str(data.get("quiet_hours") or ""),
                one_shot=data.get("one_shot") if data.get("one_shot") is None else bool(data.get("one_shot")),
                enabled=bool(data.get("enabled", True)),
            )
            return web.json_response({"success": True, "job": job})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_patch_schedule(self, request):
        jid = request.match_info.get("job_id", "").strip()
        existing = get_db().get_scheduled_job(jid)
        if not existing:
            return web.json_response({"success": False, "error": "Задача не найдена"}, status=404)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            job = await get_scheduler().create_job(
                job_id=jid,
                title=str(data.get("title") or existing["title"]).strip(),
                trigger=data.get("trigger") if isinstance(data.get("trigger"), dict) else existing["trigger"],
                action=data.get("action") if isinstance(data.get("action"), dict) else existing["action"],
                owner_user_id=str(data.get("owner_user_id") or existing["owner_user_id"]),
                notify_channel=str(data.get("notify_channel") if "notify_channel" in data else existing["notify_channel"]),
                quiet_hours=str(data.get("quiet_hours") if "quiet_hours" in data else existing["quiet_hours"]),
                one_shot=bool(data["one_shot"]) if "one_shot" in data else existing["one_shot"],
                enabled=bool(data["enabled"]) if "enabled" in data else existing["enabled"],
            )
            return web.json_response({"success": True, "job": job})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_delete_schedule(self, request):
        jid = request.match_info.get("job_id", "").strip()
        ok = get_db().delete_scheduled_job(jid)
        if not ok:
            return web.json_response({"success": False, "error": "Задача не найдена"}, status=404)
        return web.json_response({"success": True})

    async def handle_toggle_schedule(self, request):
        jid = request.match_info.get("job_id", "").strip()
        job = get_db().get_scheduled_job(jid)
        if not job:
            return web.json_response({"success": False, "error": "Задача не найдена"}, status=404)
        try:
            data = await request.json()
        except Exception:
            data = {}
        enabled = bool(data.get("enabled", not job["enabled"]))
        nxt = job.get("next_run_at")
        if enabled and not nxt and (job.get("trigger") or {}).get("type") in ("interval", "cron"):
            nxt = get_scheduler()._compute_following_run(job["trigger"])
        upd = get_db().upsert_scheduled_job(
            job_id=jid,
            job_type=job["job_type"],
            title=job["title"],
            owner_user_id=job["owner_user_id"],
            cron_or_run_at=job["cron_or_run_at"],
            trigger=job["trigger"],
            action=job["action"],
            notify_channel=job["notify_channel"],
            quiet_hours=job["quiet_hours"],
            one_shot=job["one_shot"],
            enabled=enabled,
            status="active" if enabled else "paused",
            next_run_at=nxt,
        )
        return web.json_response({"success": True, "job": upd})

    async def handle_run_schedule(self, request):
        jid = request.match_info.get("job_id", "").strip()
        res = await get_scheduler().run_job_now(jid)
        return web.json_response({"success": res.get("status") == "ok", "result": res}, status=200 if res.get("status") == "ok" else 400)

    async def handle_get_schedule_runs(self, request):
        jid = request.match_info.get("job_id", "").strip()
        try:
            limit = int(request.query.get("limit", "20"))
        except Exception:
            limit = 20
        return web.json_response({"success": True, "runs": get_db().list_job_runs(jid, limit=limit)})

    async def handle_get_quiet_candidates(self, request):
        try:
            data = await get_quiet_mode().get_candidates()
            return web.json_response(data)
        except Exception as e:
            logger.warning(f"[QUIET] Failed to list candidates: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_get_quiet_status(self, request):
        try:
            return web.json_response({"success": True, "status": get_quiet_mode().get_status()})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    @staticmethod
    def _get_log_dir() -> str:
        return "/data/logs" if os.path.exists("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")

    async def handle_get_logs(self, request):
        try:
            log_dir = self._get_log_dir()
            os.makedirs(log_dir, exist_ok=True)
            files = []
            for fn in os.listdir(log_dir):
                fp = os.path.join(log_dir, fn)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    files.append({"name": fn, "size": st.st_size, "mtime": int(st.st_mtime)})
            files.sort(key=lambda x: x["mtime"], reverse=True)

            req_file = os.path.basename((request.query.get("file") or "porfiriy.log").strip()) or "porfiriy.log"
            try:
                lines_n = max(1, min(5000, int(request.query.get("lines") or 200)))
            except (ValueError, TypeError):
                lines_n = 200
            target_path = os.path.join(log_dir, req_file)
            tail_lines: List[str] = []
            if os.path.isfile(target_path):
                with open(target_path, "r", encoding="utf-8", errors="replace") as lf:
                    all_lines = lf.readlines()
                    tail_lines = [ln.rstrip("\r\n") for ln in all_lines[-lines_n:]]

            if request.query.get("format") == "text":
                return web.Response(text="\n".join(tail_lines), content_type="text/plain", charset="utf-8")
            return web.json_response({
                "success": True,
                "log_dir": log_dir,
                "file": req_file,
                "files": files,
                "tail": tail_lines,
            })
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_download_logs(self, request):
        import io
        import zipfile
        from datetime import datetime
        try:
            log_dir = self._get_log_dir()
            if request.query.get("all") in ("1", "true", "yes"):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    if os.path.isdir(log_dir):
                        for fn in sorted(os.listdir(log_dir)):
                            fp = os.path.join(log_dir, fn)
                            if os.path.isfile(fp):
                                zf.write(fp, arcname=fn)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                fname = f"porfiriy_logs_{ts}.zip"
                return web.Response(
                    body=buf.getvalue(),
                    headers={
                        "Content-Type": "application/zip",
                        "Content-Disposition": f'attachment; filename="{fname}"',
                        "Cache-Control": "no-store",
                    },
                )
            req_file = os.path.basename((request.query.get("file") or "porfiriy.log").strip()) or "porfiriy.log"
            target_path = os.path.join(log_dir, req_file)
            if not os.path.isfile(target_path):
                return web.json_response({"success": False, "error": "Log file not found"}, status=404)
            return web.FileResponse(
                target_path,
                headers={
                    "Content-Disposition": f'attachment; filename="{req_file}"',
                    "Cache-Control": "no-store",
                },
            )
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_cluster_status(self, request):
        from cluster_manager import cluster_manager_singleton
        return web.json_response({"success": True, "cluster": cluster_manager_singleton.get_status_snapshot()})

    async def handle_cluster_ha_location(self, request):
        if not self.ha_api:
            return web.json_response({"success": False, "error": "HA API unavailable"}, status=503)
        try:
            sess = self.ha_api._get_session()
            async with sess.get(f"{self.ha_api.base_url}/config", timeout=aiohttp.ClientTimeout(total=5.0)) as resp:
                if resp.status != 200:
                    return web.json_response({"success": False, "error": f"HTTP {resp.status}"}, status=502)
                cfg = await resp.json(content_type=None)
                return web.json_response({
                    "success": True,
                    "latitude": str(cfg.get("latitude") or ""),
                    "longitude": str(cfg.get("longitude") or ""),
                    "time_zone": str(cfg.get("time_zone") or "Europe/Moscow"),
                    "location_name": str(cfg.get("location_name") or ""),
                })
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_backup_download(self, request):
        try:
            gz_path = get_db().create_backup(keep_last=7)
            fname = os.path.basename(gz_path)
            return web.FileResponse(
                gz_path,
                headers={
                    "Content-Type": "application/gzip",
                    "Content-Disposition": f'attachment; filename="{fname}"',
                    "Cache-Control": "no-store",
                },
            )
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_backup_restore(self, request):
        """POST /api/backup/restore — безопасное восстановление SQLite БД (.db или .db.gz) с проверкой целостности."""
        import gzip
        import sqlite3
        import tempfile

        try:
            raw_bytes = b""
            ctype = (request.content_type or "").lower()
            if "multipart" in ctype:
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if part.name in ("file", "backup", "db"):
                        raw_bytes = await part.read()
                        break
            else:
                raw_bytes = await request.read()

            if not raw_bytes or len(raw_bytes) < 100:
                return web.json_response({"success": False, "error": "Файл бэкапа пуст или слишком мал"}, status=400)

            if raw_bytes[:2] == b"\x1f\x8b":
                try:
                    raw_bytes = gzip.decompress(raw_bytes)
                except Exception as exc:
                    return web.json_response({"success": False, "error": f"Повреждённый gzip: {exc}"}, status=400)

            if not raw_bytes.startswith(b"SQLite format 3\x00"):
                return web.json_response({"success": False, "error": "Файл не является базой SQLite 3"}, status=400)

            db = get_db()
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                tmp.write(raw_bytes)
                tmp_path = tmp.name

            try:
                src_conn = sqlite3.connect(tmp_path)
                try:
                    chk = src_conn.execute("PRAGMA integrity_check").fetchone()
                    if not chk or str(chk[0]).lower() != "ok":
                        return web.json_response({"success": False, "error": f"Integrity check failed: {chk}"}, status=400)
                    # Safety pre-restore hot backup
                    try:
                        db.create_backup(keep_last=7)
                    except Exception:
                        pass
                    dst_conn = sqlite3.connect(db.db_path)
                    try:
                        src_conn.backup(dst_conn)
                        dst_conn.commit()
                    finally:
                        dst_conn.close()
                finally:
                    src_conn.close()
            finally:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

            return web.json_response({"success": True, "message": "База данных восстановлена и проверена (integrity_check=ok)"})
        except Exception as e:
            logger.error(f"Error restoring backup: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_big_models_status(self, request):
        opts = self.options_callback() if self.options_callback else {}
        pool = get_big_models()
        keys = pool.get_api_keys(str(opts.get("gemini_api_key") or ""))
        return web.json_response({
            "success": True,
            "enabled": bool(opts.get("big_models_enabled", True)),
            "api_keys_count": len(keys),
            "models": opts.get("big_models_pool") or [],
            "health": pool.get_health_map(),
        })

    async def handle_big_models_auto_pick(self, request):
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        opts = self.options_callback() if self.options_callback else {}
        strategy = str((body or {}).get("strategy") or "balanced").strip().lower()
        try:
            max_models = max(1, min(10, int((body or {}).get("max_models") or 8)))
        except (ValueError, TypeError):
            max_models = 8
        apply_now = bool((body or {}).get("apply", True))
        models = []
        if self.refresh_models_callback:
            try:
                models = await self.refresh_models_callback()
            except Exception as e:
                logger.warning(f"[BIG-POOL] refresh_models failed: {e}")
        if not models and self.models_callback:
            models = self.models_callback()
        res = await get_big_models().auto_discover_and_build_pool(
            opts,
            available_models=models,
            strategy=strategy,
            max_models=max_models,
        )
        res["applied"] = False
        if apply_now and res.get("pool"):
            updated_opts = dict(opts)
            updated_opts["big_models_pool"] = res["pool"]
            updated_opts["big_models_enabled"] = True
            if self.options_save_callback:
                self.options_save_callback(updated_opts)
            res["applied"] = True
        return web.json_response(res)

    async def handle_big_models_unban(self, request):
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        model_id = str((body or {}).get("model") or "").strip()
        res = get_big_models().unban_model(model_id)
        return web.json_response({"success": True, **res})

    async def handle_system_self_check(self, request):
        """GET /api/system/self_check — быстрая параллельная самодиагностика всех подсистем."""
        import time as _time
        t0 = _time.monotonic()
        opts = self.options_callback() if self.options_callback else {}
        db = get_db()
        checks = []

        # 1. Home Assistant
        ha_ok = False
        ha_detail = "Не настроен"
        if self.ha_api:
            try:
                areas = await asyncio.wait_for(self.ha_api.get_areas(), timeout=3.0)
                ha_ok = True
                ha_detail = f"Подключён ({len(areas or [])} зон)"
            except Exception as e:
                ha_detail = f"Ошибка: {str(e)[:80]}"
        checks.append({"id": "home_assistant", "title": "Home Assistant", "status": "ok" if ha_ok else "error", "detail": ha_detail})

        # 2. Gemini API Keys & BigModelPool
        keys = get_big_models().get_api_keys(str(opts.get("gemini_api_key") or ""))
        hmap = get_big_models().get_health_map()
        banned_cnt = sum(1 for v in hmap.values() if isinstance(v, dict) and v.get("banned"))
        checks.append({
            "id": "gemini",
            "title": "Gemini Live & Big Models",
            "status": "error" if not keys else ("warn" if banned_cnt > 0 else "ok"),
            "detail": "Нет API-ключа" if not keys else f"Ключей: {len(keys)}, банов BigModel: {banned_cnt}",
        })

        # 3. Devices
        devs = self.device_manager.get_all_devices() if self.device_manager else []
        online_devs = [d for d in devs if d.get("is_online") or d.get("online")]
        checks.append({
            "id": "devices",
            "title": "Устройства",
            "status": "ok" if online_devs else ("warn" if devs else "idle"),
            "detail": f"Онлайн: {len(online_devs)} из {len(devs)}",
        })

        # 4. Cluster Peer
        try:
            from cluster_manager import cluster_manager_singleton
            cs = cluster_manager_singleton.get_status_snapshot()
            c_enabled = bool(cs.get("enabled"))
            peer_ok = bool(cs.get("peer_online"))
            checks.append({
                "id": "cluster",
                "title": f"Кластер ({cs.get('site_title') or cs.get('site_id')})",
                "status": "idle" if not c_enabled else ("ok" if peer_ok else "warn"),
                "detail": "Отключён" if not c_enabled else (f"Пир {cs.get('peer_site_title')}: онлайн" if peer_ok else f"Пир {cs.get('peer_site_title')}: недоступен"),
            })
        except Exception as e:
            checks.append({"id": "cluster", "title": "Кластер", "status": "warn", "detail": str(e)[:80]})

        # 5. Providers & MCP
        provs = db.list_providers(mask_secrets=True)
        enabled_provs = [p for p in provs if p.get("enabled")]
        mcp_provs = [p for p in enabled_provs if p.get("kind") == "mcp_http"]
        checks.append({
            "id": "providers",
            "title": "Плагины и MCP",
            "status": "ok" if enabled_provs else "warn",
            "detail": f"Включено: {len(enabled_provs)} (MCP: {len(mcp_provs)})",
        })

        # 6. Quiet Mode & Intercom
        q_st = get_quiet_mode().get_status() if get_quiet_mode() else {}
        checks.append({
            "id": "quiet_mode",
            "title": "Тихий режим",
            "status": "ok",
            "detail": "Активен" if q_st.get("active") else ("Включён (ожидание)" if opts.get("quiet_mode_enabled") else "Выключен"),
        })

        dur_ms = int((_time.monotonic() - t0) * 1000)
        overall = "error" if any(c["status"] == "error" for c in checks) else ("warn" if any(c["status"] == "warn" for c in checks) else "ok")
        return web.json_response({"success": True, "status": overall, "duration_ms": dur_ms, "checks": checks})

    async def handle_activity_feed(self, request):
        """GET /api/activity/feed?limit=25 — объединённая лента последних событий (аудит инструментов + диалоги)."""
        try:
            limit = max(5, min(100, int(request.query.get("limit", "25"))))
        except Exception:
            limit = 25
        db = get_db()
        audit_rows = db.list_audit_log(limit=limit)
        items = []
        for row in audit_rows:
            items.append({
                "kind": "tool",
                "ts": row.get("created_at") or "",
                "tool": row.get("tool_name") or "",
                "provider": row.get("provider_id") or "",
                "status": row.get("status") or "ok",
                "duration_ms": row.get("duration_ms") or 0,
                "summary": str(row.get("result_preview") or row.get("args_preview") or "")[:180],
            })
        return web.json_response({"success": True, "items": items})

    async def handle_cluster_sync_now(self, request):
        from cluster_manager import cluster_manager_singleton
        cluster_manager_singleton.reload_config()
        ok = await cluster_manager_singleton.check_peer_health()
        res = await cluster_manager_singleton.sync_with_peer()
        return web.json_response({
            "success": True,
            "peer_online": ok,
            "sync": res,
            "cluster": cluster_manager_singleton.get_status_snapshot(),
        })

    async def handle_cluster_set_user_home(self, request):
        from cluster_manager import cluster_manager_singleton
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        uid = str(data.get("user_id") or "").strip().lower()
        home = str(data.get("home") or "").strip().lower()
        if not uid or not home:
            return web.json_response({"success": False, "error": "user_id and home required"}, status=400)
        homes = cluster_manager_singleton.set_user_active_home([uid], home, source="web_ui")
        return web.json_response({"success": True, "user_homes": homes, "cluster": cluster_manager_singleton.get_status_snapshot()})

    @staticmethod
    def _check_cluster_token(request) -> bool:
        from cluster_manager import cluster_manager_singleton
        tok = request.headers.get("X-Porfiriy-Cluster-Token", "")
        return cluster_manager_singleton.verify_token(tok)

    async def handle_cluster_p2p_health(self, request):
        if not self._check_cluster_token(request):
            return web.json_response({"error": "Forbidden"}, status=403)
        from cluster_manager import cluster_manager_singleton
        return web.json_response(cluster_manager_singleton.get_status_snapshot())

    async def handle_cluster_p2p_sync(self, request):
        if not self._check_cluster_token(request):
            return web.json_response({"error": "Forbidden"}, status=403)
        from cluster_manager import cluster_manager_singleton
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        since = str(body.get("since") or "")
        incoming_delta = body.get("delta") or {}
        cluster_manager_singleton.ensure_shared_brain_seeded()
        try:
            applied = get_db().apply_sync_delta(incoming_delta)
        except ValueError as ve:
            return web.json_response({"error": str(ve)}, status=409)
        cluster_manager_singleton.apply_shared_brain_if_newer()
        peer_delta = get_db().export_sync_delta(since, exclude_origin=cluster_manager_singleton.peer_site_id)
        return web.json_response({
            "server_now": peer_delta.get("server_now"),
            "applied": applied,
            "delta": peer_delta,
        })

    async def handle_cluster_p2p_delegate(self, request):
        if not self._check_cluster_token(request):
            return web.json_response({"error": "Forbidden"}, status=403)
        from cluster_manager import cluster_manager_singleton
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        req_text = str(body.get("request") or "").strip()
        if not req_text:
            return web.json_response({"status": "error", "error": "request is required"}, status=400)
        res = await cluster_manager_singleton.execute_local_delegated_request(
            req_text,
            speaker_user_id=str(body.get("speaker_user_id") or "").strip() or None,
            speaker_name=str(body.get("speaker_name") or "").strip(),
        )
        return web.json_response(res)

    async def handle_cluster_p2p_tg_message(self, request):
        if not self._check_cluster_token(request):
            return web.json_response({"error": "Forbidden"}, status=403)
        from cluster_manager import cluster_manager_singleton
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"accepted": False, "error": "Invalid JSON"}, status=400)
        msg = body.get("message")
        gw = cluster_manager_singleton.telegram_gateway
        if not gw or not isinstance(msg, dict):
            return web.json_response({"accepted": False}, status=400)
        asyncio.create_task(gw.handle_forwarded_peer_message(msg))
        return web.json_response({"accepted": True})

    async def handle_camera_snapshot(self, request):
        eid = request.match_info.get("entity_id", "").strip()
        if not eid:
            return web.json_response({"success": False, "error": "Missing entity_id"}, status=400)
        snap = await self.ha_api.get_camera_snapshot(eid)
        if not snap:
            return web.json_response({"success": False, "error": f"Failed to capture {eid}"}, status=502)
        return web.Response(body=snap, headers={"Content-Type": "image/jpeg", "Cache-Control": "no-store"})

    async def handle_get_scenarios(self, request):
        from scenarios_manager import scenarios_manager_singleton
        return web.json_response({"success": True, "scenarios": scenarios_manager_singleton.list_scenarios()})

    async def handle_save_scenario(self, request):
        from scenarios_manager import scenarios_manager_singleton
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            rec = scenarios_manager_singleton.save_scenario(
                name=str(body.get("name") or ""),
                triggers=body.get("triggers") if isinstance(body.get("triggers"), list) else [],
                steps=body.get("steps") if isinstance(body.get("steps"), list) else [],
                description=str(body.get("description") or ""),
                scenario_id=str(body.get("id") or ""),
            )
            return web.json_response({"success": True, "scenario": rec})
        except ValueError as ve:
            return web.json_response({"success": False, "error": str(ve)}, status=400)

    async def handle_delete_scenario(self, request):
        from scenarios_manager import scenarios_manager_singleton
        sid = request.match_info.get("scenario_id", "").strip()
        ok = scenarios_manager_singleton.delete_scenario(sid)
        return web.json_response({"success": ok, "deleted": ok}, status=200 if ok else 404)
