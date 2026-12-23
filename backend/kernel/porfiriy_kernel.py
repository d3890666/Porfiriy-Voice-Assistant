"""Unified 2-Model Entry Point (`PorfiriyKernel.run_turn`) for Porfiriy Voice Assistant.

Every request — from Yandex Station, Wear OS Watch, Telegram, Cross-Home Cluster Delegation,
Scheduled AI Jobs, or Debug HTTP — can enter through `PorfiriyKernel.run_turn(TurnRequest)`.
Strictly uses Gemini Live API WebSocket (`bidiGenerateContent`, `response_modalities=["AUDIO"]`)
with automatic Live fallback model switching, unified `CapabilityRegistry` execution, multimodal
`FunctionResponse.parts` + `send_client_content` fallback, and `BigModelPool` delegation.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from google.genai import types

from config import DEFAULT_GEMINI_MODEL, get_active_api_key, get_options
from gemini_client import (
    GeminiProxyClient,
    build_function_response_with_media,
    send_live_media_via_client_content,
)
from prompt_builder import build_live_history_turns, build_system_prompt, format_dialogue_context_block
from text_formatter import format_reply_text

logger = logging.getLogger("Porfiriy.Kernel")

_MARKETPLACE_PREFIXES = ("ozon_", "avito_", "wb_", "yandex_", "dns_", "citilink_", "lamoda_")


@dataclass
class TurnRequest:
    """Normalized multimodal turn input from any channel."""

    channel: str = "generic"
    user_text: str = ""
    audio_wav_bytes: Optional[bytes] = None
    audio_pcm16_16k: Optional[bytes] = None
    media_parts: List[Tuple[str, bytes]] = field(default_factory=list)  # [(mime_type, raw_bytes)]
    history_messages: List[Dict[str, Any]] = field(default_factory=list)
    history_include_sender: bool = False
    history_fallback_header: str = "### RECENT DIALOGUE:"
    compact_plugins: bool = True
    enable_google_search: Optional[bool] = False
    timeout_s: float = 500.0
    device: Optional[Dict[str, Any]] = None
    area_name: str = ""
    speaker_user_id: Optional[str] = None
    speaker_name: str = ""
    speaker_verified: bool = False
    extra_context: str = ""
    allow_cluster_delegate: bool = True
    allowed_tools: Optional[Set[str]] = None
    apply_russian_itn: bool = True
    collect_audio_pcm: bool = False
    preferred_model: str = ""
    thinking_level: Optional[str] = None
    chrome_semaphore: Optional[asyncio.Semaphore] = None
    on_audio_chunk: Optional[Callable[[bytes], Awaitable[None]]] = None
    on_output_text_delta: Optional[Callable[[str], Awaitable[None]]] = None
    on_input_transcript: Optional[Callable[[str], Awaitable[None]]] = None
    on_tool_call: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None
    should_terminate_after_tool: Optional[Callable[[str, Dict[str, Any], Any, int], bool]] = None


@dataclass
class TurnResult:
    """Normalized result produced by `PorfiriyKernel.run_turn`."""

    status: str = "ok"
    reply_text: str = ""
    raw_reply_text: str = ""
    input_transcript: str = ""
    audio_pcm_24k: bytes = b""
    captured_images: List[bytes] = field(default_factory=list)
    tool_executed: bool = False
    executed_tools: List[Dict[str, Any]] = field(default_factory=list)
    early_terminated: bool = False
    dialogue_mode_cmd: str = ""
    turn_state: Dict[str, Any] = field(default_factory=dict)
    model_used: str = ""
    error: str = ""


class PorfiriyKernel:
    """Single-entry 2-model execution engine (Gemini Live dispatcher + CapabilityRegistry + BigModelPool)."""

    def __init__(
        self,
        *,
        ha_api: Any = None,
        tool_executor: Any = None,
        options_callback: Optional[Callable[[], Dict[str, Any]]] = None,
        client_cls: Any = None,
    ):
        self.ha_api = ha_api
        self.tool_executor = tool_executor
        self.options_callback = options_callback or get_options
        self.client_cls = client_cls  # optional override for dependency injection / testing
        self._default_chrome_sem = asyncio.Semaphore(1)

    def configure(
        self,
        *,
        ha_api: Any,
        tool_executor: Any,
        options_callback: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.ha_api = ha_api
        self.tool_executor = tool_executor
        if options_callback is not None:
            self.options_callback = options_callback

    def _candidate_live_models(self, options: Dict[str, Any], preferred_model: str = "") -> List[str]:
        primary = (preferred_model or options.get("gemini_model") or DEFAULT_GEMINI_MODEL).strip()
        fallback = str(options.get("gemini_fallback_model") or "").strip()
        models = [primary]
        if fallback and fallback not in models:
            models.append(fallback)
        return models

    async def run_single_shot_live(
        self,
        parts: List[Any],
        options: Dict[str, Any],
        *,
        system_instruction: str = "",
        collect_audio: bool = False,
        collect_text: bool = True,
        timeout_s: float = 18.0,
        preferred_model: str = "",
    ) -> Dict[str, Any]:
        """Single-shot Gemini Live API WebSocket helper (no tools) for TTS synthesis & multimodal verification.

        Strictly uses `bidiGenerateContent` (`response_modalities=["AUDIO"]`) with `gemini_model` ->
        `gemini_fallback_model` failover.
        """
        from google import genai

        opts = options or {}
        api_key = get_active_api_key(str(opts.get("gemini_api_key") or "").strip())
        if not api_key:
            return {"status": "error", "text": "", "audio_pcm_24k": b"", "model_used": "", "error": "Gemini API key is missing"}

        voice_name = str(opts.get("voice_name") or "Charon")
        cfg_kwargs: Dict[str, Any] = {
            "response_modalities": ["AUDIO"],
        }
        if collect_audio:
            cfg_kwargs["speech_config"] = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
                )
            )
        if collect_text:
            cfg_kwargs["output_audio_transcription"] = types.AudioTranscriptionConfig()
        if system_instruction:
            cfg_kwargs["system_instruction"] = types.Content(parts=[types.Part(text=system_instruction)])

        live_cfg = types.LiveConnectConfig(**cfg_kwargs)
        client = genai.Client(http_options={"api_version": "v1alpha"}, api_key=api_key)
        candidates = self._candidate_live_models(opts, preferred_model)
        last_err = ""

        for m_name in candidates:
            live_model = m_name if m_name.startswith("models/") else f"models/{m_name}"
            try:
                async def _run_one() -> Tuple[str, bytes]:
                    txt_buf: List[str] = []
                    pcm_buf = bytearray()
                    async with client.aio.live.connect(model=live_model, config=live_cfg) as session:
                        await session.send_client_content(
                            turns=[types.Content(role="user", parts=parts)],
                            turn_complete=True,
                        )
                        async for resp in session.receive():
                            sc = getattr(resp, "server_content", None)
                            if not sc:
                                continue
                            if collect_text:
                                ot = getattr(sc, "output_transcription", None)
                                if ot and getattr(ot, "text", None):
                                    txt_buf.append(ot.text)
                            if collect_audio:
                                mt = getattr(sc, "model_turn", None)
                                if mt and getattr(mt, "parts", None):
                                    for part in mt.parts:
                                        idata = getattr(part, "inline_data", None)
                                        if idata and getattr(idata, "data", None):
                                            pcm_buf.extend(idata.data)
                            if getattr(sc, "turn_complete", False) or getattr(sc, "generation_complete", False):
                                break
                    return "".join(txt_buf).strip(), bytes(pcm_buf)

                txt_out, pcm_out = await asyncio.wait_for(_run_one(), timeout=timeout_s)
                if (collect_audio and pcm_out) or (collect_text and txt_out):
                    return {
                        "status": "ok",
                        "text": txt_out,
                        "audio_pcm_24k": pcm_out,
                        "model_used": live_model,
                        "error": "",
                    }
            except Exception as exc:
                last_err = str(exc)
                logger.warning(f"[KERNEL] run_single_shot_live failed on {live_model}: {exc}")

        return {"status": "error", "text": "", "audio_pcm_24k": b"", "model_used": "", "error": last_err or "empty live response"}

    async def execute_live_tool_batch(
        self,
        session: Any,
        calls: List[Any],
        opts: Dict[str, Any],
        *,
        tool_executor: Any = None,
        device: Optional[Dict[str, Any]] = None,
        turn_state: Optional[Dict[str, Any]] = None,
        user_query: str = "",
        on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
        on_tool_call: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
        on_tool_result: Optional[Callable[[str, Dict[str, Any], Any], Awaitable[None]]] = None,
        allowed_tools: Optional[Set[str]] = None,
        chrome_semaphore: Optional[asyncio.Semaphore] = None,
        send_lock: Optional[asyncio.Lock] = None,
        tag: str = "KERNEL",
        should_terminate_after_tool: Optional[Callable[[str, Dict[str, Any], Any, int], bool]] = None,
        captured_images_out: Optional[List[bytes]] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """Executes a Live API `tool_call.function_calls` batch with unified `chrome_semaphore`,
        multimodal `FunctionResponse.parts` attachment, and automatic `send_client_content` fallback.

        Returns `(executed_tools_records, early_terminated)`.
        """
        te = tool_executor or self.tool_executor
        chrome_sem = chrome_semaphore or self._default_chrome_sem
        t_state = turn_state if turn_state is not None else {}

        fn_resps: List[Any] = []
        fallback_media_batches: List[Tuple[List[bytes], List[Any]]] = []
        executed_records: List[Dict[str, Any]] = []
        fast_done = False

        call_media_holder: Dict[str, Optional[Tuple[List[bytes], List[Any]]]] = {"data": None}

        async def _on_media(frames_list, ref_list):
            f_copy = list(frames_list or [])
            r_copy = list(ref_list or [])
            if f_copy and captured_images_out is not None:
                captured_images_out.extend(f_copy)
            call_media_holder["data"] = (f_copy, r_copy)
            return True

        total_calls = len(calls)
        for call in calls:
            call_args = dict(call.args) if call.args else {}
            call_media_holder["data"] = None
            if on_tool_call:
                await on_tool_call(call.name, call_args)

            if allowed_tools is not None and call.name not in allowed_tools:
                res: Any = {
                    "status": "error",
                    "error": f"Инструмент '{call.name}' не разрешён для этой фоновой задачи",
                }
            else:
                is_mkt = call.name in ("compare_prices", "compare_verify_offer") or call.name.startswith(
                    _MARKETPLACE_PREFIXES
                )
                if is_mkt:
                    async with chrome_sem:
                        res = await te.execute(
                            call.name,
                            call_args,
                            opts,
                            dev=device,
                            turn_state=t_state,
                            user_query=user_query,
                            on_progress=on_progress,
                            on_media=_on_media,
                        )
                else:
                    res = await te.execute(
                        call.name,
                        call_args,
                        opts,
                        dev=device,
                        turn_state=t_state,
                        user_query=user_query,
                        on_progress=on_progress,
                        on_media=_on_media,
                    )
                executed_records.append({"name": call.name, "args": call_args, "result": res})
                if on_tool_result:
                    await on_tool_result(call.name, call_args, res)

                if should_terminate_after_tool and should_terminate_after_tool(call.name, call_args, res, total_calls):
                    fast_done = True

                cm = call_media_holder["data"]
                if cm and (cm[0] or cm[1]):
                    fr, attached = build_function_response_with_media(call.id, call.name, res, cm[0], cm[1])
                    if attached:
                        logger.info(
                            f"[{tag}] Attached {len(cm[0])} frame(s) + {len(cm[1])} ref(s) "
                            f"into FunctionResponse.parts for {call.name}"
                        )
                        fallback_media_batches.append(cm)
                    else:
                        if send_lock is not None:
                            async with send_lock:
                                await send_live_media_via_client_content(session, cm[0], cm[1], tag=tag)
                        else:
                            await send_live_media_via_client_content(session, cm[0], cm[1], tag=tag)
                    fn_resps.append(fr)
                    continue

            fn_resps.append(types.FunctionResponse(id=call.id, name=call.name, response=res))

        if fast_done or not fn_resps:
            return executed_records, fast_done

        async def _send_resps() -> None:
            try:
                await session.send_tool_response(function_responses=fn_resps)
            except Exception as e_tr:
                if fallback_media_batches:
                    logger.warning(f"[{tag}] FunctionResponse.parts rejected ({e_tr}); falling back to send_client_content")
                    for f_list, r_list in fallback_media_batches:
                        await send_live_media_via_client_content(session, f_list, r_list, tag=tag)
                    plain_resps = [
                        types.FunctionResponse(id=fr.id, name=fr.name, response=fr.response) for fr in fn_resps
                    ]
                    await session.send_tool_response(function_responses=plain_resps)
                else:
                    raise

        if send_lock is not None:
            async with send_lock:
                await _send_resps()
        else:
            await _send_resps()
        return executed_records, False

    @staticmethod
    def is_quota_error(err: Exception) -> bool:
        msg = str(err or "").lower()
        return (
            "exceeded your current quota" in msg
            or "resource_exhausted" in msg
            or ("quota" in msg and ("1011" in msg or "429" in msg or "billing" in msg))
        )

    async def run_turn(self, req: TurnRequest, options: Optional[Dict[str, Any]] = None) -> TurnResult:
        opts = options if options is not None else (self.options_callback() if self.options_callback else {})
        api_key = get_active_api_key(opts.get("gemini_api_key", ""))
        if not api_key:
            return TurnResult(status="error", error="Gemini API key is not configured")
        if not self.tool_executor:
            return TurnResult(status="error", error="ToolExecutor is not configured on PorfiriyKernel")

        system_prompt = await build_system_prompt(
            opts,
            self.ha_api,
            dev=req.device,
            area_name=req.area_name,
            mode="satellite",
            extra_context=req.extra_context,
            compact_plugins=req.compact_plugins,
        )

        candidates = self._candidate_live_models(opts, req.preferred_model)
        last_err: Optional[Exception] = None
        for idx, model_id in enumerate(candidates):
            try:
                return await self._execute_on_live_model(req, opts, api_key, system_prompt, model_id)
            except Exception as exc:
                if self.is_quota_error(exc):
                    logger.error(f"[KERNEL] Gemini API quota exceeded on '{model_id}': {exc}")
                    return TurnResult(status="quota_exceeded", error=str(exc), model_used=model_id)
                if idx == 0 and req.history_messages:
                    logger.warning(
                        f"[KERNEL] Multi-turn Live failed on '{model_id}' ({exc}); retrying with single-turn text context fallback..."
                    )
                    fb_block = format_dialogue_context_block(
                        req.history_messages,
                        header=req.history_fallback_header,
                        include_sender=req.history_include_sender,
                    )
                    fb_prompt = f"{system_prompt}\n\n{fb_block}" if fb_block else system_prompt
                    try:
                        return await self._execute_on_live_model(
                            req, opts, api_key, fb_prompt, model_id, use_history_turns=False
                        )
                    except Exception as exc2:
                        if self.is_quota_error(exc2):
                            return TurnResult(status="quota_exceeded", error=str(exc2), model_used=model_id)
                        exc = exc2
                last_err = exc
                if idx + 1 < len(candidates):
                    logger.warning(
                        f"[KERNEL] Live model '{model_id}' failed ({exc}); switching to fallback Live model '{candidates[idx + 1]}'"
                    )
                else:
                    logger.error(f"[KERNEL] Live turn failed on '{model_id}': {exc}")

        return TurnResult(status="error", error=str(last_err or "Live session failed"))

    async def _execute_on_live_model(
        self,
        req: TurnRequest,
        opts: Dict[str, Any],
        api_key: str,
        system_prompt: str,
        model_id: str,
        *,
        use_history_turns: bool = True,
    ) -> TurnResult:
        # Resolve GeminiProxyClient dynamically so `patch("gemini_client.GeminiProxyClient", ...)` works seamlessly
        import gemini_client as gc_mod
        proxy_cls = self.client_cls or gc_mod.GeminiProxyClient

        enable_gs = opts.get("enable_google_search", True) if req.enable_google_search is None else bool(req.enable_google_search)
        proxy = proxy_cls(
            api_key=api_key,
            system_prompt=system_prompt,
            ha_api=self.ha_api,
            voice_name=opts.get("voice_name", "Charon"),
            model=model_id,
            enable_google_search=enable_gs,
            response_modalities=["AUDIO"],
            manual_vad=True,
            thinking_level=req.thinking_level,
        )

        output_parts: List[str] = []
        input_tr_parts: List[str] = []
        audio_chunks: List[bytes] = []
        captured_images: List[bytes] = []
        executed_tools: List[Dict[str, Any]] = []
        early_terminated = False
        turn_state: Dict[str, Any] = {
            "tool_executed": False,
            "playback_changed": False,
            "allow_cluster_delegate": req.allow_cluster_delegate,
            "speaker": {
                "user_id": req.speaker_user_id or "",
                "user_name": req.speaker_name or "",
                "confident": bool(req.speaker_verified or req.speaker_user_id),
            },
        }

        call_media_holder: Dict[str, Optional[Tuple[List[bytes], List[Any]]]] = {"data": None}

        async def _on_media(frames_list, ref_list):
            f_copy = list(frames_list or [])
            r_copy = list(ref_list or [])
            if f_copy:
                captured_images.extend(f_copy)
            call_media_holder["data"] = (f_copy, r_copy)
            return True

        chrome_sem = req.chrome_semaphore or self._default_chrome_sem

        async with proxy.connect() as session:
            # Build user parts (multimodal attachments + text / WAV / PCM)
            user_parts: List[Any] = []
            for mime_t, raw_b in req.media_parts:
                user_parts.append(types.Part.from_bytes(data=raw_b, mime_type=mime_t))
            if req.audio_wav_bytes:
                user_parts.append(types.Part.from_bytes(data=req.audio_wav_bytes, mime_type="audio/wav"))
            if req.user_text:
                user_parts.append(types.Part.from_text(text=req.user_text))

            if use_history_turns and req.history_messages and user_parts:
                turns = build_live_history_turns(
                    req.history_messages,
                    types.Content(role="user", parts=user_parts),
                    include_sender=req.history_include_sender,
                )
                await session.send_client_content(turns=turns, turn_complete=True)
            elif user_parts:
                await session.send_client_content(
                    turns=[types.Content(role="user", parts=user_parts)],
                    turn_complete=True,
                )
            elif req.audio_pcm16_16k:
                await session.send_realtime_input(activity_start=types.ActivityStart())
                await session.send_realtime_input(
                    audio=types.Blob(data=req.audio_pcm16_16k, mime_type="audio/pcm;rate=16000")
                )
                await session.send_realtime_input(activity_end=types.ActivityEnd())
            else:
                return TurnResult(status="error", error="Empty TurnRequest")

            async def _consume() -> None:
                nonlocal early_terminated
                turn_done = False
                waiting_for_tool_reply = False

                while not turn_done:
                    got_any = False
                    async for response in session.receive():
                        got_any = True
                        sc_pre = getattr(response, "server_content", None)
                        if sc_pre:
                            in_tr = getattr(sc_pre, "input_transcription", None)
                            if in_tr and getattr(in_tr, "text", None):
                                input_tr_parts.append(in_tr.text)
                                if req.on_input_transcript:
                                    await req.on_input_transcript(in_tr.text)

                        if response.tool_call:
                            calls = list(response.tool_call.function_calls or [])
                            effective_query = req.user_text or "".join(input_tr_parts).strip()
                            batch_recs, fast_done = await self.execute_live_tool_batch(
                                session,
                                calls,
                                opts,
                                device=req.device,
                                turn_state=turn_state,
                                user_query=effective_query,
                                on_progress=req.on_progress,
                                on_tool_call=req.on_tool_call,
                                allowed_tools=req.allowed_tools,
                                chrome_semaphore=chrome_sem,
                                tag=req.channel.upper(),
                                should_terminate_after_tool=req.should_terminate_after_tool,
                                captured_images_out=captured_images,
                            )
                            executed_tools.extend(batch_recs)
                            if fast_done:
                                early_terminated = True
                                turn_done = True
                                break
                            waiting_for_tool_reply = True
                            continue

                        sc = getattr(response, "server_content", None)
                        if sc:
                            out_tr = getattr(sc, "output_transcription", None)
                            if out_tr and getattr(out_tr, "text", None):
                                waiting_for_tool_reply = False
                                output_parts.append(out_tr.text)
                                if req.on_output_text_delta:
                                    await req.on_output_text_delta(out_tr.text)

                            mt = getattr(sc, "model_turn", None)
                            if mt and getattr(mt, "parts", None):
                                for part in mt.parts:
                                    inl = getattr(part, "inline_data", None)
                                    if inl and getattr(inl, "data", None):
                                        waiting_for_tool_reply = False
                                        if req.collect_audio_pcm:
                                            audio_chunks.append(inl.data)
                                        if req.on_audio_chunk:
                                            await req.on_audio_chunk(inl.data)
                                    elif getattr(part, "text", None) and not getattr(part, "thought", False):
                                        waiting_for_tool_reply = False
                                        output_parts.append(part.text)
                                        if req.on_output_text_delta:
                                            await req.on_output_text_delta(part.text)

                            if getattr(sc, "turn_complete", False):
                                int_st = str(getattr(sc, "interaction_status", "") or "").upper()
                                if "IN_PROGRESS" not in int_st:
                                    if waiting_for_tool_reply:
                                        waiting_for_tool_reply = False
                                        continue
                                    turn_done = True
                                    break
                    if not got_any:
                        break

            try:
                await asyncio.wait_for(_consume(), timeout=req.timeout_s)
            except Exception as consume_exc:
                if turn_state.get("card_sent_in_same_chat"):
                    logger.info(
                        f"[KERNEL] Live session closed ({consume_exc}) after card already sent to same chat; "
                        "finishing turn cleanly without retry"
                    )
                    early_terminated = True
                else:
                    raise

        raw_reply = "".join(output_parts).strip()
        final_reply = raw_reply
        if req.apply_russian_itn and raw_reply:
            try:
                final_reply = await format_reply_text(raw_reply, opts)
            except Exception:
                final_reply = raw_reply

        return TurnResult(
            status="ok",
            reply_text=final_reply,
            raw_reply_text=raw_reply,
            input_transcript="".join(input_tr_parts).strip(),
            audio_pcm_24k=b"".join(audio_chunks),
            captured_images=captured_images,
            tool_executed=bool(turn_state.get("tool_executed") or executed_tools),
            executed_tools=executed_tools,
            early_terminated=early_terminated,
            dialogue_mode_cmd=str(turn_state.get("dialogue_mode_cmd") or ""),
            turn_state=turn_state,
            model_used=model_id,
        )


porfiriy_kernel_singleton = PorfiriyKernel()
