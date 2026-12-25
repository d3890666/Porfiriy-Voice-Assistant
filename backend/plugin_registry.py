from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from .db import PorfiriyDB, db_singleton
    from .big_models import big_model_pool_singleton
    from .mcp_client import mcp_http_client_singleton
except ImportError:
    from db import PorfiriyDB, db_singleton
    from big_models import big_model_pool_singleton
    from mcp_client import mcp_http_client_singleton

logger = logging.getLogger("plugins")

CONTEXT_GATE_TOOLS = {"tg_read_messages", "tg_search_messages", "mail_search", "mail_read_message", "max_read_messages", "max_search_messages"}


class PorfiriyPlugin:
    """Базовый класс встроенного плагина Порфирия."""

    provider_id: str = ""

    def get_tool_specs(self, db: PorfiriyDB, provider: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Возвращает список спецификаций инструментов: [{'name', 'description', 'parameters'}]."""
        return []

    def get_prompt_snippet(self, db: PorfiriyDB, provider: Dict[str, Any], options: Dict[str, Any]) -> str:
        """Возвращает фрагмент системного промпта для активного плагина."""
        return ""

    async def _deliver_tool_images(self, res: Any, ctx_dict: Dict[str, Any]) -> Tuple[int, bool]:
        if not isinstance(res, dict) or "_images" not in res:
            return 0, False
        raw_images = res.pop("_images", None)
        if not isinstance(raw_images, list) or not raw_images:
            return 0, False

        raw_bytes_list: List[bytes] = []
        for item in raw_images:
            if isinstance(item, dict) and isinstance(item.get("bytes"), (bytes, bytearray)):
                raw_bytes_list.append(bytes(item["bytes"]))
            elif isinstance(item, (bytes, bytearray)):
                raw_bytes_list.append(bytes(item))

        if not raw_bytes_list:
            return 0, False

        on_media = ctx_dict.get("on_media")
        if on_media is not None:
            try:
                try:
                    from .media_utils import resize_image_jpeg
                except ImportError:
                    from media_utils import resize_image_jpeg
                frames: List[bytes] = []
                for raw in raw_bytes_list:
                    try:
                        frames.append(await resize_image_jpeg(raw, max_dim=1024, quality=5))
                    except Exception:
                        frames.append(raw)
                delivered = bool(await on_media(frames, []))
                if delivered:
                    res["images_delivered"] = len(frames)
                    res["image_note"] = "Изображения переданы напрямую в этом ответе инструмента — проанализируй их."
                    return len(frames), True
            except Exception as e_img:
                logger.warning(f"Failed to deliver tool images via on_media: {e_img}")

        res["images_omitted"] = len(raw_bytes_list)
        return len(raw_bytes_list), False

    async def execute_tool(self, tool_name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        """Выполняет вызов инструмента плагина."""
        raise NotImplementedError(f"{self.provider_id} does not implement {tool_name}")


def _safe_args_preview(args: Dict[str, Any]) -> str:
    if not args:
        return ""
    sanitized = {}
    for k, v in args.items():
        low = str(k).lower()
        if any(m in low for m in ("pass", "token", "secret", "hash", "key")):
            sanitized[k] = "***"
        else:
            sanitized[k] = v
    try:
        return json.dumps(sanitized, ensure_ascii=False)[:240]
    except Exception:
        return str(sanitized)[:240]


def _resolve_mcp_routing(cfg: Dict[str, Any]) -> str:
    mode = str((cfg or {}).get("routing_mode") or "").strip().lower()
    if mode in ("live", "agy_with_fallback", "agy_only"):
        return mode
    if bool((cfg or {}).get("agent_only")):
        return "agy_only"
    return "live"


class PluginRegistry:
    """Единый реестр встроенных плагинов, внешних MCP-серверов и LLM-делегатов."""

    def __init__(self, db: PorfiriyDB):
        self.db = db
        self._builtins: Dict[str, PorfiriyPlugin] = {}
        self._tool_owner_map: Dict[str, str] = {}

    def register_builtin(self, plugin: PorfiriyPlugin) -> None:
        pid = (plugin.provider_id or "").strip()
        if not pid:
            raise ValueError("Plugin provider_id cannot be empty")
        self._builtins[pid] = plugin
        logger.info(f"Registered builtin plugin: {pid}")

    def get_builtin(self, provider_id: str) -> Optional[PorfiriyPlugin]:
        return self._builtins.get((provider_id or "").strip())

    def _should_hide_mcp_from_live(self, prov: Dict[str, Any], providers: List[Dict[str, Any]]) -> bool:
        """Determines whether an `mcp_http` provider should be hidden from Gemini Live."""
        if prov.get("kind") != "mcp_http":
            return False
        mode = _resolve_mcp_routing(prov.get("config") or {})
        if mode == "agy_only":
            return True
        if mode != "agy_with_fallback":
            return False
        # Hide from Gemini Live ONLY while at least one enabled linked agy_agent is available & has quota
        pid = str(prov.get("id") or "").strip()
        try:
            from .agy_agent_client import agy_availability_cache
        except ImportError:
            from agy_agent_client import agy_availability_cache
        for other in providers:
            if other.get("kind") != "agy_agent" or not other.get("enabled"):
                continue
            raw_ids = (other.get("config") or {}).get("mcp_ids") or []
            if isinstance(raw_ids, str):
                raw_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
            if pid in {str(x).strip() for x in raw_ids}:
                if agy_availability_cache.is_available(str(other.get("id") or "")):
                    return True
        return False

    def get_active_tool_specs(self) -> List[Dict[str, Any]]:
        specs: List[Dict[str, Any]] = []
        new_map: Dict[str, str] = {}
        providers = self.db.list_providers(mask_secrets=False, enabled_only=True)

        for prov in providers:
            pid = prov["id"]
            kind = prov["kind"]
            cfg = prov.get("config") or {}
            raw_disabled = cfg.get("disabled_tools") or []
            if isinstance(raw_disabled, str):
                raw_disabled = [x.strip() for x in raw_disabled.split(",") if x.strip()]
            disabled_set = set(str(x).strip() for x in raw_disabled if str(x).strip())

            if kind == "builtin":
                plugin = self._builtins.get(pid)
                if not plugin:
                    continue
                try:
                    p_specs = plugin.get_tool_specs(self.db, prov) or []
                except Exception as e:
                    logger.warning(f"Plugin {pid} get_tool_specs error: {e}")
                    continue
                for spec in p_specs:
                    name = (spec.get("name") or "").strip()
                    if not name or name in new_map or name in disabled_set:
                        continue
                    new_map[name] = pid
                    specs.append(spec)
            elif kind == "agy_agent":
                agy_specs = [
                    {
                        "name": "agent_run_task",
                        "description": (
                            "Делегировать сложную многошаговую задачу автономному агенту Antigravity CLI (agy) на Windows-ПК "
                            "(глубокий ресёрч с MCP, анализ данных, подготовка плана или доработка кода/файлов). "
                            "Выполняется асинхронно: сразу возвращает job_id, а готовый отчёт приходит в Telegram. "
                            "Для mode='code' (изменение файлов/кода/команды) автоматически запрашивается подтверждение кнопкой в Telegram."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "prompt": {
                                    "type": "string",
                                    "description": "Подробная постановка задачи для агента agy.",
                                },
                                "mode": {
                                    "type": "string",
                                    "enum": ["research", "plan", "code"],
                                    "description": "research — чтение/поиск/MCP; plan — только план без правок; code — правки файлов/команды (требует апрув в Telegram).",
                                },
                                "complexity": {
                                    "type": "string",
                                    "enum": ["fast", "balanced", "deep"],
                                    "description": "Сложность задачи: fast — точечная проверка 1 отеля/цены/быстрый ответ; balanced — обычный поиск и сравнение; deep — сложный подбор с перебором дат/рейсов, код или глубокий анализ.",
                                },
                                "model_override": {
                                    "type": "string",
                                    "description": "Опционально: точный ID модели agy вместо выбранного по complexity.",
                                },
                                "require_approval": {
                                    "type": "boolean",
                                    "description": "Опционально: запросить кнопку подтверждения в Telegram перед запуском.",
                                },
                                "timeout_s": {
                                    "type": "integer",
                                    "description": "Опциональный таймаут выполнения в секундах (по умолчанию из настроек агента).",
                                },
                                "conversation_id": {
                                    "type": "string",
                                    "description": "Опциональный conversation_id для продолжения существующей ветки агента.",
                                },
                            },
                            "required": ["prompt"],
                        },
                    },
                    {
                        "name": "agent_task_status",
                        "description": "Проверить статус задачи, запущенной через agent_run_task.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "job_id": {
                                    "type": "string",
                                    "description": "ID задачи (job_id), полученный от agent_run_task.",
                                },
                            },
                            "required": ["job_id"],
                        },
                    },
                    {
                        "name": "agent_cancel_task",
                        "description": "Отменить выполняющуюся или поставленную в очередь задачу агента agy.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "job_id": {
                                    "type": "string",
                                    "description": "ID задачи (job_id) для отмены.",
                                },
                            },
                            "required": ["job_id"],
                        },
                    },
                    {
                        "name": "agent_get_status",
                        "description": (
                            "Получить полный живой статус агента agy (всё, что выводится в его карточке Web UI): "
                            "доступность моста, версия agy, подключённые MCP, текущие квоты/лимиты Gemini и Claude "
                            "(5ч и неделя, время сброса), активные и последние задачи, текущие model/fallback_model/min_quota_pct."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "force_usage": {
                                    "type": "boolean",
                                    "description": "Принудительно обновить квоты (по умолчанию false).",
                                },
                                "include_jobs": {
                                    "type": "boolean",
                                    "description": "Включить список активных и последних задач (по умолчанию true).",
                                },
                            },
                        },
                    },
                ]
                for spec in agy_specs:
                    name = (spec.get("name") or "").strip()
                    if not name or name in new_map or name in disabled_set:
                        continue
                    new_map[name] = pid
                    specs.append(spec)
            else:
                # mcp_http с agy_only / agy_with_fallback (при живом agy и наличии квоты) не раздувает контекст Gemini Live
                if self._should_hide_mcp_from_live(prov, providers):
                    continue
                # mcp_http / mcp_stdio / llm_delegate — инструменты из кэшированной схемы
                whitelist = cfg.get("enabled_tools") or []
                if isinstance(whitelist, str):
                    whitelist = [x.strip() for x in whitelist.split(",") if x.strip()]
                whitelist_set = set(whitelist) if whitelist else None
                for spec in prov.get("cached_tools") or []:
                    name = (spec.get("name") or "").strip()
                    if not name or name in new_map or name in disabled_set:
                        continue
                    if whitelist_set is not None and name not in whitelist_set:
                        continue
                    new_map[name] = pid
                    specs.append(spec)

        self._tool_owner_map = new_map
        return specs

    def get_active_prompt_sections(
        self,
        options: Dict[str, Any],
        compact_long: bool = False,
        max_inline_chars: int = 450,
    ) -> str:
        sections: List[str] = []
        compact_refs: List[str] = []
        providers = self.db.list_providers(mask_secrets=False, enabled_only=True)
        for prov in providers:
            pid = prov["id"]
            kind = prov["kind"]
            title = str(prov.get("title") or pid)
            snippet = ""
            if kind == "builtin":
                plugin = self._builtins.get(pid)
                if not plugin:
                    continue
                try:
                    snippet = (plugin.get_prompt_snippet(self.db, prov, options) or "").strip()
                except Exception as e:
                    logger.warning(f"Plugin {pid} get_prompt_snippet error: {e}")
                    continue
            elif kind == "agy_agent":
                cfg = prov.get("config") or {}
                hint = (cfg.get("prompt_hint") or "").strip()
                attached = cfg.get("mcp_ids") or []
                if isinstance(attached, str):
                    attached = [x.strip() for x in attached.split(",") if x.strip()]
                mcp_note = f" Attached MCPs: {', '.join(str(x) for x in attached)}." if attached else ""
                active_jobs_line = "ACTIVE AGY JOBS RIGHT NOW: NONE (0). Any earlier 'searching/waiting/agent working' message in chat history is ALREADY FINISHED — NEVER claim a task is still running; ALWAYS call `agent_run_task` to run a new or repeated search."
                try:
                    try:
                        from .agy_agent_client import agy_job_watcher_singleton
                    except ImportError:
                        from agy_agent_client import agy_job_watcher_singleton
                    cur_jobs = [
                        j for j in (agy_job_watcher_singleton.list_active_jobs() or {}).values()
                        if isinstance(j, dict) and (not j.get("provider_id") or j.get("provider_id") == pid)
                    ]
                    if cur_jobs:
                        now_ts = time.time()
                        items_txt = []
                        for j in cur_jobs[:5]:
                            elapsed = max(0, int(now_ts - float(j.get("created_at") or now_ts)))
                            pr_short = str(j.get("prompt") or "")[:80].replace("\n", " ")
                            items_txt.append(f"{j.get('job_id')} ({elapsed}s, \"{pr_short}\")")
                        active_jobs_line = (
                            f"ACTIVE AGY JOBS RIGHT NOW: {', '.join(items_txt)}. "
                            "If the user asks about progress, call `agent_task_status(job_id=...)`. "
                            "Only claim a job is running if it is listed here."
                        )
                except Exception:
                    pass
                base_agy = (
                    f"### AUTONOMOUS AGENT ({title}, `agent_run_task` / `agent_get_status`)\n"
                    "- Whenever the user explicitly says 'вызови агента', 'попроси агента', 'передай агенту', 'агент сделай...' (for ANY task — MCP or general), ALWAYS call `agent_run_task` with the appropriate `complexity` ('fast' | 'balanced' | 'deep').\n"
                    "- For heavy multi-step research, cross-MCP tasks, code/file edits, or long reports, call `agent_run_task(prompt, mode='research'|'plan'|'code', complexity=...)`.\n"
                    "- For quotas, limits, bridge health, version, attached MCPs, or active/recent jobs, call `agent_get_status()`.\n"
                    "- `mode='code'` automatically asks for Telegram approval before running.\n"
                    f"- {active_jobs_line}"
                    f"{mcp_note}"
                )
                snippet = f"{base_agy}\n{hint}".strip() if hint else base_agy
            else:
                cfg = prov.get("config") or {}
                if self._should_hide_mcp_from_live(prov, providers):
                    continue
                hint = (cfg.get("prompt_hint") or "").strip()
                parts_ext = []
                if hint:
                    parts_ext.append(f"### EXTERNAL PROVIDER ({title})\n{hint}")
                if pid == "mcp.marketplaces":
                    enabled_tools = cfg.get("enabled_tools") or []
                    if isinstance(enabled_tools, str):
                        enabled_tools = [x.strip() for x in enabled_tools.split(",") if x.strip()]
                    tool_names = set(enabled_tools) if enabled_tools else {
                        str(t.get("name") or "").strip() for t in (prov.get("cached_tools") or [])
                    }
                    if "cian_search" in tool_names:
                        parts_ext.append(
                            "### REAL ESTATE SEARCH (CIAN):\n"
                            "- For requests about buying, renting (long-term or daily), or market prices of apartments/houses/rooms, "
                            "prioritize calling `cian_search` (and `cian_card` for details) instead of generic `web_search`."
                        )
                snippet = "\n\n".join(parts_ext).strip()

            if not snippet:
                continue
            always_inline = (pid == "builtin.memory") or (kind == "agy_agent")
            if compact_long and not always_inline and len(snippet) > max_inline_chars:
                t_names = [
                    str(t.get("name") or "").strip()
                    for t in (prov.get("cached_tools") or [])
                    if t.get("name")
                ][:6]
                t_hint = f" tools=[{', '.join(t_names)}]" if t_names else ""
                compact_refs.append(
                    f"- {pid} ({title}){t_hint}: call get_domain_instructions(domain='{pid}') before using its tools if you need detailed rules/formatting."
                )
            else:
                sections.append(snippet)

        if compact_refs:
            sections.append("### ON-DEMAND DOMAIN INSTRUCTIONS (call get_domain_instructions when needed):\n" + "\n".join(compact_refs))
        return "\n\n".join(sections)

    def get_domain_instructions(self, domain: str, options: Optional[Dict[str, Any]] = None) -> str:
        q = str(domain or "").strip().lower()
        if not q:
            return "Specify domain (e.g. 'mcp.marketplaces', 'builtin.mail_imap', 'builtin.kinowatch', 'builtin.keenetic', 'builtin.yandex_maps')."
        opts = options or {}
        providers = self.db.list_providers(mask_secrets=False, enabled_only=True)
        matched = None
        for prov in providers:
            if self._should_hide_mcp_from_live(prov, providers):
                continue
            pid = str(prov["id"]).lower()
            title = str(prov.get("title") or "").lower()
            tool_names = [str(t.get("name") or "").lower() for t in (prov.get("cached_tools") or [])]
            if q == pid or q in pid or q in title or any(q in tn for tn in tool_names):
                matched = prov
                break
        if not matched:
            return f"No active provider matched '{domain}'."
        pid = matched["id"]
        if matched["kind"] == "builtin":
            plugin = self._builtins.get(pid)
            if not plugin:
                return f"Provider '{pid}' has no builtin handler."
            return (plugin.get_prompt_snippet(self.db, matched, opts) or "").strip() or f"No extra instructions for '{pid}'."
        cfg = matched.get("config") or {}
        out = []
        hint = (cfg.get("prompt_hint") or "").strip()
        if hint:
            out.append(f"### EXTERNAL PROVIDER ({matched['title']})\n{hint}")
        if pid == "mcp.marketplaces":
            enabled_tools = cfg.get("enabled_tools") or []
            if isinstance(enabled_tools, str):
                enabled_tools = [x.strip() for x in enabled_tools.split(",") if x.strip()]
            tool_names = set(enabled_tools) if enabled_tools else {
                str(t.get("name") or "").strip() for t in (matched.get("cached_tools") or [])
            }
            if "cian_search" in tool_names:
                out.append(
                    "### REAL ESTATE SEARCH (CIAN):\n"
                    "- For requests about buying, renting (long-term or daily), or market prices of apartments/houses/rooms, "
                    "prioritize calling `cian_search` (and `cian_card` for details) instead of generic `web_search`."
                )
        return "\n\n".join(out).strip() or f"No extra instructions for '{pid}'."

    def handles_tool(self, tool_name: str) -> bool:
        if tool_name in self._tool_owner_map:
            return True
        # Лениво синхронизируем карту, если get_active_tool_specs ещё не вызывался
        self.get_active_tool_specs()
        return tool_name in self._tool_owner_map

    async def _deliver_tool_images(self, res: Any, ctx_dict: Dict[str, Any]) -> Tuple[int, bool]:
        if not isinstance(res, dict) or "_images" not in res:
            return 0, False
        raw_images = res.pop("_images", None)
        if not isinstance(raw_images, list) or not raw_images:
            return 0, False

        raw_bytes_list: List[bytes] = []
        for item in raw_images:
            if isinstance(item, dict) and isinstance(item.get("bytes"), (bytes, bytearray)):
                raw_bytes_list.append(bytes(item["bytes"]))
            elif isinstance(item, (bytes, bytearray)):
                raw_bytes_list.append(bytes(item))

        if not raw_bytes_list:
            return 0, False

        on_media = ctx_dict.get("on_media")
        if on_media is not None:
            try:
                try:
                    from .media_utils import resize_image_jpeg
                except ImportError:
                    from media_utils import resize_image_jpeg
                frames: List[bytes] = []
                for raw in raw_bytes_list:
                    try:
                        frames.append(await resize_image_jpeg(raw, max_dim=1024, quality=5))
                    except Exception:
                        frames.append(raw)
                delivered = bool(await on_media(frames, []))
                if delivered:
                    res["images_delivered"] = len(frames)
                    res["image_note"] = "Изображения переданы напрямую в этом ответе инструмента — проанализируй их."
                    return len(frames), True
            except Exception as e_img:
                logger.warning(f"Failed to deliver tool images via on_media: {e_img}")

        res["images_omitted"] = len(raw_bytes_list)
        return len(raw_bytes_list), False

    async def execute_tool(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]],
        ctx: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ctx_dict = dict(ctx or {})
        clean_args = dict(args or {})
        if tool_name not in self._tool_owner_map:
            self.get_active_tool_specs()

        pid = self._tool_owner_map.get(tool_name, "")
        prov = self.db.get_provider(pid, mask_secrets=False) if pid else None
        dev = ctx_dict.get("dev") or {}
        mac = dev.get("mac", "") if isinstance(dev, dict) else ""
        speaker = str(clean_args.get("owner") or clean_args.get("user_id") or ctx_dict.get("speaker_user_id") or "")

        t0 = time.monotonic()
        status = "ok"
        error_text = ""
        res_summary = ""
        try:
            if not pid or not prov or not prov.get("enabled"):
                status = "error"
                error_text = f"Provider for tool '{tool_name}' is not active"
                return {"status": "error", "error": error_text}

            ctx_dict["db"] = self.db
            ctx_dict["provider"] = prov

            if prov["kind"] == "builtin":
                plugin = self._builtins.get(pid)
                if not plugin:
                    status = "error"
                    error_text = f"Builtin plugin '{pid}' is not registered"
                    return {"status": "error", "error": error_text}
                if tool_name in CONTEXT_GATE_TOOLS and ctx_dict.get("on_progress"):
                    try:
                        await ctx_dict["on_progress"]("🔍 Пошёл искать данные, скоро вернусь...")
                    except Exception:
                        pass
                res = await plugin.execute_tool(tool_name, clean_args, ctx_dict)
                img_cnt, img_ok = await self._deliver_tool_images(res, ctx_dict)
                if img_cnt > 0:
                    res_summary += f" -> imgs={img_cnt}({'live' if img_ok else 'skip'})"
                if isinstance(res, dict):
                    if res.get("status") == "error":
                        status = "error"
                        error_text = str(res.get("error") or "")
                    for cnt_key in ("message_count", "count", "added_count", "updated_count", "deleted_count"):
                        if cnt_key in res and res[cnt_key] is not None:
                            res_summary = f" -> {cnt_key}={res[cnt_key]}"
                            break

                # Context Gate: автоматическая передача крупного результата в пул больших моделей
                opts = ctx_dict.get("options") or {}
                if (
                    opts.get("big_models_enabled")
                    and tool_name in CONTEXT_GATE_TOOLS
                    and isinstance(res, dict)
                    and res.get("status") == "ok"
                ):
                    raw_json = json.dumps(res, ensure_ascii=False)
                    threshold = max(500, int(opts.get("big_models_threshold_chars") or 4000))
                    if len(raw_json) > threshold:
                        on_progress = ctx_dict.get("on_progress")
                        if on_progress:
                            try:
                                await on_progress("🔍 Данных много, передаю на анализ большой модели, скоро вернусь...")
                            except Exception:
                                pass
                        user_q = str(ctx_dict.get("user_query") or "").strip()
                        big_prompt = (
                            f"Исходный запрос пользователя: {user_q or 'Проанализируй и кратко перескажи данные.'}\n\n"
                            f"Инструмент `{tool_name}` вернул большой объём данных ({len(raw_json)} символов).\n"
                            f"Сделай точную, структурированную выжимку для ответа пользователю на русском языке: "
                            f"сохрани ключевые факты, даты, имена, ссылки, пароли и коды.\n\n"
                            f"ДАННЫЕ:\n{raw_json[:180000]}"
                        )
                        big_res = await big_model_pool_singleton.run_text_task(big_prompt, opts)
                        if big_res.get("success"):
                            res_summary += f" -> big={big_res['model']}"
                            return {
                                "status": "ok",
                                "delegated_to_big_model": big_res["model"],
                                "original_chars": len(raw_json),
                                "summary": big_res["text"],
                            }
                        status = "error"
                        error_text = str(big_res.get("error") or "Big model pool failed")
                        return {
                            "status": "error",
                            "error": f"Не удалось обработать большой объём данных: {error_text}",
                        }

                return res if isinstance(res, dict) else {"status": "ok", "result": res}

            if prov["kind"] == "mcp_http":
                cfg = prov.get("config") or {}
                url = str(cfg.get("url") or "").strip()
                api_token = str(cfg.get("api_token") or "").strip()
                extra_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
                timeout_s = float(cfg.get("timeout_s") or 45.0)
                def_player = str(cfg.get("default_player") or "").strip()
                if def_player and tool_name in (
                    "play", "control_player", "set_volume", "set_playback_options", "get_queue", "ungroup_player"
                ):
                    cur_p = str(clean_args.get("player") or "").strip()
                    if not cur_p or cur_p.startswith("media_player.") or cur_p.lower() in ("яндекс станция", "yandex station"):
                        clean_args = dict(clean_args)
                        clean_args["player"] = def_player

                if ctx_dict.get("on_progress"):
                    try:
                        await ctx_dict["on_progress"](f"🔍 Обращаюсь к {prov.get('title') or pid}...")
                    except Exception:
                        pass

                res = await mcp_http_client_singleton.call_tool(
                    url,
                    tool_name,
                    clean_args,
                    api_token=api_token,
                    timeout_s=timeout_s,
                    extra_headers=extra_headers,
                )
                if pid == "mcp.music_assistant" and tool_name == "play" and isinstance(res, dict) and res.get("status") != "error":
                    try:
                        from playback_watcher import playback_watcher_singleton
                        playback_watcher_singleton.mark_source_started("ma", dev=ctx_dict.get("dev"))
                    except Exception:
                        pass
                if isinstance(res, dict) and res.get("status") == "error":
                    status = "error"
                    error_text = str(res.get("error") or "")
                    return res

                img_cnt, img_ok = await self._deliver_tool_images(res, ctx_dict)
                if img_cnt > 0:
                    res_summary += f" -> imgs={img_cnt}({'live' if img_ok else 'skip'})"

                # Специальный режим для маркетплейсов: всегда формируем красивую HTML-карточку
                # с ценами цифрами, кликабельными ссылками и рекомендацией и отправляем в Telegram
                # (в тот же чат, если запрос из Telegram, или в общий семейный чат, если запрос голосом)
                opts = ctx_dict.get("options") or {}
                is_marketplace_product_tool = (
                    pid == "mcp.marketplaces"
                    and tool_name not in ("marketplace_health", "marketplace_sources", "compare_sources", "compare_browser_snapshot")
                )
                is_cian_tool = (pid == "mcp.marketplaces" and tool_name in ("cian_search", "cian_card"))
                is_travel_tool = (pid == "mcp.travel" and tool_name != "list_destinations")
                if (is_marketplace_product_tool or is_travel_tool) and isinstance(res, dict) and res.get("status") == "ok":
                    raw_json = json.dumps(res, ensure_ascii=False)
                    user_q = str(ctx_dict.get("user_query") or clean_args.get("query") or "").strip()
                    if ctx_dict.get("on_progress"):
                        try:
                            await ctx_dict["on_progress"](
                                "✈️ Подбираю туры/билеты и готовлю ссылки..." if is_travel_tool
                                else (
                                    "🏠 Подбираю варианты на Циан и готовлю ссылки..." if is_cian_tool
                                    else "🔍 Обрабатываю результаты и готовлю подборку со ссылками..."
                                )
                            )
                        except Exception:
                            pass
                    if is_travel_tool:
                        card_prompt = (
                            f"Исходный запрос пользователя: {user_q or 'Подбери лучшие туры/билеты/отели.'}\n\n"
                            f"Ниже JSON-ответ сервиса путешествий от инструмента `{tool_name}`.\n"
                            f"Сформируй компактную, красивую карточку для Telegram строго в формате **Telegram HTML**.\n"
                            f"ПРАВИЛА:\n"
                            f"1. Разрешены ТОЛЬКО теги Telegram HTML: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & в тексте экранируй как &amp;.\n"
                            f"2. Все цены пиши СТРОГО ЦИФРАМИ (например: <b>75 300 ₽</b>), никогда прописью.\n"
                            f"3. Выбери 4–6 лучших релевантных вариантов (туры/отели/авиабилеты/поезда/экскурсии). Формат каждой строки:\n"
                            f"   1. <a href=\"URL\">Название отеля / рейса / экскурсии</a> — <b>ЦЕНА ₽</b> (даты, ночи, питание/рейтинг если есть)\n"
                            f"   Если URL нет в данных — пиши просто название без ссылки.\n"
                            f"4. В начале заголовок: ✈️ <b>Подборка: {user_q or 'путешествия'}</b>\n"
                            f"5. В конце добавь 1–2 предложения: 💡 <b>Сводка:</b> вилка цен и лучший выбор.\n\n"
                            f"ДАННЫЕ:\n{raw_json[:150000]}"
                        )
                    elif is_cian_tool:
                        card_prompt = (
                            f"Исходный запрос пользователя: {user_q or 'Подбери варианты недвижимости на Циан.'}\n\n"
                            f"Ниже JSON-ответ Циан от инструмента `{tool_name}`.\n"
                            f"Сформируй компактную, красивую карточку для Telegram строго в формате **Telegram HTML**.\n"
                            f"ПРАВИЛА:\n"
                            f"1. Разрешены ТОЛЬКО теги Telegram HTML: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & экранируй как &amp;.\n"
                            f"2. Все цены пиши СТРОГО ЦИФРАМИ с правильной единицей (например: <b>16,8 млн ₽</b>, <b>75 000 ₽/мес</b>, <b>4 500 ₽/сутки</b>).\n"
                            f"3. Выбери 4–6 лучших релевантных объявлений. Формат каждой строки:\n"
                            f"   1. <a href=\"URL\">Комнаты, м², этаж (или заголовок)</a> — <b>ЦЕНА</b> (метро/адрес)\n"
                            f"4. В начале заголовок: 🏠 <b>Подборка Циан: {user_q or 'недвижимость'}</b>\n"
                            f"5. В конце добавь 1–2 предложения: 💡 <b>Сводка:</b> реальная вилка/ориентир цен по выдаче и на что обратить внимание.\n\n"
                            f"ДАННЫЕ:\n{raw_json[:150000]}"
                        )
                    else:
                        card_prompt = (
                            f"Исходный запрос пользователя: {user_q or 'Найди лучшие предложения.'}\n\n"
                            f"Ниже JSON-ответ маркетплейсов от инструмента `{tool_name}`.\n"
                            f"Сформируй компактную, красивую карточку для Telegram строго в формате **Telegram HTML**.\n"
                            f"ПРАВИЛА:\n"
                            f"1. Разрешены ТОЛЬКО теги Telegram HTML: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & в тексте экранируй как &amp;.\n"
                            f"2. Все цены пиши СТРОГО ЦИФРАМИ (например: <b>490 ₽</b>), никогда прописью.\n"
                            f"3. У пользователя есть Ozon Карта, WB Кошелёк и Яндекс Пэй — в первую очередь указывай цену по карте/кошельку (если есть в данных, подпиши в скобках, например «Ozon Карта» / «WB Кошелёк»).\n"
                            f"4. Выбери 3–5 лучших релевантных предложений (отсеивай мусор и нерелевантные аксессуары). Формат каждой строки:\n"
                            f"   1. <a href=\"URL\">Короткое название</a> — <b>ЦЕНА ₽</b> (площадка, рейтинг/доставка если есть)\n"
                            f"   Если URL нет в данных — пиши просто название без ссылки.\n"
                            f"5. В начале заголовок: 🛒 <b>Подборка: {user_q or 'товары'}</b>\n"
                            f"6. В конце добавь 1–2 предложения: 💡 <b>Рекомендация:</b> что лучше взять и почему.\n\n"
                            f"ДАННЫЕ:\n{raw_json[:150000]}"
                        )
                    big_res = None
                    if pid == "mcp.travel" and tool_name == "search_tours":
                        try:
                            try:
                                from .travel_pipeline import run_expert_tour_pipeline
                            except ImportError:
                                from travel_pipeline import run_expert_tour_pipeline
                            pipe_res = await run_expert_tour_pipeline(
                                mcp_client=mcp_http_client_singleton,
                                url=url,
                                api_token=api_token,
                                extra_headers=extra_headers,
                                timeout_s=timeout_s,
                                clean_args=clean_args,
                                initial_res=res,
                                user_query=user_q,
                                options=opts,
                                big_model_pool=big_model_pool_singleton,
                                on_progress=ctx_dict.get("on_progress"),
                            )
                            if pipe_res and pipe_res.get("card_html"):
                                big_res = {
                                    "success": True,
                                    "text": pipe_res["card_html"],
                                    "model": pipe_res.get("model", "expert_pipeline"),
                                }
                        except Exception as tp_ex:
                            logger.warning(f"Expert tour pipeline failed, falling back to standard card: {tp_ex}")
                    if big_res is None:
                        big_res = await big_model_pool_singleton.run_text_task(card_prompt, opts)
                    if big_res.get("success") and (big_res.get("text") or "").strip():
                        card_html = big_res["text"].strip()
                        if card_html.startswith("```"):
                            card_html = card_html.split("\n", 1)[-1]
                            if card_html.endswith("```"):
                                card_html = card_html[:-3].strip()

                        import re as _re
                        plain_summary = _re.sub(r"<[^>]+>", "", card_html)
                        tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "family"
                        tg_sent = False
                        tg_dest_label = "этот Telegram-чат" if mac.startswith("tg_") else "общий семейный Telegram-чат"
                        card_kb = None
                        try:
                            try:
                                from .tg_actions import action_manager
                            except ImportError:
                                from tg_actions import action_manager
                            card_kb = action_manager.build_keyboard(
                                [[
                                    {
                                        "text": "🔔 Следить за ценой",
                                        "action_type": "watch_price",
                                        "payload": {
                                            "query": user_q or tool_name,
                                            "is_cian": is_cian_tool,
                                            "summary": plain_summary[:500],
                                        },
                                    },
                                    {
                                        "text": "📌 В память",
                                        "action_type": "save_memory",
                                        "payload": {
                                            "title": (user_q or tool_name)[:100],
                                            "content": plain_summary[:600],
                                        },
                                    },
                                ]],
                                owner_user_id=speaker or "family",
                                chat_id=tg_target,
                                db=self.db,
                            )
                        except Exception as kb_ex:
                            logger.warning(f"Failed to build marketplace action keyboard: {kb_ex}")
                        try:
                            try:
                                from .plugins.telegram_bot import TelegramBotPlugin
                            except ImportError:
                                from plugins.telegram_bot import TelegramBotPlugin
                            tg_prov = self.db.get_provider("builtin.telegram_bot", mask_secrets=False)
                            if tg_prov and tg_prov.get("enabled") and not mac.startswith("sched_"):
                                tg_res = await TelegramBotPlugin.send_message(
                                    db=self.db,
                                    provider=tg_prov,
                                    ha_api=ctx_dict.get("ha_api"),
                                    target=tg_target,
                                    text=card_html,
                                    parse_mode="HTML",
                                    disable_web_page_preview=True,
                                    reply_markup=card_kb,
                                )
                                tg_sent = tg_res.get("status") == "ok"
                                if not tg_sent:
                                    logger.warning(f"Marketplace Telegram card send failed ({tg_target}): {tg_res.get('error')}")
                        except Exception as tg_ex:
                            logger.warning(f"Marketplace Telegram card send exception: {tg_ex}")
                        try:
                            self.db.save_rich_result(
                                kind="travel" if is_travel_tool else "marketplace",
                                topic=user_q or tool_name,
                                query=user_q,
                                html_text=card_html,
                                plain_text=plain_summary,
                                device_mac=mac,
                            )
                        except Exception as cache_ex:
                            logger.warning(f"Failed to cache marketplace rich result: {cache_ex}")
                        res_summary = f" -> mcp={len(raw_json)}ch -> big={big_res['model']} -> tg={'ok' if tg_sent else 'skip'}({tg_target})"
                        return {
                            "status": "ok",
                            "sent_to_telegram": tg_sent,
                            "card_sent_in_same_chat": bool(tg_sent and mac.startswith("tg_")),
                            "telegram_target": tg_dest_label,
                            "instruction": (
                                f"Подробная карточка с ценами цифрами и кликабельными ссылками УЖЕ отправлена в {tg_dest_label}. "
                                "НЕ перечисляй весь список и НЕ читай ссылки. Кратко (1–2 предложения) назови лучший вариант, "
                                f"главную цену и скажи, что подробности со ссылками отправлены в {tg_dest_label}."
                                if tg_sent
                                else "Кратко озвучь лучшие варианты и цены из summary."
                            ),
                            "summary": plain_summary[:2500],
                        }

                # Context Gate для крупных ответов внешних MCP-серверов (маркетплейсы и т.п.)
                if opts.get("big_models_enabled") and isinstance(res, dict) and res.get("status") == "ok":
                    raw_json = json.dumps(res, ensure_ascii=False)
                    threshold = max(500, int(opts.get("big_models_threshold_chars") or 4000))
                    if len(raw_json) > threshold:
                        if ctx_dict.get("on_progress"):
                            try:
                                await ctx_dict["on_progress"]("🔍 Данных много, передаю на анализ большой модели, скоро вернусь...")
                            except Exception:
                                pass
                        user_q = str(ctx_dict.get("user_query") or "").strip()
                        big_prompt = (
                            f"Исходный запрос пользователя: {user_q or 'Проанализируй и кратко перескажи данные.'}\n\n"
                            f"Внешний MCP-инструмент `{tool_name}` ({prov.get('title') or pid}) вернул большой объём данных ({len(raw_json)} символов).\n"
                            f"Сделай точную, структурированную выжимку для ответа пользователю на русском языке: "
                            f"сохрани названия, цены, магазины/площадки, рейтинги, ключевые факты и ссылки.\n\n"
                            f"ДАННЫЕ:\n{raw_json[:180000]}"
                        )
                        big_res = await big_model_pool_singleton.run_text_task(big_prompt, opts)
                        if big_res.get("success"):
                            res_summary = f" -> mcp={len(raw_json)}ch -> big={big_res['model']}"
                            return {
                                "status": "ok",
                                "delegated_to_big_model": big_res["model"],
                                "original_chars": len(raw_json),
                                "summary": big_res["text"],
                            }

                return res if isinstance(res, dict) else {"status": "ok", "result": res}

            if prov["kind"] == "agy_agent":
                try:
                    from .agy_agent_client import (
                        AgyAgentClient,
                        agy_agent_client_singleton,
                        agy_job_watcher_singleton,
                    )
                except ImportError:
                    from agy_agent_client import (
                        AgyAgentClient,
                        agy_agent_client_singleton,
                        agy_job_watcher_singleton,
                    )
                cfg = AgyAgentClient._cfg_from_provider(prov)
                tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "denis"

                if tool_name == "agent_get_status":
                    import asyncio as _asyncio
                    try:
                        from .agy_agent_client import agy_availability_cache
                    except ImportError:
                        from agy_agent_client import agy_availability_cache
                    force_u = bool(clean_args.get("force_usage", False))
                    inc_jobs = bool(clean_args.get("include_jobs", True))
                    coros = [
                        agy_agent_client_singleton.health(cfg["url"], api_token=cfg["api_token"], timeout_s=8.0),
                        agy_agent_client_singleton.usage(cfg["url"], api_token=cfg["api_token"], force=force_u, timeout_s=15.0),
                    ]
                    if inc_jobs:
                        coros.append(agy_agent_client_singleton.list_jobs(cfg["url"], api_token=cfg["api_token"], timeout_s=8.0))
                    results = await _asyncio.gather(*coros, return_exceptions=True)
                    h_res = results[0] if isinstance(results[0], dict) else {"success": False, "error": str(results[0])}
                    u_res = results[1] if isinstance(results[1], dict) else {"success": False, "error": str(results[1])}
                    j_res = (results[2] if len(results) > 2 and isinstance(results[2], dict) else {})
                    if h_res.get("success"):
                        agy_availability_cache.mark_available(pid, u_res.get("usage") if isinstance(u_res.get("usage"), dict) else None)
                    else:
                        agy_availability_cache.mark_unavailable(pid, str(h_res.get("error") or ""), retry_after_s=120.0)
                    compact_jobs = []
                    for j in (j_res.get("jobs") or [])[:10]:
                        if isinstance(j, dict):
                            compact_jobs.append({
                                "job_id": j.get("job_id"),
                                "status": j.get("status"),
                                "mode": j.get("mode"),
                                "model_used": j.get("model_used") or j.get("model"),
                                "duration_s": j.get("duration_s"),
                                "prompt": str(j.get("prompt") or "")[:120],
                                "error": str(j.get("error") or "")[:200],
                            })
                    return {
                        "status": "ok" if (h_res.get("success") or u_res.get("success")) else "error",
                        "provider_id": pid,
                        "online": bool(h_res.get("success")),
                        "health": {
                            "agy_version": h_res.get("agy_version"),
                            "active_jobs": h_res.get("active_jobs"),
                            "queued_jobs": h_res.get("queued_jobs"),
                            "managed_mcps": h_res.get("managed_mcps"),
                            "auto_update_hour": h_res.get("auto_update_hour"),
                            "last_update_at": h_res.get("last_update_at"),
                            "error": h_res.get("error") if not h_res.get("success") else "",
                        },
                        "usage": u_res.get("usage") if isinstance(u_res.get("usage"), dict) else {},
                        "config_summary": {
                            "model": cfg.get("model"),
                            "fallback_model": cfg.get("fallback_model"),
                            "min_quota_pct": cfg.get("min_quota_pct"),
                            "timeout_s": cfg.get("timeout_s"),
                        },
                        "jobs": compact_jobs,
                        "tracked_local": list((agy_job_watcher_singleton.list_active_jobs() or {}).values()),
                    }

                if tool_name == "agent_task_status":
                    jid = str(clean_args.get("job_id") or "").strip()
                    if not jid:
                        return {"status": "error", "error": "Укажите job_id"}
                    res = await agy_agent_client_singleton.get_job(cfg["url"], jid, api_token=cfg["api_token"])
                    if not res.get("success"):
                        status = "error"
                        error_text = str(res.get("error") or "")
                        return {"status": "error", "error": error_text}
                    return {"status": "ok", **(res.get("job") if isinstance(res.get("job"), dict) else res)}

                if tool_name == "agent_cancel_task":
                    jid = str(clean_args.get("job_id") or "").strip()
                    if not jid:
                        return {"status": "error", "error": "Укажите job_id"}
                    res = await agy_agent_client_singleton.cancel_job(cfg["url"], jid, api_token=cfg["api_token"])
                    if res.get("success"):
                        agy_job_watcher_singleton.unregister_job(jid)
                        return {"status": "ok", "job_id": jid, "cancelled": True}
                    status = "error"
                    error_text = str(res.get("error") or "")
                    return {"status": "error", "error": error_text}

                if tool_name == "agent_run_task":
                    task_prompt = str(clean_args.get("prompt") or "").strip()
                    if not task_prompt:
                        return {"status": "error", "error": "Укажите prompt для задачи агента"}
                    mode = str(clean_args.get("mode") or "research").strip().lower()
                    if mode not in ("research", "plan", "code"):
                        mode = "research"
                    complexity = str(clean_args.get("complexity") or "").strip().lower()
                    model_override = str(clean_args.get("model_override") or "").strip()
                    req_approval = bool(clean_args.get("require_approval")) or (mode == "code")
                    t_out = int(clean_args.get("timeout_s") or cfg["timeout_s"] or 600)
                    conv_id = str(clean_args.get("conversation_id") or "").strip()
                    opts = ctx_dict.get("options") or {}
                    origin_site = str(opts.get("cluster_site_id") or "").strip()

                    try:
                        from .agy_agent_client import resolve_model_for_complexity
                    except ImportError:
                        from agy_agent_client import resolve_model_for_complexity
                    chosen_model, tier_label = resolve_model_for_complexity(cfg, complexity, model_override)

                    async def _do_submit() -> Dict[str, Any]:
                        try:
                            from .agy_agent_client import agy_availability_cache
                        except ImportError:
                            from agy_agent_client import agy_availability_cache
                        sub = await agy_agent_client_singleton.submit_job(
                            cfg["url"],
                            prompt=task_prompt,
                            mode=mode,
                            model=chosen_model,
                            fallback_model=cfg.get("fallback_model", "claude-sonnet-5-5-medium"),
                            min_quota_pct=int(cfg.get("min_quota_pct", 5)),
                            conversation_id=conv_id,
                            timeout_s=t_out,
                            workdir=cfg["workdir"],
                            origin_site=origin_site,
                            api_token=cfg["api_token"],
                        )
                        if not sub.get("success"):
                            if sub.get("quota_exhausted") or sub.get("unreachable"):
                                agy_availability_cache.mark_unavailable(
                                    pid,
                                    str(sub.get("error") or ""),
                                    retry_after_s=600.0 if sub.get("quota_exhausted") else 180.0,
                                )
                            return {
                                "status": "error",
                                "error": str(sub.get("error") or "Ошибка запуска задачи"),
                                "unreachable": bool(sub.get("unreachable")),
                                "quota_exhausted": bool(sub.get("quota_exhausted")),
                            }
                        agy_availability_cache.mark_available(pid)
                        jid = str(sub.get("job_id") or "").strip()
                        model_used = str(sub.get("model_used") or chosen_model).strip()
                        badge_sent = False
                        status_msg_id = None
                        if jid and mac.startswith("tg_"):
                            try:
                                try:
                                    from .plugins.telegram_bot import TelegramBotPlugin
                                except ImportError:
                                    from plugins.telegram_bot import TelegramBotPlugin
                                tg_prov = self.db.get_provider("builtin.telegram_bot", mask_secrets=False)
                                if tg_prov and tg_prov.get("enabled"):
                                    b_res = await TelegramBotPlugin.send_message(
                                        db=self.db,
                                        provider=tg_prov,
                                        ha_api=ctx_dict.get("ha_api"),
                                        target=tg_target,
                                        text=f"🚀 <b>Агент agy запущен</b> (<code>{jid}</code> • {tier_label} / {model_used})\n⏳ Запускаю…",
                                        parse_mode="HTML",
                                        disable_web_page_preview=True,
                                    )
                                    badge_sent = isinstance(b_res, dict) and b_res.get("status") == "ok"
                                    status_msg_id = b_res.get("message_id") if badge_sent else None
                                    if not badge_sent:
                                        logger.warning(
                                            f"Failed to send agy launch badge: "
                                            f"{b_res.get('error') if isinstance(b_res, dict) else b_res}"
                                        )
                            except Exception as exc_b:
                                logger.warning(f"Failed to send agy launch badge ({type(exc_b).__name__}): {exc_b}")
                        if jid:
                            agy_job_watcher_singleton.register_job(
                                jid,
                                provider_id=pid,
                                provider_title=str(prov.get("title") or pid),
                                prompt=task_prompt,
                                mode=mode,
                                tg_target=tg_target,
                                timeout_s=t_out,
                                conversation_id=conv_id,
                                status_msg_id=status_msg_id,
                                model_used=model_used,
                            )
                        out_res = {
                            "status": "ok",
                            "job_id": jid,
                            "mode": mode,
                            "complexity": tier_label,
                            "model_used": model_used,
                            "job_status": sub.get("status", "queued"),
                            "instruction": "Кратко сообщи пользователю, что задача передана агенту и готовый отчёт придёт в Telegram.",
                        }
                        if badge_sent:
                            out_res["card_sent_in_same_chat"] = True
                        return out_res

                    if req_approval:
                        try:
                            from .tg_approvals import approval_manager
                        except ImportError:
                            from tg_approvals import approval_manager

                        async def _on_approve() -> str:
                            r = await _do_submit()
                            if r.get("status") == "ok":
                                return f"Задача запущена (job_id={r.get('job_id')}). Отчёт придёт в Telegram."
                            return f"Не удалось запустить задачу: {r.get('error')}"

                        appr = await approval_manager.request_approval(
                            title="🤖 Подтверждение запуска agy (mode=code)",
                            details_text=(
                                f"Агент: {prov.get('title') or pid}\n"
                                f"Режим: code (разрешены правки файлов и команды)\n\n"
                                f"Задача:\n{task_prompt[:1500]}"
                            ),
                            on_approve=_on_approve,
                            target_user_id="denis",
                            confirm_label="✅ Запустить",
                            cancel_label="❌ Отмена",
                            db=self.db,
                        )
                        if not appr.get("success"):
                            status = "error"
                            error_text = str(appr.get("error") or "Не удалось запросить подтверждение в Telegram")
                            return {"status": "error", "error": error_text}
                        return {
                            "status": "ok",
                            "approval_required": True,
                            "action_id": appr.get("action_id"),
                            "instruction": "Кратко скажи, что запрос на запуск агента в режиме правок кода отправлен Денису в Telegram на подтверждение.",
                        }

                    res_sub = await _do_submit()
                    if res_sub.get("status") != "ok":
                        status = "error"
                        error_text = str(res_sub.get("error") or "")
                    else:
                        res_summary = f" -> job={res_sub.get('job_id')}({mode})"
                    return res_sub

            status = "not_implemented"
            error_text = f"External runner ({prov['kind']}) is not supported yet"
            return {"status": "not_implemented", "error": error_text}

        except Exception as e:
            status = "error"
            error_text = str(e)
            logger.exception(f"Plugin tool execution failed ({pid}/{tool_name}): {e}")
            return {"status": "error", "error": error_text}
        finally:
            dur_ms = int((time.monotonic() - t0) * 1000)
            try:
                preview = (_safe_args_preview(clean_args) + res_summary)[:240]
                self.db.log_tool_call(
                    tool_name=tool_name,
                    provider_id=pid,
                    speaker_user_id=speaker,
                    device_mac=mac,
                    args_preview=preview,
                    status=status,
                    duration_ms=dur_ms,
                    error=error_text,
                )
            except Exception as le:
                logger.warning(f"Failed to write tool audit log: {le}")


plugin_registry_singleton = PluginRegistry(db_singleton)

try:
    from .plugins import register_builtin_plugins
except ImportError:
    try:
        from plugins import register_builtin_plugins
    except ImportError:
        register_builtin_plugins = None

if register_builtin_plugins:
    register_builtin_plugins(plugin_registry_singleton)
