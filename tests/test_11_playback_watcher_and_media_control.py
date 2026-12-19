"""Tests for multi-zone PlaybackStateWatcher, media_control, DACP routing, and MA MCP suppression."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from playback_watcher import PlaybackStateWatcher


def _make_dm(devices):
    dm = MagicMock()
    dm.get_all_devices.return_value = devices
    dm.get_device.side_effect = lambda m: next((d for d in devices if d.get("mac", "").lower() == m.lower()), None)
    dm.get_device_config.side_effect = lambda m: dict((dm.get_device(m) or {}).get("config") or {})
    dm.update_device_config = AsyncMock()
    dm.send_command = AsyncMock(return_value=True)
    return dm


def _make_ha(states: dict):
    ha = MagicMock()
    ha.get_entity_state = AsyncMock(side_effect=lambda eid: states.get(eid))
    ha.call_ha_action = AsyncMock(return_value={"status": "success"})
    return ha


@pytest.mark.asyncio
async def test_ma_priority_over_airplay_and_media_control():
    w = PlaybackStateWatcher()
    dev = {
        "mac": "b8:87:6e:59:fb:38",
        "name": "Гостиная",
        "device_type": "yandex_station",
        "config": {"music_player": "media_player.living_room", "speaker_volume": 0.2},
    }
    dm = _make_dm([dev])
    ha = _make_ha({"media_player.living_room": {"state": "playing", "attributes": {"volume_level": 0.4, "media_title": "Track"}}})
    w.update_from_station_media_state(
        "b8:87:6e:59:fb:38",
        {"airplay_active": True, "music_volume": 0.95, "airplay_meta": {"session_active": True, "dacp_ready": True}},
        device_manager=dm,
    )
    res = await w.execute_media_control("pause", ha_api=ha, device_manager=dm, dev=dev)
    assert res["status"] == "success"
    assert res["source"] == "ma"
    ha.call_ha_action.assert_awaited_once_with(
        domain="media_player",
        service="media_pause",
        service_data={"entity_id": "media_player.living_room"},
    )

    res_vol = await w.execute_media_control("volume_up", ha_api=ha, device_manager=dm, dev=dev)
    assert res_vol["status"] == "success"
    assert res_vol["volume_level"] == 0.52


@pytest.mark.asyncio
async def test_airplay_dacp_pause_next_and_volume():
    w = PlaybackStateWatcher()
    dev = {
        "mac": "b8:87:6e:59:fb:38",
        "name": "Гостиная",
        "device_type": "yandex_station",
        "config": {"music_player": "media_player.living_room"},
    }
    dm = _make_dm([dev])
    ha = _make_ha({"media_player.living_room": {"state": "idle", "attributes": {}}})
    w.update_from_station_media_state(
        "b8:87:6e:59:fb:38",
        {
            "airplay_active": True,
            "music_volume": 0.95,
            "airplay_meta": {
                "session_active": True,
                "dacp_ready": True,
                "client_ip": "fd53:de37:29d7::1",
                "title": "Bring The Pain",
                "artist": "Method Man",
            },
        },
        device_manager=dm,
    )

    async def _fake_send(mac, cmd):
        if cmd.get("type") == "airplay_control":
            w.resolve_airplay_control_result(cmd["req_id"], {"ok": True, "via": "dacp", "status": 200})
        return True

    dm.send_command = AsyncMock(side_effect=_fake_send)

    res_next = await w.execute_media_control("next", ha_api=ha, device_manager=dm, dev=dev)
    assert res_next["status"] == "success"
    assert res_next["source"] == "airplay"
    assert res_next["via"] == "dacp"

    res_vol = await w.execute_media_control("volume_down", ha_api=ha, device_manager=dm, dev=dev)
    assert res_vol["status"] == "success"
    assert res_vol["via"] == "dacp"


@pytest.mark.asyncio
async def test_idle_volume_changes_speaker_volume_and_resume_last_source():
    w = PlaybackStateWatcher()
    dev = {
        "mac": "b8:87:6e:59:fb:38",
        "name": "Гостиная",
        "device_type": "yandex_station",
        "config": {"music_player": "media_player.living_room", "speaker_volume": 0.2},
    }
    dm = _make_dm([dev])
    ha = _make_ha({"media_player.living_room": {"state": "idle", "attributes": {}}})

    res_v = await w.execute_media_control("volume_up", ha_api=ha, device_manager=dm, dev=dev)
    assert res_v["target"] == "assistant_voice"
    assert res_v["speaker_volume"] == 0.24
    dm.update_device_config.assert_awaited_once_with("b8:87:6e:59:fb:38", {"speaker_volume": 0.24})

    w.mark_source_started("ma", dev=dev, device_manager=dm)
    z = w.zones["dev:b8:87:6e:59:fb:38"]
    z.source = "none"
    z.state = "idle"
    res_p = await w.execute_media_control("play", ha_api=ha, device_manager=dm, dev=dev)
    assert res_p["status"] == "success"
    assert res_p["source"] == "ma"


@pytest.mark.asyncio
async def test_multizone_target_and_all():
    w = PlaybackStateWatcher()
    dev1 = {
        "mac": "aa:aa:aa:aa:aa:01",
        "name": "Гостиная",
        "device_type": "yandex_station",
        "config": {"music_player": "media_player.living", "area": "Гостиная"},
    }
    dev2 = {
        "mac": "aa:aa:aa:aa:aa:02",
        "name": "Кухня",
        "device_type": "yandex_station",
        "config": {"music_player": "media_player.kitchen", "area": "Кухня"},
    }
    dm = _make_dm([dev1, dev2])
    ha = _make_ha({
        "media_player.living": {"state": "playing", "attributes": {}},
        "media_player.kitchen": {"state": "playing", "attributes": {}},
    })

    # Ambiguous from Telegram when 2 zones playing
    res_amb = await w.execute_media_control("pause", ha_api=ha, device_manager=dm, dev=None)
    assert res_amb["status"] == "error"
    assert "несколько колонок" in res_amb["error"]

    # Target specific room
    res_k = await w.execute_media_control("pause", target="кухня", ha_api=ha, device_manager=dm, dev=None)
    assert res_k["status"] == "success"
    assert res_k["zone"] == "Кухня"

    # Target all
    res_all = await w.execute_media_control("stop", target="all", ha_api=ha, device_manager=dm, dev=None)
    assert res_all["status"] == "success"
    assert len(res_all["zones"]) == 2


def test_declarations_hide_redundant_ma_mcp_transport_tools():
    from capabilities.declarations import build_all_tool_declarations
    from google.genai import types

    fake_reg = MagicMock()
    fake_reg.get_active_tool_specs.return_value = [
        {"name": "search_music", "description": "s", "parameters": {"type": "OBJECT", "properties": {}}},
        {"name": "play", "description": "p", "parameters": {"type": "OBJECT", "properties": {}}},
        {"name": "control_player", "description": "c", "parameters": {"type": "OBJECT", "properties": {}}},
        {"name": "set_volume", "description": "v", "parameters": {"type": "OBJECT", "properties": {}}},
    ]
    decls = build_all_tool_declarations(
        manual_vad=True,
        model_name="models/gemini-3.8-live",
        plugin_registry=fake_reg,
        _json_schema_to_genai=lambda s: types.Schema(type=types.Type.OBJECT, properties={}),
    )
    names = {d.name for d in decls}
    assert "media_control" in names
    assert "search_music" in names
    assert "play" in names
    assert "control_player" not in names
    assert "set_volume" not in names
    assert "search_music_assistant" not in names
    assert "play_music_assistant" not in names
