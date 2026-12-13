from __future__ import annotations

import asyncio
import datetime
import io
import logging
import os
import struct
import zlib
from typing import Any, Callable, Dict, List, Optional

import aiohttp

try:
    from ..db import PorfiriyDB
    from ..plugin_registry import PorfiriyPlugin
    from .telegram_bot import TelegramBotPlugin
except ImportError:
    from db import PorfiriyDB
    from plugin_registry import PorfiriyPlugin
    from plugins.telegram_bot import TelegramBotPlugin

logger = logging.getLogger("plugins.max_userbot")

MAX_SESSIONS_DIR = (
    "/data/max_sessions"
    if os.path.exists("/data")
    else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "max_sessions")
)


def _render_qr_png(qr_link: str, scale: int = 10) -> bytes:
    """Генерирует 8-битный grayscale PNG с QR-кодом на чистом Python (без зависимости от Pillow)."""
    import qrcode
    qr = qrcode.QRCode(border=4)
    qr.add_data(qr_link)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix) * scale
    raw_rows = bytearray()
    for row in matrix:
        line = b"".join((b"\x00" if cell else b"\xff") * scale for cell in row)
        for _ in range(scale):
            raw_rows.append(0)
            raw_rows.extend(line)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw_rows))) + _chunk(b"IEND", b"")


class MaxUserbotPlugin(PorfiriyPlugin):
    """Read-only плагин для чтения и поиска сообщений в мессенджере MAX (max.ru) через PyMax."""

    provider_id = "builtin.max_userbot"
    _lock = asyncio.Lock()
    _auth_task: Optional[asyncio.Task] = None

    def get_tool_specs(self, db: PorfiriyDB, provider: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {
                "name": "max_start_qr_auth",
                "description": (
                    "Запустить авторизацию в мессенджере MAX по QR-коду: сгенерирует QR и пришлёт картинку в Telegram "
                    "для сканирования в приложении MAX (Настройки -> Устройства -> Подключить устройство)."
                ),
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "max_list_chats",
                "description": "Показать список доступных чатов, групп и каналов в мессенджере MAX (только чтение).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "description": "Максимум чатов (по умолчанию 25)."},
                    },
                },
            },
            {
                "name": "max_read_messages",
                "description": "Прочитать последние сообщения из указанного чата или канала MAX (только чтение, с картинками и файлами).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chat": {"type": "string", "description": "Название чата/канала или числовой chat_id."},
                        "limit": {"type": "integer", "description": "Сколько сообщений прочитать (по умолчанию 20)."},
                        "include_images": {"type": "boolean", "description": "Передать прикреплённые фото на просмотр (по умолчанию true)."},
                    },
                    "required": ["chat"],
                },
            },
            {
                "name": "max_search_messages",
                "description": "Поиск сообщений по ключевому слову в чатах MAX (только чтение).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Поисковый запрос."},
                        "chat": {"type": "string", "description": "Опционально: конкретный чат (иначе по последним 8 чатам)."},
                        "limit": {"type": "integer", "description": "Максимум совпадений (по умолчанию 25)."},
                    },
                    "required": ["query"],
                },
            },
        ]

    def get_prompt_snippet(self, db: PorfiriyDB, provider: Dict[str, Any], options: Dict[str, Any]) -> str:
        return (
            "### MAX MESSENGER (builtin.max_userbot, read-only):\n"
            "- На «подключи Макс / авторизуй Макс» -> `max_start_qr_auth` (пришлёт QR-код в Telegram).\n"
            "- На «какие чаты в Максе / что пишут в Максе в чате X / найди в Максе ...» -> `max_list_chats`, `max_read_messages`, `max_search_messages`.\n"
            "- Ты видишь прикреплённые фото и названия файлов в чатах MAX. Плагин строго read-only: отправлять сообщения в MAX нельзя."
        )

    @staticmethod
    def _session_path(cfg: Dict[str, Any]) -> str:
        os.makedirs(MAX_SESSIONS_DIR, exist_ok=True)
        sname = os.path.basename(str(cfg.get("session_name") or "denis.db").strip()) or "denis.db"
        return os.path.join(MAX_SESSIONS_DIR, sname)

    async def _with_client(self, cfg: Dict[str, Any], fn: Callable[[Any], Any]) -> Any:
        sess_path = self._session_path(cfg)
        if not os.path.exists(sess_path):
            raise FileNotFoundError("Сессия MAX не найдена. Сначала вызови max_start_qr_auth и отсканируй QR-код из Telegram.")
        try:
            from pymax import WebClient
        except ImportError as e:
            raise RuntimeError(f"Библиотека pymax не установлена: {e}")

        async with self._lock:
            client = WebClient(
                session_name=os.path.basename(sess_path),
                work_dir=os.path.dirname(sess_path),
            )
            try:
                await client._ensure_runtime()
                await client._app.start()
                return await fn(client)
            finally:
                try:
                    await client.close()
                except Exception:
                    pass

    @staticmethod
    async def _load_all_chats(client: Any) -> List[Any]:
        seen: Dict[int, Any] = {}
        for c in (getattr(client, "chats", None) or []):
            cid = int(getattr(c, "id", 0) or 0)
            if cid:
                seen[cid] = c
        try:
            fetched: List[Any] = []
            if hasattr(client, "fetch_chats"):
                fetched = list(await client.fetch_chats() or [])
            elif hasattr(client, "_app") and hasattr(client._app.api.chats, "fetch_chats"):
                fetched = list(await client._app.api.chats.fetch_chats() or [])
            for c in fetched:
                cid = int(getattr(c, "id", 0) or 0)
                if cid and cid not in seen:
                    seen[cid] = c
        except Exception as e_fc:
            logger.debug(f"[MAX] fetch_chats skipped: {e_fc}")
        return list(seen.values())

    @staticmethod
    def _chat_title(c: Any) -> str:
        return str(getattr(c, "title", None) or getattr(c, "name", None) or getattr(c, "id", "")).strip()

    @staticmethod
    def _msg_to_dict(m: Any) -> Dict[str, Any]:
        ts = getattr(m, "time", None) or getattr(m, "date", None) or 0
        date_str = ""
        if isinstance(ts, (int, float)) and ts > 0:
            sec = ts / 1000.0 if ts > 10_000_000_000 else float(ts)
            date_str = datetime.datetime.fromtimestamp(sec).strftime("%Y-%m-%d %H:%M")
        elif ts:
            date_str = str(ts)

        att_labels: List[str] = []
        photo_urls: List[str] = []
        for att in (getattr(m, "attaches", None) or []):
            atype = str(getattr(att, "type", "") or "").upper()
            if "PHOTO" in atype or getattr(att, "base_url", None):
                att_labels.append("[📷 Фото]")
                url = str(getattr(att, "base_url", "") or "").strip()
                if url:
                    photo_urls.append(url)
            elif "FILE" in atype or (getattr(att, "file_id", None) is not None and getattr(att, "name", None)):
                fname = str(getattr(att, "name", None) or "файл").strip()
                fsize = int(getattr(att, "size", 0) or 0)
                kb = max(1, fsize // 1024) if fsize else 0
                att_labels.append(f"[📎 Файл: {fname}" + (f" ({kb} КБ)]" if kb else "]"))
            elif "VIDEO" in atype:
                att_labels.append("[🎬 Видео]")
            elif "AUDIO" in atype:
                att_labels.append("[🎤 Голосовое/Аудио]")
            elif "SHARE" in atype:
                stitle = str(getattr(att, "title", None) or getattr(att, "url", None) or "Ссылка").strip()
                att_labels.append(f"[🔗 {stitle}]")

        base_txt = str(getattr(m, "text", None) or "").strip()
        full_txt = " ".join(x for x in (base_txt, " ".join(att_labels)) if x).strip()
        out: Dict[str, Any] = {
            "id": int(getattr(m, "id", 0) or 0),
            "date": date_str,
            "sender": str(getattr(m, "sender", None) or getattr(m, "sender_id", "") or ""),
            "text": full_txt,
        }
        if photo_urls:
            out["_photo_urls"] = photo_urls
        return out

    @classmethod
    async def _send_qr_photo_to_tg(cls, db: Any, target: str, qr_link: str) -> None:
        png_bytes = _render_qr_png(qr_link, scale=10)
        logger.info(f"[MAX] Rendered QR PNG ({len(png_bytes)} bytes) for target={target}")

        prov = db.get_provider("builtin.telegram_bot", mask_secrets=False) or {}
        bot_token = str((prov.get("config") or {}).get("bot_token") or "").strip()
        chat_id, _ = TelegramBotPlugin._resolve_chat_id(db, target)
        if not bot_token or not chat_id:
            logger.warning("[MAX] Cannot send QR photo: missing bot_token or chat_id")
            return

        form = aiohttp.FormData()
        form.add_field("chat_id", chat_id)
        form.add_field("photo", png_bytes, filename="max_qr.png", content_type="image/png")
        form.add_field(
            "caption",
            "📱 Отсканируй QR-код в приложении MAX:\nНастройки → Устройства → Подключить устройство",
        )
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                f"https://api.telegram.org/bot{bot_token}/sendPhoto",
                data=form,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                body = await resp.text()
                if resp.status == 200:
                    logger.info(f"[MAX] QR photo sent OK to chat_id={chat_id}")
                else:
                    logger.warning(f"[MAX] QR sendPhoto failed HTTP {resp.status}: {body[:250]}")

    async def execute_tool(self, tool_name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        db = ctx.get("db")
        prov = ctx.get("provider") or {}
        cfg = dict(prov.get("config") or {})

        if tool_name == "max_start_qr_auth":
            if self._auth_task and not self._auth_task.done():
                self._auth_task.cancel()

            try:
                from pymax import QrAuthFlow, QrHandler, WebClient
            except ImportError as e:
                return {"status": "error", "error": f"Библиотека pymax не установлена: {e}"}

            sess_path = self._session_path(cfg)
            target = str(cfg.get("qr_target") or "denis").strip() or "denis"

            class _TgQrHandler(QrHandler):
                async def show_qr(self, qr_link: str) -> None:
                    await MaxUserbotPlugin._send_qr_photo_to_tg(db, target, qr_link)

            async def _run_qr() -> None:
                client = WebClient(
                    session_name=os.path.basename(sess_path),
                    work_dir=os.path.dirname(sess_path),
                    auth_flow=QrAuthFlow(_TgQrHandler()),
                )
                try:
                    await client._ensure_runtime()
                    await client._app.start()
                    tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                    if tg_prov and tg_prov.get("enabled"):
                        await TelegramBotPlugin.send_message(
                            db=db,
                            provider=tg_prov,
                            ha_api=ctx.get("ha_api"),
                            target=target,
                            text="✅ MAX успешно подключён (read-only)!",
                        )
                except Exception as e_qr:
                    logger.warning(f"[MAX] QR auth failed: {e_qr}")
                    tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                    if tg_prov and tg_prov.get("enabled"):
                        await TelegramBotPlugin.send_message(
                            db=db,
                            provider=tg_prov,
                            ha_api=ctx.get("ha_api"),
                            target=target,
                            text=f"⚠️ Ошибка QR-авторизации MAX: {e_qr}",
                        )
                finally:
                    try:
                        await client.close()
                    except Exception:
                        pass

            self._auth_task = asyncio.create_task(_run_qr())
            return {"status": "ok", "message": f"QR-код для входа в MAX отправляется в Telegram ({target})."}

        try:
            if tool_name == "max_list_chats":
                limit = max(1, min(60, int(args.get("limit") or 25)))

                async def _job(client: Any) -> List[Dict[str, Any]]:
                    chats = await self._load_all_chats(client)
                    return [
                        {
                            "id": int(getattr(c, "id", 0) or 0),
                            "title": self._chat_title(c),
                            "type": str(getattr(c, "type", "")),
                        }
                        for c in chats[:limit]
                    ]

                items = await self._with_client(cfg, _job)
                return {"status": "ok", "count": len(items), "chats": items}

            if tool_name == "max_read_messages":
                chat_q = str(args.get("chat") or "").strip()
                limit = max(1, min(50, int(args.get("limit") or cfg.get("default_limit") or 20)))
                include_images = bool(args.get("include_images", True))
                if not chat_q:
                    return {"status": "error", "error": "Укажите название или ID чата MAX."}

                async def _job(client: Any) -> Dict[str, Any]:
                    chats = await self._load_all_chats(client)
                    target_chat = None
                    if chat_q.lstrip("-").isdigit():
                        cid = int(chat_q)
                        target_chat = next((c for c in chats if int(getattr(c, "id", 0) or 0) == cid), None)
                    if not target_chat:
                        ql = chat_q.lower()
                        target_chat = next((c for c in chats if ql in self._chat_title(c).lower()), None)
                    if not target_chat:
                        return {"status": "error", "error": f"Чат '{chat_q}' не найден в MAX."}
                    cid = int(getattr(target_chat, "id", 0))
                    msgs = await client.fetch_history(chat_id=cid, backward=limit)
                    parsed: List[Dict[str, Any]] = []
                    all_photo_urls: List[str] = []
                    for m in (msgs or []):
                        d = self._msg_to_dict(m)
                        purls = d.pop("_photo_urls", [])
                        if d["text"]:
                            parsed.append(d)
                            all_photo_urls.extend(purls)

                    out: Dict[str, Any] = {
                        "status": "ok",
                        "chat": self._chat_title(target_chat),
                        "chat_id": cid,
                        "message_count": len(parsed),
                        "messages": parsed,
                    }
                    if include_images and all_photo_urls:
                        images_out: List[Dict[str, Any]] = []
                        try:
                            async with aiohttp.ClientSession() as sess:
                                for purl in all_photo_urls[-4:]:
                                    try:
                                        async with sess.get(purl, timeout=aiohttp.ClientTimeout(total=8.0)) as resp:
                                            if resp.status == 200:
                                                raw = await resp.read()
                                                if 0 < len(raw) <= 8 * 1024 * 1024:
                                                    images_out.append({"bytes": raw, "mime_type": "image/jpeg"})
                                    except Exception:
                                        pass
                        except Exception:
                            pass
                        if images_out:
                            out["_images"] = images_out
                    return out

                return await self._with_client(cfg, _job)

            if tool_name == "max_search_messages":
                query = str(args.get("query") or "").strip()
                chat_q = str(args.get("chat") or "").strip()
                limit = max(1, min(40, int(args.get("limit") or 25)))
                if not query:
                    return {"status": "error", "error": "Укажите поисковый запрос."}

                async def _job(client: Any) -> Dict[str, Any]:
                    chats = await self._load_all_chats(client)
                    if chat_q:
                        ql = chat_q.lower()
                        scan = [c for c in chats if ql in self._chat_title(c).lower() or str(getattr(c, "id", "")) == chat_q][:3]
                    else:
                        scan = chats[:8]
                    ql_q = query.lower()
                    hits: List[Dict[str, Any]] = []
                    for c in scan:
                        cid = int(getattr(c, "id", 0) or 0)
                        cname = self._chat_title(c)
                        msgs = await client.fetch_history(chat_id=cid, backward=30)
                        for m in msgs or []:
                            d = self._msg_to_dict(m)
                            if d["text"] and ql_q in d["text"].lower():
                                hits.append({"chat": cname, **d})
                                if len(hits) >= limit:
                                    return {"status": "ok", "count": len(hits), "matches": hits}
                    return {"status": "ok", "count": len(hits), "matches": hits}

                return await self._with_client(cfg, _job)

        except FileNotFoundError as fnf:
            return {"status": "error", "error": str(fnf)}
        except Exception as e:
            logger.warning(f"[MAX] {tool_name} failed: {e}")
            return {"status": "error", "error": str(e)}

        return {"status": "error", "error": f"Unknown tool: {tool_name}"}
