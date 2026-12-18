"""Verify the opt-in adapter and the payload sent through Home Assistant."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from custom_components.chromatic.color import rgb_to_lab
from custom_components.chromatic.lights import LightManager
from custom_components.chromatic.models import Settings
from custom_components.chromatic.transitions import decide
from custom_components.chromatic.tuya_scene import device_id_for_light, scene_data

LIGHT = "light.test_bulb"
DEVICE = "synthetic_bulb"
PROFILE = {
    "strategy": "tuya_scene",
    "software_hz": 2,
    "high_rate_confirmed": False,
    "allow_software": False,
    "hardware_interval": 0,
    "hardware_max_duration": 4,
    "min_delta": 0.002,
}


def decode_units(packet):
    data = bytes.fromhex(packet)
    return [data[i:i + 13] for i in range(1, len(data), 13)]


def dps_value(unit):
    return tuple(int.from_bytes(unit[i:i + 2]) for i in (3, 5, 7))


def plain_light():
    return SimpleNamespace(
        state="on",
        attributes={
            "brightness": 128,
            "color_mode": "hs",
            "raw_color_mode": "colour",
            "supported_color_modes": ["hs", "color_temp"],
            "hs_color": (2, 100),
            "effect": "Mode Color",
        },
    )


def setup():
    light = plain_light()
    device = {
        "protocol_version": "3.5",
        "dps_strings": ["20 (value: True)", "21", "22", "23", "24", "25"],
        "entities": [{
            "platform": "light", "id": "20", "brightness": "22",
            "brightness_lower": 10, "brightness_upper": 1000,
            "color": "24", "color_mode": "21", "color_mode_set": "0",
            "color_temp": "23", "scene": "25",
        }],
    }
    entry = SimpleNamespace(domain="localtuya", data={"devices": {DEVICE: device}})
    entity = SimpleNamespace(
        platform="localtuya", config_entry_id="config", unique_id=f"local_{DEVICE}_20",
    )
    hass = SimpleNamespace(
        states={LIGHT: light},
        services=SimpleNamespace(has_service=Mock(return_value=True), async_call=AsyncMock()),
        config_entries=SimpleNamespace(async_get_entry=Mock(return_value=entry)),
    )
    registry = SimpleNamespace(async_get=Mock(return_value=entity))
    return hass, registry, device


class SceneTests(unittest.TestCase):
    def test_seeded_gradient_ends_with_the_same_static_color(self):
        units = decode_units(scene_data((0, 0, 255), 50, 2.4, (255, 0, 0)))
        self.assertEqual(len(units), 6)
        self.assertEqual(sum(unit[0] for unit in units), 24)
        self.assertTrue(all(unit[0] == unit[1] and unit[2] == 2 for unit in units[:-1]))
        self.assertEqual(dps_value(units[0]), (0, 1000, 505))
        self.assertEqual(units[-1][:3], bytes(3))
        self.assertEqual(dps_value(units[-1]), (240, 1000, 505))
        self.assertEqual(dps_value(units[-2]), dps_value(units[-1]))

    def test_short_or_unseeded_fade_has_two_units(self):
        gradient, final = decode_units(scene_data((255, 0, 0), 20, 0.2, (0, 0, 255)))
        self.assertEqual(gradient[:3], bytes((2, 2, 2)))
        self.assertEqual(final[:3], bytes(3))
        self.assertEqual(gradient[3:], final[3:])

    def test_rejects_an_unverified_config(self):
        hass, registry, device = setup()
        with patch("custom_components.chromatic.tuya_scene.er.async_get", return_value=registry):
            self.assertEqual(device_id_for_light(hass, LIGHT), DEVICE)
            device["entities"][0]["scene"] = "51"
            self.assertIsNone(device_id_for_light(hass, LIGHT))
            device["entities"][0]["scene"] = "25"
            device["dps_strings"].remove("25")
            self.assertIsNone(device_id_for_light(hass, LIGHT))

    def test_strategy_is_opt_in_and_respects_fallback(self):
        self.assertEqual(decide(PROFILE, False, supports_tuya_scene=True).strategy, "tuya_scene")
        self.assertEqual(decide(PROFILE | {"strategy": "auto"}, False, supports_tuya_scene=True).strategy, "disabled")
        self.assertEqual(decide(PROFILE, True).strategy, "hardware")
        self.assertEqual(decide(PROFILE, False).reason, "tuya_scene_unavailable")
        self.assertEqual(decide(PROFILE | {"allow_software": True}, False).strategy, "software")
        self.assertEqual(decide(PROFILE, False, unstable=True, supports_tuya_scene=True).strategy, "disabled")


class LightTests(unittest.IsolatedAsyncioTestCase):
    async def test_device_action_and_color_restore(self):
        hass, registry, _device = setup()
        manager = LightManager(hass, Settings(mode="static"), Mock())
        with patch("custom_components.chromatic.tuya_scene.er.async_get", return_value=registry):
            self.assertEqual(manager.tuya_scene_device(LIGHT), DEVICE)
            worker = manager.worker(LIGHT)
            await worker.move((rgb_to_lab((0, 0, 255)), 60), 2.4, PROFILE, False, supports_tuya_scene=True)
            await worker.task
            hass.services.async_call.assert_awaited_once()
            domain, service, data = hass.services.async_call.await_args.args
            self.assertEqual((domain, service), ("localtuya", "set_dp"))
            self.assertEqual(data["device_id"], DEVICE)
            self.assertEqual(data["value"]["21"], "scene")
            self.assertNotIn("20", data["value"])
            self.assertEqual(decode_units(data["value"]["25"])[-1][:3], bytes(3))
            self.assertEqual(
                manager._restore_data(LIGHT, manager.originals[LIGHT]),
                ("turn_on", {"entity_id": LIGHT, "brightness": 128, "hs_color": (2, 100)}),
            )
            # With an active DP25 scene, only the new scene is written.
            updated = plain_light()
            updated.attributes["raw_color_mode"] = "scene"
            hass.states[LIGHT] = updated
            await worker.move((rgb_to_lab((0, 255, 0)), 42), 2.4, PROFILE, False, supports_tuya_scene=True)
            await worker.task
            values = hass.services.async_call.await_args.args[2]["value"]
            self.assertEqual(set(values), {"25"})
            service, data = manager._restore_data(LIGHT, plain_light())
            await manager.call(LIGHT, service, data)
            self.assertEqual(hass.services.async_call.await_args.args[:2], ("light", "turn_on"))

    def test_white_restore_keeps_brightness_and_temperature(self):
        state = SimpleNamespace(
            state="on",
            attributes={
                "brightness": 95, "color_mode": "color_temp", "raw_color_mode": "white",
                "color_temp_kelvin": 3000, "effect": "Default",
            },
        )
        self.assertEqual(
            LightManager._restore_data(LIGHT, state),
            ("turn_on", {"entity_id": LIGHT, "brightness": 95, "color_temp_kelvin": 3000}),
        )

    async def test_nonstatic_and_off_lights_do_not_use_the_adapter(self):
        hass, registry, _device = setup()
        with patch("custom_components.chromatic.tuya_scene.er.async_get", return_value=registry):
            manager = LightManager(hass, Settings(mode="color_field"), Mock())
            self.assertIsNone(manager.tuya_scene_device(LIGHT))
            manager.settings.mode = "static"
            hass.states[LIGHT].state = "off"
            self.assertIsNone(manager.tuya_scene_device(LIGHT))
