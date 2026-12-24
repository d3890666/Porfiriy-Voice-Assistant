"""Unified Gemini Live FunctionDeclarations builder for all native, plugin, and MCP capabilities."""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List

from google.genai import types

logger = logging.getLogger('capabilities.declarations')


def build_all_tool_declarations(
    *,
    manual_vad: bool,
    model_name: str,
    plugin_registry: Any,
    _json_schema_to_genai: Callable[[Dict[str, Any]], types.Schema],
) -> List[types.FunctionDeclaration]:
    plugin_registry_singleton = plugin_registry
    m_low = (model_name or "").lower()
    tool_extra: Dict[str, Any] = {}
    if manual_vad and "gemini-3.8" in m_low and "extended-thinking" not in m_low:
        if hasattr(types, "Behavior") and hasattr(types.Behavior, "BLOCKING"):
            tool_extra["behavior"] = types.Behavior.BLOCKING
        else:
            tool_extra["behavior"] = "BLOCKING"

    def _make_decl(**kwargs):
        if tool_extra:
            try:
                return types.FunctionDeclaration(**kwargs, **tool_extra)
            except Exception:
                pass
        return types.FunctionDeclaration(**kwargs)

    ha_tool = _make_decl(
        name="call_ha_service",
        description=(
            "Call a Home Assistant service or action to control smart home devices, run scripts/scenes, "
            "or query live data actions (e.g. transport arrivals moscow_transport.get_arrivals, calendar events, weather forecasts)."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "domain": types.Schema(type=types.Type.STRING, description="The domain of the service or action, e.g. light, switch, cover, script, scene, climate, media_player, vacuum, fan, moscow_transport"),
                "service": types.Schema(type=types.Type.STRING, description="The service or action to call, e.g. turn_on, turn_off, toggle, open_cover, close_cover, stop_cover, set_cover_position, media_play, media_pause, media_stop, media_next_track, media_previous_track, volume_set, volume_up, volume_down, select_option, press, start, pause, stop, return_to_base, set_percentage, get_arrivals"),
                "entity_id": types.Schema(type=types.Type.STRING, description="Optional entity_id of the device from the provided context (e.g. light.kitchen, cover.living_room_curtains). Omit for services that do not use entity_id."),
                "parameters": types.Schema(type=types.Type.OBJECT, description="Optional key-value arguments for actions (e.g. {'stop_id': '9600123'} for transport arrivals, or extra action-specific parameters)."),
                "position": types.Schema(type=types.Type.INTEGER, description="Optional target position for cover (curtains/blinds) from 0 (closed) to 100 (open)."),
                "temperature": types.Schema(type=types.Type.NUMBER, description="Optional target temperature for climate devices."),
                "hvac_mode": types.Schema(type=types.Type.STRING, description="Optional HVAC mode for climate devices (e.g. heat, cool, off)."),
                "percentage": types.Schema(type=types.Type.INTEGER, description="Optional fan speed percentage (0-100) for fan devices."),
                "volume_level": types.Schema(type=types.Type.NUMBER, description="Optional target volume level from 0.0 to 1.0 for media_player.volume_set (e.g. 0.35 for 35%)."),
            },
            required=["domain", "service"]
        )
    )
    get_state_tool = _make_decl(
        name="get_ha_state",
        description="Get current state, sensor value (temperature, humidity, battery, etc.) or attributes of any Home Assistant entity.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "entity_id": types.Schema(type=types.Type.STRING, description="The entity_id to inspect, e.g. sensor.living_room_temp, vacuum.robot, climate.thermostat"),
            },
            required=["entity_id"]
        )
    )
    search_music_tool = _make_decl(
        name="search_music_assistant",
        description=(
            "Search Music Assistant catalog for artists, albums, tracks, playlists, or radio. "
            "Always normalize the query: remove filler words ('включи', 'поставь', 'песню', 'трек', 'артиста', 'группу', 'альбом', 'музыку'), "
            "use nominative case, and prefer original Latin spelling for foreign names (e.g. 'Боба Марли' -> 'Bob Marley', 'Куин' -> 'Queen'). "
            "Returns items with name, artists, album, type, and uri."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "name": types.Schema(
                    type=types.Type.STRING,
                    description="Clean track, album, or artist title in canonical form without filler words (e.g. 'Сила ума', 'Bob Marley', 'Bohemian Rhapsody')."
                ),
                "artist": types.Schema(
                    type=types.Type.STRING,
                    description="Optional artist/band name when searching for a specific album or track (e.g. 'Кирпичи', 'Queen')."
                ),
                "media_type": types.Schema(
                    type=types.Type.STRING,
                    description="Optional type filter: 'artist' (when user asks for an artist/band), 'album', 'track' (for a specific song), 'playlist', or 'radio'. Omit when unsure to search all types."
                ),
            },
            required=["name"]
        )
    )

    play_music_tool = _make_decl(
        name="play_music_assistant",
        description="Play a music URI obtained from search_music_assistant on the smart speaker.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "uri": types.Schema(type=types.Type.STRING, description="Exact URI of the chosen item from search_music_assistant"),
                "media_type": types.Schema(type=types.Type.STRING, description="Optional media type of the URI: 'artist', 'album', 'track', 'playlist', or 'radio'"),
                "radio_mode": types.Schema(type=types.Type.BOOLEAN, description="Optional. Set true for artist/genre/mood requests to play similar music continuously."),
                "player": types.Schema(type=types.Type.STRING, description="Optional target media_player entity_id. Leave empty to use the speaker's default player."),
            },
            required=["uri"]
        )
    )

    media_control_tool = _make_decl(
        name="media_control",
        description=(
            "Unified playback & volume controller across all rooms/speakers (Music Assistant, AirPlay, HA players). "
            "ALWAYS use this for pause, stop, resume/play, next/previous track, checking what is currently playing (status), "
            "and ALL generic volume commands ('тише', 'громче', 'сделай тише/громче', 'убавь/прибавь громкость', 'громкость N%')."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "action": types.Schema(
                    type=types.Type.STRING,
                    enum=["play", "pause", "stop", "next", "previous", "volume_up", "volume_down", "volume_set", "status"],
                    description="Playback, volume, or status action to perform.",
                ),
                "target": types.Schema(
                    type=types.Type.STRING,
                    description="Optional room/speaker name, entity_id, or 'all' (везде). Omit for current speaker or single active zone.",
                ),
                "level": types.Schema(
                    type=types.Type.NUMBER,
                    description="Optional target volume for volume_set (0..100 or 0.0..1.0).",
                ),
            },
            required=["action"],
        ),
    )

    schedule_create_tool = _make_decl(
        name="schedule_create",
        description=(
            "Create a persistent background scheduled job, countdown alarm/timer, delayed device action, "
            "delayed Telegram message, or HA event watcher (survives reboots). "
            "Supports countdown chimes ('поставь таймер на 5 минут' -> tool_name='alarm_chime'), "
            "delayed Telegram messages ('через 45 секунд напиши в телегу...' -> tool_name='send_to_telegram'), "
            "delayed HA device control ('выключи свет через 10 минут' -> tool_name='call_ha_service'), "
            "recurring price/movie watchers & cron briefings (action_type='ai_prompt'), "
            "and Home Assistant entity triggers with hold time ('когда Денис придёт домой и не уйдёт 5 минут'). "
            "IMPORTANT FOR RECURRING WATCHERS (price/tour/movie tracking): "
            "(1) ONLY create a watcher when the user EXPLICITLY asks to track/watch ('отслеживай', 'следи за ценой', 'поставь радар'); "
            "NEVER create one when the user merely asks a question or refines search parameters. "
            "(2) Before creating, check existing jobs via `schedule_list`; if a similar watcher already exists, update it via `schedule_manage(operation='update')` or ask the user instead of creating duplicates. "
            "(3) Preserve ALL search details inside `prompt` (full departure date window like 'окно вылета 27.02–02.03, возврат до 08.03 включительно, 6 ночей' — NOT just 'заезд 27.02'; adults, meal, budget, strict direct flights, hotels) and set `allowed_tools` to `['travel_search']` for tours or `['shop_search']` for products."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "title": types.Schema(type=types.Type.STRING, description="Short Russian job title."),
                "trigger_type": types.Schema(
                    type=types.Type.STRING,
                    enum=["once", "interval", "cron", "ha_event"],
                    description="Trigger type: 'once' (delay/one-time), 'interval' (every N min), 'cron' (5-field schedule), 'ha_event' (HA state change).",
                ),
                "delay_seconds": types.Schema(type=types.Type.INTEGER, description="For trigger_type='once': delay in seconds (e.g. 10, 45, 300)."),
                "run_at": types.Schema(type=types.Type.STRING, description="For trigger_type='once': optional ISO datetime instead of delay_seconds (e.g. '2026-11-26T19:00:00+03:00')."),
                "every_minutes": types.Schema(type=types.Type.INTEGER, description="For trigger_type='interval': repeat interval in minutes (>=60 for marketplaces, >=15 for ai_prompt)."),
                "cron_expr": types.Schema(type=types.Type.STRING, description="For trigger_type='cron': 5-field cron e.g. '30 8 * * 1-5'."),
                "entity_id": types.Schema(type=types.Type.STRING, description="For trigger_type='ha_event': HA entity_id (e.g. 'person.denis')."),
                "to_state": types.Schema(type=types.Type.STRING, description="For trigger_type='ha_event': target state (e.g. 'home')."),
                "above": types.Schema(type=types.Type.NUMBER, description="For trigger_type='ha_event': numeric threshold (> above, e.g. 1000 for CO2)."),
                "below": types.Schema(type=types.Type.NUMBER, description="For trigger_type='ha_event': numeric threshold (< below, e.g. 5 for washer power)."),
                "attribute": types.Schema(type=types.Type.STRING, description="For trigger_type='ha_event': optional HA attribute name instead of state."),
                "for_seconds": types.Schema(type=types.Type.INTEGER, description="For trigger_type='ha_event': hold duration in seconds before firing (e.g. 300)."),
                "conditions_json": types.Schema(type=types.Type.STRING, description="Optional JSON array of guard conditions, e.g. '[{\"type\":\"ha_state\",\"entity_id\":\"person.denis\",\"state\":\"home\"}]'."),
                "action_type": types.Schema(
                    type=types.Type.STRING,
                    enum=["direct_tool", "ai_prompt"],
                    description="Use 'direct_tool' for alarm_chime, send_to_telegram, or call_ha_service; 'ai_prompt' for smart checks/summaries/radars.",
                ),
                "tool_name": types.Schema(type=types.Type.STRING, description="For action_type='direct_tool': 'alarm_chime' (countdown timer), 'voice_announce' (spoken reminder), 'send_to_telegram', or 'call_ha_service'."),
                "voice_text": types.Schema(type=types.Type.STRING, description="For tool_name='voice_announce': exact spoken text to announce on speaker."),
                "telegram_target": types.Schema(type=types.Type.STRING, description="For tool_name='send_to_telegram': 'denis', 'sveta', 'family', or numeric chat_id."),
                "telegram_text": types.Schema(type=types.Type.STRING, description="For tool_name='send_to_telegram': exact message text to send."),
                "ha_domain": types.Schema(type=types.Type.STRING, description="For tool_name='call_ha_service': HA domain (e.g. 'light')."),
                "ha_service": types.Schema(type=types.Type.STRING, description="For tool_name='call_ha_service': HA service (e.g. 'turn_off')."),
                "ha_entity_id": types.Schema(type=types.Type.STRING, description="For tool_name='call_ha_service': target entity_id."),
                "tool_args_json": types.Schema(type=types.Type.STRING, description="Optional JSON string of extra args for direct_tool."),
                "prompt": types.Schema(type=types.Type.STRING, description="For action_type='ai_prompt': clear instruction for background execution."),
                "allowed_tools": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(type=types.Type.STRING),
                    description="For action_type='ai_prompt': tool names allowed during execution (e.g. ['ozon_card','wb_card','kinowatch_search']).",
                ),
                "owner_user_id": types.Schema(type=types.Type.STRING, description="Resident user_id ('denis', 'sveta') or 'family'."),
                "notify_channel": types.Schema(type=types.Type.STRING, description="Delivery target. Default is Telegram only ('tg_denis', 'tg_sveta', 'tg_family'). Use 'voice', 'voice:<room>' or 'tg_and_voice' ONLY when user explicitly asks to speak aloud on a speaker."),
                "quiet_hours": types.Schema(type=types.Type.STRING, description="Optional quiet hours 'HH:MM-HH:MM' e.g. '23:00-08:00'."),
                "one_shot": types.Schema(type=types.Type.BOOLEAN, description="Set true to auto-complete after first trigger."),
            },
            required=["title", "trigger_type", "action_type"],
        ),
    )

    schedule_list_tool = _make_decl(
        name="schedule_list",
        description="List all persistent scheduled jobs, radars, and timers ('какие задачи в планировщике', 'за чем следишь').",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "status": types.Schema(type=types.Type.STRING, description="Optional filter: 'active', 'paused', 'paused_error', 'completed'."),
            },
        ),
    )

    schedule_manage_tool = _make_decl(
        name="schedule_manage",
        description="Pause, resume, delete, update, or run immediately a scheduled job ('поставь радар на паузу', 'удали задачу', 'проверь радар сейчас').",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "operation": types.Schema(type=types.Type.STRING, enum=["pause", "resume", "delete", "run_now", "update"], description="'pause', 'resume', 'delete', 'run_now', or 'update'."),
                "query": types.Schema(type=types.Type.STRING, description="Job ID or keyword from title."),
                "title": types.Schema(type=types.Type.STRING, description="Optional new title for 'update'."),
                "delay_seconds": types.Schema(type=types.Type.INTEGER, description="Optional new delay_seconds for 'update'."),
                "run_at": types.Schema(type=types.Type.STRING, description="Optional new ISO run_at for 'update'."),
                "every_minutes": types.Schema(type=types.Type.INTEGER, description="Optional new every_minutes for 'update'."),
                "cron_expr": types.Schema(type=types.Type.STRING, description="Optional new cron_expr for 'update'."),
                "prompt": types.Schema(type=types.Type.STRING, description="Optional new ai_prompt text for 'update'."),
                "notify_channel": types.Schema(type=types.Type.STRING, description="Optional new notify_channel for 'update'."),
                "quiet_hours": types.Schema(type=types.Type.STRING, description="Optional new quiet_hours for 'update'."),
            },
            required=["operation", "query"],
        ),
    )

    bus_watch_tool = _make_decl(
        name="bus_watch",
        description=(
            "Universal on-demand Moscow public transport arrival watcher (moscow_transport). "
            "Polls any stop every minute without daily recurrence, announces each approaching bus of the requested route when it is <= lead_minutes away, "
            "and continues tracking subsequent buses until stopped by the user or auto-stop timeout (default 30 min) expires. Supports action='start' (begin watching stop/route), 'extend' (continue watching for the next bus, "
            "skipping the departing one), 'stop' (cancel), 'status'."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "action": types.Schema(type=types.Type.STRING, enum=["start", "extend", "stop", "status"], description="One of: 'start', 'extend', 'stop', 'status'."),
                "stop": types.Schema(type=types.Type.STRING, description="Stop entity_id (sensor.*) or stop_name (required for 'start')."),
                "route": types.Schema(type=types.Type.STRING, description="Route number (e.g. '683', '680', 'м3'). Optional."),
                "lead_minutes": types.Schema(type=types.Type.INTEGER, description="Notify when arrival is <= N minutes away (default 4)."),
                "duration_minutes": types.Schema(type=types.Type.INTEGER, description="Auto-stop timeout in minutes (default 30)."),
                "allow_in_quiet": types.Schema(type=types.Type.BOOLEAN, description="Speak softly even during quiet hours (default true)."),
            },
            required=["action"],
        ),
    )

    set_assistant_audio_tool = _make_decl(
        name="set_assistant_audio",
        description=(
            "ONLY use when user EXPLICITLY mentions your voice or shimmers "
            "('говори тише/громче', 'твой голос на 20%', 'шиммеры тише'). "
            "NEVER use for generic 'тише/громче/сделай тише/громкость' — ALWAYS use media_control."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "target": types.Schema(type=types.Type.STRING, enum=["voice", "earcons"], description="Target: 'voice' (default) or 'earcons'."),
                "action": types.Schema(type=types.Type.STRING, enum=["up", "down", "set"], description="Action: 'up', 'down', or 'set'."),
                "level": types.Schema(type=types.Type.NUMBER, description="Target level (0..100 or 0.0..1.0) when action='set'."),
            },
            required=["action"],
        ),
    )

    run_scenario_tool = _make_decl(
        name="run_scenario",
        description=(
            "Execute a saved multi-step home scenario in 1 fast call (all turn_off steps first, then turn_on). "
            "ALWAYS call this whenever the user's phrase matches any scenario in ACTIVE HOME SCENARIOS."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "name": types.Schema(
                    type=types.Type.STRING,
                    description="Scenario name or trigger phrase (e.g. 'Смотреть телевизор').",
                ),
            },
            required=["name"],
        ),
    )

    manage_scenario_tool = _make_decl(
        name="manage_scenario",
        description=(
            "Create, update, list, or delete fast structured home scenarios (multi-step HA actions triggered by a phrase)."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "operation": types.Schema(type=types.Type.STRING, enum=["save", "delete", "list"]),
                "name": types.Schema(type=types.Type.STRING, description="Scenario name (required for save/delete)."),
                "triggers": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(type=types.Type.STRING),
                    description="Trigger phrases in Russian (for save).",
                ),
                "description": types.Schema(type=types.Type.STRING, description="Short Russian summary of what the scenario does."),
                "steps": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "domain": types.Schema(type=types.Type.STRING),
                            "service": types.Schema(type=types.Type.STRING),
                            "entity_id": types.Schema(type=types.Type.STRING),
                        },
                        required=["domain", "service"],
                    ),
                    description="Ordered HA service steps (for save).",
                ),
            },
            required=["operation"],
        ),
    )

    base_decls = [
        ha_tool, get_state_tool, search_music_tool, play_music_tool, media_control_tool,
        run_scenario_tool, manage_scenario_tool,
        schedule_create_tool, schedule_list_tool, schedule_manage_tool, bus_watch_tool,
        set_assistant_audio_tool,
    ]
    inspect_camera_tool = _make_decl(
        name="inspect_camera",
        description=(
            "Capture 1 snapshot or a 1-FPS mini-stream (3-5 frames) from a Home Assistant camera (`camera.*`), "
            "optionally recognize family members using resident reference photos, answer a visual question, "
            "and/or send the photo to Telegram ('покажи камеру', 'кто у двери', 'пришли фото с балкона')."
            " MANDATORY: after rotating/moving a PTZ camera or preset, you MUST call inspect_camera with delay_seconds=3 before describing the new view."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "entity_id": types.Schema(type=types.Type.STRING, description="Home Assistant camera entity_id (e.g. 'camera.entrance')."),
                "question": types.Schema(type=types.Type.STRING, description="What to check or describe on the camera. Omit if user only wants the snapshot sent to Telegram."),
                "frames": types.Schema(type=types.Type.INTEGER, description="Number of frames at 1 FPS: 1 for single snapshot (default), 3-5 to check movement/activity."),
                "delay_seconds": types.Schema(type=types.Type.NUMBER, description="Optional wait in seconds (0-10) BEFORE capturing the first frame — useful right after rotating a PTZ camera to a preset."),
                "send_to_tg": types.Schema(type=types.Type.BOOLEAN, description="Set true to send the captured camera snapshot to Telegram."),
                "tg_target": types.Schema(type=types.Type.STRING, description="Optional Telegram recipient ('denis', 'sveta', 'family')."),
                "caption": types.Schema(type=types.Type.STRING, description="Optional Telegram photo caption (defaults to camera entity_id)."),
                "identify_people": types.Schema(type=types.Type.BOOLEAN, description="Include resident reference photos to recognize family members (default true)."),
            },
            required=["entity_id"],
        ),
    )
    base_decls.append(inspect_camera_tool)
    intercom_watch_tool = _make_decl(
        name="intercom_watch",
        description=(
            "Start, stop, or check status of background intercom face-recognition auto-unlock. "
            "When started, watches the street intercom camera locally with YuNet face detection, verifies known residents "
            "via Gemini vision, and automatically unlocks the entrance door + sends a Telegram photo report."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "action": types.Schema(
                    type=types.Type.STRING,
                    enum=["start", "stop", "status"],
                    description="Action: 'start' to begin watching, 'stop' to cancel, 'status' to check current state.",
                ),
                "duration_minutes": types.Schema(
                    type=types.Type.NUMBER,
                    description="How many minutes to watch (1-60, default 15; use 30-40 for walking the dog).",
                ),
                "delay_seconds": types.Schema(
                    type=types.Type.NUMBER,
                    description="Optional start delay in seconds (0-300). Use ~30 when leaving home so it doesn't unlock while exiting; 0 when approaching.",
                ),
                "target_person": types.Schema(
                    type=types.Type.STRING,
                    description="Optional specific resident name. Omit to recognize ANY known resident.",
                ),
                "dry_run": types.Schema(
                    type=types.Type.BOOLEAN,
                    description="Optional test mode: detect and report in Telegram without unlocking the door.",
                ),
            },
            required=["action"],
        ),
    )
    base_decls.append(intercom_watch_tool)
    set_dialogue_mode_tool = _make_decl(
        name="set_dialogue_mode",
        description=(
            "Control multi-turn voice dialogue mode on the smart speaker. "
            "Call with mode='conversation' ONLY when the user explicitly invites an ongoing discussion, brainstorm, "
            "or multi-step help ('давай обсудим', 'помоги разобраться', 'поговорим', 'поболтаем', 'не отключайся'). "
            "Call with mode='clarify_once' ONLY when you genuinely did not hear/understand the request or are missing "
            "a required parameter to act (e.g. which room, device, or recipient) — NEVER for casual "
            "'хотите узнать подробнее?' or 'чем ещё помочь?' endings. "
            "Call with mode='end' when the user finishes the conversation ('спасибо, всё', 'хватит', 'отбой')."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "mode": types.Schema(
                    type=types.Type.STRING,
                    enum=["conversation", "clarify_once", "end"],
                    description="Dialogue mode transition: 'conversation', 'clarify_once', or 'end'.",
                ),
            },
            required=["mode"],
        ),
    )
    base_decls.append(set_dialogue_mode_tool)
    declared_names = {d.name for d in base_decls}

    # Явный инструмент делегирования в пул больших моделей и/или быстрый веб-поиск
    try:
        from config import get_options as _get_opts
        _opts = _get_opts()
        if _opts.get("big_models_enabled"):
            big_tool = _make_decl(
                name="ask_big_model",
                description=(
                    "Delegate a complex analytical task, multi-source synthesis, or large text analysis "
                    "to the pool of large-context Gemini models."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "task": types.Schema(type=types.Type.STRING, description="Clear instruction or question for the big model."),
                        "context": types.Schema(type=types.Type.STRING, description="Raw text/data to analyze or summarize."),
                    },
                    required=["task"],
                ),
            )
            base_decls.append(big_tool)
            declared_names.add("ask_big_model")

            refresh_pool_tool = _make_decl(
                name="refresh_big_models_pool",
                description=(
                    "Discover fresh Gemini models from the API, live-test the top candidates, "
                    "and rebuild the round-robin big models pool (up to 8 working models). "
                    "Use when asked to update/rebuild/test the pool of big models ('пересобери пул больших моделей')."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "strategy": types.Schema(
                            type=types.Type.STRING,
                            description="Selection strategy: 'balanced' (default), 'smartest', or 'fast_quota'.",
                        ),
                        "max_models": types.Schema(
                            type=types.Type.INTEGER,
                            description="Max working models to keep in round-robin pool (default 8).",
                        ),
                    },
                ),
            )
            base_decls.append(refresh_pool_tool)
            declared_names.add("refresh_big_models_pool")

        dom_tool = _make_decl(
            name="get_domain_instructions",
            description=(
                "Load detailed instructions/rules for a specific plugin or MCP domain "
                "(e.g. 'mcp.marketplaces', 'builtin.mail_imap', 'builtin.kinowatch', 'builtin.keenetic', 'builtin.yandex_maps') "
                "when needed before calling its tools."
            ),
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "domain": types.Schema(type="STRING", description="Provider/plugin ID or domain keyword"),
                },
                required=["domain"],
            ),
        )
        base_decls.append(dom_tool)
        declared_names.add("get_domain_instructions")

        if (
            _opts.get("serper_api_key")
            or _opts.get("web_search_model")
            or _opts.get("big_models_enabled")
        ):
            web_search_tool = _make_decl(
                name="web_search",
                description=(
                    "Search the live Internet via Google Search "
                    "(use for fresh news, release dates, prices, weather, facts, food/cocktail recipes, or anything post-training)."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(type=types.Type.STRING, description="Clear search query or question. For foreign names, actors, movies, or brands, prefer original Latin spelling if Cyrillic returns no match."),
                        "mode": types.Schema(
                            type=types.Type.STRING,
                            enum=["fact", "recipe", "cocktail"],
                            description="Search mode: 'fact' (default: news, weather, history, facts — cached for 3 days, not auto-sent), 'recipe' (food recipes — auto-sent to Telegram with exact measurements), 'cocktail' (cocktail recipes — prioritizes edim.tv and auto-sends to Telegram).",
                        ),
                    },
                    required=["query"],
                ),
            )
            base_decls.append(web_search_tool)
            declared_names.add("web_search")
    except Exception:
        pass

    if plugin_registry_singleton:
        try:
            for spec in plugin_registry_singleton.get_active_tool_specs():
                t_name = (spec.get("name") or "").strip()
                if not t_name or t_name in declared_names:
                    continue
                params_dict = spec.get("parameters") or {"type": "OBJECT", "properties": {}}
                base_decls.append(
                    _make_decl(
                        name=t_name,
                        description=spec.get("description") or "",
                        parameters=_json_schema_to_genai(params_dict),
                    )
                )
                declared_names.add(t_name)
        except Exception as e:
            logger.warning(f"Failed to attach plugin tool declarations: {e}")

    # Automatically suppress legacy HA Music Assistant wrappers & redundant MA MCP transport tools when native MA MCP is active
    if "search_music" in declared_names and "play" in declared_names:
        base_decls = [
            d for d in base_decls
            if getattr(d, "name", "") not in ("search_music_assistant", "play_music_assistant", "control_player", "set_volume")
        ]

    # Wrap low-level mcp.travel tools behind the single 3-stage travel_search agent
    _travel_raw = {
        "search_tours", "get_cheapest_travelata_tours", "get_tour_details",
        "search_hotels", "search_flights", "get_flight_price_calendar",
        "search_train_tickets", "search_activities", "list_destinations",
    }
    if "search_tours" in declared_names:
        base_decls = [d for d in base_decls if getattr(d, "name", "") not in _travel_raw]
        base_decls.append(
            _make_decl(
                name="travel_search",
                description=(
                    "Expert travel planner & search for package tours, hotels, flights, trains, and excursions "
                    "(uses history, exact dates, direct-flight priority, and sends a full card to Telegram). "
                    "ALWAYS call this for ANY travel/tour/hotel/flight request or follow-up refinement — NEVER invent hotels or prices!"
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(
                            type=types.Type.STRING,
                            description="User's travel request in plain Russian (e.g. 'найди лучший 5* тур в Хургаду из Москвы на 6 ночей до 170000 руб').",
                        ),
                    },
                    required=["query"],
                ),
            )
        )

    # Wrap ALL low-level mcp.marketplaces tools (120+) behind shop_search (keep cian_search/cian_card for realty_search)
    if "compare_prices" in declared_names:
        _shop_keep = {"cian_search", "cian_card"}
        _shop_raw_prefixes = (
            "wb_", "ozon_", "yandex_search", "yandex_card", "detmir_",
            "avito_", "taobao_", "megamarket_", "lamoda_", "dns_",
            "citilink_", "aliexpress_", "marketplace_", "compare_",
        )
        _mp_cached_names = set()
        try:
            from db import db_singleton as _mp_db
            _mp_prov = _mp_db.get_provider("mcp.marketplaces", mask_secrets=False)
            if _mp_prov:
                for _t in _mp_prov.get("cached_tools") or []:
                    _tn = str(_t.get("name") or "").strip()
                    if _tn and _tn not in _shop_keep:
                        _mp_cached_names.add(_tn)
        except Exception:
            pass
        base_decls = [
            d for d in base_decls
            if getattr(d, "name", "") in _shop_keep
            or (
                getattr(d, "name", "") not in _mp_cached_names
                and not str(getattr(d, "name", "")).startswith(_shop_raw_prefixes)
            )
        ]
        base_decls.append(
            _make_decl(
                name="shop_search",
                description=(
                    "Smart ReAct shopping search across 50+ Russian stores: "
                    "marketplaces (Ozon, Wildberries, Yandex Market, Avito, Lamoda, AliExpress), "
                    "DIY & tools (Лемана ПРО / Леруа, ВсеИнструменты, Петрович, Бауцентр, Максидом), "
                    "electronics & PC (DNS, Citilink, М.Видео, Эльдорадо, ОнлайнТрейд, Regard), "
                    "groceries (ВкусВилл, Яндекс Лавка/Еда, Пятёрочка, Перекрёсток, Лента, Магнит, Ашан, Метро, Глобус, Азбука Вкуса), "
                    "pharmacies (Ютека, Еаптека, Аптека.ру, Здравсити), cosmetics (Золотое Яблоко), books (Читай-город), "
                    "digital goods, subscriptions, keys & accounts (Plati.Market, FunPay, GGSel, Playerok, WMCentre), "
                    "and basket/price-history comparisons. "
                    "ALWAYS call this for ANY product, subscription, digital key/account, grocery, medicine, DIY, or price/shopping request or follow-up — NEVER substitute generic web_search when the user asks to find/buy something on marketplaces!"
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(
                            type=types.Type.STRING,
                            description="User's product search request in plain Russian (e.g. 'найди хорошие наушники Sony WH-1000XM5').",
                        ),
                    },
                    required=["query"],
                ),
            )
        )

    # Wrap low-level Cian tools behind the universal ReAct realty_search agent
    if "cian_search" in declared_names:
        base_decls = [d for d in base_decls if getattr(d, "name", "") not in ("cian_search", "cian_card")]
        base_decls.append(
            _make_decl(
                name="realty_search",
                description=(
                    "Expert Cian real estate search (uses chat history, inspects top listing cards, filters fakes, "
                    "and sends a formatted HTML card with links to Telegram). ALWAYS use this for buying/renting flats/houses."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(
                            type=types.Type.STRING,
                            description="User's real estate request in plain Russian.",
                        ),
                    },
                    required=["query"],
                ),
            )
        )

    # Wrap any other external MCP provider that has `smart_search_enabled: true` behind `smart_mcp_search`
    try:
        from db import db_singleton as _decl_db
        _smart_provs = []
        _wrapped_raw = set()
        for _p in _decl_db.list_providers(mask_secrets=False, enabled_only=True):
            _pid = str(_p.get("id") or "").strip()
            if _p.get("kind") == "builtin" or _pid in ("mcp.travel", "mcp.marketplaces"):
                continue
            _cfg = _p.get("config") or {}
            if not _cfg.get("smart_search_enabled"):
                continue
            _smart_provs.append(f"{_pid} ({_p.get('title') or _pid})")
            for _t in _p.get("cached_tools") or []:
                _tn = str(_t.get("name") or "").strip()
                if _tn:
                    _wrapped_raw.add(_tn)
        if _smart_provs:
            base_decls = [d for d in base_decls if getattr(d, "name", "") not in _wrapped_raw]
            base_decls.append(
                _make_decl(
                    name="smart_mcp_search",
                    description=(
                        "Universal ReAct smart search over configured external MCP providers "
                        "(uses history, optional clarification wizard, Serper web research, and sends a formatted HTML card to Telegram). "
                        f"Available providers: {', '.join(_smart_provs)}."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "provider_id": types.Schema(
                                type=types.Type.STRING,
                                description="Target MCP provider id (e.g. 'mcp.leroy').",
                            ),
                            "query": types.Schema(
                                type=types.Type.STRING,
                                description="User's search request in plain Russian.",
                            ),
                        },
                        required=["provider_id", "query"],
                    ),
                )
            )
    except Exception:
        pass

    # Add cross-source deep search across Mail IMAP, Telegram, and MAX (keep quick list/read tools intact)
    if any(t in declared_names for t in ("mail_search", "tg_search_messages", "max_search_messages")):
        base_decls.append(
            _make_decl(
                name="personal_search",
                description=(
                    "Deep cross-search across Mail IMAP, Telegram, and MAX with synonyms and expert summary "
                    "(use for thematic/multi-source searches or verifying sums/bookings/receipts/codes across accounts). "
                    "Keep direct list/read tools for simple recent-message checks."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(
                            type=types.Type.STRING,
                            description="What to search for across mail, Telegram, and MAX in plain Russian.",
                        ),
                        "owner": types.Schema(
                            type=types.Type.STRING,
                            description="Optional mailbox/account owner ('denis', 'sveta').",
                        ),
                    },
                    required=["query"],
                ),
            )
        )

    return base_decls
