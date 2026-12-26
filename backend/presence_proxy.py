from __future__ import annotations

import asyncio
import datetime
import json
import logging
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("presence_proxy")


def normalize_source_state(raw_state: Any) -> Optional[str]:
    """
    Нормализует состояние исходного трекера HA строго в 'home' / 'not_home'.
    Для 'unavailable' / 'unknown' / пустого значения возвращает None (защита от ребута роутера).
    Любая внешняя GPS-зона (например, 'work', 'away') считается 'not_home'.
    """
    if raw_state is None:
        return None
    s = str(raw_state).strip().lower()
    if not s or s in ("unavailable", "unknown", "none"):
        return None
    if s in ("home", "on", "true", "1"):
        return "home"
    return "not_home"


class PresenceProxyManager:
    """
    Прокси-трекер присутствия пользователей:
    для каждого активного пользователя публикует в HA постоянный MQTT device_tracker
    `device_tracker.porfiriy_presence_<user_id>` (home / not_home),
    агрегируя 1 или несколько выбранных исходных трекеров по правилу:
    'home', если хотя бы один исходный трекер сейчас 'home'.
    """

    def __init__(self) -> None:
        self.db: Any = None
        self.ha_api: Any = None
        self.mqtt_manager: Any = None
        self._source_to_users: Dict[str, Set[str]] = {}
        self._source_states: Dict[str, str] = {}
        self._user_states: Dict[str, str] = {}
        self._discovered_slugs: Set[str] = set()
        self._on_change_callbacks: List[Any] = []
        self._lock = asyncio.Lock()

    def add_on_change_callback(self, cb: Any) -> None:
        if cb not in self._on_change_callbacks:
            self._on_change_callbacks.append(cb)

    def configure(self, db: Any, ha_api: Any, mqtt_manager: Any) -> None:
        self.db = db
        self.ha_api = ha_api
        self.mqtt_manager = mqtt_manager
        if mqtt_manager and hasattr(mqtt_manager, "add_on_connect_callback"):
            mqtt_manager.add_on_connect_callback(self._on_mqtt_connect)

    async def _on_mqtt_connect(self) -> None:
        await self.sync_all(force_publish=True)

    @staticmethod
    def _now_iso() -> str:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()

    def _user_slug(self, user_id: str) -> str:
        if self.db and hasattr(self.db, "sanitize_presence_slug"):
            return self.db.sanitize_presence_slug(user_id)
        return (user_id or "user").strip().lower() or "user"

    def publish_user_discovery(self, user: Dict[str, Any]) -> bool:
        if not self.mqtt_manager or not getattr(self.mqtt_manager, "is_connected", False):
            return False
        uid = str(user.get("id") or "").strip()
        if not uid:
            return False
        slug = self._user_slug(uid)
        uname = str(user.get("name") or uid).strip()
        topic = f"homeassistant/device_tracker/porfiriy_presence_{slug}/config"
        payload = {
            "name": f"Присутствие — {uname}",
            "unique_id": f"porfiriy_presence_{slug}",
            "default_entity_id": f"device_tracker.porfiriy_presence_{slug}",
            "state_topic": f"porfiriy/presence/{slug}/state",
            "json_attributes_topic": f"porfiriy/presence/{slug}/attributes",
            "payload_home": "home",
            "payload_not_home": "not_home",
            "source_type": "router",
            "icon": "mdi:account-check-outline",
            "device": {
                "identifiers": ["porfiriy_presence_hub"],
                "name": "Порфирий — Присутствие",
                "manufacturer": "Porfiriy AI",
                "model": "Virtual Presence Proxy",
            },
        }
        ok = self.mqtt_manager.publish_raw(topic, json.dumps(payload, ensure_ascii=False), retain=True)
        if ok:
            self._discovered_slugs.add(slug)
        return ok

    def remove_user_discovery(self, user_id: str) -> None:
        slug = self._user_slug(user_id)
        self._discovered_slugs.discard(slug)
        self._user_states.pop((user_id or "").strip().lower(), None)
        if self.mqtt_manager and getattr(self.mqtt_manager, "is_connected", False):
            self.mqtt_manager.publish_raw(f"homeassistant/device_tracker/porfiriy_presence_{slug}/config", "", retain=True)
            self.mqtt_manager.publish_raw(f"porfiriy/presence/{slug}/state", "", retain=True)
            self.mqtt_manager.publish_raw(f"porfiriy/presence/{slug}/attributes", "", retain=True)

    def _compute_user_state(self, user: Dict[str, Any]) -> str:
        uid = str(user.get("id") or "").strip()
        sources = [str(s).strip() for s in (user.get("ha_trackers") or []) if str(s).strip()]
        if not sources:
            return self._user_states.get(uid, "not_home")
        has_home = False
        has_not_home = False
        for src in sources:
            st = self._source_states.get(src)
            if st == "home":
                has_home = True
                break
            if st == "not_home":
                has_not_home = True
        if has_home:
            return "home"
        if has_not_home:
            return "not_home"
        # Если все источники временно unavailable/unknown — сохраняем последнее валидное состояние
        return self._user_states.get(uid, "not_home")

    def compute_and_publish_user(self, user: Dict[str, Any], force_publish: bool = False) -> str:
        uid = str(user.get("id") or "").strip()
        slug = self._user_slug(uid)
        prev_st = self._user_states.get(uid)
        new_st = self._compute_user_state(user)
        changed = (prev_st != new_st)
        self._user_states[uid] = new_st

        if (changed or force_publish) and self.mqtt_manager and getattr(self.mqtt_manager, "is_connected", False):
            if slug not in self._discovered_slugs or force_publish:
                self.publish_user_discovery(user)
            sources = [str(s).strip() for s in (user.get("ha_trackers") or []) if str(s).strip()]
            attrs = {
                "user_id": uid,
                "user_name": str(user.get("name") or uid),
                "virtual_entity_id": f"device_tracker.porfiriy_presence_{slug}",
                "sources": sources,
                "source_states": {s: self._source_states.get(s, "unknown") for s in sources},
                "updated_at": self._now_iso(),
            }
            self.mqtt_manager.publish_raw(f"porfiriy/presence/{slug}/state", new_st, retain=True)
            self.mqtt_manager.publish_raw(
                f"porfiriy/presence/{slug}/attributes",
                json.dumps(attrs, ensure_ascii=False),
                retain=True,
            )
            if changed and prev_st is not None:
                logger.info(
                    f"[PRESENCE] {user.get('name', uid)} ({attrs['virtual_entity_id']}): {prev_st} -> {new_st}"
                )
        return new_st

    def _rebuild_source_map(self, users: List[Dict[str, Any]]) -> None:
        mapping: Dict[str, Set[str]] = {}
        for u in users:
            uid = str(u.get("id") or "").strip()
            for src in (u.get("ha_trackers") or []):
                s = str(src or "").strip()
                if s and not s.startswith("device_tracker.porfiriy_presence_"):
                    mapping.setdefault(s, set()).add(uid)
        self._source_to_users = mapping

    async def sync_all(self, force_publish: bool = False) -> None:
        if not self.db:
            return
        async with self._lock:
            users = self.db.list_users(active_only=True)
            self._rebuild_source_map(users)

            if self.ha_api and self._source_to_users:
                try:
                    states = await self.ha_api.get_states()
                    state_map = {st.get("entity_id"): st.get("state") for st in states if isinstance(st, dict)}
                    for src in self._source_to_users:
                        norm = normalize_source_state(state_map.get(src))
                        if norm is not None:
                            self._source_states[src] = norm
                except Exception as e:
                    logger.warning(f"[PRESENCE] Failed to fetch initial HA tracker states: {e}")

            for u in users:
                if force_publish:
                    self.publish_user_discovery(u)
                self.compute_and_publish_user(u, force_publish=force_publish)

    async def on_ha_state_changed(self, entity_id: str, new_state: str, old_state: str = "") -> None:
        if not self.db or not entity_id:
            return
        affected_uids = self._source_to_users.get(entity_id)
        if not affected_uids:
            return
        norm = normalize_source_state(new_state)
        if norm is None:
            # Источник стал unavailable/unknown (например, ребут роутера) — сохраняем последнее валидное состояние
            logger.debug(f"[PRESENCE] Ignoring transient state '{new_state}' for {entity_id}")
            return

        transitions: List[tuple] = []
        async with self._lock:
            self._source_states[entity_id] = norm
            users = self.db.list_users(active_only=True)
            users_by_id = {u["id"]: u for u in users}
            for uid in list(affected_uids):
                u = users_by_id.get(uid)
                if u:
                    prev_st = self._user_states.get(uid)
                    new_st = self.compute_and_publish_user(u, force_publish=False)
                    if prev_st is not None and prev_st != new_st:
                        transitions.append((u, new_st, prev_st))

        for u, new_st, prev_st in transitions:
            for cb in list(self._on_change_callbacks):
                try:
                    res = cb(u, new_st, prev_st)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as e:
                    logger.warning(f"[PRESENCE] Change callback error: {e}")

    def get_user_presence(self, user: Dict[str, Any]) -> Dict[str, Any]:
        uid = str(user.get("id") or "").strip()
        slug = self._user_slug(uid)
        sources = [str(s).strip() for s in (user.get("ha_trackers") or []) if str(s).strip()]
        return {
            "state": self._user_states.get(uid, "not_home") if sources else "unconfigured",
            "virtual_entity_id": f"device_tracker.porfiriy_presence_{slug}",
            "source_states": {s: self._source_states.get(s, "unknown") for s in sources},
        }

    def is_anyone_home(self) -> bool:
        """Возвращает True, если хотя бы один пользователь с настроенными трекерами дома (или если трекеры ни у кого не настроены)."""
        if not self.db:
            return True
        try:
            users = self.db.list_users(active_only=True)
        except Exception:
            return True
        configured = [
            u for u in (users or [])
            if any(str(s).strip() for s in (u.get("ha_trackers") or []))
        ]
        if not configured:
            return True
        return any(self._user_states.get(str(u.get("id") or "").strip()) == "home" for u in configured)

    def is_anyone_away(self) -> bool:
        """Возвращает True, если хотя бы один активный пользователь с настроенными трекерами сейчас 'not_home'."""
        if not self.db:
            return False
        try:
            users = self.db.list_users(active_only=True)
        except Exception:
            return False
        configured = [
            u for u in (users or [])
            if any(str(s).strip() for s in (u.get("ha_trackers") or []))
        ]
        if not configured:
            return False
        return any(self._user_states.get(str(u.get("id") or "").strip()) == "not_home" for u in configured)


presence_proxy_singleton = PresenceProxyManager()
