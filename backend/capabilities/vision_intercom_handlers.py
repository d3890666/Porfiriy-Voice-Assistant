from __future__ import annotations
import asyncio
import datetime
import html as _html
import json
import logging
import re as _re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from audio_utils import get_earcon_pcm, is_simple_smarthome_action
from net_utils import get_device_ip
from prompt_builder import resolve_target_player

try:
    from .plugin_registry import plugin_registry_singleton
except ImportError:
    try:
        from plugin_registry import plugin_registry_singleton
    except ImportError:
        plugin_registry_singleton = None

tool_logger = logging.getLogger("tools")


from dataclasses import dataclass

from .context import ToolExecutionCall

async def handle_vision_and_intercom(call: ToolExecutionCall) -> Dict[str, Any]:
    self = call.executor
    name = call.name
    args = call.args
    options = call.options
    dev = call.dev
    turn_state = call.turn_state
    on_feedback = call.on_feedback
    on_media = call.on_media
    if name == "inspect_camera":
        from media_utils import load_all_user_reference_photos, resize_image_jpeg
        from db import db_singleton
        from plugins.telegram_bot import TelegramBotPlugin

        entity_id = str(args.get("entity_id") or "").strip()
        question = str(args.get("question") or "").strip()
        frames_n = min(5, max(1, int(args.get("frames") or 1)))
        try:
            delay_s = max(0.0, min(10.0, float(args.get("delay_seconds") or 0)))
        except (TypeError, ValueError):
            delay_s = 0.0
        send_to_tg = bool(args.get("send_to_tg", False))
        tg_target = str(args.get("tg_target") or "").strip()
        caption = str(args.get("caption") or "").strip()
        identify_people = bool(args.get("identify_people", True))

        if not entity_id:
            return {"status": "error", "error": "Не указан entity_id камеры"}

        tool_logger.info(
            f"[CAMERA] inspect_camera entity={entity_id} frames={frames_n} delay={delay_s}s "
            f"send_to_tg={send_to_tg} q='{question[:80]}'"
        )
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        raw_frames = await self.ha_api.get_camera_frames(entity_id, count=frames_n, interval_s=1.0)
        if not raw_frames:
            tool_logger.warning(f"[CAMERA] get_camera_frames returned 0 frames for {entity_id}")
            return {"status": "error", "error": f"Не удалось получить кадр с камеры {entity_id}"}

        live_frames: List[bytes] = []
        for rf in raw_frames:
            live_frames.append(await resize_image_jpeg(rf, max_dim=768, quality=4))
        _raw_kb = sum(len(b) for b in raw_frames) / 1024.0
        _live_kb = sum(len(b) for b in live_frames) / 1024.0
        tool_logger.info(
            f"[CAMERA] Captured {len(live_frames)} frame(s) from {entity_id} "
            f"(raw={_raw_kb:.1f} KB -> resized={_live_kb:.1f} KB)"
        )

        ref_photos: List[Tuple[str, bytes]] = []
        ref_names: List[str] = []
        if identify_people and not (send_to_tg and not question):
            for uname, _uid, rbytes in load_all_user_reference_photos(db_singleton, max_per_user=1):
                ref_photos.append((f"Reference photo of resident {uname}", rbytes))
                if uname not in ref_names:
                    ref_names.append(uname)

        tg_sent = False
        tg_info: Dict[str, Any] = {}
        if send_to_tg:
            mac = (dev or {}).get("mac", "")
            target = tg_target or (mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "")
            if not target and dev:
                target = str((dev.get("config") or {}).get("user_id") or "").strip()
            target = target or "family"
            prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
            tg_info = await TelegramBotPlugin.send_photo(
                db=db_singleton,
                provider=prov,
                ha_api=self.ha_api,
                target=target,
                photo_bytes=live_frames[-1],
                caption=caption or f"📷 {entity_id}",
                filename=f"{entity_id.replace('.', '_')}.jpg",
            )
            tg_sent = (tg_info.get("status") == "ok")
            if not tg_sent:
                tool_logger.warning(f"[CAMERA] send_photo failed for {entity_id} (target={target}): {tg_info}")

        if not question and send_to_tg:
            if turn_state is not None:
                turn_state["tool_executed"] = True
            if on_feedback:
                await on_feedback("success" if tg_sent else "error", False)
            return {
                "status": "success" if tg_sent else "error",
                "entity_id": entity_id,
                "tg_sent": tg_sent,
                "tg_result": tg_info,
            }

        streamed = False
        if on_media is not None:
            try:
                streamed = await on_media(live_frames, ref_photos)
            except Exception as e_om:
                tool_logger.warning(f"[CAMERA] on_media live stream failed, falling back to BigModelPool: {e_om}")
                streamed = False

        if streamed:
            tool_logger.info(
                f"[CAMERA] Delivered {len(live_frames)} frame(s) + {len(ref_photos)} ref(s) "
                f"({ref_names}) from {entity_id} directly to Gemini Live"
            )
            if turn_state is not None:
                turn_state["tool_executed"] = True
            if on_feedback:
                await on_feedback("success", True)
            return {
                "status": "success",
                "entity_id": entity_id,
                "frames_streamed_to_live": len(live_frames),
                "reference_people": ref_names,
                "tg_sent": tg_sent,
                "note": (
                    "Camera frame(s) (and resident reference photos if any) have been streamed directly "
                    "into your live visual input. Describe what you see and answer the user's question concisely in Russian."
                ),
            }

        # Fallback на BigModelPool vision
        try:
            from .big_models import big_model_pool_singleton
        except ImportError:
            from big_models import big_model_pool_singleton

        labeled_imgs: List[Tuple[str, bytes]] = list(ref_photos)
        for i, lf in enumerate(live_frames):
            labeled_imgs.append((f"Camera {entity_id} frame {i + 1}/{len(live_frames)}", lf))

        vision_prompt = (
            (question or "Опиши кратко, что происходит в кадре камеры.")
            + ("\nЕсли на камере человек, сравни с приложенными Reference photo и назови имя, если уверен." if ref_photos else "")
        )
        vres = await big_model_pool_singleton.run_vision_task(vision_prompt, labeled_imgs, options)
        if vres.get("success"):
            if turn_state is not None:
                turn_state["tool_executed"] = True
            if on_feedback:
                await on_feedback("success", True)
            return {
                "status": "success",
                "entity_id": entity_id,
                "analysis": vres["text"],
                "vision_model": vres["model"],
                "tg_sent": tg_sent,
            }
        if on_feedback:
            await on_feedback("error", False)
        return {
            "status": "error",
            "error": vres.get("error") or "Не удалось проанализировать кадр с камеры",
            "tg_sent": tg_sent,
        }

    if name == "intercom_watch":
        try:
            from .intercom_watcher import intercom_watcher_singleton
        except ImportError:
            from intercom_watcher import intercom_watcher_singleton

        act = str(args.get("action") or "status").strip().lower()
        if act == "start":
            dur = float(args.get("duration_minutes") or 15.0)
            dly = float(args.get("delay_seconds") or 0.0)
            tp = str(args.get("target_person") or "").strip()
            dry = args.get("dry_run")
            if dry is not None:
                dry = bool(dry)
            mac = (dev or {}).get("mac", "")
            nt = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else ""
            if not nt and dev:
                nt = str((dev.get("config") or {}).get("user_id") or "").strip()
            st = await intercom_watcher_singleton.start(
                self.ha_api,
                options,
                duration_minutes=dur,
                delay_seconds=dly,
                target_person=tp,
                dry_run=dry,
                notify_target=nt or "denis",
            )
            if turn_state is not None:
                turn_state["tool_executed"] = True
            return {"status": "success", "intercom_watch": st}
        if act == "stop":
            st = await intercom_watcher_singleton.stop("user_requested")
            if turn_state is not None:
                turn_state["tool_executed"] = True
            return {"status": "success", "intercom_watch": st}
        return {"status": "success", "intercom_watch": intercom_watcher_singleton.get_status(options)}

