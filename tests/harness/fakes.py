import asyncio
import base64
import json
import math
import os
import struct
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from aiohttp import web
from google.genai import types

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def make_sine_pcm16(freq_hz: float = 440.0, duration_s: float = 1.2, sr: int = 16000, amp: float = 0.4) -> bytes:
    n = int(sr * duration_s)
    samples = [
        max(-32767, min(32767, int(32767.0 * amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *samples)


# Minimal valid 1x1 JPEG bytes
MINIMAL_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000ffdb004300030202030202030303030403030405"
    "0805050404050a070706080c0a0c0c0b0a0b0b0d0e12100d0e110e0b0b1016101113141515150c0f"
    "171816141812141514ffc0000b080001000101011100ffc400140001000000000000000000000000"
    "00000008ffc40014100100000000000000000000000000000000ffda0008010100003f007f00ffd9"
)


class ScriptedLiveSession:
    """Deterministic fake Gemini Live WebSocket session (`bidiGenerateContent`)."""

    def __init__(self, script_steps: List[Dict[str, Any]], fail_first_multimodal_tool_resp: bool = False):
        self.script_steps = list(script_steps)
        self.fail_first_multimodal_tool_resp = fail_first_multimodal_tool_resp
        self._multimodal_failed_once = False
        self.realtime_inputs: List[Any] = []
        self.client_contents: List[Any] = []
        self.tool_responses: List[Any] = []
        self._step_gate = asyncio.Event()
        self._step_gate.set()  # allow initial emission once input arrives or immediately if configured
        self._input_ready = asyncio.Event()

    async def send_realtime_input(self, **kwargs):
        self.realtime_inputs.append(kwargs)
        # ActivityEnd or audio marks input ready
        if kwargs.get("activity_end") is not None or kwargs.get("audio_stream_end"):
            self._input_ready.set()
        elif kwargs.get("audio") is not None and any(s.get("trigger_on_first_audio") for s in self.script_steps):
            self._input_ready.set()

    async def send_client_content(self, **kwargs):
        self.client_contents.append(kwargs)
        if kwargs.get("turn_complete", True):
            self._input_ready.set()

    async def send_tool_response(self, *, function_responses):
        if self.fail_first_multimodal_tool_resp and not self._multimodal_failed_once:
            for fr in function_responses:
                if getattr(fr, "parts", None):
                    self._multimodal_failed_once = True
                    raise RuntimeError("Simulated Live model rejecting multimodal FunctionResponse.parts")
        self.tool_responses.append(function_responses)
        self._step_gate.set()

    async def receive(self):
        await asyncio.wait_for(self._input_ready.wait(), timeout=5.0)
        while self.script_steps:
            await asyncio.wait_for(self._step_gate.wait(), timeout=5.0)
            step = self.script_steps.pop(0)

            if "input_transcript" in step:
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        input_transcription=types.Transcription(text=step["input_transcript"])
                    )
                )

            if "tool_calls" in step:
                self._step_gate.clear()
                fcs = [
                    types.FunctionCall(
                        id=tc.get("id", f"call_{i}"),
                        name=tc["name"],
                        args=tc.get("args", {}),
                    )
                    for i, tc in enumerate(step["tool_calls"])
                ]
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=fcs))
                continue

            if "audio_pcm" in step:
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        model_turn=types.Content(
                            role="model",
                            parts=[types.Part(inline_data=types.Blob(data=step["audio_pcm"], mime_type="audio/pcm;rate=24000"))],
                        )
                    )
                )

            if "output_transcript" in step:
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        output_transcription=types.Transcription(text=step["output_transcript"])
                    )
                )

            if step.get("turn_complete", True):
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(turn_complete=True, generation_complete=True)
                )
                if not self.script_steps:
                    self._input_ready.clear()
                    break


class FakeGeminiClientFactory:
    """Captures all GeminiProxyClient instantiations and yields ScriptedLiveSession instances."""

    def __init__(self):
        self.created_clients: List[Dict[str, Any]] = []
        self.sessions_queue: List[ScriptedLiveSession] = []

    def enqueue_session(self, steps: List[Dict[str, Any]], fail_first_multimodal_tool_resp: bool = False) -> ScriptedLiveSession:
        sess = ScriptedLiveSession(steps, fail_first_multimodal_tool_resp=fail_first_multimodal_tool_resp)
        self.sessions_queue.append(sess)
        return sess

    def make_client_class(self):
        factory = self

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                self.init_args = args
                self.init_kwargs = kwargs
                factory.created_clients.append({"args": args, "kwargs": kwargs})

            @asynccontextmanager
            async def connect(self):
                if not factory.sessions_queue:
                    sess = ScriptedLiveSession([{"output_transcript": "Ок.", "audio_pcm": make_sine_pcm16(duration_s=0.1, sr=24000), "turn_complete": True}])
                else:
                    sess = factory.sessions_queue.pop(0)
                yield sess

        return _FakeClient


class FakeHomeAssistantAPI:
    """Stateful in-memory Home Assistant Core & Music Assistant simulator."""

    def __init__(self):
        self.states: Dict[str, Dict[str, Any]] = {
            "light.kitchen": {"entity_id": "light.kitchen", "state": "off", "attributes": {"friendly_name": "Свет на кухне"}},
            "media_player.station_living": {
                "entity_id": "media_player.station_living",
                "state": "idle",
                "attributes": {"friendly_name": "Колонка Гостиная", "volume_level": 0.40},
            },
            "media_player.tv_bedroom": {
                "entity_id": "media_player.tv_bedroom",
                "state": "playing",
                "attributes": {"friendly_name": "ТВ Спальня", "volume_level": 0.50},
            },
            "select.cam_living_ptz": {
                "entity_id": "select.cam_living_ptz",
                "state": "Диван",
                "attributes": {"friendly_name": "PTZ Гостиная", "options": ["Диван", "Окно", "Дверь"]},
            },
            "camera.living_room": {
                "entity_id": "camera.living_room",
                "state": "idle",
                "attributes": {"friendly_name": "Камера Гостиная"},
            },
            "switch.intercom_open": {
                "entity_id": "switch.intercom_open",
                "state": "off",
                "attributes": {"friendly_name": "Открыть домофон"},
            },
            "sensor.living_temp": {
                "entity_id": "sensor.living_temp",
                "state": "23.5",
                "attributes": {"friendly_name": "Температура", "unit_of_measurement": "°C"},
            },
            "device_tracker.denis_phone": {
                "entity_id": "device_tracker.denis_phone",
                "state": "home",
                "attributes": {"friendly_name": "Телефон Дениса"},
            },
        }
        self.service_calls: List[Dict[str, Any]] = []
        self.arrivals_response: Dict[str, Any] = {
            "stop_name": "Улица Академика Янгеля",
            "arrivals": [
                {"route": "683", "minutes": 3},
                {"route": "683", "minutes": 14},
                {"route": "м95", "minutes": 5},
            ],
        }
        self.keenetic_groups: Dict[str, List[str]] = {"vpn_ai": ["openai.com"]}
        self.ma_play_AutoStart: bool = True

    async def get_states(self):
        return list(self.states.values())

    async def get_entity_state(self, entity_id: str):
        return self.states.get(entity_id)

    async def get_playing_media_players(self):
        return [s for s in self.states.values() if s["entity_id"].startswith("media_player.") and s["state"] == "playing"]

    async def get_media_players(self):
        return [s for s in self.states.values() if s["entity_id"].startswith("media_player.")]

    async def get_areas(self):
        return [{"area_id": "living_room", "name": "Гостиная"}, {"area_id": "kitchen", "name": "Кухня"}]

    async def get_device_area_name(self, mac: str):
        return "Гостиная"

    async def get_media_player_areas(self):
        return {"media_player.station_living": "Гостиная", "media_player.tv_bedroom": "Спальня"}

    async def get_entities_prompt(self):
        return "- light.kitchen (Свет на кухне, state=off, area=Кухня)\n- media_player.station_living (Колонка Гостиная, state=idle, vol=40%)"

    async def get_filtered_entities(self, allowed_domains=None):
        return list(self.states.values())

    async def get_data_actions_prompt(self):
        return "- moscow_transport.get_arrivals (returns bus arrivals)"

    async def get_exposed_entities_metadata(self):
        return {k: {"area_name": "Гостиная", "exposed": True} for k in self.states}

    async def get_config_entries(self, domain: Optional[str] = None):
        entries = [
            {"entry_id": "keenetic_entry_1", "domain": "keenetic_api", "title": "Keenetic Ultra"},
            {"entry_id": "ma_entry_1", "domain": "music_assistant", "title": "Music Assistant"},
        ]
        if domain:
            return [e for e in entries if e["domain"] == domain]
        return entries

    async def call_service(self, domain: str, service: str, service_data: Optional[Dict[str, Any]] = None):
        res = await self.call_ha_action(domain, service, service_data or {})
        return res.get("success", True)

    async def call_service_ws(self, domain: str, service: str, service_data: Optional[Dict[str, Any]] = None, return_response: bool = False):
        return await self.call_ha_action(domain, service, service_data or {})

    async def call_ha_action(self, domain: str, service: str, service_data: Optional[Dict[str, Any]] = None):
        data = dict(service_data or {})
        self.service_calls.append({"domain": domain, "service": service, "data": data})
        eid = data.get("entity_id")

        if domain == "moscow_transport" and service == "get_arrivals":
            return {"success": True, "response": self.arrivals_response}
        if domain == "moscow_transport" and service == "wake_up":
            return {"success": True, "response": {"status": "awake"}}
        if domain in ("keenetic_api", "keenetic_ndms2", "keenetic") and service in ("request_api", "rci"):
            ep = data.get("endpoint", "")
            method = str(data.get("method", "GET")).upper()
            if "object-group/fqdn" in ep and method == "GET":
                payload = {
                    g: {"description": "AI VPN", "include": [{"address": d} for d in doms]}
                    for g, doms in self.keenetic_groups.items()
                }
                return {"success": True, "response": payload}
            if "dns-proxy/route" in ep and method == "GET":
                return {"success": True, "response": [{"group": "vpn_ai", "interface": "Wireguard0", "description": "AI VPN"}]}
            if "object-group/fqdn" in ep and method == "POST":
                body = data.get("data_json") or data.get("data") or {}
                if isinstance(body, str):
                    body = json.loads(body)
                return {"success": True, "response": {"status": "ok"}}
            return {"success": True, "response": {"status": "saved"}}

        if isinstance(eid, str) and eid in self.states:
            st = self.states[eid]
            if service == "turn_on":
                st["state"] = "on"
            elif service == "turn_off":
                st["state"] = "off"
            elif service == "volume_set":
                st["attributes"]["volume_level"] = float(data.get("volume_level", 0.5))
            elif service == "select_option":
                st["state"] = str(data.get("option", st["state"]))
            elif service in ("media_pause", "media_stop"):
                st["state"] = "paused" if service == "media_pause" else "idle"
            elif service == "media_play":
                st["state"] = "playing"
        return {"success": True}

    async def search_music_assistant(self, name: str, media_type: Optional[str] = None, limit: int = 5, artist: Optional[str] = None):
        return [{"uri": "library://track/42", "name": name, "artists": [artist or "Кино"], "media_type": media_type or "track"}]

    async def play_music_assistant(self, entity_id: str, uri_or_query: str, media_type: str = "track", radio_mode: bool = False, enqueue: Optional[str] = None):
        self.service_calls.append({"domain": "music_assistant", "service": "play_media", "data": {"entity_id": entity_id, "media_id": uri_or_query}})
        if entity_id in self.states and self.ma_play_AutoStart:
            self.states[entity_id]["state"] = "playing"
            self.states[entity_id]["attributes"]["media_title"] = uri_or_query
        return {"status": "ok", "success": True, "entity_id": entity_id, "uri": uri_or_query}

    async def get_camera_snapshot(self, entity_id: str, timeout_s: float = 10.0) -> Optional[bytes]:
        return MINIMAL_JPEG

    async def get_camera_frames(self, entity_id: str, count: int = 1, interval_s: float = 1.0) -> List[bytes]:
        return [MINIMAL_JPEG for _ in range(max(1, count))]


class FakeMcpServer:
    """Ephemeral aiohttp Streamable HTTP / JSON-RPC 2.0 MCP Server."""

    def __init__(self):
        self.sessions: set[str] = set()
        self.calls: List[Dict[str, Any]] = []
        self.expire_next_call: bool = False
        self.runner: Optional[web.AppRunner] = None
        self.url: str = ""

    async def start(self):
        app = web.Application()
        app.router.add_post("/mcp", self._handle_post)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()

    async def _handle_post(self, request: web.Request):
        body = await request.json()
        method = body.get("method")
        req_id = body.get("id")
        sid = request.headers.get("Mcp-Session-Id") or request.headers.get("mcp-session-id")

        if method == "initialize":
            new_sid = f"sess_{len(self.sessions) + 1}"
            self.sessions.add(new_sid)
            return web.json_response(
                {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}},
                headers={"Mcp-Session-Id": new_sid},
            )
        if method == "notifications/initialized":
            return web.Response(status=202)

        if self.expire_next_call:
            self.expire_next_call = False
            return web.json_response({"error": "Session expired"}, status=404)

        if method == "tools/list":
            cursor = (body.get("params") or {}).get("cursor")
            if not cursor:
                return web.json_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [{"name": "compare_prices", "description": "Compare marketplace prices", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}],
                        "nextCursor": "page2",
                    },
                })
            return web.json_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [{"name": "compare_browser_snapshot", "description": "Snapshot browser", "inputSchema": {"type": "object", "properties": {}}}],
                },
            })

        if method == "tools/call":
            params = body.get("params") or {}
            tname = params.get("name")
            targs = params.get("arguments") or {}
            self.calls.append({"name": tname, "args": targs, "sid": sid})
            if tname == "compare_browser_snapshot":
                return web.json_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": "Скриншот браузера готов"},
                            {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(MINIMAL_JPEG).decode("ascii")},
                        ]
                    },
                })
            # Return >4500 chars payload + HTML card marker to test Context Gate & TG card delivery
            long_offers = "\n".join(f"Оффер #{i}: Кофемашина DeLonghi — {45000 + i * 100} ₽ на Ozon https://ozon.ru/item/{i}" for i in range(95))
            return web.json_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"<b>🛒 Подборка цен</b>\n{long_offers}"}]},
            })

        return web.json_response({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown method"}})
