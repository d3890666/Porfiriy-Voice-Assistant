from __future__ import annotations

import logging
from typing import Any, Dict, List

try:
    from ..cluster_manager import cluster_manager_singleton
    from ..plugin_registry import PorfiriyPlugin
except ImportError:
    from cluster_manager import cluster_manager_singleton
    from plugin_registry import PorfiriyPlugin

logger = logging.getLogger("plugins.multi_home")


class MultiHomePlugin(PorfiriyPlugin):
    """Плагин управления двумя домами (Москва / Дача): присутствие, статус кластера и поручения."""

    provider_id = "builtin.multi_home"

    def get_tool_specs(self, db: Any, provider: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {
                "name": "set_active_home",
                "description": (
                    "Switch the active home context for a resident or the whole family when they say they moved/arrived "
                    "(e.g. 'я уехал на дачу', 'мы приехали на дачу', 'мы вернулись в Москву', 'Света на даче')."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "home": {
                            "type": "STRING",
                            "description": "Target home: 'moscow' (Москва/квартира) or 'dacha' (Дача).",
                        },
                        "resident": {
                            "type": "STRING",
                            "description": "Optional resident user_id/name (e.g. 'denis', 'sveta'). Leave empty to update the current speaker (or family if unclear).",
                        },
                    },
                    "required": ["home"],
                },
            },
            {
                "name": "get_homes_status",
                "description": "Check current house, WireGuard link to the second house, active Primary node, and where each resident is currently located.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {},
                },
            },
            {
                "name": "delegate_to_home",
                "description": (
                    "Delegate a smart-home command, sensor check, or camera inspection to the OTHER house over WireGuard "
                    "(e.g. from Moscow: 'включи конвектор на даче', 'покажи камеру у ворот на даче'; from Dacha: 'выключи свет в Москве')."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "home": {
                            "type": "STRING",
                            "description": "Target house: 'dacha' or 'moscow'.",
                        },
                        "request": {
                            "type": "STRING",
                            "description": "Exact natural-language command or question for the target house.",
                        },
                    },
                    "required": ["home", "request"],
                },
            },
        ]

    def get_prompt_snippet(self, db: Any, provider: Dict[str, Any], options: Dict[str, Any]) -> str:
        snap = cluster_manager_singleton.get_status_snapshot()
        peer_state = "online" if snap["peer_online"] else ("configured (offline)" if snap["peer_configured"] else "not configured yet")
        return (
            "### PLUGIN: MULTI-HOME CLUSTER (builtin.multi_home)\n"
            f"- THIS server belongs to house: '{snap['site_title']}' (site_id='{snap['site_id']}').\n"
            f"- OTHER house: '{snap['peer_site_title']}' (site_id='{snap['peer_site_id']}', WireGuard link: {peer_state}).\n"
            f"- Physical speakers in '{snap['site_title']}' ALWAYS control '{snap['site_title']}' by default. "
            f"Call `delegate_to_home` ONLY when the user explicitly asks about '{snap['peer_site_title']}' (or when in Telegram their active_home is '{snap['peer_site_id']}').\n"
            "- When the user says they moved/arrived at a house ('я уехал на дачу', 'мы вернулись в Москву'), call `set_active_home`."
        )

    async def execute_tool(self, tool_name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        db = ctx["db"]
        speaker = (ctx.get("speaker_user_id") or "").strip().lower()
        speaker_name = (ctx.get("speaker_name") or "").strip()

        if tool_name == "get_homes_status":
            return {"status": "ok", **cluster_manager_singleton.get_status_snapshot()}

        if tool_name == "set_active_home":
            target = cluster_manager_singleton.resolve_home_alias(str(args.get("home") or ""))
            res_raw = str(args.get("resident") or "").strip().lower()
            target_uids: List[str] = []
            if res_raw in ("all", "family", "все", "семья", "мы"):
                target_uids = [u["id"] for u in db.list_users(active_only=True)]
            elif res_raw:
                for u in db.list_users(active_only=True):
                    if res_raw == u["id"].lower() or res_raw in u["name"].lower():
                        target_uids.append(u["id"])
                        break
            if not target_uids:
                if speaker and speaker != "family":
                    target_uids = [speaker]
                else:
                    target_uids = [u["id"] for u in db.list_users(active_only=True)]

            homes = cluster_manager_singleton.set_user_active_home(target_uids, target, source="voice_or_chat")
            title = cluster_manager_singleton.site_title if target == cluster_manager_singleton.site_id else cluster_manager_singleton.peer_site_title
            return {
                "status": "ok",
                "active_home": target,
                "active_home_title": title,
                "updated_residents": target_uids,
                "user_homes": homes,
            }

        if tool_name == "delegate_to_home":
            turn_state = ctx.get("turn_state") or {}
            if turn_state.get("allow_cluster_delegate") is False:
                return {"status": "error", "error": "Рекурсивное делегирование между домами запрещено."}
            target_home = str(args.get("home") or "").strip()
            req_text = str(args.get("request") or "").strip()
            if not req_text:
                return {"status": "error", "error": "Пустой запрос для соседнего дома."}
            res = await cluster_manager_singleton.delegate_command(
                target_home,
                req_text,
                speaker_user_id=speaker or None,
                speaker_name=speaker_name,
            )
            await self._deliver_tool_images(res, ctx)
            return res

        return {"status": "error", "error": f"Unknown tool: {tool_name}"}
