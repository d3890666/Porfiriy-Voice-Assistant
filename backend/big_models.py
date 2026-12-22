from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import Any, Dict, List

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

logger = logging.getLogger("big_models")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _is_quota_or_rate_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(
        tok in low
        for tok in ("429", "quota", "resource_exhausted", "resourceexhausted", "rate limit", "too many requests")
    )


def _is_model_not_found_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(tok in low for tok in ("404", "not_found", "no longer available", "is not found"))


def _is_live_model(model_id: str) -> bool:
    low = (model_id or "").lower()
    return ("live" in low) or ("native-audio" in low)


class BigModelPool:
    """
    Единый серверный пул больших моделей Google Gemini с приоритетами,
    ротацией API-ключей при 429/квоте и отслеживанием состояния здоровья моделей.
    """

    BAN_DURATION_S = 4 * 3600  # 4 часа бана для нерабочей модели

    def __init__(self) -> None:
        self._health: Dict[str, Dict[str, Any]] = {}
        self._banned_until: Dict[str, float] = {}
        self._last_sweep_ts: float = 0.0
        self._db: Any = None
        self._kv_key = "big_models_health_v1"
        self._key_offset: int = 0
        self._model_rr_offset: int = 0
        self._search_grounding_disabled_until: float = 0.0

    def configure_db(self, db: Any) -> None:
        """Подключает SQLite KV и загружает сохранённые статусы и баны моделей."""
        self._db = db
        if not db:
            return
        try:
            saved = db.get_kv(self._kv_key, None)
            if isinstance(saved, dict):
                raw_health = saved.get("health")
                raw_bans = saved.get("banned_until")
                now_ts = time.time()
                if isinstance(raw_health, dict):
                    self._health = {str(k): dict(v) for k, v in raw_health.items() if isinstance(v, dict)}
                if isinstance(raw_bans, dict):
                    self._banned_until = {
                        str(k): float(v)
                        for k, v in raw_bans.items()
                        if isinstance(v, (int, float)) and float(v) > now_ts
                    }
                self._last_sweep_ts = float(saved.get("last_sweep_ts") or 0.0)
                active_bans = len(self._banned_until)
                logger.info(
                    f"[BIG-POOL] Loaded persistent health for {len(self._health)} models "
                    f"(active 4h bans: {active_bans})"
                )
        except Exception as e:
            logger.warning(f"[BIG-POOL] Failed to load persistent health: {e}")

    def _persist_state(self) -> None:
        if not self._db:
            return
        try:
            now_ts = time.time()
            active_bans = {k: v for k, v in self._banned_until.items() if v > now_ts}
            self._db.set_kv(
                self._kv_key,
                {
                    "health": self._health,
                    "banned_until": active_bans,
                    "last_sweep_ts": self._last_sweep_ts,
                },
            )
        except Exception as e:
            logger.debug(f"[BIG-POOL] Failed to persist health: {e}")

    def get_health_map(self) -> Dict[str, Dict[str, Any]]:
        now_ts = time.time()
        out: Dict[str, Dict[str, Any]] = {}
        for k, v in self._health.items():
            item = dict(v)
            ban_ts = self._banned_until.get(k, 0.0)
            item["banned"] = bool(ban_ts > now_ts)
            if ban_ts > now_ts:
                item["banned_until"] = datetime.datetime.fromtimestamp(
                    ban_ts, tz=datetime.timezone.utc
                ).replace(microsecond=0).isoformat()
            else:
                item.pop("banned_until", None)
            out[k] = item
        return out

    def unban_model(self, model_id: str = "") -> Dict[str, Any]:
        mid = str(model_id or "").strip()
        removed = []
        if mid:
            if mid in self._banned_until:
                self._banned_until.pop(mid, None)
                removed.append(mid)
            if mid in self._health:
                self._health[mid].pop("banned_until", None)
                self._health[mid]["banned"] = False
        else:
            removed = list(self._banned_until.keys())
            self._banned_until.clear()
            for entry in self._health.values():
                if isinstance(entry, dict):
                    entry.pop("banned_until", None)
                    entry["banned"] = False
        self._persist_state()
        return {"removed": removed, "health": self.get_health_map()}

    def _compute_ban_duration_s(self, error: str) -> float:
        low = (error or "").strip().lower()
        if not low:
            return 120.0
        if any(tok in low for tok in ("503", "unavailable", "high demand", "overloaded", "timeout", "timed out")):
            return 120.0
        if any(tok in low for tok in ("429", "resource_exhausted", "rate limit")):
            if any(tok in low for tok in ("daily", "per day", "rpd")):
                return float(self.BAN_DURATION_S)
            return 75.0
        if "empty response" in low:
            return 300.0
        return float(self.BAN_DURATION_S)

    def _record_health(
        self,
        model_id: str,
        ok: bool,
        latency_ms: int = 0,
        error: str = "",
        *,
        ban_on_error: bool = True,
    ) -> float:
        ban_until_iso = None
        ban_sec = 0.0
        if ok:
            self._banned_until.pop(model_id, None)
        elif ban_on_error:
            ban_sec = self._compute_ban_duration_s(error)
            ban_ts = time.time() + ban_sec
            self._banned_until[model_id] = ban_ts
            ban_until_iso = datetime.datetime.fromtimestamp(
                ban_ts, tz=datetime.timezone.utc
            ).replace(microsecond=0).isoformat()
        entry = {
            "status": "ok" if ok else "error",
            "last_latency_ms": int(latency_ms),
            "last_error": (error or "")[:240],
            "last_checked_at": _now_iso(),
        }
        if ban_until_iso:
            entry["banned_until"] = ban_until_iso
        self._health[model_id] = entry
        self._persist_state()
        return ban_sec

    def get_api_keys(self, api_key_str: str) -> List[str]:
        keys = [k.strip() for k in (api_key_str or "").split(",") if k.strip()]
        if len(keys) <= 1:
            return keys
        start = self._key_offset % len(keys)
        self._key_offset = (self._key_offset + 1) % len(keys)
        return keys[start:] + keys[:start]

    async def _call_live_model(
        self,
        model_id: str,
        api_key: str,
        prompt: str,
        *,
        system_instruction: str = "",
        enable_google_search: bool = False,
        timeout_s: float = 45.0,
    ) -> str:
        if genai is None or types is None:
            raise RuntimeError("google-genai SDK is not available")
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1alpha"})
        cfg_kwargs: Dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }
        if system_instruction:
            cfg_kwargs["system_instruction"] = system_instruction
        if enable_google_search and hasattr(types, "Tool") and hasattr(types, "GoogleSearch"):
            cfg_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
        if "extended-thinking" in (model_id or "").lower() and hasattr(types, "ThinkingConfig"):
            try:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="low")
            except Exception:
                try:
                    cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=1024)
                except Exception:
                    pass

        live_cfg = types.LiveConnectConfig(**cfg_kwargs)
        out_parts: List[str] = []

        async def _run_live() -> str:
            async with client.aio.live.connect(model=model_id, config=live_cfg) as session:
                await session.send_client_content(
                    turns=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                    turn_complete=True,
                )
                done = False
                while not done:
                    got = False
                    async for response in session.receive():
                        got = True
                        sc = getattr(response, "server_content", None)
                        if not sc:
                            continue
                        out_tr = getattr(sc, "output_transcription", None)
                        if out_tr and getattr(out_tr, "text", None):
                            out_parts.append(out_tr.text)
                        mt = getattr(sc, "model_turn", None)
                        if mt and getattr(mt, "parts", None):
                            for p in mt.parts:
                                if getattr(p, "thought", False):
                                    continue
                                if getattr(p, "text", None):
                                    out_parts.append(p.text)
                        if getattr(sc, "turn_complete", False):
                            int_st = str(getattr(sc, "interaction_status", "") or "").upper()
                            if "IN_PROGRESS" not in int_st:
                                done = True
                                break
                    if not got:
                        break
            return "".join(out_parts).strip()

        clean = await asyncio.wait_for(_run_live(), timeout=timeout_s)
        if not clean:
            raise RuntimeError(f"Live model '{model_id}' returned an empty response")
        return clean

    async def _call_single_model(
        self,
        model_id: str,
        api_key: str,
        prompt: str,
        *,
        system_instruction: str = "",
        enable_google_search: bool = False,
        timeout_s: float = 45.0,
    ) -> str:
        if _is_live_model(model_id):
            return await self._call_live_model(
                model_id,
                api_key,
                prompt,
                system_instruction=system_instruction,
                enable_google_search=enable_google_search,
                timeout_s=timeout_s,
            )

        if genai is None:
            raise RuntimeError("google-genai SDK is not available")
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        cfg = None
        if types is not None and hasattr(types, "GenerateContentConfig"):
            cfg_kwargs: Dict[str, Any] = {}
            if system_instruction:
                cfg_kwargs["system_instruction"] = system_instruction
            if enable_google_search and hasattr(types, "Tool") and hasattr(types, "GoogleSearch"):
                cfg_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
            if cfg_kwargs:
                try:
                    cfg = types.GenerateContentConfig(**cfg_kwargs)
                except Exception:
                    cfg = None

        coro = client.aio.models.generate_content(
            model=model_id,
            contents=prompt,
            config=cfg,
        )
        resp = await asyncio.wait_for(coro, timeout=timeout_s)
        text = getattr(resp, "text", None)
        if not text and getattr(resp, "candidates", None):
            parts_txt = []
            for cand in resp.candidates:
                content = getattr(cand, "content", None)
                for p in getattr(content, "parts", []) or []:
                    if getattr(p, "text", None):
                        parts_txt.append(p.text)
            text = "".join(parts_txt)
        clean = (text or "").strip()
        if not clean:
            raise RuntimeError(f"Model '{model_id}' returned an empty response")
        return clean

    async def test_model(
        self,
        model_id: str,
        api_key_str: str,
        *,
        enable_google_search: bool = False,
    ) -> Dict[str, Any]:
        mid = (model_id or "").strip()
        if not mid:
            return {"success": False, "error": "Не указана модель"}
        keys = self.get_api_keys(api_key_str)
        if not keys:
            err = "Не задан Gemini API Key"
            self._record_health(mid, False, 0, err)
            return {"success": False, "model": mid, "status": "error", "error": err, "health": self.get_health_map()}

        t0 = time.monotonic()
        last_err = ""
        test_prompt = (
            "Какая сегодня дата и какой курс доллара к рублю? Ответь одним коротким предложением."
            if enable_google_search
            else "Ответь одним словом: ОК"
        )
        test_timeout = 30.0 if enable_google_search else 20.0
        for idx, key in enumerate(keys):
            try:
                txt = await self._call_single_model(
                    mid,
                    key,
                    test_prompt,
                    enable_google_search=enable_google_search,
                    timeout_s=test_timeout,
                )
                dur = int((time.monotonic() - t0) * 1000)
                self._record_health(mid, True, dur, "")
                return {
                    "success": True,
                    "model": mid,
                    "status": "ok",
                    "latency_ms": dur,
                    "reply": txt[:140],
                    "key_index": idx + 1,
                    "health": self.get_health_map(),
                }
            except Exception as e:
                last_err = str(e)
                if _is_quota_or_rate_error(last_err) and idx + 1 < len(keys):
                    continue
                break

        dur = int((time.monotonic() - t0) * 1000)
        self._record_health(mid, False, dur, last_err)
        return {
            "success": False,
            "model": mid,
            "status": "error",
            "latency_ms": dur,
            "error": last_err,
            "health": self.get_health_map(),
        }

    async def run_text_task(
        self,
        prompt: str,
        options: Dict[str, Any],
        *,
        system_instruction: str = "",
        enable_google_search: bool = False,
        timeout_s: float = 45.0,
        preferred_model: str = "",
    ) -> Dict[str, Any]:
        pool_raw = options.get("big_models_pool") or []
        pool_candidates = [
            item
            for item in pool_raw
            if isinstance(item, dict) and item.get("enabled", True) and str(item.get("model") or "").strip()
        ]
        pool_candidates.sort(key=lambda x: int(x.get("priority", 10)))

        candidates: List[Dict[str, Any]] = []
        seen: set[str] = set()
        pref = (preferred_model or "").strip()
        if pref:
            candidates.append({"model": pref, "priority": 0})
            seen.add(pref)
        for item in pool_candidates:
            m = str(item.get("model") or "").strip()
            if m and m not in seen:
                candidates.append(item)
                seen.add(m)

        if not candidates:
            return {
                "success": False,
                "error": "Пул больших моделей пуст или отключён. Добавьте модели во вкладке «Мозг & Вейкворд».",
            }

        keys = self.get_api_keys(options.get("gemini_api_key", ""))
        if not keys:
            return {"success": False, "error": "Не задан Gemini API Key"}

        now_ts = time.time()
        alive_candidates = [
            it for it in candidates
            if now_ts >= self._banned_until.get(str(it["model"]).strip(), 0.0)
        ]
        if not alive_candidates:
            alive_candidates = candidates

        if len(alive_candidates) > 1:
            if pref and str(alive_candidates[0]["model"]).strip() == pref:
                rest = alive_candidates[1:]
                rot = self._model_rr_offset % len(rest)
                self._model_rr_offset += 1
                alive_candidates = [alive_candidates[0]] + rest[rot:] + rest[:rot]
            else:
                rot = self._model_rr_offset % len(alive_candidates)
                self._model_rr_offset += 1
                alive_candidates = alive_candidates[rot:] + alive_candidates[:rot]

        effective_search = bool(enable_google_search)
        if effective_search and time.time() < self._search_grounding_disabled_until:
            effective_search = False

        last_err = ""
        for item in alive_candidates:
            mid = str(item["model"]).strip()
            t0 = time.monotonic()
            model_err = ""
            for k_idx, key in enumerate(keys):
                try:
                    txt = await self._call_single_model(
                        mid,
                        key,
                        prompt,
                        system_instruction=system_instruction,
                        enable_google_search=effective_search,
                        timeout_s=timeout_s,
                    )
                    dur = int((time.monotonic() - t0) * 1000)
                    self._record_health(mid, True, dur, "")
                    logger.info(f"[BIG-POOL] Success via '{mid}' (prio={item.get('priority')}, {dur}ms, {len(txt)} chars)")
                    return {
                        "success": True,
                        "text": txt,
                        "model": mid,
                        "latency_ms": dur,
                    }
                except Exception as e:
                    model_err = str(e) or type(e).__name__
                    last_err = f"{mid}: {model_err}"
                    logger.warning(f"[BIG-POOL] Attempt failed on '{mid}' (key #{k_idx + 1}/{len(keys)}): {model_err}")
                    if _is_model_not_found_error(model_err):
                        break
                    if _is_quota_or_rate_error(model_err) and k_idx + 1 < len(keys):
                        continue
                    # При фатальной ошибке модели или отказе на последнем ключе переходим к следующей модели
                    break
            err_low = (model_err or "").lower()
            if effective_search and (
                _is_quota_or_rate_error(model_err)
                or "search" in err_low
                or "grounding" in err_low
            ):
                self._search_grounding_disabled_until = time.time() + 1800.0
                logger.warning(
                    f"[BIG-POOL] Google Search Grounding failed on '{mid}' ({model_err[:120]}), "
                    f"disabling grounding for 30m and retrying without grounding"
                )
                return await self.run_text_task(
                    prompt,
                    options,
                    system_instruction=system_instruction,
                    enable_google_search=False,
                    timeout_s=timeout_s,
                    preferred_model=preferred_model,
                )
            dur = int((time.monotonic() - t0) * 1000)
            ban_sec = self._record_health(mid, False, dur, model_err or last_err)
            ban_lbl = f"{int(ban_sec)}s" if ban_sec < 3600 else f"{int(round(ban_sec / 3600))}h"
            logger.warning(f"[BIG-POOL] Model '{mid}' banned for {ban_lbl} due to failure: {model_err[:120]}")

        return {
            "success": False,
            "error": f"Все большие модели из пула не ответили ({last_err})",
        }

    @staticmethod
    def _score_model_for_pool(model_id: str, strategy: str = "balanced") -> float | None:
        import re as _re
        mid = str(model_id or "").strip().lower()
        if mid.startswith("models/"):
            short = mid[7:]
        else:
            short = mid
        if not short.startswith("gemini-"):
            return None
        excluded = (
            "image", "tts", "transcribe", "translate", "live", "native-audio",
            "embedding", "lyria", "genie", "nano-banana", "robotics", "computer-use",
            "aqa", "deep-research", "decision", "antigravity", "gemma",
        )
        if any(tok in short for tok in excluded):
            return None

        m_ver = _re.search(r"gemini-(\d+(?:\.\d+)?)", short)
        ver = float(m_ver.group(1)) if m_ver else 3.0
        is_preview = any(tok in short for tok in ("preview", "-exp"))
        is_latest = short.endswith("-latest")
        is_gen4 = ver >= 4.0 or any(tok in short for tok in ("neon", "carbon", "helium", "hydrogen", "argon"))
        is_pro = "pro" in short
        is_flash_lite = "flash-lite" in short
        is_flash = ("flash" in short) and not is_flash_lite

        score = ver * 10.0
        if strategy == "smartest":
            if is_gen4:
                score += 25.0
            elif is_pro:
                score += 18.0
            elif is_flash:
                score += 10.0
            elif is_flash_lite:
                score += 2.0
        elif strategy == "fast_quota":
            if is_flash_lite:
                score += 22.0
            elif is_flash:
                score += 16.0
            elif is_gen4:
                score += 8.0
            elif is_pro:
                score += 2.0
        else:  # balanced
            if is_gen4:
                score += 16.0
            elif is_flash:
                score += 14.0
            elif is_flash_lite:
                score += 12.0
            elif is_pro:
                score += 10.0

        if is_latest:
            score += 3.0
        if is_preview:
            score -= 2.5
        return round(score, 2)

    async def auto_discover_and_build_pool(
        self,
        options: Dict[str, Any],
        *,
        available_models: List[Dict[str, Any]],
        strategy: str = "balanced",
        max_models: int = 8,
        max_candidates: int = 16,
    ) -> Dict[str, Any]:
        strat = (strategy or "balanced").strip().lower()
        if strat not in ("balanced", "smartest", "fast_quota"):
            strat = "balanced"
        limit_n = max(1, min(10, int(max_models or 8)))
        cand_n = max(limit_n, min(24, int(max_candidates or 16)))

        scored: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for entry in available_models or []:
            raw_id = str(entry.get("id") or entry.get("name") or "").strip() if isinstance(entry, dict) else str(entry or "").strip()
            if not raw_id:
                continue
            mid = raw_id if raw_id.startswith("models/") else f"models/{raw_id}"
            if mid in seen:
                continue
            seen.add(mid)
            sc = self._score_model_for_pool(mid, strat)
            if sc is None:
                continue
            scored.append({"model": mid, "score": sc})

        scored.sort(key=lambda x: (-x["score"], x["model"]))
        candidates = scored[:cand_n]

        tested: List[Dict[str, Any]] = []
        working: List[Dict[str, Any]] = []
        api_key_str = str(options.get("gemini_api_key") or "")
        for idx, cand in enumerate(candidates):
            if len(working) >= limit_n:
                break
            mid = cand["model"]
            res = await self.test_model(mid, api_key_str, enable_google_search=False)
            ok = bool(res.get("success"))
            rec = {
                "model": mid,
                "score": cand["score"],
                "ok": ok,
                "latency_ms": int(res.get("latency_ms") or 0),
                "error": "" if ok else str(res.get("error") or "")[:180],
            }
            tested.append(rec)
            if ok:
                working.append(rec)
            if idx + 1 < len(candidates) and len(working) < limit_n:
                await asyncio.sleep(1.2)

        pool = [
            {"model": item["model"], "priority": idx + 1, "enabled": True}
            for idx, item in enumerate(working[:limit_n])
        ]
        return {
            "success": bool(pool),
            "strategy": strat,
            "pool": pool,
            "working_count": len(pool),
            "tested": tested,
        }

    async def run_vision_task(
        self,
        prompt: str,
        images: List[tuple],
        options: Dict[str, Any],
        *,
        system_instruction: str = "",
        timeout_s: float = 45.0,
    ) -> Dict[str, Any]:
        """Анализ изображений (в т.ч. с эталонными фото пользователей) через не-Live модели BigModelPool."""
        if genai is None or types is None:
            return {"success": False, "error": "google-genai SDK is not available"}

        pool_raw = options.get("big_models_pool") or []
        candidates = [
            item
            for item in pool_raw
            if isinstance(item, dict)
            and item.get("enabled", True)
            and str(item.get("model") or "").strip()
            and not _is_live_model(str(item.get("model") or ""))
        ]
        candidates.sort(key=lambda x: int(x.get("priority", 10)))
        if not candidates:
            return {"success": False, "error": "В пуле больших моделей нет активных не-Live vision-моделей"}

        keys = self.get_api_keys(options.get("gemini_api_key", ""))
        if not keys:
            return {"success": False, "error": "Не задан Gemini API Key"}

        parts: List[Any] = []
        for item_img in images:
            if isinstance(item_img, tuple) and len(item_img) == 3:
                label, mime_t, raw_bytes = item_img
                if label:
                    parts.append(types.Part.from_text(text=str(label)))
                if raw_bytes:
                    parts.append(types.Part.from_bytes(data=raw_bytes, mime_type=str(mime_t or "image/jpeg")))
            elif isinstance(item_img, tuple) and len(item_img) == 2:
                label, img_bytes = item_img
                if label:
                    parts.append(types.Part.from_text(text=str(label)))
                if img_bytes:
                    parts.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))
            elif isinstance(item_img, (bytes, bytearray)) and item_img:
                parts.append(types.Part.from_bytes(data=bytes(item_img), mime_type="image/jpeg"))
        parts.append(types.Part.from_text(text=(prompt or "Опиши, что на изображении.")))

        now_ts = time.time()
        alive = [it for it in candidates if now_ts >= self._banned_until.get(str(it["model"]).strip(), 0.0)]
        if not alive:
            alive = candidates

        last_err = ""
        for item in alive:
            mid = str(item["model"]).strip()
            t0 = time.monotonic()
            model_err = ""
            for k_idx, key in enumerate(keys):
                try:
                    client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
                    cfg = (
                        types.GenerateContentConfig(system_instruction=system_instruction)
                        if system_instruction
                        else None
                    )
                    resp = await asyncio.wait_for(
                        client.aio.models.generate_content(model=mid, contents=parts, config=cfg),
                        timeout=timeout_s,
                    )
                    text = getattr(resp, "text", None) or ""
                    clean = text.strip()
                    if not clean:
                        raise RuntimeError(f"Vision model '{mid}' returned an empty response")
                    dur = int((time.monotonic() - t0) * 1000)
                    self._record_health(mid, True, dur, "")
                    logger.info(f"[BIG-POOL] Vision success via '{mid}' ({dur}ms, {len(clean)} chars)")
                    return {"success": True, "text": clean, "model": mid, "latency_ms": dur}
                except Exception as e:
                    model_err = str(e)
                    last_err = f"{mid}: {e}"
                    logger.warning(f"[BIG-POOL] Vision attempt failed on '{mid}' (key #{k_idx + 1}/{len(keys)}): {e}")
                    if _is_model_not_found_error(model_err):
                        break
                    if _is_quota_or_rate_error(model_err) and k_idx + 1 < len(keys):
                        continue
                    break
            dur = int((time.monotonic() - t0) * 1000)
            self._record_health(mid, False, dur, model_err or last_err)
            logger.warning(f"[BIG-POOL] Vision model '{mid}' banned for 4h due to failure: {model_err[:120]}")

        return {"success": False, "error": f"Vision-модели пула не ответили ({last_err})"}

    async def run_health_check_once(
        self,
        options: Dict[str, Any],
        refresh_models_cb: Any = None,
    ) -> Dict[str, Any]:
        """Периодическая проверка всех активных моделей пула и бан нерабочих на 4 часа."""
        if refresh_models_cb is not None:
            try:
                await refresh_models_cb()
            except Exception as e_ref:
                logger.debug(f"[BIG-POOL] Model catalog refresh note: {e_ref}")

        api_key_str = str(options.get("gemini_api_key") or "").strip()
        if not api_key_str:
            return {"ok": 0, "banned": 0, "skipped": "no_api_key"}

        models_to_check: List[str] = []
        seen: set[str] = set()
        for item in (options.get("big_models_pool") or []):
            if isinstance(item, dict) and item.get("enabled", True):
                m = str(item.get("model") or "").strip()
                if m and m not in seen:
                    seen.add(m)
                    models_to_check.append(m)
        ws_m = str(options.get("web_search_model") or "").strip()
        if ws_m and ws_m not in seen:
            seen.add(ws_m)
            models_to_check.append(ws_m)

        ok_cnt = 0
        ban_cnt = 0
        for mid in models_to_check:
            try:
                res = await self.test_model(mid, api_key_str, enable_google_search=False)
                if res.get("success"):
                    ok_cnt += 1
                else:
                    ban_cnt += 1
            except Exception as e_chk:
                self._record_health(mid, False, 0, str(e_chk))
                ban_cnt += 1

        self._last_sweep_ts = time.time()
        self._persist_state()
        logger.info(f"[BIG-POOL] Periodic 4h health-check done: checked={len(models_to_check)}, ok={ok_cnt}, banned={ban_cnt}")
        return {"checked": len(models_to_check), "ok": ok_cnt, "banned": ban_cnt}

    async def start_periodic_health_check(
        self,
        options_cb: Any,
        refresh_models_cb: Any = None,
        interval_s: float = 4 * 3600,
    ) -> None:
        """Фоновая задача: каждые 4 часа проверяет здоровье моделей и банит нерабочие на 4 часа."""
        await asyncio.sleep(60)
        while True:
            try:
                if time.time() - self._last_sweep_ts >= interval_s:
                    opts = options_cb() if callable(options_cb) else {}
                    await self.run_health_check_once(opts, refresh_models_cb=refresh_models_cb)
                sleep_for = max(60.0, min(interval_s, (self._last_sweep_ts + interval_s) - time.time()))
            except asyncio.CancelledError:
                break
            except Exception as e_loop:
                logger.warning(f"[BIG-POOL] Periodic health-check error: {e_loop}")
                sleep_for = 1800.0
            await asyncio.sleep(sleep_for)


big_model_pool_singleton = BigModelPool()
