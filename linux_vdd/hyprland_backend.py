"""
Hyprland backend for virtual display management via hyprctl.

Uses headless outputs and hl.monitor (Hyprland 0.55+) or keyword monitor
(older versions) to create virtual displays on Wayland.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .display_manager import DisplayManager, Mode, Output, VirtualDisplay


def _models():
    from .display_manager import Mode, Output, VirtualDisplay
    return Mode, Output, VirtualDisplay

VDD_OUTPUT_PREFIX = "vdd-"
_HYPRLAND_VERSION_RE = re.compile(r"Hyprland\s+(\d+)\.(\d+)")


def check_hyprctl_available() -> bool:
    try:
        _hyprctl("version", check=False)
        return True
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


def detect_hyprland() -> bool:
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") is None:
        return False
    return check_hyprctl_available()


def _hyprctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["hyprctl", *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _hyprctl_json(*args: str) -> list | dict:
    result = _hyprctl("-j", *args)
    return json.loads(result.stdout)


def _hyprland_version() -> tuple[int, int]:
    try:
        result = _hyprctl("version", check=False)
        match = _HYPRLAND_VERSION_RE.search(result.stdout)
        if match:
            return int(match.group(1)), int(match.group(2))
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass
    return 0, 0


def _supports_eval() -> bool:
    major, minor = _hyprland_version()
    return major > 0 or minor >= 55


def is_vdd_output(name: str) -> bool:
    return name.startswith(VDD_OUTPUT_PREFIX)


def _format_refresh(refresh: float) -> str:
    if abs(refresh - round(refresh)) < 0.01:
        return str(int(round(refresh)))
    return f"{refresh:g}"


def _format_mode(width: int, height: int, refresh: float) -> str:
    return f"{width}x{height}@{_format_refresh(refresh)}"


def parse_monitors(active_only: bool = False) -> list[dict]:
    try:
        args = ["monitors", "all"] if not active_only else ["monitors"]
        data = _hyprctl_json(*args)
    except (FileNotFoundError, subprocess.CalledProcessError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return data
    return []


def _monitor_to_output(monitor: dict):
    Mode, Output, VirtualDisplay = _models()
    mode = Mode(
        width=monitor["width"],
        height=monitor["height"],
        refresh=float(monitor.get("refreshRate", 60)),
        name=_format_mode(
            monitor["width"],
            monitor["height"],
            float(monitor.get("refreshRate", 60)),
        ),
        current=True,
    )
    return Output(
        name=monitor["name"],
        connected=True,
        active=not monitor.get("disabled", False),
        modes=[mode],
        current_mode=mode,
        position_x=int(monitor.get("x", 0)),
        position_y=int(monitor.get("y", 0)),
        width=monitor["width"],
        height=monitor["height"],
    )


def get_physical_outputs() -> list:
    return [
        _monitor_to_output(m)
        for m in parse_monitors(active_only=True)
        if not is_vdd_output(m["name"]) and not m.get("disabled", False)
    ]


def get_vdd_outputs() -> list:
    return [
        _monitor_to_output(m)
        for m in parse_monitors(active_only=True)
        if is_vdd_output(m["name"])
    ]


def get_primary_output():
    monitors = parse_monitors(active_only=True)
    physical = [m for m in monitors if not is_vdd_output(m["name"]) and not m.get("disabled", False)]
    if not physical:
        return None

    for monitor in physical:
        if monitor.get("focused"):
            return _monitor_to_output(monitor)

    return _monitor_to_output(physical[0])


def _compute_position(
    position: str,
    relative_to: Optional[str],
    width: int,
    height: int,
    monitors: list[dict],
) -> tuple[str, Optional[str]]:
    """Return (position_string, mirror_target)."""
    physical = [m for m in monitors if not is_vdd_output(m["name"]) and not m.get("disabled", False)]
    if not physical:
        return "0x0", None

    ref = None
    if relative_to:
        ref = next((m for m in physical if m["name"] == relative_to), None)
    if ref is None:
        ref = physical[0]

    rx, ry = int(ref["x"]), int(ref["y"])
    rw, rh = int(ref["width"]), int(ref["height"])

    if position == "left-of":
        return f"{rx - width}x{ry}", None
    if position == "above":
        return f"{rx}x{ry - height}", None
    if position == "below":
        return f"{rx}x{ry + rh}", None
    if position == "same-as":
        return f"{rx}x{ry}", ref["name"]
    # Default: right-of
    return f"{rx + rw}x{ry}", None


def _set_monitor(
    output: str,
    *,
    mode: Optional[str] = None,
    position: Optional[str] = None,
    scale: str = "1",
    mirror: Optional[str] = None,
    disabled: bool = False,
):
    if _supports_eval():
        fields = [f'output = "{output}"']
        if disabled:
            fields.append("disabled = true")
        else:
            fields.append("disabled = false")
            if mode is not None:
                fields.append(f'mode = "{mode}"')
            if position is not None:
                fields.append(f'position = "{position}"')
            fields.append(f'scale = "{scale}"')
            if mirror:
                fields.append(f'mirror = "{mirror}"')
        lua = "hl.monitor({ " + ", ".join(fields) + " })"
        result = _hyprctl("eval", lua, check=False)
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(err or f"Failed to configure monitor {output}")
        if err := (result.stdout or "").strip():
            if err.startswith("error:"):
                raise RuntimeError(err)
        return

    if disabled:
        raise RuntimeError(
            "Disabling monitors via hyprctl keyword is not supported on "
            "Hyprland versions older than 0.55."
        )

    if mode is None or position is None:
        raise RuntimeError("Mode and position are required.")

    spec = f"{output},{mode},{position},{scale}"
    result = _hyprctl("keyword", "monitor", spec, check=False)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(err or f"Failed to configure monitor {output}")


def _get_monitor(name: str) -> Optional[dict]:
    return next(
        (m for m in parse_monitors(active_only=False) if m["name"] == name),
        None,
    )


def _format_scale(monitor: dict) -> str:
    scale = monitor.get("scale", 1)
    if isinstance(scale, float) and scale == int(scale):
        return str(int(scale))
    return str(scale)


def _ensure_monitor_active(vd: "VirtualDisplay", monitor: Optional[dict] = None):
    """Re-enable a disabled output with its configured mode/position."""
    monitor = monitor or _get_monitor(vd.output)
    if monitor is None:
        _create_headless_output(vd.output)
        time.sleep(0.25)
        monitor = _get_monitor(vd.output)

    if monitor is None:
        raise RuntimeError(f"Output {vd.output} does not exist in Hyprland.")

    mode = _format_mode(vd.width, vd.height, vd.refresh)
    position = f"{int(monitor.get('x', 0))}x{int(monitor.get('y', 0))}"
    scale = _format_scale(monitor)

    for _ in range(6):
        _set_monitor(
            vd.output,
            mode=mode,
            position=position,
            scale=scale,
            disabled=False,
        )
        time.sleep(0.1)
        current = _get_monitor(vd.output)
        if current and not current.get("disabled", False):
            return

    raise RuntimeError(
        f"Failed to enable {vd.output}. Hyprland still reports it as disabled."
    )


def _create_headless_output(name: str):
    result = _hyprctl("output", "create", "headless", name, check=False)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        if "already exists" not in err.lower():
            raise RuntimeError(err or f"Failed to create headless output {name}")


def _remove_output(name: str):
    result = _hyprctl("output", "remove", name, check=False)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        if "not found" not in err.lower():
            raise RuntimeError(err or f"Failed to remove output {name}")


def _next_output_name(managed_names: set[str]) -> str:
    existing = {m["name"] for m in parse_monitors(active_only=False)}
    used = managed_names | existing
    index = 1
    while f"{VDD_OUTPUT_PREFIX}{index}" in used:
        index += 1
    return f"{VDD_OUTPUT_PREFIX}{index}"


def _apply_display(
    vd: "VirtualDisplay",
    position: str = "right-of",
    relative_to: Optional[str] = None,
):
    monitors = parse_monitors(active_only=False)
    pos, mirror = _compute_position(position, relative_to, vd.width, vd.height, monitors)
    mode = _format_mode(vd.width, vd.height, vd.refresh)

    existing = next((m for m in monitors if m["name"] == vd.output), None)
    if existing is None:
        _create_headless_output(vd.output)
        time.sleep(0.25)
    elif existing.get("disabled", False):
        _ensure_monitor_active(vd, existing)

    _set_monitor(
        vd.output,
        mode=mode,
        position=pos,
        scale="1",
        mirror=mirror,
        disabled=False,
    )

    for _ in range(6):
        monitor = _get_monitor(vd.output)
        if monitor and not monitor.get("disabled", False):
            if existing is None and (
                monitor["width"] != vd.width or monitor["height"] != vd.height
            ):
                _set_monitor(
                    vd.output,
                    mode=mode,
                    position=pos,
                    scale="1",
                    mirror=mirror,
                    disabled=False,
                )
                time.sleep(0.1)
                continue
            break
        _set_monitor(
            vd.output,
            mode=mode,
            position=pos,
            scale="1",
            mirror=mirror,
            disabled=False,
        )
        time.sleep(0.1)
    else:
        monitor = _get_monitor(vd.output)
        if monitor and monitor.get("disabled", False):
            raise RuntimeError(
                f"Failed to activate {vd.output}. Hyprland still reports disabled."
            )

    pos_flag = f"--{position.replace('_', '-')}"
    if relative_to:
        vd.position = f"{pos_flag} {relative_to}"
    else:
        vd.position = pos_flag


def create_display(
    manager: "DisplayManager",
    width: int,
    height: int,
    refresh: float,
    output: Optional[str] = None,
    position: str = "right-of",
    relative_to: Optional[str] = None,
):
    _, _, VirtualDisplay = _models()
    managed_names = {vd.output for vd in manager.managed_displays}
    if output is None:
        output = _next_output_name(managed_names)
    elif output in managed_names:
        raise RuntimeError(f"Output {output} is already managed.")

    vd = VirtualDisplay(
        output=output,
        mode_name=_format_mode(width, height, refresh),
        width=width,
        height=height,
        refresh=refresh,
        active=False,
    )
    _apply_display(vd, position=position, relative_to=relative_to)
    vd.active = True
    return vd


def enable_display(
    vd: "VirtualDisplay",
    position: str = "right-of",
    relative_to: Optional[str] = None,
):
    if relative_to is None:
        relative_to = _relative_from_flag(vd.position)
    if vd.position:
        position = _position_from_flag(vd.position)

    monitors = parse_monitors(active_only=False)
    if vd.output not in {m["name"] for m in monitors}:
        _create_headless_output(vd.output)
        time.sleep(0.25)

    _apply_display(vd, position=position, relative_to=relative_to)
    vd.active = True


def disable_display(vd: "VirtualDisplay"):
    monitor = _get_monitor(vd.output)
    if monitor is None:
        vd.active = False
        return
    if monitor.get("disabled", False):
        vd.active = False
        return
    _set_monitor(vd.output, disabled=True)
    time.sleep(0.1)
    current = _get_monitor(vd.output)
    if current and not current.get("disabled", False):
        raise RuntimeError(f"Failed to disable {vd.output}.")
    vd.active = False


def remove_display(vd: "VirtualDisplay"):
    monitor = _get_monitor(vd.output)
    if monitor is None:
        return

    # Hyprland cannot remove disabled outputs — re-enable first.
    if monitor.get("disabled", False):
        _ensure_monitor_active(vd, monitor)
        time.sleep(0.15)

    _remove_output(vd.output)
    time.sleep(0.1)

    if _get_monitor(vd.output) is not None:
        raise RuntimeError(
            f"Failed to remove {vd.output} from Hyprland. "
            "Try running: hyprctl output remove " + vd.output
        )


def sync_state(manager: "DisplayManager"):
    """Sync managed displays with Hyprland and restore missing active outputs."""
    monitors = parse_monitors(active_only=False)
    monitor_map = {m["name"]: m for m in monitors}

    for vd in manager.managed_displays:
        monitor = monitor_map.get(vd.output)
        if monitor is None:
            if vd.active:
                try:
                    rel = _relative_from_flag(vd.position)
                    _apply_display(
                        vd,
                        position=_position_from_flag(vd.position),
                        relative_to=rel,
                    )
                    monitor_map[vd.output] = next(
                        m for m in parse_monitors(active_only=False)
                        if m["name"] == vd.output
                    )
                except RuntimeError:
                    vd.active = False
            continue

        if monitor.get("disabled", False):
            if vd.active:
                try:
                    rel = _relative_from_flag(vd.position)
                    _apply_display(
                        vd,
                        position=_position_from_flag(vd.position),
                        relative_to=rel,
                    )
                    monitor = _get_monitor(vd.output)
                except RuntimeError:
                    vd.active = False
                    continue
            else:
                vd.active = False
                continue

            if monitor and not monitor.get("disabled", False):
                vd.active = True
                vd.width = int(monitor["width"])
                vd.height = int(monitor["height"])
                vd.refresh = float(monitor.get("refreshRate", vd.refresh))
                vd.mode_name = _format_mode(vd.width, vd.height, vd.refresh)
            else:
                vd.active = False
            continue

        vd.active = not monitor.get("disabled", False)
        vd.width = int(monitor["width"])
        vd.height = int(monitor["height"])
        vd.refresh = float(monitor.get("refreshRate", vd.refresh))
        vd.mode_name = _format_mode(vd.width, vd.height, vd.refresh)

    # Only adopt untracked outputs during initial load — not on every refresh,
    # otherwise removed displays reappear when hyprctl removal is delayed.


def adopt_untracked(manager: "DisplayManager"):
    """Adopt existing vdd-* headless outputs not yet tracked by the app."""
    _, _, VirtualDisplay = _models()
    managed_names = {vd.output for vd in manager.managed_displays}
    adopted = False

    for monitor in parse_monitors(active_only=False):
        name = monitor["name"]
        if not is_vdd_output(name) or name in managed_names:
            continue
        manager.managed_displays.append(
            VirtualDisplay(
                output=name,
                mode_name=_format_mode(
                    monitor["width"],
                    monitor["height"],
                    float(monitor.get("refreshRate", 60)),
                ),
                width=int(monitor["width"]),
                height=int(monitor["height"]),
                refresh=float(monitor.get("refreshRate", 60)),
                active=not monitor.get("disabled", False),
            )
        )
        adopted = True

    if adopted:
        manager._save_state()


def _position_from_flag(position: str) -> str:
    if not position:
        return "right-of"
    for key in ("right-of", "left-of", "above", "below", "same-as"):
        if key in position:
            return key
    return "right-of"


def _relative_from_flag(position: str) -> Optional[str]:
    if not position or " " not in position:
        return None
    return position.split(" ", 1)[1].strip() or None
