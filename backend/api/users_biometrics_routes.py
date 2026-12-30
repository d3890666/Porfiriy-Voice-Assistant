"""Residents CRUD, HA Presence Trackers, Reference Face Photos, Voiceprint Biometrics & Family Channels Routes."""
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


class UsersAndBiometricsRoutesMixin:
    async def handle_get_ha_trackers(self, request):
        if not self.ha_api:
            return web.json_response({"success": True, "trackers": []})
        try:
            states = await self.ha_api.get_states()
            trackers = []
            for st in states:
                if not isinstance(st, dict):
                    continue
                eid = str(st.get("entity_id") or "").strip()
                if not eid or eid.startswith("device_tracker.porfiriy_presence_"):
                    continue
                domain = eid.split(".", 1)[0]
                attrs = st.get("attributes") or {}
                dclass = str(attrs.get("device_class") or "").lower()
                if domain in ("device_tracker", "person") or (
                    domain == "binary_sensor" and dclass in ("presence", "occupancy", "connectivity")
                ):
                    fname = str(attrs.get("friendly_name") or eid).strip()
                    trackers.append({
                        "entity_id": eid,
                        "name": fname,
                        "domain": domain,
                        "state": str(st.get("state") or "unknown"),
                        "source_type": str(attrs.get("source_type") or ""),
                    })
            domain_rank = {"device_tracker": 0, "person": 1, "binary_sensor": 2}
            trackers.sort(key=lambda x: (domain_rank.get(x["domain"], 9), x["name"].lower(), x["entity_id"]))
            return web.json_response({"success": True, "trackers": trackers})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e), "trackers": []}, status=500)

    async def handle_get_users(self, request):
        from media_utils import get_all_face_templates, list_user_photos, summarize_face_poses
        from voiceprint import voiceprint_singleton
        users = get_db().list_users()
        all_faces = get_all_face_templates(get_db())
        for u in users:
            uid = u.get("id", "")
            u["photos"] = list_user_photos(uid)
            u["voice_samples"] = voiceprint_singleton.list_user_samples(uid)
            f_entry = all_faces.get(uid) if isinstance(all_faces.get(uid), dict) else {}
            f_tpls = f_entry.get("templates") if isinstance(f_entry.get("templates"), list) else []
            u["face_model"] = str(f_entry.get("model") or "")
            u["face_templates_count"] = len(f_tpls)
            u["face_poses"] = summarize_face_poses(f_tpls)
            pres = get_presence_proxy().get_user_presence(u)
            u["presence_state"] = pres.get("state", "unconfigured")
            u["presence_source_states"] = pres.get("source_states", {})
        return web.json_response({
            "success": True,
            "voiceprint_ready": voiceprint_singleton.is_model_ready(),
            "users": users,
            "family_channels": get_db().get_family_channels(),
        })

    async def handle_save_user(self, request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            raw_trackers = data.get("ha_trackers") if isinstance(data.get("ha_trackers"), list) else None
            user = get_db().upsert_user(
                user_id=data.get("id"),
                name=str(data.get("name") or ""),
                gender=str(data.get("gender") or "unknown"),
                voice_notes=str(data.get("voice_notes") or ""),
                persona_notes=str(data.get("persona_notes") or ""),
                telegram_chat_id=data.get("telegram_chat_id"),
                ha_tracker_entity=data.get("ha_tracker_entity"),
                ha_trackers=raw_trackers,
                is_active=bool(data.get("is_active", True)),
            )
            await get_presence_proxy().sync_all(force_publish=True)
            pres = get_presence_proxy().get_user_presence(user)
            user["presence_state"] = pres.get("state", "unconfigured")
            user["presence_source_states"] = pres.get("source_states", {})
            return web.json_response({"success": True, "user": user})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_delete_user(self, request):
        uid = request.match_info.get("user_id", "").strip()
        try:
            deleted = get_db().delete_user(uid)
            if not deleted:
                return web.json_response({"success": False, "error": "Пользователь не найден"}, status=404)
            get_presence_proxy().remove_user_discovery(uid)
            await get_presence_proxy().sync_all()
            return web.json_response({"success": True})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_get_user_photos(self, request):
        from media_utils import list_user_photos
        uid = request.match_info.get("user_id", "").strip()
        return web.json_response({"success": True, "user_id": uid, "photos": list_user_photos(uid)})

    async def handle_upload_user_photo(self, request):
        import base64
        from media_utils import save_user_photo, list_user_photos
        uid = request.match_info.get("user_id", "").strip()
        try:
            raw_bytes = b""
            ctype = (request.content_type or "").lower()
            if "multipart" in ctype:
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if part.name in ("file", "photo", "image"):
                        raw_bytes = await part.read()
                        break
            else:
                data = await request.json()
                b64 = str(data.get("image_b64") or "").strip()
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                if b64:
                    raw_bytes = base64.b64decode(b64)
            if not raw_bytes:
                return web.json_response({"success": False, "error": "Файл изображения не передан"}, status=400)
            saved = await save_user_photo(uid, raw_bytes)
            try:
                from intercom_watcher import intercom_watcher_singleton
                if intercom_watcher_singleton.sface.ready:
                    asyncio.create_task(
                        intercom_watcher_singleton.sface.sync_reference_embeddings(
                            get_db(), intercom_watcher_singleton.detector, force=True
                        )
                    )
            except Exception:
                pass
            return web.json_response({"success": True, "photo": saved, "photos": list_user_photos(uid)})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_get_user_photo_file(self, request):
        from media_utils import get_user_photo_path
        uid = request.match_info.get("user_id", "").strip()
        fn = request.match_info.get("filename", "").strip()
        fp = get_user_photo_path(uid, fn)
        if not fp:
            return web.json_response({"success": False, "error": "Photo not found"}, status=404)
        return web.FileResponse(fp, headers={"Content-Type": "image/jpeg", "Cache-Control": "no-store"})

    async def handle_delete_user_photo(self, request):
        from media_utils import delete_user_photo, list_user_photos
        uid = request.match_info.get("user_id", "").strip()
        fn = request.match_info.get("filename", "").strip()
        ok = delete_user_photo(uid, fn)
        if ok:
            try:
                from intercom_watcher import intercom_watcher_singleton
                if intercom_watcher_singleton.sface.ready:
                    asyncio.create_task(
                        intercom_watcher_singleton.sface.sync_reference_embeddings(
                            get_db(), intercom_watcher_singleton.detector, force=True
                        )
                    )
            except Exception:
                pass
        return web.json_response({"success": ok, "photos": list_user_photos(uid)})

    async def handle_get_user_face_profile(self, request):
        from media_utils import get_user_face_templates, list_user_photos, summarize_face_poses
        from intercom_watcher import intercom_watcher_singleton

        uid = request.match_info.get("user_id", "").strip().lower()
        entry = get_user_face_templates(get_db(), uid)
        tpls = entry.get("templates") or []
        meta_tpls = [
            {
                "id": t.get("id"),
                "pose": t.get("pose"),
                "sharpness": t.get("sharpness"),
                "yaw": t.get("yaw"),
                "pitch": t.get("pitch"),
                "source": t.get("source"),
                "created_at": t.get("created_at"),
            }
            for t in tpls
        ]
        return web.json_response({
            "success": True,
            "user_id": uid,
            "model": entry.get("model") or intercom_watcher_singleton.sface.model_name,
            "active_model": intercom_watcher_singleton.sface.model_name,
            "model_ready": intercom_watcher_singleton.sface.ready,
            "liveness_ready": intercom_watcher_singleton.liveness.ready,
            "updated_at": entry.get("updated_at") or "",
            "templates_count": len(tpls),
            "poses": summarize_face_poses(tpls),
            "templates": meta_tpls,
            "photos": list_user_photos(uid),
        })

    async def handle_scan_user_face(self, request):
        import base64
        from intercom_watcher import intercom_watcher_singleton

        uid = request.match_info.get("user_id", "").strip().lower()
        if not uid:
            return web.json_response({"success": False, "error": "Не указан user_id"}, status=400)
        opts = self.options_callback() if self.options_callback else {}
        ctype = (request.content_type or "").lower()
        try:
            if "multipart" in ctype:
                video_bytes = b""
                replace = False
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if part.name in ("file", "video"):
                        video_bytes = await part.read()
                    elif part.name == "replace":
                        val = (await part.text()).strip().lower()
                        replace = val in ("1", "true", "yes", "on")
                if not video_bytes:
                    return web.json_response({"success": False, "error": "Видеофайл не передан"}, status=400)
                res = await intercom_watcher_singleton.enroll_face_video(
                    get_db(), uid, video_bytes, options=opts, replace=replace
                )
                return web.json_response(res, status=(200 if res.get("success") else 400))

            data = await request.json()
            replace = bool(data.get("replace", False))
            frames_b64 = data.get("frames_b64") or []
            if not isinstance(frames_b64, list) or not frames_b64:
                return web.json_response({"success": False, "error": "Кадры не переданы"}, status=400)
            jpeg_frames: List[bytes] = []
            for raw in frames_b64[:30]:
                s = str(raw or "").strip()
                if not s:
                    continue
                if "," in s:
                    s = s.split(",", 1)[1]
                try:
                    jpeg_frames.append(base64.b64decode(s))
                except Exception:
                    continue
            if not jpeg_frames:
                return web.json_response({"success": False, "error": "Не удалось декодировать кадры"}, status=400)
            res = await intercom_watcher_singleton.enroll_face_frames(
                get_db(), uid, jpeg_frames, options=opts, source="scan", replace=replace
            )
            return web.json_response(res, status=(200 if res.get("success") else 400))
        except Exception as e:
            logger.exception(f"[BIOMETRICS] Face scan failed for {uid}: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_delete_user_face_templates(self, request):
        from media_utils import delete_user_face_templates
        from intercom_watcher import intercom_watcher_singleton

        uid = request.match_info.get("user_id", "").strip().lower()
        tpl_id = request.query.get("template_id") or None
        ok = delete_user_face_templates(get_db(), uid, template_id=tpl_id)
        if ok:
            try:
                if intercom_watcher_singleton.sface.ready:
                    await intercom_watcher_singleton.sface.sync_reference_embeddings(
                        get_db(), intercom_watcher_singleton.detector, force=True
                    )
            except Exception:
                pass
        return web.json_response({"success": ok, "user_id": uid})

    async def handle_get_user_voice(self, request):
        from voiceprint import voiceprint_singleton
        uid = request.match_info.get("user_id", "").strip()
        return web.json_response({
            "success": True,
            "user_id": uid,
            "voiceprint_ready": voiceprint_singleton.is_model_ready(),
            "samples": voiceprint_singleton.list_user_samples(uid),
        })

    async def handle_upload_user_voice(self, request):
        from voiceprint import voiceprint_singleton
        uid = request.match_info.get("user_id", "").strip()
        try:
            ctype = (request.content_type or "").lower()
            if "multipart" in ctype:
                raw_bytes = b""
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if part.name in ("file", "audio", "voice"):
                        raw_bytes = await part.read()
                        break
                if not raw_bytes:
                    return web.json_response({"success": False, "error": "Аудиофайл не передан"}, status=400)
                res = await voiceprint_singleton.enroll_audio_bytes(uid, raw_bytes)
                return web.json_response(res, status=(200 if res.get("success") else 400))

            data = await request.json()
            from_mac = str(data.get("from_device_mac") or "").strip().lower()
            if from_mac:
                utt = self.device_manager.get_last_utterance_result(from_mac)
                if not utt or not utt.get("wav"):
                    return web.json_response({"success": False, "error": "Нет сохранённой фразы с этого устройства"}, status=400)
                res = await voiceprint_singleton.enroll_audio_bytes(uid, utt["wav"])
                return web.json_response(res, status=(200 if res.get("success") else 400))
            return web.json_response({"success": False, "error": "Укажите аудиофайл или from_device_mac"}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_delete_user_voice(self, request):
        from voiceprint import voiceprint_singleton
        uid = request.match_info.get("user_id", "").strip()
        fn = request.match_info.get("filename", "").strip()
        ok = voiceprint_singleton.delete_sample(uid, fn)
        return web.json_response({"success": ok, "samples": voiceprint_singleton.list_user_samples(uid)})

    async def handle_save_family_channels(self, request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            if isinstance(data, dict):
                for ctype, val in data.items():
                    if ctype in ("telegram_chat",):
                        get_db().set_family_channel(ctype, str(val or ""), label="Общий чат дома")
            return web.json_response({"success": True, "family_channels": get_db().get_family_channels()})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)
