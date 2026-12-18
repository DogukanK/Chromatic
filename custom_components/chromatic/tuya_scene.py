"""Opt-in scene transitions for a known LocalTuya RGB+CCT layout."""

from __future__ import annotations

from colorsys import rgb_to_hsv

from homeassistant.helpers import entity_registry as er

from .color import RGB

_LAYOUT = {
    "id": "20",
    "brightness": "22",
    "brightness_lower": "10",
    "brightness_upper": "1000",
    "color": "24",
    "color_mode": "21",
    "color_mode_set": "0",
    "color_temp": "23",
    "scene": "25",
}


def device_id_for_light(hass, entity_id: str) -> str | None:
    """Resolve the public LocalTuya action target from a known device config."""
    if not hass.services.has_service("localtuya", "set_dp"):
        return None
    entity = er.async_get(hass).async_get(entity_id)
    if not entity or entity.platform != "localtuya" or not entity.config_entry_id:
        return None
    prefix, suffix = "local_", "_20"
    if not entity.unique_id.startswith(prefix) or not entity.unique_id.endswith(suffix):
        return None
    device_id = entity.unique_id[len(prefix):-len(suffix)]
    entry = hass.config_entries.async_get_entry(entity.config_entry_id)
    if not entry or entry.domain != "localtuya":
        return None
    device = entry.data.get("devices", {}).get(device_id)
    if (
        not device
        or device.get("node_id")
        or str(device.get("protocol_version")) not in {"3.3", "3.5"}
    ):
        return None
    dps = {
        dp.split(" ", 1)[0]
        for dp in (device.get("dps_strings") or ())
        if isinstance(dp, str)
    }
    if not {"20", "21", "22", "23", "24", "25"} <= dps:
        return None
    if any(
        config.get("platform") == "light"
        and all(str(config.get(key)) == value for key, value in _LAYOUT.items())
        for config in (device.get("entities") or ())
    ):
        return device_id
    return None


def plain_light_mode(state) -> str | None:
    """Recognize the two LocalTuya modes we can restore with standard services."""
    if not state or state.state != "on":
        return None
    attrs = state.attributes
    mode, raw_mode = attrs.get("color_mode"), attrs.get("raw_color_mode")
    if mode == "hs" and raw_mode == "colour" and attrs.get("hs_color") is not None:
        return "colour"
    if (
        mode == "color_temp"
        and raw_mode == "white"
        and attrs.get("color_temp_kelvin") is not None
    ):
        return "white"
    return None


def scene_data(rgb: RGB, brightness: float, duration: float, source: RGB | None = None) -> str:
    """Encode gradient units and a terminal static target in one DP25 write."""
    ticks = min(40, max(1, round(duration * 10)))
    value = min(1000, max(10, round(10 + 990 * brightness / 100)))

    def chroma(color: RGB) -> tuple[int, int]:
        h, s, _ = rgb_to_hsv(*(channel / 255 for channel in color))
        return round(h * 360) % 360, round(s * 1000)

    def unit(t: int, mode: int, h: int, s: int) -> str:
        return f"{t:02x}{t:02x}{mode:02x}{h:04x}{s:04x}{value:04x}00000000"

    target_h, target_s = chroma(rgb)
    start = chroma(source) if source is not None else (target_h, target_s)
    if ticks < 5 or start == (target_h, target_s):
        return "18" + unit(ticks, 2, target_h, target_s) + unit(0, 0, target_h, target_s)

    start_h, start_s = start
    if start_s == 0:
        start_h = target_h
    if target_s == 0:
        target_h = start_h
    delta_h = (target_h - start_h + 180) % 360 - 180
    frames = [unit(1, 2, start_h, start_s)]
    remaining = ticks - 1
    for step, fraction in enumerate((0.18, 0.48, 0.80, 1.0), 1):
        span = round(remaining * step / 4) - round(remaining * (step - 1) / 4)
        hue = round(start_h + delta_h * fraction) % 360
        saturation = round(start_s + (target_s - start_s) * fraction)
        frames.append(unit(span, 2, hue, saturation))
    return "18" + "".join(frames) + unit(0, 0, target_h, target_s)
