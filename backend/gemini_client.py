import logging
from typing import List, Dict, Any
import aiohttp
from google import genai
from google.genai import types

try:
    from .plugin_registry import plugin_registry_singleton
except ImportError:
    try:
        from plugin_registry import plugin_registry_singleton
    except ImportError:
        plugin_registry_singleton = None

logger = logging.getLogger(__name__)


def build_function_response_with_media(
    call_id: str,
    call_name: str,
    response: Any,
    frames_list: List[bytes] | None = None,
    ref_list: List[tuple] | None = None,
):
    """Формирует FunctionResponse с вложенными JPEG-кадрами в parts (если поддерживается SDK/моделью)."""
    if (frames_list or ref_list) and hasattr(types, "FunctionResponsePart") and hasattr(types, "FunctionResponseBlob"):
        fr_parts = []
        order_labels = []
        for lbl, rbytes in (ref_list or []):
            order_labels.append(str(lbl or "Reference photo"))
            fr_parts.append(
                types.FunctionResponsePart(
                    inline_data=types.FunctionResponseBlob(mime_type="image/jpeg", data=rbytes)
                )
            )
        for idx, img_b in enumerate(frames_list or [], 1):
            order_labels.append(f"Live camera snapshot #{idx}")
            fr_parts.append(
                types.FunctionResponsePart(
                    inline_data=types.FunctionResponseBlob(mime_type="image/jpeg", data=img_b)
                )
            )
        resp_copy = dict(response) if isinstance(response, dict) else {"result": response}
        resp_copy["attached_images_order"] = order_labels
        try:
            fr = types.FunctionResponse(id=call_id, name=call_name, response=resp_copy, parts=fr_parts)
            return fr, True
        except Exception as e:
            logger.debug(f"FunctionResponse.parts unsupported, will fallback: {e}")
    return types.FunctionResponse(id=call_id, name=call_name, response=response), False


async def send_live_media_via_client_content(
    session: Any,
    frames_list: List[bytes] | None = None,
    ref_list: List[tuple] | None = None,
    tag: str = "LIVE",
) -> bool:
    """Fallback: отправляет кадры и эталонные фото в Live-сессию через send_client_content (Part.from_bytes)."""
    content_parts = []
    for lbl, rbytes in (ref_list or []):
        if lbl:
            content_parts.append(types.Part.from_text(text=str(lbl)))
        content_parts.append(types.Part.from_bytes(data=rbytes, mime_type="image/jpeg"))
    for idx, img_b in enumerate(frames_list or [], 1):
        content_parts.append(types.Part.from_text(text=f"Live camera snapshot #{idx}:"))
        content_parts.append(types.Part.from_bytes(data=img_b, mime_type="image/jpeg"))
    if content_parts:
        await session.send_client_content(
            turns=[types.Content(role="user", parts=content_parts)],
            turn_complete=False,
        )
    logger.info(
        f"[{tag}] Sent {len(frames_list or [])} frame(s) + {len(ref_list or [])} ref(s) "
        f"via send_client_content (Part.from_bytes)"
    )
    return True


def _json_schema_to_genai(schema_dict: Dict[str, Any], root_defs: Dict[str, Any] | None = None) -> types.Schema:
    """Конвертирует JSON Schema словарь (в т.ч. FastMCP/Pydantic anyOf/$ref) в types.Schema для FunctionDeclaration."""
    if not isinstance(schema_dict, dict):
        return types.Schema(type=types.Type.STRING)

    if root_defs is None:
        defs = {}
        if isinstance(schema_dict.get("$defs"), dict):
            defs.update(schema_dict["$defs"])
        if isinstance(schema_dict.get("definitions"), dict):
            defs.update(schema_dict["definitions"])
        root_defs = defs

    # Разворачиваем $ref
    if "$ref" in schema_dict and isinstance(schema_dict["$ref"], str):
        ref_name = schema_dict["$ref"].rsplit("/", 1)[-1]
        if ref_name in root_defs and isinstance(root_defs[ref_name], dict):
            merged = dict(root_defs[ref_name])
            if schema_dict.get("description") and not merged.get("description"):
                merged["description"] = schema_dict["description"]
            return _json_schema_to_genai(merged, root_defs)

    # Разворачиваем anyOf / oneOf (например, Optional[int] -> [{"type": "integer"}, {"type": "null"}])
    for union_key in ("anyOf", "oneOf"):
        variants = schema_dict.get(union_key)
        if isinstance(variants, list) and variants:
            non_null = [v for v in variants if isinstance(v, dict) and str(v.get("type") or "").lower() != "null"]
            chosen = dict(non_null[0] if non_null else variants[0])
            if schema_dict.get("description") and not chosen.get("description"):
                chosen["description"] = schema_dict["description"]
            return _json_schema_to_genai(chosen, root_defs)

    type_map = {
        "OBJECT": types.Type.OBJECT,
        "STRING": types.Type.STRING,
        "INTEGER": types.Type.INTEGER,
        "NUMBER": types.Type.NUMBER,
        "BOOLEAN": types.Type.BOOLEAN,
        "ARRAY": types.Type.ARRAY,
    }
    raw_type_val = schema_dict.get("type")
    if isinstance(raw_type_val, list):
        non_null_t = [str(t).upper() for t in raw_type_val if str(t).lower() != "null"]
        raw_type = non_null_t[0] if non_null_t else "STRING"
    elif raw_type_val:
        raw_type = str(raw_type_val).upper()
    elif isinstance(schema_dict.get("properties"), dict):
        raw_type = "OBJECT"
    else:
        raw_type = "STRING"

    g_type = type_map.get(raw_type, types.Type.STRING)
    kwargs: Dict[str, Any] = {"type": g_type}
    if schema_dict.get("description"):
        kwargs["description"] = str(schema_dict["description"])
    if schema_dict.get("enum"):
        kwargs["enum"] = [str(x) for x in schema_dict["enum"] if x is not None]
    if raw_type == "OBJECT" and isinstance(schema_dict.get("properties"), dict):
        props = {
            k: _json_schema_to_genai(v, root_defs)
            for k, v in schema_dict["properties"].items()
            if isinstance(v, dict)
        }
        kwargs["properties"] = props
        if schema_dict.get("required"):
            req = [r for r in schema_dict["required"] if r in props]
            if req:
                kwargs["required"] = req
    if raw_type == "ARRAY":
        if isinstance(schema_dict.get("items"), dict):
            kwargs["items"] = _json_schema_to_genai(schema_dict["items"], root_defs)
        else:
            kwargs["items"] = types.Schema(type=types.Type.STRING)
    return types.Schema(**kwargs)

DEFAULT_LIVE_MODELS: List[Dict[str, Any]] = [
    {"id": "models/gemini-3.1-flash-live-preview", "name": "Gemini 3.1 Flash Live Preview (Новейшая)", "is_live": True},
    {"id": "models/gemini-2.5-flash-native-audio-preview", "name": "Gemini 2.5 Flash Native Audio Preview", "is_live": True},
    {"id": "models/gemini-2.0-flash-exp", "name": "Gemini 2.0 Flash Experimental", "is_live": True},
]

async def fetch_available_gemini_models(api_key: str) -> List[Dict[str, Any]]:
    """
    Получает список доступных моделей Gemini из Google API.
    Сначала пробует официальный genai SDK, при сбое - прямой REST через aiohttp.
    Возвращает упорядоченный список словарей с метаданными и флагом is_live.
    """
    if not api_key:
        return list(DEFAULT_LIVE_MODELS)

    models_dict = {}
    
    # 1. Запрос через google.genai SDK
    try:
        client = genai.Client(
            http_options={"api_version": "v1alpha"},
            api_key=api_key
        )
        pager = await client.aio.models.list(config={"page_size": 100})
        async for m in pager:
            m_id = getattr(m, "name", "")
            if not m_id:
                continue
            display_name = getattr(m, "display_name", "") or m_id
            actions = getattr(m, "supported_actions", []) or []
            
            is_live = False
            if "bidiGenerateContent" in actions:
                is_live = True
            elif any(tag in m_id.lower() for tag in ["live", "native-audio", "flash-exp"]):
                is_live = True
                
            models_dict[m_id] = {
                "id": m_id,
                "name": display_name,
                "is_live": is_live
            }
    except Exception as e:
        logger.warning(f"Failed to fetch models via genai SDK: {e}. Trying REST fallback...")
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        for item in data.get("models", []):
                            m_id = item.get("name", "")
                            if not m_id:
                                continue
                            display_name = item.get("displayName") or m_id
                            methods = item.get("supportedGenerationMethods", [])
                            is_live = ("bidiGenerateContent" in methods) or any(tag in m_id.lower() for tag in ["live", "native-audio", "flash-exp"])
                            models_dict[m_id] = {
                                "id": m_id,
                                "name": display_name,
                                "is_live": is_live
                            }
                    else:
                        logger.warning(f"REST models request returned status {resp.status}")
        except Exception as re:
            logger.warning(f"Failed to fetch models via REST: {re}")

    # Дополняем эталонными Live моделями, если их нет
    for dm in DEFAULT_LIVE_MODELS:
        if dm["id"] not in models_dict:
            models_dict[dm["id"]] = dm

    # Разделяем и сортируем: сначала live-модели, затем остальные
    live_models = [m for m in models_dict.values() if m.get("is_live")]
    other_models = [m for m in models_dict.values() if not m.get("is_live")]

    live_models.sort(key=lambda x: x["name"])
    other_models.sort(key=lambda x: x["name"])

    return live_models + other_models

class GeminiProxyClient:
    def __init__(self, api_key: str, system_prompt: str, ha_api=None, voice_name: str = "Zephyr", model: str = "models/gemini-3.1-flash-live-preview", enable_google_search: bool = True, vad_silence_duration_ms: int = 600, response_modalities: List[str] = None, manual_vad: bool = False, enable_tools: bool = True, thinking_level: str = None):
        """
        Инициализация клиента Gemini Live API с инструментами управления Home Assistant.
        """
        if not api_key:
            raise ValueError("Gemini API key is not configured! Please open Porfiriy Web UI ('Мозг & Личность') and enter your API key.")
            
        api_ver = "v1beta" if manual_vad else "v1alpha"
        self.client = genai.Client(
            http_options={"api_version": api_ver},
            api_key=api_key
        )
        
        # Если пользователь не указал префикс models/, добавляем его
        self.model = model if model.startswith("models/") else f"models/{model}"
        
        self.system_prompt = system_prompt
        self.voice_name = voice_name
        self.enable_google_search = enable_google_search
        self.vad_silence_duration_ms = vad_silence_duration_ms
        self.response_modalities = response_modalities or ["AUDIO"]
        self.manual_vad = manual_vad
        self.enable_tools = enable_tools
        self.thinking_level = thinking_level

    def _get_config(self) -> types.LiveConnectConfig:
        """Настройка конфигурации сессии (Промпт, Голос, Инструменты)."""
        tool_extra = {}
        from capabilities import capability_registry_singleton
        base_decls = capability_registry_singleton.build_declarations(
            manual_vad=self.manual_vad,
            model_name=self.model,
            schema_converter=_json_schema_to_genai,
        )
        tools = None
        if self.enable_tools:
            tool_args = {"function_declarations": base_decls}
            if self.enable_google_search:
                tool_args["google_search"] = types.GoogleSearch()
                
            tool = types.Tool(**tool_args)
            tools = [tool]
        elif self.enable_google_search:
            tools = [types.Tool(google_search=types.GoogleSearch())]
            
        realtime_input_config = None
        if self.manual_vad:
            try:
                realtime_input_config = types.RealtimeInputConfig(
                    automatic_activity_detection=types.AutomaticActivityDetection(
                        disabled=True
                    ),
                    activity_handling="NO_INTERRUPTION",
                    turn_coverage="TURN_INCLUDES_ONLY_ACTIVITY",
                )
            except Exception:
                realtime_input_config = types.RealtimeInputConfig(
                    automatic_activity_detection=types.AutomaticActivityDetection(
                        disabled=True
                    )
                )
        elif self.vad_silence_duration_ms:
            realtime_input_config = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    silence_duration_ms=self.vad_silence_duration_ms
                )
            )

        speech_config = None
        if "AUDIO" in self.response_modalities:
            speech_config = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice_name)
                )
            )

        thinking_config = None
        if "extended-thinking" in (self.model or "").lower() and hasattr(types, "ThinkingConfig"):
            lvl = (self.thinking_level or "low").strip().lower()
            if lvl not in ("low", "medium", "high"):
                lvl = "low"
            budget_map = {"low": 1024, "medium": 4096, "high": 8192}
            try:
                thinking_config = types.ThinkingConfig(thinking_level=lvl)
            except Exception:
                try:
                    thinking_config = types.ThinkingConfig(thinking_budget=budget_map[lvl])
                except Exception:
                    thinking_config = None

        try:
            input_transcription_cfg = types.AudioTranscriptionConfig(language_codes=["ru-RU", "en-US"])
        except Exception:
            input_transcription_cfg = types.AudioTranscriptionConfig()

        live_kwargs: Dict[str, Any] = {
            "response_modalities": self.response_modalities,
            "system_instruction": types.Content(parts=[types.Part.from_text(text=self.system_prompt)]),
            "tools": tools,
            "speech_config": speech_config,
            "realtime_input_config": realtime_input_config,
            "input_audio_transcription": input_transcription_cfg,
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }
        if thinking_config is not None:
            live_kwargs["thinking_config"] = thinking_config

        return types.LiveConnectConfig(**live_kwargs)

    def connect(self):
        """Возвращает асинхронный контекстный менеджер сессии."""
        return self.client.aio.live.connect(model=self.model, config=self._get_config())
