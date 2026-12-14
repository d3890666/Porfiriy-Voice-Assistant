from __future__ import annotations

import asyncio
import base64
import datetime
import hmac
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional

import aiohttp

try:
    from .db import PorfiriyDB, SYNC_PROTOCOL_VERSION, db_singleton
except ImportError:
    from db import PorfiriyDB, SYNC_PROTOCOL_VERSION, db_singleton

logger = logging.getLogger("cluster")


SHARED_BRAIN_OPTION_KEYS = (
    "gemini_api_key",
    "gemini_model",
    "gemini_fallback_model",
    "gemini_dialogue_model",
    "gemini_dialogue_thinking_level",
    "normalize_numbers_enabled",
    "big_models_enabled",
    "big_models_threshold_chars",
    "big_models_pool",
    "web_search_model",
    "serper_api_key",
    "prompt_persona",
    "prompt_users",
    "prompt_general",
    "voice_name",
    "enable_google_search",
)


class ClusterManager:
    """Управление двухдомным кластером (Москва <-> Дача): heartbeat, failover, delta-sync, active_home и delegate."""

    def __init__(self, db: Optional[PorfiriyDB] = None) -> None:
        self.db: PorfiriyDB = db or db_singleton
        self.ha_api: Any = None
        self.tool_executor: Any = None
        self.options_callback: Optional[Callable[[], Dict[str, Any]]] = None
        self.options_save_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        self.telegram_gateway: Any = None

        self._site_id: str = "moscow"
        self._site_title: str = "Москва"
        self._peer_site_id: str = "dacha"
        self._peer_site_title: str = "Дача"
        self._peer_url: str = ""
        self._peer_token: str = ""
        self._preferred_role: str = "primary"
        self._failover_timeout_s: float = 35.0
        self._sync_interval_s: float = 20.0
        self._heartbeat_interval_s: float = 10.0
        self._enabled: bool = True
        self._location_name: str = ""
        self._latitude: str = ""
        self._longitude: str = ""
        self._timezone: str = "Europe/Moscow"

        self._active_role: str = "primary"
        self._failover_active: bool = False
        self._peer_online: bool = False
        self._peer_last_seen_mono: float = 0.0
        self._peer_last_health: Dict[str, Any] = {}
        self._last_sync_at: str = ""
        self._last_sync_error: str = ""

        self._running: bool = False
        self._hb_task: Optional[asyncio.Task] = None
        self._sync_task: Optional[asyncio.Task] = None
        self._sync_wake_event: Optional[asyncio.Event] = None
        self._sync_lock: Optional[asyncio.Lock] = None

        self.reload_config()

    def configure(
        self,
        *,
        db: Optional[PorfiriyDB] = None,
        ha_api: Any = None,
        tool_executor: Any = None,
        options_callback: Optional[Callable[[], Dict[str, Any]]] = None,
        options_save_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        telegram_gateway: Any = None,
    ) -> None:
        if db is not None:
            self.db = db
        if ha_api is not None:
            self.ha_api = ha_api
        if tool_executor is not None:
            self.tool_executor = tool_executor
        if options_callback is not None:
            self.options_callback = options_callback
        if options_save_callback is not None:
            self.options_save_callback = options_save_callback
        if telegram_gateway is not None:
            self.telegram_gateway = telegram_gateway
        self.reload_config()

    def reload_config(self) -> None:
        prov = self.db.get_provider("builtin.multi_home", mask_secrets=False) or {}
        cfg = prov.get("config") or {}
        self._enabled = bool(prov.get("enabled", True))
        self._site_id = str(cfg.get("site_id") or "moscow").strip().lower() or "moscow"
        self._site_title = str(cfg.get("site_title") or ("Дача" if self._site_id == "dacha" else "Москва")).strip()
        self._peer_site_id = str(cfg.get("peer_site_id") or ("moscow" if self._site_id == "dacha" else "dacha")).strip().lower()
        self._peer_site_title = str(cfg.get("peer_site_title") or ("Москва" if self._site_id == "dacha" else "Дача")).strip()
        self._peer_url = str(cfg.get("peer_url") or "").strip().rstrip("/")
        self._peer_token = str(cfg.get("peer_token") or "").strip()
        pref = str(cfg.get("preferred_role") or "primary").strip().lower()
        self._preferred_role = pref if pref in ("primary", "standby") else "primary"
        self._failover_timeout_s = max(1.0, float(cfg.get("failover_timeout_s") or 35.0))
        self._sync_interval_s = max(2.0, float(cfg.get("sync_interval_s") or 20.0))
        self._location_name = str(cfg.get("location_name") or self._site_title).strip()
        self._latitude = str(cfg.get("latitude") or "").strip()
        self._longitude = str(cfg.get("longitude") or "").strip()
        self._timezone = str(cfg.get("timezone") or "Europe/Moscow").strip() or "Europe/Moscow"
        self.db.set_site_id(self._site_id)

        if not self._enabled or not self._peer_url:
            self._active_role = "primary"
            self._failover_active = False
            self._peer_online = False
        elif not self._running:
            self._active_role = self._preferred_role

    @property
    def site_id(self) -> str:
        return self._site_id

    @property
    def site_title(self) -> str:
        return self._site_title

    @property
    def peer_site_id(self) -> str:
        return self._peer_site_id

    @property
    def peer_site_title(self) -> str:
        return self._peer_site_title

    def is_configured_cluster(self) -> bool:
        return bool(self._enabled and self._peer_url)

    def is_peer_online(self) -> bool:
        return bool(self.is_configured_cluster() and self._peer_online)

    def is_primary(self) -> bool:
        if not self.is_configured_cluster():
            return True
        return self._active_role == "primary"

    def should_poll_telegram(self) -> bool:
        return self.is_primary()

    def verify_token(self, token: str) -> bool:
        if not self._peer_token or not token:
            return False
        return hmac.compare_digest(self._peer_token.encode("utf-8"), str(token).strip().encode("utf-8"))

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._sync_wake_event = asyncio.Event()
        self._sync_lock = asyncio.Lock()
        self.reload_config()
        self._hb_task = asyncio.create_task(self._heartbeat_loop(), name="cluster_heartbeat")
        self._sync_task = asyncio.create_task(self._sync_loop(), name="cluster_sync")
        logger.info(
            f"[CLUSTER] Started (site={self._site_id}, role={self._active_role}, "
            f"peer={'configured' if self._peer_url else 'standalone'})"
        )

    def stop(self) -> None:
        self._running = False
        for t in (self._hb_task, self._sync_task):
            if t and not t.done():
                t.cancel()

    def trigger_sync_soon(self) -> None:
        if self._sync_wake_event is not None and self.is_configured_cluster():
            self._sync_wake_event.set()

    def _desired_primary_site(self) -> str:
        kv = self.db.get_kv("cluster_desired_primary", None)
        if isinstance(kv, dict) and kv.get("site_id"):
            return str(kv["site_id"]).strip().lower()
        return self._site_id if self._preferred_role == "primary" else self._peer_site_id

    async def _heartbeat_loop(self) -> None:
        while self._running:
            try:
                if self.is_configured_cluster():
                    await self.check_peer_health()
                    self._recompute_role()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"[CLUSTER] Heartbeat error: {e}")
            await asyncio.sleep(self._heartbeat_interval_s)

    async def check_peer_health(self) -> bool:
        if not self.is_configured_cluster():
            self._peer_online = False
            return False
        headers = {"X-Porfiriy-Cluster-Token": self._peer_token}
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(
                    f"{self._peer_url}/api/cluster/health",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=3.5),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        self._peer_last_health = data if isinstance(data, dict) else {}
                        self._peer_online = True
                        self._peer_last_seen_mono = time.monotonic()
                        return True
        except Exception:
            pass
        self._peer_online = False
        return False

    def _recompute_role(self) -> None:
        if not self.is_configured_cluster():
            self._active_role = "primary"
            self._failover_active = False
            return

        desired_site = self._desired_primary_site()
        want_primary = desired_site == self._site_id
        now_m = time.monotonic()

        if want_primary:
            if self._active_role != "primary":
                # Если пир онлайн и ещё держит Telegram polling, подождём 1 тик чтобы избежать 409 Conflict
                if self._peer_online and self._peer_last_health.get("is_polling_tg"):
                    logger.info("[CLUSTER] Waiting for peer to release Telegram polling before assuming PRIMARY...")
                    return
                self._active_role = "primary"
                self._failover_active = False
                logger.info(f"[CLUSTER] Role switched to PRIMARY ({self._site_id})")
        else:
            if self._peer_online:
                if self._active_role == "primary":
                    # Сначала отдаём накопленную за время офлайна дельту, затем уступаем роль
                    self.trigger_sync_soon()
                self._active_role = "standby"
                self._failover_active = False
            else:
                elapsed = (now_m - self._peer_last_seen_mono) if self._peer_last_seen_mono > 0 else self._failover_timeout_s + 1.0
                if elapsed >= self._failover_timeout_s:
                    if self._active_role != "primary":
                        self._active_role = "primary"
                        self._failover_active = True
                        logger.warning(
                            f"[CLUSTER] Peer primary ({self._peer_site_id}) unreachable >{int(self._failover_timeout_s)}s — promoted to PRIMARY!"
                        )

    async def _sync_loop(self) -> None:
        while self._running:
            try:
                if self.is_configured_cluster():
                    await self.sync_with_peer()
                if self._sync_wake_event is not None:
                    self._sync_wake_event.clear()
                    try:
                        await asyncio.wait_for(self._sync_wake_event.wait(), timeout=self._sync_interval_s)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(self._sync_interval_s)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"[CLUSTER] Sync loop error: {e}")
                await asyncio.sleep(5.0)

    def ensure_shared_brain_seeded(self) -> None:
        if not self.options_callback:
            return
        cur_kv = self.db.get_kv("cluster_shared_brain_options", None)
        if isinstance(cur_kv, dict) and cur_kv.get("gemini_api_key"):
            return
        opts = self.options_callback() or {}
        if not str(opts.get("gemini_api_key") or "").strip():
            return
        payload = {k: opts.get(k) for k in SHARED_BRAIN_OPTION_KEYS if opts.get(k) not in (None, "")}
        payload["_updated_at"] = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
        self.db.set_kv("cluster_shared_brain_options", payload, sync_scope="shared")

    def apply_shared_brain_if_newer(self) -> None:
        if not self.options_callback or not self.options_save_callback:
            return
        shared = self.db.get_kv("cluster_shared_brain_options", None)
        if not isinstance(shared, dict) or not shared.get("gemini_api_key"):
            return
        local_opts = self.options_callback() or {}
        local_ts = str(self.db.get_kv("cluster_sync_cursors", {}).get("brain_applied_at") or "")
        remote_ts = str(shared.get("_updated_at") or "")
        if not str(local_opts.get("gemini_api_key") or "").strip() or (remote_ts and remote_ts > local_ts):
            updates = {k: shared[k] for k in SHARED_BRAIN_OPTION_KEYS if k in shared}
            if updates:
                self.options_save_callback(updates)
                cursors = dict(self.db.get_kv("cluster_sync_cursors", {}) or {})
                cursors["brain_applied_at"] = remote_ts or datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
                self.db.set_kv("cluster_sync_cursors", cursors, sync_scope="local")
                logger.info("[CLUSTER] Applied shared Brain options from peer")

    async def sync_with_peer(self) -> Dict[str, Any]:
        if not self.is_configured_cluster():
            return {"status": "standalone"}
        if self._sync_lock is None:
            self._sync_lock = asyncio.Lock()
        async with self._sync_lock:
            self.ensure_shared_brain_seeded()
            cursors = self.db.get_kv("cluster_sync_cursors", {}) or {}
            last_pulled = str(cursors.get("last_pulled_at") or "")
            last_pushed = str(cursors.get("last_pushed_at") or "")

            # 2-секундный overlap безопасен благодаря LWW-идемпотентности
            since_push = ""
            if last_pushed:
                try:
                    dt = datetime.datetime.fromisoformat(last_pushed) - datetime.timedelta(seconds=2)
                    since_push = dt.replace(microsecond=0).isoformat()
                except Exception:
                    since_push = last_pushed

            local_delta = self.db.export_sync_delta(since_push, exclude_origin=self._peer_site_id)
            headers = {"X-Porfiriy-Cluster-Token": self._peer_token}
            try:
                async with aiohttp.ClientSession() as sess:
                    async with sess.post(
                        f"{self._peer_url}/api/cluster/sync",
                        headers=headers,
                        json={"since": last_pulled, "delta": local_delta},
                        timeout=aiohttp.ClientTimeout(total=8.0),
                    ) as resp:
                        if resp.status != 200:
                            txt = await resp.text()
                            self._last_sync_error = f"HTTP {resp.status}: {txt[:120]}"
                            return {"status": "error", "error": self._last_sync_error}
                        body = await resp.json(content_type=None)
                        peer_delta = body.get("delta") or {}
                        applied = self.db.apply_sync_delta(peer_delta)
                        self.apply_shared_brain_if_newer()
                        new_pushed = str(local_delta.get("server_now") or "")
                        new_pulled = str(peer_delta.get("server_now") or body.get("server_now") or "")
                        cur_after = dict(self.db.get_kv("cluster_sync_cursors", {}) or {})
                        cur_after["last_pushed_at"] = new_pushed
                        cur_after["last_pulled_at"] = new_pulled
                        self.db.set_kv("cluster_sync_cursors", cur_after, sync_scope="local")
                        self._last_sync_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
                        self._last_sync_error = ""
                        self._peer_online = True
                        self._peer_last_seen_mono = time.monotonic()
                        return {"status": "ok", "applied": applied, "pushed_at": new_pushed, "pulled_at": new_pulled}
            except Exception as e:
                self._last_sync_error = str(e)
                return {"status": "error", "error": str(e)}

    # ------------------------------------------------------------------
    # Per-User Active Home & Presence
    # ------------------------------------------------------------------
    def get_user_homes(self) -> Dict[str, Dict[str, Any]]:
        raw = self.db.get_kv("cluster_user_homes", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def get_user_active_home(self, user_id: Optional[str]) -> str:
        homes = self.get_user_homes()
        if user_id and user_id in homes:
            return str(homes[user_id].get("site_id") or self._site_id)
        if homes:
            latest = max(homes.values(), key=lambda x: str(x.get("updated_at") or ""))
            if latest.get("site_id"):
                return str(latest["site_id"])
        return self._site_id

    def set_user_active_home(
        self,
        user_ids: List[str],
        target_site_id: str,
        *,
        source: str = "manual",
        auto_handover_primary: bool = True,
    ) -> Dict[str, Any]:
        target = (target_site_id or self._site_id).strip().lower()
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
        homes = self.get_user_homes()
        for uid in user_ids:
            clean_uid = (uid or "").strip().lower()
            if clean_uid:
                homes[clean_uid] = {"site_id": target, "source": source, "updated_at": now}
        self.db.set_kv("cluster_user_homes", homes, sync_scope="shared")

        if auto_handover_primary and self.is_configured_cluster():
            active_users = [u["id"] for u in self.db.list_users(active_only=True)]
            if active_users and all(homes.get(uid, {}).get("site_id") == target for uid in active_users):
                if target == self._site_id or self._peer_online:
                    self.db.set_kv(
                        "cluster_desired_primary",
                        {"site_id": target, "updated_at": now},
                        sync_scope="shared",
                    )
                    self._recompute_role()

        self.trigger_sync_soon()
        return homes

    def touch_user_presence(self, user_id: str, source: str = "voiceprint") -> None:
        uid = (user_id or "").strip().lower()
        if not uid:
            return
        if self.get_user_active_home(uid) != self._site_id:
            self.set_user_active_home([uid], self._site_id, source=source, auto_handover_primary=False)

    # ------------------------------------------------------------------
    # Cross-House Delegation & TG Message Forwarding
    # ------------------------------------------------------------------
    def resolve_home_alias(self, raw_home: str) -> str:
        low = (raw_home or "").strip().lower()
        if not low:
            return self._site_id
        if low in (self._site_id, self._site_title.lower()):
            return self._site_id
        if low in (self._peer_site_id, self._peer_site_title.lower()):
            return self._peer_site_id
        if any(w in low for w in ("дач", "dacha", "загород")):
            return "dacha"
        if any(w in low for w in ("москв", "moscow", "квартир", "город")):
            return "moscow"
        return low

    async def delegate_command(
        self,
        target_home: str,
        request_text: str,
        *,
        speaker_user_id: Optional[str] = None,
        speaker_name: str = "",
    ) -> Dict[str, Any]:
        resolved = self.resolve_home_alias(target_home)
        if resolved == self._site_id:
            return {
                "status": "local_target",
                "message": f"Ты уже находишься в доме «{self._site_title}» ({self._site_id}). Вызови локальные инструменты умного дома напрямую.",
            }
        if not self._peer_url or not self._peer_token:
            return {
                "status": "not_configured",
                "message": f"Сервер дома «{self._peer_site_title}» ещё не настроен в кластере.",
            }
        headers = {"X-Porfiriy-Cluster-Token": self._peer_token}
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    f"{self._peer_url}/api/cluster/delegate",
                    headers=headers,
                    json={
                        "request": request_text,
                        "speaker_user_id": speaker_user_id or "",
                        "speaker_name": speaker_name or "",
                    },
                    timeout=aiohttp.ClientTimeout(total=50.0, connect=4.0),
                ) as resp:
                    if resp.status != 200:
                        txt = await resp.text()
                        return {"status": "error", "error": f"Дом «{self._peer_site_title}» вернул HTTP {resp.status}: {txt[:200]}"}
                    body = await resp.json(content_type=None)
                    imgs_b64 = body.pop("images_b64", None) or []
                    if imgs_b64:
                        body["_images"] = [base64.b64decode(b) for b in imgs_b64 if b]
                    return body
        except Exception as e:
            return {"status": "unreachable", "error": f"Дом «{self._peer_site_title}» сейчас недоступен по WireGuard: {e}"}

    async def execute_local_delegated_request(
        self,
        request_text: str,
        *,
        speaker_user_id: Optional[str] = None,
        speaker_name: str = "",
    ) -> Dict[str, Any]:
        """Исполняет поручение от соседнего дома строго через Gemini Live API (WebSocket)."""
        if not self.options_callback or not self.tool_executor:
            return {"status": "error", "error": "ClusterManager is not configured with options_callback/tool_executor"}
        try:
            from google.genai import types
            from config import DEFAULT_GEMINI_MODEL, get_active_api_key
            from gemini_client import GeminiProxyClient, build_function_response_with_media, send_live_media_via_client_content
            from prompt_builder import build_system_prompt
        except ImportError as e:
            return {"status": "error", "error": f"Gemini Live dependencies missing: {e}"}

        options = self.options_callback()
        api_key = get_active_api_key(options.get("gemini_api_key", ""))
        if not api_key:
            return {"status": "error", "error": "Gemini API key is not configured on this node"}

        model = options.get("gemini_model") or DEFAULT_GEMINI_MODEL
        extra_ctx = (
            f"### DELEGATED CROSS-HOME REQUEST:\n"
            f"- Target House: {self._site_title} ({self._site_id}).\n"
            f"- Requester: {speaker_name or speaker_user_id or 'Семья'}.\n"
            f"- Execute this request using THIS house's Home Assistant devices, sensors, cameras, and local playbooks. "
            f"Return a concise factual summary in Russian."
        )
        system_prompt = await build_system_prompt(
            options,
            self.ha_api,
            mode="satellite",
            extra_context=extra_ctx,
            compact_plugins=True,
        )
        proxy = GeminiProxyClient(
            api_key=api_key,
            system_prompt=system_prompt,
            ha_api=self.ha_api,
            voice_name=options.get("voice_name", "Charon"),
            model=model,
            enable_google_search=False,
            response_modalities=["AUDIO"],
            manual_vad=True,
        )

        output_parts: List[str] = []
        captured_images: List[bytes] = []
        turn_state: Dict[str, Any] = {
            "allow_cluster_delegate": False,
            "speaker": {"user_id": speaker_user_id, "user_name": speaker_name, "confident": bool(speaker_user_id)},
        }

        async def _on_media(frames_list, _ref_list):
            if frames_list:
                captured_images.extend(frames_list)
            return True

        async with proxy.connect() as session:
            await session.send_client_content(
                turns=[types.Content(role="user", parts=[types.Part.from_text(text=request_text)])],
                turn_complete=True,
            )
            turn_done = False
            while not turn_done:
                async for response in session.receive():
                    if response.tool_call:
                        fn_resps = []
                        for call in list(response.tool_call.function_calls or []):
                            call_args = dict(call.args) if call.args else {}
                            before_len = len(captured_images)
                            res = await self.tool_executor.execute(
                                call.name,
                                call_args,
                                options,
                                dev={"mac": f"cluster_{self._site_id}", "name": self._site_title, "area_name": ""},
                                turn_state=turn_state,
                                user_query=request_text,
                                on_media=_on_media,
                            )
                            new_frames = captured_images[before_len:]
                            if new_frames:
                                fr, attached = build_function_response_with_media(call.id, call.name, res, new_frames, [])
                                if not attached:
                                    await send_live_media_via_client_content(session, new_frames, [], tag="CLUSTER")
                                fn_resps.append(fr)
                            else:
                                fn_resps.append(types.FunctionResponse(id=call.id, name=call.name, response=res))
                        await session.send_tool_response(function_responses=fn_resps)
                        continue

                    sc = getattr(response, "server_content", None)
                    if sc:
                        out_tr = getattr(sc, "output_transcription", None)
                        if out_tr and getattr(out_tr, "text", None):
                            output_parts.append(out_tr.text)
                        mt = getattr(sc, "model_turn", None)
                        if mt and getattr(mt, "parts", None):
                            for part in mt.parts:
                                if getattr(part, "text", None) and not getattr(part, "thought", False):
                                    output_parts.append(part.text)
                        if getattr(sc, "turn_complete", False):
                            turn_done = True
                            break

        return {
            "status": "ok",
            "home": self._site_title,
            "reply": "".join(output_parts).strip() or "Выполнено.",
            "images_b64": [base64.b64encode(img).decode("ascii") for img in captured_images[:4]],
        }

    async def forward_tg_message_to_peer(self, msg: Dict[str, Any]) -> bool:
        if not self.is_configured_cluster() or not self._peer_online:
            return False
        headers = {"X-Porfiriy-Cluster-Token": self._peer_token}
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    f"{self._peer_url}/api/cluster/tg_message",
                    headers=headers,
                    json={"message": msg},
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    if resp.status == 200:
                        body = await resp.json(content_type=None)
                        return bool(body.get("accepted"))
        except Exception as e:
            logger.debug(f"[CLUSTER] Forward TG message failed: {e}")
        return False

    def get_status_snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "mode": "cluster" if self.is_configured_cluster() else "standalone",
            "protocol_version": SYNC_PROTOCOL_VERSION,
            "site_id": self._site_id,
            "site_title": self._site_title,
            "location_name": self._location_name or self._site_title,
            "latitude": self._latitude,
            "longitude": self._longitude,
            "timezone": self._timezone,
            "peer_site_id": self._peer_site_id,
            "peer_site_title": self._peer_site_title,
            "peer_configured": bool(self._peer_url),
            "peer_online": self._peer_online,
            "preferred_role": self._preferred_role,
            "active_role": self._active_role,
            "failover_active": self._failover_active,
            "is_polling_tg": bool(getattr(self.telegram_gateway, "is_actively_polling", False)),
            "last_sync_at": self._last_sync_at,
            "last_sync_error": self._last_sync_error,
            "user_homes": self.get_user_homes(),
        }


cluster_manager_singleton = ClusterManager()
