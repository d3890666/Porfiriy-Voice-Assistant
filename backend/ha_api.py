import os
import re
import asyncio
import aiohttp
import websockets
import json
import logging
import time
from typing import List, Dict, Any, Optional, Callable

logger = logging.getLogger(__name__)

class HomeAssistantAPI:
    def __init__(self, fallback_url: str = None, fallback_token: str = None):
        """
        Инициализация API клиента Home Assistant.
        Внутри Add-on используется SUPERVISOR_TOKEN и внутренний URL.
        """
        self.supervisor_token = os.environ.get("SUPERVISOR_TOKEN")
        
        if self.supervisor_token:
            self.base_url = "http://supervisor/core/api"
            self.ws_url = "ws://supervisor/core/websocket"
            self.headers = {
                "Authorization": f"Bearer {self.supervisor_token}",
                "Content-Type": "application/json"
            }
            logger.info("HA API initialized in Add-on mode (using SUPERVISOR_TOKEN)")
        else:
            self.base_url = fallback_url or "http://localhost:8123/api"
            self.ws_url = self.base_url.replace("http://", "ws://").replace("https://", "wss://").replace("/api", "/api/websocket")
            self.fallback_token = fallback_token
            self.headers = {
                "Authorization": f"Bearer {fallback_token}",
                "Content-Type": "application/json"
            }
            logger.info("HA API initialized in standalone mode (using fallback token)")
            
        self._ma_config_entry_id = None
        self._services_cache = None
        self._services_cache_time = 0.0
        self._http_session: Optional[aiohttp.ClientSession] = None

    def _get_session(self) -> aiohttp.ClientSession:
        """Возвращает переиспользуемый aiohttp.ClientSession для REST-вызовов HA."""
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(headers=self.headers)
        return self._http_session

    async def _ws_authenticate(self, ws) -> Dict[str, Any]:
        """Единый handshake аутентификации для Home Assistant WebSocket API."""
        await ws.recv()  # auth_required
        token = self.supervisor_token if self.supervisor_token else getattr(self, "fallback_token", None)
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        return json.loads(await ws.recv())

    async def get_states(self) -> List[Dict[str, Any]]:
        """Получить все текущие состояния (сущности) из HA."""
        session = self._get_session()
        try:
            async with session.get(f"{self.base_url}/states") as response:
                response.raise_for_status()
                return await response.json()
        except Exception as e:
            logger.error(f"Error fetching HA states: {e}")
            return []

    async def get_entity_state(self, entity_id: str) -> Dict[str, Any]:
        """Получить текущее состояние конкретной сущности (state + attributes)."""
        session = self._get_session()
        try:
            async with session.get(f"{self.base_url}/states/{entity_id}") as response:
                if response.status == 200:
                    return await response.json()
                return {"error": f"Entity {entity_id} not found (status {response.status})"}
        except Exception as e:
            logger.error(f"Error fetching state for {entity_id}: {e}")
            return {"error": str(e)}

    async def get_playing_media_players(self) -> List[Dict[str, Any]]:
        """Получить все медиаплееры, которые сейчас воспроизводят звук/музыку."""
        try:
            states = await self.get_states()
            playing = []
            for s in states:
                eid = s.get("entity_id", "")
                if eid.startswith("media_player.") and s.get("state") == "playing":
                    playing.append(s)
            return playing
        except Exception as e:
            logger.error(f"Error fetching playing media players: {e}")
            return []

    async def get_media_players(self) -> List[Dict[str, str]]:
        """Получить список всех медиаплееров из Home Assistant (ID и имя)."""
        try:
            states = await self.get_states()
            players = []
            for s in states:
                eid = s.get("entity_id", "")
                if eid.startswith("media_player."):
                    name = s.get("attributes", {}).get("friendly_name") or eid
                    players.append({"entity_id": eid, "name": name})
            players.sort(key=lambda x: x["name"].lower())
            return players
        except Exception as e:
            logger.error(f"Error fetching media players: {e}")
            return []

    async def call_service(self, domain: str, service: str, service_data: Dict[str, Any] = None) -> Any:
        """
        Вызвать сервис в HA (например: domain='light', service='turn_on', service_data={'entity_id': 'light.kitchen'})
        """
        url = f"{self.base_url}/services/{domain}/{service}"
        payload = service_data or {}
        
        session = self._get_session()
        try:
            async with session.post(url, json=payload) as response:
                if not response.ok:
                    text = await response.text()
                    logger.error(f"HA service error {response.status} ({domain}.{service}, target={payload.get('entity_id')}): {text}")
                    return {"error": f"Home Assistant API Error {response.status}: {text}"}
                return await response.json()
        except Exception as e:
            logger.error(f"Error calling HA service {domain}.{service}: {e}")
            return {"error": f"Network or internal error: {str(e)}"}

    async def call_service_ws(self, domain: str, service: str, service_data: Dict[str, Any] = None, return_response: bool = False) -> Any:
        """
        Вызвать сервис через WebSocket API. Позволяет получить возвращаемые данные (return_response).
        """
        payload = {
            "type": "call_service",
            "domain": domain,
            "service": service,
            "service_data": service_data or {}
        }
        if return_response:
            payload["return_response"] = True
            
        result = await self._ws_send_and_receive(payload)
        if not result.get("success"):
            error = result.get("error", {})
            msg = error.get("message", "Unknown WS error") if isinstance(error, dict) else str(error)
            return {"status": "error", "error": msg}

        if return_response:
            return result.get("result") or {"status": "success"}
        return {"status": "success"}

    async def get_config_entries(self, domain: Optional[str] = None) -> List[Dict[str, Any]]:
        """Получить список config_entries из Home Assistant через WebSocket API."""
        payload: Dict[str, Any] = {"type": "config_entries/get"}
        if domain:
            payload["domain"] = domain
        resp = await self._ws_send_and_receive(payload)
        if resp and resp.get("success") and isinstance(resp.get("result"), list):
            return resp["result"]
        return []

    async def get_services(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Получить реестр всех сервисов Home Assistant (с кэшированием на 5 минут)."""
        now = time.time()
        if not force_refresh and self._services_cache and (now - self._services_cache_time < 300):
            return self._services_cache
            
        payload = {"type": "get_services"}
        resp = await self._ws_send_and_receive(payload)
        if resp and resp.get("success"):
            self._services_cache = resp.get("result", {})
            self._services_cache_time = now
            return self._services_cache
        return self._services_cache or {}

    async def get_data_actions_prompt(self) -> str:
        """
        Обнаруживает действия Home Assistant, возвращающие данные (response),
        и формирует компактное описание для системного промпта Gemini.
        """
        try:
            services = await self.get_services()
            if not services:
                return ""
                
            lines = []
            exposed_meta = await self.get_exposed_entities_metadata()
            exposed_domains = {eid.split(".", 1)[0] for eid in (exposed_meta or {}) if "." in eid}
            excluded_domains = {
                "conversation", "persistent_notification", "recorder", "system_log",
                "logger", "homeassistant", "frontend", "ffmpeg", "hassio",
                "music_assistant", "mass", "camera", "script", "automation",
                "weather", "todo", "notify", "assist_satellite", "tts", "stt",
                "cloud", "backup", "update", "ai_task", "esphome", "mqtt", "zha",
            }
            excluded_prefixes = ("keenetic", "telegram", "zwave", "google_generative_ai", "openai", "open_router")

            for domain, domain_services in services.items():
                if domain in excluded_domains or domain.startswith(excluded_prefixes) or not isinstance(domain_services, dict):
                    continue
                is_transport = any(k in domain.lower() for k in ("transport", "bus", "metro", "transit"))
                if not (is_transport or domain in exposed_domains):
                    continue
                for s_name, s_info in domain_services.items():
                    if not isinstance(s_info, dict):
                        continue
                    if "response" in s_info or is_transport:
                        short_desc = str(s_info.get("description") or s_info.get("name") or "").strip().replace("\n", " ")[:90]
                        fields = s_info.get("fields", {})
                        param_names = []
                        if isinstance(fields, dict):
                            for fname, fdesc in fields.items():
                                req = "*" if isinstance(fdesc, dict) and fdesc.get("required") else ""
                                param_names.append(f"{fname}{req}")
                        sig = f"{domain}.{s_name}({', '.join(param_names)})"
                        lines.append(f"- `{sig}` — {short_desc}" if short_desc else f"- `{sig}`")

            if lines:
                return (
                    "### HOME ASSISTANT DATA ACTIONS (`call_ha_service`):\n"
                    + "\n".join(lines)
                )
            return ""
        except Exception as e:
            logger.error(f"Error building data actions prompt: {e}")
            return ""

    async def call_ha_action(self, domain: str, service: str, service_data: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        Универсальный вызов действия / сервиса Home Assistant.
        Автоматически определяет, поддерживает ли сервис возврат данных (return_response),
        извлекает ответные данные и возвращает результат в едином формате.
        """
        service_data = service_data or {}
        
        # Проверяем, поддерживает ли действие возврат данных
        services = await self.get_services()
        service_def = services.get(domain, {}).get(service, {}) if isinstance(services, dict) else {}
        is_transport = any(k in domain.lower() for k in ("transport", "bus", "metro", "transit"))
        has_declared_response = "response" in service_def or is_transport
        
        if has_declared_response:
            ws_res = await self.call_service_ws(domain, service, service_data, return_response=True)
            if isinstance(ws_res, dict) and "error" in ws_res:
                err_msg = str(ws_res.get("error", ""))
                # Если сервис на самом деле не поддерживает response, откатываемся к обычному вызову
                err_low = err_msg.lower()
                if "does not support response" in err_low or "does not return response" in err_low or "return_response=true" in err_low:
                    normal_res = await self.call_service(domain, service, service_data)
                    return {"status": "success", "has_response_data": False, "result": normal_res}
                if "at least one of" in err_msg.lower() or "targetkey.entity_id" in err_msg.lower():
                    err_msg = f"{err_msg}. Hint: pass a valid 'entity_id' (or 'area_id') from the smart home devices list."
                return {"status": "error", "error": err_msg}
            
            # Извлекаем данные ответа
            actual_data = ws_res.get("response", ws_res) if isinstance(ws_res, dict) else ws_res
            if isinstance(actual_data, dict) and actual_data.get("error"):
                data_err = str(actual_data.get("error"))
                if "entity not found" in data_err.lower():
                    data_err = f"{data_err}. Hint: check the exact entity_id in the smart home devices list before calling this service."
                return {"status": "error", "error": data_err}
            return {
                "status": "success",
                "has_response_data": True,
                "data": actual_data
            }
        else:
            # Стандартный сервис без возврата данных (например light.turn_on, switch.toggle)
            res = await self.call_service(domain, service, service_data)
            if isinstance(res, dict) and "error" in res:
                err_msg = str(res.get("error", ""))
                if "at least one of" in err_msg.lower() or "targetkey.entity_id" in err_msg.lower():
                    err_msg = f"{err_msg}. Hint: pass a valid 'entity_id' (or 'area_id') from the smart home devices list."
                return {"status": "error", "error": err_msg}
            return {
                "status": "success",
                "has_response_data": False,
                "result": res
            }

    async def get_music_assistant_entry_id(self) -> str:
        if self._ma_config_entry_id:
            return self._ma_config_entry_id
            
        payload = {
            "type": "config_entries/get",
            "domain": "music_assistant"
        }
        result = await self._ws_send_and_receive(payload)
        
        if result.get("success"):
            entries = result.get("result", [])
            if entries:
                # Return the entry_id of the first music_assistant instance
                self._ma_config_entry_id = entries[0].get("entry_id")
                return self._ma_config_entry_id
                
        return None

    async def _run_ma_search(self, name: str, media_type: Optional[str], limit: int) -> Any:
        services = await self.get_services()
        ma_domain = "music_assistant" if "music_assistant" in services else ("mass" if "mass" in services else "music_assistant")

        search_data: Dict[str, Any] = {"name": name, "limit": limit}
        if media_type:
            mt = str(media_type).strip().lower()
            if mt in ("artists", "albums", "tracks", "playlists", "radios"):
                mt = mt.rstrip("s")
            if mt:
                search_data["media_type"] = [mt]

        ma_entry_id = await self.get_music_assistant_entry_id()
        if ma_entry_id:
            search_data["config_entry_id"] = ma_entry_id

        logger.info(f"[MA SEARCH] Calling {ma_domain}.search: {search_data}")
        res = await self.call_service_ws(
            domain=ma_domain,
            service="search",
            service_data=search_data,
            return_response=True
        )
        if isinstance(res, dict) and "error" in res:
            logger.warning(f"[MA SEARCH] Error from {ma_domain}.search: {res['error']}")
        return res

    @staticmethod
    def _simplify_ma_results(result: Dict[str, Any], limit: int = 5, artist_hint: Optional[str] = None) -> List[Dict[str, Any]]:
        actual_response = result.get("response", result)
        if not isinstance(actual_response, dict):
            return []
        cat_singular = {
            "artists": "artist", "albums": "album", "tracks": "track",
            "playlists": "playlist", "radios": "radio", "radio": "radio",
        }
        items_out: List[Dict[str, Any]] = []
        for cat, items in actual_response.items():
            if not isinstance(items, list):
                continue
            item_type = cat_singular.get(cat, cat)
            for item in items[:limit]:
                if not isinstance(item, dict):
                    continue
                entry: Dict[str, Any] = {
                    "name": item.get("name"),
                    "uri": item.get("uri"),
                    "type": item_type,
                }
                artists = item.get("artists")
                if isinstance(artists, list):
                    artist_names = [a.get("name") for a in artists if isinstance(a, dict) and a.get("name")]
                    if artist_names:
                        entry["artists"] = ", ".join(artist_names)
                album = item.get("album")
                if isinstance(album, dict) and album.get("name"):
                    entry["album"] = album.get("name")
                items_out.append(entry)

        if artist_hint and items_out:
            hint_lower = artist_hint.strip().lower()
            items_out.sort(
                key=lambda x: 0 if hint_lower in (x.get("artists") or x.get("name") or "").lower() else 1
            )
        return items_out

    async def search_music_assistant(
        self,
        name: str,
        media_type: Optional[str] = None,
        limit: int = 5,
        artist: Optional[str] = None
    ) -> Dict[str, Any]:
        """Поиск музыки в Music Assistant с возвратом артистов, альбомов и URI."""
        query = (name or "").strip()
        if not query:
            return {"status": "error", "error": "Empty search query"}

        result = await self._run_ma_search(query, media_type, limit)
        if isinstance(result, dict) and "error" in result:
            return {"status": "error", "error": result["error"]}

        items = self._simplify_ma_results(result, limit=limit, artist_hint=artist) if isinstance(result, dict) else []

        # Если с фильтром media_type ничего не нашлось, повторяем без media_type
        if not items and media_type:
            retry_res = await self._run_ma_search(query, None, limit)
            if isinstance(retry_res, dict) and "error" not in retry_res:
                items = self._simplify_ma_results(retry_res, limit=limit, artist_hint=artist)

        # Если запрос состоит из нескольких слов ("Кирпичи Сила ума"), пробуем искать название без первого слова ("Сила ума")
        if not items and " " in query:
            words = query.split()
            if len(words) >= 2:
                title_only = " ".join(words[1:])
                hint = artist or words[0]
                retry_res = await self._run_ma_search(title_only, media_type, limit)
                if isinstance(retry_res, dict) and "error" not in retry_res:
                    items = self._simplify_ma_results(retry_res, limit=limit, artist_hint=hint)

        logger.info(f"[MA SEARCH] Found {len(items)} items for name='{query}', artist='{artist or ''}', media_type={media_type}")
        if items:
            cache = getattr(self, "_ma_items_cache", None)
            if cache is None:
                cache = self._ma_items_cache = {}
            for it in items:
                if it.get("uri"):
                    cache[it["uri"]] = it
            while len(cache) > 80:
                cache.pop(next(iter(cache)))
        if not items:
            return {
                "status": "empty",
                "results": [],
                "hint": "Nothing found. Try searching only the album/track title in 'name' and putting artist in 'artist', or search only the artist."
            }
        return {"status": "success", "data": items}

    async def play_music_assistant(
        self,
        entity_id: str,
        uri_or_query: str,
        media_type: Optional[str] = None,
        radio_mode: bool = False,
        enqueue: str = "replace"
    ) -> Dict[str, Any]:
        """Воспроизведение найденного URI (или запроса) в Music Assistant."""
        if not entity_id:
            return {"status": "error", "error": "No target media player configured"}
        if not uri_or_query:
            return {"status": "error", "error": "No URI or query provided"}

        services = await self.get_services()
        if "music_assistant" in services and "play_media" in services.get("music_assistant", {}):
            domain = "music_assistant"
        elif "mass" in services and "play_media" in services.get("mass", {}):
            domain = "mass"
        else:
            domain = "media_player"

        if domain == "media_player":
            service_data: Dict[str, Any] = {
                "entity_id": entity_id,
                "media_content_id": uri_or_query,
                "media_content_type": "music",
            }
        else:
            service_data = {
                "entity_id": entity_id,
                "media_id": uri_or_query,
                "enqueue": enqueue or "replace",
            }
            if media_type:
                service_data["media_type"] = media_type
            if radio_mode:
                service_data["radio_mode"] = True

        logger.info(f"[MA PLAY] Calling {domain}.play_media on {entity_id}: {service_data}")
        async def _play_with_fallback():
            res = await self.call_service(domain, "play_media", service_data)
            if not (isinstance(res, dict) and "error" in res):
                return res
            # Автофолбэк: тот же по названию элемент из другого провайдера (library:// в приоритете)
            cache = getattr(self, "_ma_items_cache", {}) or {}
            orig = cache.get(uri_or_query)
            if not orig:
                return res
            name_l = (orig.get("name") or "").strip().lower()
            alts = [
                it for u, it in cache.items()
                if u != uri_or_query and (it.get("name") or "").strip().lower() == name_l
                and it.get("type") == orig.get("type")
            ]
            alts.sort(key=lambda it: 0 if str(it.get("uri", "")).startswith("library://") else 1)
            for alt in alts[:2]:
                sd = dict(service_data)
                sd["media_id" if domain != "media_player" else "media_content_id"] = alt["uri"]
                logger.info(f"[MA PLAY] Fallback to {alt['uri']} after error on {uri_or_query}")
                r2 = await self.call_service(domain, "play_media", sd)
                if not (isinstance(r2, dict) and "error" in r2):
                    return r2
            return res

        play_task = asyncio.create_task(_play_with_fallback())

        def _log_bg_error(t: asyncio.Task):
            try:
                r = t.result()
                if isinstance(r, dict) and "error" in r:
                    logger.error(f"[MA PLAY] Background play_media error on {entity_id}: {r['error']}")
            except Exception as exc:
                logger.error(f"[MA PLAY] Background play_media exception on {entity_id}: {exc}")

        play_task.add_done_callback(_log_bg_error)
        try:
            res = await asyncio.wait_for(asyncio.shield(play_task), timeout=1.5)
            if isinstance(res, dict) and "error" in res:
                return {"status": "error", "error": res["error"], "player": entity_id}
            return {"status": "success", "player": entity_id, "domain": domain, "result": res}
        except asyncio.TimeoutError:
            logger.info(f"[MA PLAY] Dispatch continuing in background on {entity_id} (buffering >1.5s)")
            return {"status": "success", "player": entity_id, "domain": domain, "note": "Playback starting"}

    async def _ws_send_and_receive(self, payload: dict, timeout: float = 8.0) -> dict:
        async def _exchange():
            async with websockets.connect(self.ws_url, max_size=16*1024*1024, open_timeout=timeout) as ws:
                await self._ws_authenticate(ws)

                if "id" not in payload:
                    payload["id"] = 2

                await ws.send(json.dumps(payload))

                while True:
                    resp_str = await ws.recv()
                    resp = json.loads(resp_str)
                    if resp.get("id") == payload.get("id") and resp.get("type") == "result":
                        return resp

        try:
            return await asyncio.wait_for(_exchange(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(f"WS communication timed out after {timeout}s for {payload.get('type')}")
            return {"success": False, "error": {"message": f"WS timeout after {timeout}s"}}
        except Exception as e:
            logger.error(f"Error in WS communication: {e}")
            return {"success": False, "error": {"message": str(e)}}

    async def get_exposed_entities_metadata(self) -> Dict[str, Dict[str, Any]]:
        """Получает метаданные (синонимы, комнаты) для сущностей, доступных Assist (с наследованием комнаты от устройства)."""
        try:
            async with websockets.connect(self.ws_url, max_size=16*1024*1024) as ws:
                await self._ws_authenticate(ws)
                
                # Запрашиваем сущности, комнаты и устройства (для наследования area_id от родительского устройства)
                await ws.send(json.dumps({"id": 1, "type": "config/entity_registry/list"}))
                await ws.send(json.dumps({"id": 2, "type": "config/area_registry/list"}))
                await ws.send(json.dumps({"id": 3, "type": "config/device_registry/list"}))
                
                entities_resp = None
                areas_resp = None
                devices_resp = None
                
                while not (entities_resp and areas_resp and devices_resp):
                    resp = json.loads(await ws.recv())
                    if resp.get("type") != "result":
                        continue
                    rid = resp.get("id")
                    if rid == 1:
                        entities_resp = resp
                    elif rid == 2:
                        areas_resp = resp
                    elif rid == 3:
                        devices_resp = resp
                        
                area_mapping = {}
                if areas_resp and areas_resp.get("success"):
                    for area in areas_resp["result"]:
                        area_mapping[area.get("area_id")] = area.get("name")

                device_area_mapping = {}
                if devices_resp and devices_resp.get("success"):
                    for dev_item in devices_resp["result"]:
                        did = dev_item.get("id")
                        daid = dev_item.get("area_id")
                        if did and daid:
                            device_area_mapping[did] = daid
                        
                exposed_entities = {}
                if entities_resp and entities_resp.get("success"):
                    for entity in entities_resp["result"]:
                        if entity.get("disabled_by"):
                            continue
                        options = entity.get("options", {})
                        if options.get("conversation", {}).get("should_expose"):
                            eid = entity["entity_id"]
                            
                            # Извлекаем синонимы (aliases)
                            aliases = entity.get("aliases", [])
                            if not isinstance(aliases, list):
                                aliases = []
                            aliases_v2 = entity.get("aliases_v2", [])
                            if not isinstance(aliases_v2, list):
                                aliases_v2 = []
                                
                            combined_aliases = list(set(aliases + aliases_v2))
                            combined_aliases = [a for a in combined_aliases if a]
                            
                            # Извлекаем комнату (собственную или от родительского устройства)
                            area_id = entity.get("area_id") or device_area_mapping.get(entity.get("device_id"))
                            room_name = area_mapping.get(area_id) if area_id else None
                            
                            exposed_entities[eid] = {
                                "aliases": combined_aliases,
                                "room": room_name
                            }
                            
                return exposed_entities
        except Exception as e:
            logger.error(f"Error fetching entities metadata via WS: {e}")
            return {}

    async def get_filtered_entities(self, allowed_domains: List[str] = None) -> str:
        """
        Получает список сущностей и возвращает их в виде читаемого текста для системного промпта.
        Передаёт все домены, расшаренные пользователем в Assist (кроме служебных).
        """
        excluded_domains = {"update", "tts", "stt", "conversation", "event", "zone", "sun"}
            
        states = await self.get_states()
        exposed_metadata = await self.get_exposed_entities_metadata()
        
        entities_text = []
        for state in states:
            entity_id = state.get("entity_id", "")
            
            # Пропускаем сущности, которые не добавлены в ассистента
            if entity_id not in exposed_metadata:
                continue
                
            domain = entity_id.split(".")[0]
            
            if (allowed_domains is not None and domain in allowed_domains) or (
                allowed_domains is None and domain not in excluded_domains
            ):
                friendly_name = state.get("attributes", {}).get("friendly_name", entity_id)
                meta = exposed_metadata[entity_id]
                
                parts = [f"- {friendly_name} (ID: {entity_id})"]
                if meta.get("room"):
                    parts.append(f"[Комната: {meta['room']}]")
                if meta.get("aliases"):
                    parts.append(f"[Синонимы: {', '.join(meta['aliases'])}]")
                    
                # Добавляем актуальное состояние/значение
                if domain == "sensor":
                    current_val = state.get("state")
                    unit = state.get("attributes", {}).get("unit_of_measurement", "")
                    if current_val is not None:
                        val_str = f"{current_val} {unit}".strip()
                        parts.append(f"[Значение: {val_str}]")
                elif domain in (
                    "vacuum", "fan", "climate", "binary_sensor", "lock", "humidifier",
                    "water_heater", "valve", "input_boolean", "input_number",
                    "input_datetime", "number", "person", "automation", "script",
                ):
                    current_val = state.get("state")
                    if current_val and current_val not in ("unavailable", "unknown"):
                        parts.append(f"[Статус: {current_val}]")
                elif domain in ("select", "input_select"):
                    options_list = state.get("attributes", {}).get("options") or []
                    if options_list:
                        parts.append(f"[Опции: {', '.join(str(o) for o in options_list[:20])}]")
                    current_val = state.get("state")
                    if current_val and current_val not in ("unavailable", "unknown"):
                        parts.append(f"[Текущая: {current_val}]")
                elif domain == "media_player":
                    current_val = state.get("state")
                    vol = state.get("attributes", {}).get("volume_level")
                    if current_val in ("playing", "paused", "buffering"):
                        parts.append(f"[Статус: {current_val}]")
                        if vol is not None:
                            try:
                                parts.append(f"[Громкость: {int(round(float(vol) * 100))}%]")
                            except (TypeError, ValueError):
                                pass
                    elif vol is not None and current_val not in ("unavailable", "unknown"):
                        try:
                            parts.append(f"[Громкость: {int(round(float(vol) * 100))}%]")
                        except (TypeError, ValueError):
                            pass
                    
                entities_text.append(" ".join(parts))
                
        return "\n".join(entities_text)

    async def get_entities_prompt(self) -> str:
        """Возвращает контекст доступных устройств и действий для системного промпта."""
        devices_text = await self.get_filtered_entities()
        data_actions_text = await self.get_data_actions_prompt()
        prompt = f"Available Home Assistant devices:\n{devices_text}"
        if data_actions_text:
            prompt += f"\n\n{data_actions_text}"
        return prompt

    async def get_areas(self) -> List[Dict[str, Any]]:
        """Получить список всех зарегистрированных комнат (Areas) из Home Assistant."""
        payload = {"type": "config/area_registry/list"}
        res = await self._ws_send_and_receive(payload)
        if res.get("success"):
            return res.get("result", [])
        return []

    async def get_devices(self) -> List[Dict[str, Any]]:
        """Получить список всех зарегистрированных устройств из Home Assistant."""
        payload = {"type": "config/device_registry/list"}
        res = await self._ws_send_and_receive(payload)
        if res.get("success"):
            return res.get("result", [])
        return []

    async def get_device_area_name(self, mac: str) -> Optional[str]:
        """Определяет человекочитаемое имя комнаты в HA по MAC-адресу колонки."""
        if not mac:
            return None
        clean_mac = mac.lower().replace(":", "").replace("-", "")
        target_identifier = f"porfiriy_{clean_mac}"
        
        try:
            devices = await self.get_devices()
            target_device = None
            for d in devices:
                identifiers = d.get("identifiers", [])
                for ident in identifiers:
                    # Идентификатор в HA хранится как кортеж/список, например ["porfiriy_voice_assistant", "porfiriy_aabbcc"]
                    if isinstance(ident, (list, tuple)):
                        if any(target_identifier in str(item).lower() for item in ident):
                            target_device = d
                            break
                    elif target_identifier in str(ident).lower():
                        target_device = d
                        break
                if target_device:
                    break
                    
            if not target_device or not target_device.get("area_id"):
                return None
                
            area_id = target_device.get("area_id")
            areas = await self.get_areas()
            for a in areas:
                if a.get("area_id") == area_id:
                    return a.get("name")
            return None
        except Exception as e:
            logger.error(f"Error resolving area name for MAC {mac}: {e}")
            return None

    async def get_media_player_areas(self) -> Dict[str, str]:
        """Возвращает соответствие entity_id медиаплеера -> имя комнаты (Area name)."""
        try:
            areas = await self.get_areas()
            area_id_to_name = {a.get("area_id"): a.get("name") for a in areas if a.get("area_id")}
            
            # 1. Получаем список сущностей
            payload_ent = {"type": "config/entity_registry/list"}
            res_ent = await self._ws_send_and_receive(payload_ent)
            entities = res_ent.get("result", []) if res_ent.get("success") else []
            
            # 2. Получаем список устройств (для наследования комнат от устройства)
            payload_dev = {"type": "config/device_registry/list"}
            res_dev = await self._ws_send_and_receive(payload_dev)
            devices = res_dev.get("result", []) if res_dev.get("success") else []
            dev_area_map = {d.get("id"): d.get("area_id") for d in devices if d.get("id")}
            
            player_areas = {}
            for e in entities:
                eid = e.get("entity_id", "")
                if eid.startswith("media_player."):
                    area_id = e.get("area_id") or dev_area_map.get(e.get("device_id"))
                    if area_id and area_id in area_id_to_name:
                        player_areas[eid] = area_id_to_name[area_id]
            return player_areas
        except Exception as e:
            logger.error(f"Error resolving media player areas: {e}")
            return {}

    async def extract_smart_home_keywords(self) -> List[str]:
        """
        Извлекает ключевые слова и синонимы всех устройств и комнат умного дома
        из Home Assistant для настройки маршрутизации Quasar Bridge на Яндекс Станции.
        """
        base_keywords = {
            "свет", "ламп", "люстр", "розетк", "подсветк", "штор", "жалюзи", 
            "кондиционер", "пылесос", "чайник", "ночник", "бра", "торшер", 
            "вытяжк", "теплый пол", "обогревател", "вентилятор", "выключател", 
            "реле", "телевизор", "тв", "приставк", "увлажнител", "очистител", 
            "колонки", "датчик", "температур", "влажност",
            "выключи всё", "погаси всё", "выключи весь свет", "включи всё",
            "спокойной ночи", "доброе утро"
        }
        
        extracted = set(base_keywords)
        
        # 1. Извлекаем названия комнат (Areas)
        try:
            areas = await self.get_areas()
            for a in areas:
                name = a.get("name", "").strip()
                if name:
                    self._add_phrase_keywords(extracted, name)
        except Exception as e:
            logger.warning(f"Could not extract areas for keywords: {e}")

        # 2. Извлекаем устройства и синонимы (Entities & Aliases)
        try:
            states = await self.get_states()
            exposed_meta = await self.get_exposed_entities_metadata()
            
            allowed_domains = {
                "light", "switch", "climate", "cover", "vacuum", "fan", 
                "media_player", "sensor", "scene", "script"
            }
            
            for s in states:
                eid = s.get("entity_id", "")
                domain = eid.split(".")[0] if "." in eid else ""
                if domain not in allowed_domains:
                    continue
                
                # Friendly name
                fname = s.get("attributes", {}).get("friendly_name", "")
                if fname:
                    self._add_phrase_keywords(extracted, fname)
                    
                # Aliases from metadata
                meta = exposed_meta.get(eid, {})
                for alias in meta.get("aliases", []):
                    if alias:
                        self._add_phrase_keywords(extracted, alias)
        except Exception as e:
            logger.warning(f"Could not extract entities for keywords: {e}")

        # Фильтруем пустые и отсортируем
        cleaned = sorted([k for k in extracted if len(k) >= 2])
        return cleaned

    def _add_phrase_keywords(self, target_set: set, phrase: str):
        """Парсит фразу на ключевые слова и корни для добавления в словарь."""
        # Убираем спецсимволы
        cleaned = re.sub(r"[^\w\s-]", " ", phrase, flags=re.UNICODE).lower().strip()
        words = [w.strip() for w in cleaned.split() if w.strip()]
        
        # Слова-исключения, которые нельзя делать триггерами умного дома
        stop_words = {
            "для", "под", "над", "при", "про", "без", "через", "около", "возле", 
            "вкл", "выкл", "статус", "режим", "уровень", "значение", "номер", 
            "кнопка", "клавиша", "левая", "правая", "верхняя", "нижняя", "дом",
            "порфирий", "алиса", "яндекс", "музыка", "песня", "трек", "радио"
        }
        
        for w in words:
            if len(w) < 3 or w in stop_words or w.isdigit():
                continue
                
            # Добавляем исходное слово
            target_set.add(w)
            
            # Добавляем стемминг (корень) для покрытия окончаний в русском языке
            for ending in ("ами", "ями", "ей", "ов", "ев", "ом", "ем", "ой", "ам", "ям", "ах", "ях", "ую", "юю", "ые", "ие", "ый", "ий", "ая", "яя", "ое", "ее", "е", "и", "ы", "у", "ю", "а", "я", "о"):
                if w.endswith(ending) and (len(w) - len(ending)) >= 3:
                    stem = w[:-len(ending)]
                    if stem not in stop_words:
                        target_set.add(stem)
                    break

    async def start_state_listener(
        self,
        on_state_changed: Callable[[str, str, str], Any],
        on_connected: Optional[Callable[[], Any]] = None,
    ):
        """
        Подключается к WebSocket Home Assistant и слушает события state_changed.
        Вызывает on_state_changed(entity_id, new_state, old_state) при любых изменениях.
        Автоматически переподключается при обрывах соединения.
        """
        while True:
            try:
                async with websockets.connect(self.ws_url, max_size=16*1024*1024) as ws:
                    auth_resp = await self._ws_authenticate(ws)
                    if auth_resp.get("type") != "auth_ok":
                        logger.warning(f"[HA WS] Auth failed: {auth_resp}")
                        await asyncio.sleep(10)
                        continue

                    await ws.send(json.dumps({
                        "id": 1,
                        "type": "subscribe_events",
                        "event_type": "state_changed"
                    }))
                    sub_resp = json.loads(await ws.recv())
                    if not sub_resp.get("success"):
                        logger.warning(f"[HA WS] Subscription failed: {sub_resp}")
                        await asyncio.sleep(10)
                        continue

                    logger.info("[HA WS] Subscribed to Home Assistant state_changed events")
                    if on_connected is not None:
                        try:
                            c_res = on_connected()
                            if asyncio.iscoroutine(c_res):
                                asyncio.create_task(c_res)
                        except Exception as e_oc:
                            logger.debug(f"[HA WS] on_connected callback error: {e_oc}")

                    while True:
                        msg_str = await ws.recv()
                        msg = json.loads(msg_str)
                        if msg.get("type") == "event":
                            evt_data = msg.get("event", {}).get("data", {})
                            eid = evt_data.get("entity_id", "")
                            if eid:
                                try:
                                    from intercom_watcher import intercom_watcher_singleton
                                    if (
                                        intercom_watcher_singleton.state == "watching"
                                        and eid == intercom_watcher_singleton.ring_sensor_entity
                                    ):
                                        asyncio.create_task(
                                            intercom_watcher_singleton.on_ha_event(
                                                eid, evt_data.get("new_state") or {}
                                            )
                                        )
                                except Exception:
                                    pass
                                new_st = (evt_data.get("new_state") or {}).get("state", "")
                                old_st = (evt_data.get("old_state") or {}).get("state", "")
                                if new_st and new_st != old_st:
                                    try:
                                        res = on_state_changed(eid, new_st, old_st)
                                        if asyncio.iscoroutine(res):
                                            asyncio.create_task(res)
                                    except Exception as e:
                                        logger.error(f"[HA WS] Error in state callback: {e}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"[HA WS] Listener disconnected ({e}), reconnecting in 5s...")
                await asyncio.sleep(5)

    async def get_camera_snapshot(self, entity_id: str, timeout_s: float = 10.0) -> Optional[bytes]:
        """Скачивает свежий JPEG-кадр с камеры Home Assistant через /camera_proxy/{entity_id}."""
        eid = (entity_id or "").strip()
        if not eid:
            return None
        session = self._get_session()
        last_info = ""
        for attempt in range(3):
            url = f"{self.base_url}/camera_proxy/{eid}?time={int(time.time() * 1000)}"
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    if resp.status == 200:
                        data = await resp.read()
                        if data and len(data) > 500:
                            return data
                        preview = (data or b"")[:120].decode("utf-8", errors="replace")
                        last_info = f"HTTP 200 size={len(data) if data else 0} ctype={ctype} body={preview!r}"
                    else:
                        txt = await resp.text()
                        last_info = f"HTTP {resp.status} ctype={ctype} {txt[:200]}"
            except Exception as e:
                last_info = f"exc={e}"
            if attempt < 2:
                await asyncio.sleep(0.8)
        logger.warning(f"[HA-CAM] Snapshot failed for {eid} after 3 attempts: {last_info}")
        return None

    async def get_camera_frames(self, entity_id: str, count: int = 1, interval_s: float = 1.0) -> List[bytes]:
        """Снимает 1..5 последовательных кадров с камеры (по умолчанию 1 FPS)."""
        n = min(5, max(1, int(count or 1)))
        frames: List[bytes] = []
        for idx in range(n):
            snap = await self.get_camera_snapshot(entity_id)
            if snap:
                frames.append(snap)
            if idx + 1 < n:
                await asyncio.sleep(max(0.2, float(interval_s)))
        return frames

    async def get_camera_stream_url(self, entity_id: str, timeout_s: float = 8.0) -> Optional[str]:
        """Возвращает полный URL живого HLS-потока камеры через HA WebSocket `camera/stream`."""
        eid = (entity_id or "").strip()
        if not eid:
            return None
        resp = await self._ws_send_and_receive({"type": "camera/stream", "entity_id": eid}, timeout=timeout_s)
        if not resp.get("success"):
            logger.warning(f"[HA-CAM] camera/stream failed for {eid}: {resp.get('error')}")
            return None
        rel_url = str((resp.get("result") or {}).get("url") or "").strip()
        if not rel_url:
            return None
        if rel_url.startswith(("http://", "https://")):
            return rel_url
        root = self.base_url[:-4] if self.base_url.endswith("/api") else self.base_url.rstrip("/")
        return f"{root}{rel_url}"

    async def get_direct_camera_stream_url(self, entity_id: str, timeout_s: float = 5.0) -> Optional[str]:
        """Пытается получить прямой низколатентный поток камеры (например rtkey live.mp4) мимо HLS."""
        eid = (entity_id or "").strip()
        if not eid:
            return None
        try:
            st = await self.get_entity_state(eid)
            attrs = (st or {}).get("attributes") or {}
            attr_url = str(attrs.get("stream_url") or "").strip()
            if attr_url.startswith(("http://", "https://", "rtsp://")):
                return attr_url
        except Exception:
            pass
        if not self.supervisor_token:
            return None
        try:
            import base64
            import re as _re
            session = self._get_session()
            headers = {
                "Authorization": f"Bearer {self.supervisor_token}",
                "Accept": "text/plain",
                "Range": "entries=-150:",
            }
            async with session.get(
                "http://supervisor/core/logs",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status != 200:
                    return None
                txt = await resp.text(errors="ignore")
            matches = list(
                _re.finditer(
                    r'(https://[^\s"\']+?/stream/[^\s"\']+?/live\.mp4\?[^\s"\']*token=([A-Za-z0-9_\-\.]+))',
                    txt,
                )
            )
            if not matches:
                return None
            last_m = matches[-1]
            url = last_m.group(1)
            tok = last_m.group(2)
            parts = tok.split(".")
            if len(parts) >= 2:
                b64 = parts[1] + "=" * (-len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8", errors="ignore"))
                exp = payload.get("exp")
                if exp is not None and float(exp) < time.time() + 15:
                    return None
            return url
        except Exception as e:
            logger.debug(f"[HA-CAM] get_direct_camera_stream_url({eid}) skipped: {e}")
            return None


