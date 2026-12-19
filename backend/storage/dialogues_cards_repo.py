from __future__ import annotations
import base64
import datetime
import glob
import gzip
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from .scopes import (
    KV_SCOPE_PREFIXES, KV_SCOPE_REGISTRY, MASK_VALUE, SECRET_KEY_MARKERS, SEED_EPOCH, SYNC_PROTOCOL_VERSION,
    _CYRILLIC_MAP, _LOCAL_BUILTIN_PROVIDERS, _LOCAL_JOB_TOOLS, _SHARED_BUILTIN_PROVIDERS,
    _default_db_path, _is_secret_key, _mask_dict, _merge_preserving_secrets, _now_iso, _slugify,
    logger, resolve_job_sync_scope, resolve_kv_scope, resolve_memory_sync_scope, resolve_provider_sync_scope,
)

class DialoguesAndCardsRepoMixin:
    def save_rich_result(
        self,
        *,
        kind: str,
        topic: str,
        query: str = "",
        html_text: str = "",
        plain_text: str = "",
        device_mac: str = "",
    ) -> Optional[int]:
        """Сохраняет оформленный результат поиска/рецепта/маркетплейсов (для повторной отправки в Telegram)."""
        clean_html = (html_text or "").strip()
        clean_plain = (plain_text or "").strip()
        if not clean_html and not clean_plain:
            return None
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO rich_results(kind, topic, query, html_text, plain_text, device_mac, sync_uuid, origin_site, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (kind or "web_search").strip(),
                        (topic or "")[:300].strip(),
                        (query or "")[:300].strip(),
                        clean_html or clean_plain,
                        clean_plain or clean_html,
                        (device_mac or "").strip(),
                        uuid.uuid4().hex,
                        self.site_id,
                        now,
                        now,
                    ),
                )
                conn.commit()
                return int(cur.lastrowid) if cur.lastrowid is not None else None
            finally:
                conn.close()

    def create_tg_card_action(
        self,
        *,
        action_id: str,
        action_type: str,
        payload: Dict[str, Any],
        owner_user_id: str = "family",
        chat_id: str = "",
        ttl_hours: int = 72,
    ) -> Dict[str, Any]:
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        now = now_dt.replace(microsecond=0).isoformat()
        exp = (now_dt + datetime.timedelta(hours=max(1, int(ttl_hours or 72)))).replace(microsecond=0).isoformat()
        payload_str = json.dumps(payload or {}, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM tg_card_actions WHERE expires_at < ?", (now,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tg_card_actions
                    (id, action_type, payload_json, owner_user_id, chat_id, status, origin_site, created_at, updated_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                    """,
                    (
                        str(action_id).strip(),
                        str(action_type).strip(),
                        payload_str,
                        (owner_user_id or "family").strip(),
                        str(chat_id or "").strip(),
                        self.site_id,
                        now,
                        now,
                        exp,
                    ),
                )
                conn.commit()
                return {
                    "id": str(action_id).strip(),
                    "action_type": str(action_type).strip(),
                    "payload": payload or {},
                    "owner_user_id": (owner_user_id or "family").strip(),
                    "chat_id": str(chat_id or "").strip(),
                    "status": "active",
                    "created_at": now,
                    "expires_at": exp,
                }
            finally:
                conn.close()

    def get_tg_card_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        clean_id = (action_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tg_card_actions WHERE id = ?", (clean_id,)).fetchone()
                if not row:
                    return None
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                    if not isinstance(payload, dict):
                        payload = {}
                except Exception:
                    payload = {}
                return {
                    "id": row["id"],
                    "action_type": row["action_type"],
                    "payload": payload,
                    "owner_user_id": row["owner_user_id"],
                    "chat_id": row["chat_id"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                }
            finally:
                conn.close()

    def mark_tg_card_action_done(self, action_id: str) -> bool:
        clean_id = (action_id or "").strip()
        if not clean_id:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("UPDATE tg_card_actions SET status = 'done', updated_at = ? WHERE id = ?", (now, clean_id))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def cleanup_expired_tg_card_actions(self) -> int:
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM tg_card_actions WHERE expires_at < ?", (now,))
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def list_recent_rich_results(self, *, limit: int = 5, ttl_hours: int = 72) -> List[Dict[str, Any]]:
        """Возвращает последние N тем из кэша rich_results за последние ttl_hours (для системного промпта)."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(hours=max(1, int(ttl_hours)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, kind, topic, query, created_at
                    FROM rich_results
                    WHERE created_at >= ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (cutoff, max(1, min(20, int(limit)))),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def find_rich_result(
        self,
        *,
        query: str = "",
        device_mac: str = "",
        ttl_hours: int = 72,
    ) -> Optional[Dict[str, Any]]:
        """Находит последний сохранённый результат в пределах TTL по теме/запросу или просто самый свежий."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(hours=max(1, int(ttl_hours)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM rich_results WHERE created_at >= ? ORDER BY id DESC LIMIT 100",
                    (cutoff,),
                ).fetchall()
            finally:
                conn.close()

        if not rows:
            return None

        stop_words = {
            "вчера", "вчерашний", "вчерашнее", "вчерашнего", "вчерашнюю",
            "позавчера", "позавчерашний", "сегодня", "сегодняшний", "недавний", "недавнее",
            "результат", "результаты", "результату", "поиск", "поиска", "поиску",
            "про", "что", "искал", "искали", "телегу", "телеграм", "телеграмм", "телеграме", "телеграмме",
            "скинь", "отправь", "отправить", "пришли", "прислать", "пожалуйста",
            "последний", "последняя", "последнее", "последнего", "предыдущий", "предыдущее", "предыдущую",
            "ответ", "информацию", "инфу", "ссылку", "ссылки", "рецепт", "найденное",
        }
        raw_q = (query or "").strip().lower()
        tokens = [
            t for t in re.findall(r"[a-zа-яё0-9]{3,}", raw_q)
            if t not in stop_words
        ]

        if not tokens:
            if device_mac:
                for r in rows:
                    if (r["device_mac"] or "") == device_mac:
                        return dict(r)
            return dict(rows[0])

        best_row = None
        best_score = 0
        for r in rows:
            hay = f"{r['topic'] or ''} {r['query'] or ''} {(r['plain_text'] or '')[:800]}".lower()
            score = 0
            for tok in tokens:
                if tok in hay:
                    score += 2
                elif (len(tok) >= 5 and tok[:-1] in hay) or (len(tok) >= 6 and tok[:-2] in hay):
                    score += 1
            if score > best_score:
                best_score = score
                best_row = r

        return dict(best_row) if best_row is not None and best_score > 0 else None

    def cleanup_rich_results(self, *, ttl_hours: int = 72, max_items: int = 50) -> int:
        """Удаляет устаревшие сохранённые результаты старше ttl_hours и ограничивает их число."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(hours=max(1, int(ttl_hours)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                res = conn.execute(
                    """
                    DELETE FROM rich_results
                    WHERE created_at < ?
                       OR id NOT IN (SELECT id FROM rich_results ORDER BY id DESC LIMIT ?)
                    """,
                    (cutoff, max(1, int(max_items))),
                )
                conn.commit()
                return int(res.rowcount or 0)
            finally:
                conn.close()

    def save_dialogue_message(
        self,
        *,
        channel: str,
        scope_id: str,
        role: str,
        text: str,
        sender_name: str = "",
        external_msg_id: Optional[int] = None,
        reply_to_msg_id: Optional[int] = None,
        is_ephemeral: bool = False,
    ) -> Optional[int]:
        """Сохраняет реплику диалога (Telegram, колонка, часы) в единую таблицу истории."""
        clean_txt = (text or "").strip()[:3000]
        if not clean_txt or not channel or not scope_id:
            return None
        ch = str(channel).strip()
        sc = str(scope_id).strip()
        rl = "model" if str(role).strip().lower() in ("model", "assistant") else "user"
        sn = (sender_name or "").strip()[:80]
        eph = 1 if is_ephemeral else 0
        now = _now_iso()
        ext_id = int(external_msg_id) if external_msg_id is not None else None
        rep_id = int(reply_to_msg_id) if reply_to_msg_id is not None else None

        with self._lock:
            conn = self._connect()
            try:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO dialogue_messages(
                            channel, scope_id, external_msg_id, reply_to_msg_id,
                            role, sender_name, text, is_ephemeral, sync_uuid, origin_site, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (ch, sc, ext_id, rep_id, rl, sn, clean_txt, eph, uuid.uuid4().hex, self.site_id, now, now),
                    )
                    conn.commit()
                    return int(cur.lastrowid) if cur.lastrowid is not None else None
                except sqlite3.IntegrityError:
                    if ext_id is not None:
                        conn.execute(
                            """
                            UPDATE dialogue_messages
                            SET reply_to_msg_id = COALESCE(?, reply_to_msg_id),
                                role = ?,
                                sender_name = CASE WHEN ? != '' THEN ? ELSE sender_name END,
                                text = ?,
                                is_ephemeral = ?,
                                updated_at = ?
                            WHERE channel = ? AND scope_id = ? AND external_msg_id = ?
                            """,
                            (rep_id, rl, sn, sn, clean_txt, eph, now, ch, sc, ext_id),
                        )
                        conn.commit()
                        row = conn.execute(
                            "SELECT id FROM dialogue_messages WHERE channel = ? AND scope_id = ? AND external_msg_id = ?",
                            (ch, sc, ext_id),
                        ).fetchone()
                        return int(row["id"]) if row else None
                    return None
            finally:
                conn.close()

    def get_reply_thread(
        self,
        *,
        scope_id: str,
        start_msg_id: int,
        channel: str = "tg",
        max_depth: int = 16,
        ttl_days: int = 14,
    ) -> List[Dict[str, Any]]:
        """Восстанавливает ветку переписки по цепочке reply_to_msg_id в хронологическом порядке."""
        if not scope_id or start_msg_id is None:
            return []
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(days=max(1, int(ttl_days)))
        ).isoformat()
        ch = str(channel).strip()
        sc = str(scope_id).strip()
        cur_id: Optional[int] = int(start_msg_id)
        visited = set()
        chain: List[Dict[str, Any]] = []

        with self._lock:
            conn = self._connect()
            try:
                while cur_id is not None and len(chain) < max(1, int(max_depth)):
                    if cur_id in visited:
                        break
                    visited.add(cur_id)
                    row = conn.execute(
                        """
                        SELECT id, channel, scope_id, external_msg_id, reply_to_msg_id,
                               role, sender_name, text, is_ephemeral, created_at
                        FROM dialogue_messages
                        WHERE channel = ? AND scope_id = ? AND external_msg_id = ? AND created_at >= ?
                        ORDER BY id DESC LIMIT 1
                        """,
                        (ch, sc, cur_id, cutoff),
                    ).fetchone()
                    if not row:
                        break
                    chain.append(dict(row))
                    nxt = row["reply_to_msg_id"]
                    cur_id = int(nxt) if nxt is not None else None
            finally:
                conn.close()

        chain.reverse()
        return chain

    def get_recent_dialogue(
        self,
        *,
        channel: str,
        scope_id: str,
        limit: int = 6,
        ttl_seconds: int = 300,
        include_ephemeral: bool = False,
    ) -> List[Dict[str, Any]]:
        """Возвращает последние N реплик (скользящее окно с TTL) в хронологическом порядке."""
        if not channel or not scope_id:
            return []
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(seconds=max(1, int(ttl_seconds)))
        ).isoformat()
        eph_clause = "" if include_ephemeral else "AND is_ephemeral = 0"
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"""
                    SELECT id, channel, scope_id, external_msg_id, reply_to_msg_id,
                           role, sender_name, text, is_ephemeral, created_at
                    FROM dialogue_messages
                    WHERE channel = ? AND scope_id = ? AND created_at >= ? {eph_clause}
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (str(channel).strip(), str(scope_id).strip(), cutoff, max(1, min(32, int(limit)))),
                ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in reversed(rows)]

    def cleanup_dialogue_messages(self, *, ttl_days: int = 14, max_rows: int = 5000) -> int:
        """Удаляет реплики старше ttl_days и ограничивает общий объём таблицы."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(days=max(1, int(ttl_days)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                res = conn.execute(
                    """
                    DELETE FROM dialogue_messages
                    WHERE created_at < ?
                       OR id NOT IN (SELECT id FROM dialogue_messages ORDER BY id DESC LIMIT ?)
                    """,
                    (cutoff, max(100, int(max_rows))),
                )
                conn.commit()
                return int(res.rowcount or 0)
            finally:
                conn.close()

    def get_kv(self, key: str, default: Any = None) -> Any:
        k = (key or "").strip()
        if not k:
            return default
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value_json FROM kv_store WHERE key = ?", (k,)).fetchone()
                if not row:
                    return default
                return json.loads(row["value_json"])
            except Exception:
                return default
            finally:
                conn.close()

    def set_kv(self, key: str, value: Any, *, sync_scope: Optional[str] = None) -> None:
        k = (key or "").strip()
        if not k:
            return
        resolved_scope = resolve_kv_scope(k, sync_scope)
        payload = json.dumps(value, ensure_ascii=False)
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO kv_store(key, value_json, sync_scope, origin_site, updated_at) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, sync_scope = excluded.sync_scope, origin_site = excluded.origin_site, updated_at = excluded.updated_at
                    """,
                    (k, payload, resolved_scope, self.site_id, now),
                )
                conn.commit()
            finally:
                conn.close()
