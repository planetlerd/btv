#!/usr/bin/env python3
"""
Context-aware gamepad-to-pointer mapper for Bazzite Bigscreen.
Activates virtual mouse/navigation controls ONLY when a Firefox kiosk
streaming webapp is the focused window.
"""

import asyncio
import math
import time
import evdev
from evdev import UInput, ecodes
from pathlib import Path

# Virtual mouse + navigation keys
UINPUT_CAPS = {
    ecodes.EV_REL: [ecodes.REL_X, ecodes.REL_Y, ecodes.REL_WHEEL],
    ecodes.EV_KEY: [
        ecodes.BTN_LEFT,
        ecodes.BTN_RIGHT,
        ecodes.KEY_SPACE,
        ecodes.KEY_ESC,
        ecodes.KEY_LEFT,
        ecodes.KEY_RIGHT,
        ecodes.KEY_UP,
        ecodes.KEY_DOWN,
        ecodes.KEY_LEFTALT,
        ecodes.KEY_BACKSPACE,
    ],
}

DEADZONE = 0.18
MAX_CURSOR_SPEED = 18.0  # pixels per 16ms tick
SCROLL_INTERVAL = 0.12

active_webapp = False
ui: UInput | None = None


async def run_cmd(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    stdout, _ = await proc.communicate()
    return stdout.decode("utf-8", errors="ignore").strip()


async def poll_active_window():
    """Check every 350ms whether the active KWin window is a Firefox kiosk webapp."""
    global active_webapp
    while True:
        win_id = await run_cmd("kdotool", "getactivewindow")
        if win_id:
            win_class = (await run_cmd("kdotool", "getwindowclassname", win_id)).lower()
            pid_str = await run_cmd("kdotool", "getwindowpid", win_id)
            is_kiosk = False
            if "firefox" in win_class and pid_str.isdigit():
                try:
                    with open(f"/proc/{pid_str}/cmdline", "rb") as f:
                        cmdline = f.read().decode("utf-8", errors="ignore")
                    is_kiosk = "--kiosk" in cmdline
                except Exception:
                    pass
            active_webapp = is_kiosk
        else:
            active_webapp = False
        await asyncio.sleep(0.35 if active_webapp else 1.5)


def normalize_axis(val: int, min_v: int, max_v: int) -> float:
    mid = (max_v + min_v) / 2.0
    span = (max_v - min_v) / 2.0
    if span == 0:
        return 0.0
    norm = (val - mid) / span
    if abs(norm) < DEADZONE:
        return 0.0
    # Smooth quadratic curve for fine pointer control
    sign = 1.0 if norm > 0 else -1.0
    scaled = (abs(norm) - DEADZONE) / (1.0 - DEADZONE)
    return sign * (scaled ** 1.6)




def is_osk_active() -> bool:
    proc_root = Path("/proc")
    if not proc_root.exists():
        return False
    for pid_dir in proc_root.iterdir():
        if pid_dir.name.isdigit():
            try:
                if (pid_dir / "comm").read_text().strip() in (
                    "maliit-keyboard",
                    "plasma-keyboard",
                    "kwin-virtual-keyboard",
                ):
                    return True
            except OSError:
                pass
    return False

def is_game_active() -> bool:
    import subprocess
    try:
        out = subprocess.check_output(["ps", "-eo", "comm="], text=True, timeout=0.4)
    except Exception:
        return False
    for raw in out.splitlines():
        comm = raw.strip().lower()
        if not comm or comm == "oom_reaper":
            continue
        if comm in {"reaper", "wine", "wine64-preloader", "wineserver"}:
            return True
        if "proton" in comm or comm.endswith(".exe"):
            return True
    return False


def release_pointer_buttons(ui, rz_pressed: bool, lz_pressed: bool) -> tuple[bool, bool]:
    changed = False
    if rz_pressed:
        ui.write(ecodes.EV_KEY, ecodes.BTN_LEFT, 0)
        rz_pressed = False
        changed = True
    if lz_pressed:
        ui.write(ecodes.EV_KEY, ecodes.BTN_RIGHT, 0)
        lz_pressed = False
        changed = True
    if changed:
        ui.syn()
    return rz_pressed, lz_pressed

def find_matching_gamepad_path(expected_name: str, expected_phys: str | None) -> str | None:
    for path in sorted(evdev.list_devices()):
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        try:
            same_phys = bool(expected_phys) and getattr(dev, "phys", None) == expected_phys
            same_name = dev.name == expected_name
            if same_phys or same_name:
                return path
        finally:
            dev.close()
    return None

async def handle_gamepad(path: str):
    global ui
    rx, ry, ly = 0.0, 0.0, 0.0
    hat_y = 0
    last_scroll = 0.0

    try:
        dev = evdev.InputDevice(path)
    except OSError:
        return

    abs_info = {code: info for code, info in dev.capabilities().get(ecodes.EV_ABS, [])}
    rx_info = abs_info.get(ecodes.ABS_RX)
    ry_info = abs_info.get(ecodes.ABS_RY)
    ly_info = abs_info.get(ecodes.ABS_Y)
    z_info = abs_info.get(ecodes.ABS_Z)
    rz_info = abs_info.get(ecodes.ABS_RZ)

    rz_pressed = False
    lz_pressed = False
    hat_x_last = 0.0

    async def read_events():
        nonlocal rx, ry, ly, hat_y, rz_pressed, lz_pressed, hat_x_last
        async for ev in dev.async_read_loop():
            if ev.type == ecodes.EV_ABS:
                if ev.code == ecodes.ABS_RX and rx_info:
                    rx = normalize_axis(ev.value, rx_info.min, rx_info.max)
                elif ev.code == ecodes.ABS_RY and ry_info:
                    ry = normalize_axis(ev.value, ry_info.min, ry_info.max)
                elif ev.code == ecodes.ABS_Y and ly_info:
                    ly = normalize_axis(ev.value, ly_info.min, ly_info.max)
                elif ev.code == ecodes.ABS_HAT0Y:
                    hat_y = ev.value
                elif ev.code == ecodes.ABS_RZ and rz_info and active_webapp and ui:
                    threshold_hi = rz_info.min + (rz_info.max - rz_info.min) * 0.6
                    threshold_lo = rz_info.min + (rz_info.max - rz_info.min) * 0.3
                    if ev.value >= threshold_hi and not rz_pressed:
                        rz_pressed = True
                        ui.write(ecodes.EV_KEY, ecodes.BTN_LEFT, 1)
                        ui.syn()
                    elif ev.value <= threshold_lo and rz_pressed:
                        rz_pressed = False
                        ui.write(ecodes.EV_KEY, ecodes.BTN_LEFT, 0)
                        ui.syn()
                elif ev.code == ecodes.ABS_Z and z_info and active_webapp and ui:
                    threshold_hi = z_info.min + (z_info.max - z_info.min) * 0.6
                    threshold_lo = z_info.min + (z_info.max - z_info.min) * 0.3
                    if ev.value >= threshold_hi and not lz_pressed:
                        lz_pressed = True
                        ui.write(ecodes.EV_KEY, ecodes.BTN_RIGHT, 1)
                        ui.syn()
                    elif ev.value <= threshold_lo and lz_pressed:
                        lz_pressed = False
                        ui.write(ecodes.EV_KEY, ecodes.BTN_RIGHT, 0)
                        ui.syn()
                elif ev.code == ecodes.ABS_HAT0X and active_webapp and ui and not is_game_active():
                    now_hx = time.monotonic()
                    if ev.value in (-1, 1) and (now_hx - hat_x_last) >= 0.14:
                        hat_x_last = now_hx
                        key = ecodes.KEY_LEFT if ev.value == -1 else ecodes.KEY_RIGHT
                        ui.write(ecodes.EV_KEY, key, 1)
                        ui.write(ecodes.EV_KEY, key, 0)
                        ui.syn()

            elif ev.type == ecodes.EV_KEY:
                if not (active_webapp and ui and not is_game_active()):
                    rz_pressed, lz_pressed = release_pointer_buttons(ui, rz_pressed, lz_pressed)
                    continue
                if ev.value == 2:
                    continue
                osk_open = is_osk_active()
                # A / Cross -> Left Click (suppressed while OSK is open)
                if ev.code == ecodes.BTN_SOUTH and ev.value in (0, 1):
                    if not osk_open:
                        ui.write(ecodes.EV_KEY, ecodes.BTN_LEFT, ev.value)
                        ui.syn()
                # Digital triggers (e.g., 8BitDo SN30 Pro / Switch Pro)
                elif ev.code == ecodes.BTN_TR2 and ev.value in (0, 1):
                    rz_pressed = bool(ev.value)
                    ui.write(ecodes.EV_KEY, ecodes.BTN_LEFT, ev.value)
                    ui.syn()
                elif ev.code == ecodes.BTN_TL2 and ev.value in (0, 1):
                    lz_pressed = bool(ev.value)
                    ui.write(ecodes.EV_KEY, ecodes.BTN_RIGHT, ev.value)
                    ui.syn()
                # B / Circle -> Browser Back (suppressed while OSK is open)
                elif ev.code == ecodes.BTN_EAST and ev.value == 1:
                    if not osk_open:
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFTALT, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFT, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFT, 0)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFTALT, 0)
                        ui.syn()
                # X / Square -> Backspace when OSK is active, else Spacebar (Play/Pause)
                elif ev.code == ecodes.BTN_WEST and ev.value in (0, 1):
                    key = ecodes.KEY_BACKSPACE if osk_open else ecodes.KEY_SPACE
                    ui.write(ecodes.EV_KEY, key, ev.value)
                    ui.syn()
                # L1 / LB -> Caret Left when OSK is active, else Tab
                elif ev.code == ecodes.BTN_TL and ev.value == 1:
                    if osk_open:
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFT, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFT, 0)
                    else:
                        ui.write(ecodes.EV_KEY, ecodes.KEY_TAB, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_TAB, 0)
                    ui.syn()
                # R1 / RB -> Caret Right when OSK is active, else Shift+Tab
                elif ev.code == ecodes.BTN_TR and ev.value == 1:
                    if osk_open:
                        ui.write(ecodes.EV_KEY, ecodes.KEY_RIGHT, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_RIGHT, 0)
                    else:
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFTSHIFT, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_TAB, 1)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_TAB, 0)
                        ui.write(ecodes.EV_KEY, ecodes.KEY_LEFTSHIFT, 0)
                    ui.syn()
    async def cursor_tick():
        nonlocal last_scroll, rz_pressed, lz_pressed
        while True:
            if not (active_webapp and ui and not is_game_active() and not is_osk_active()):
                if ui and (rz_pressed or lz_pressed):
                    if rz_pressed:
                        ui.write(ecodes.EV_KEY, ecodes.BTN_LEFT, 0)
                        rz_pressed = False
                    if lz_pressed:
                        ui.write(ecodes.EV_KEY, ecodes.BTN_RIGHT, 0)
                        lz_pressed = False
                    ui.syn()
            if active_webapp and ui and not is_game_active():
                dx = int(round(rx * MAX_CURSOR_SPEED))
                dy = int(round(ry * MAX_CURSOR_SPEED))
                wrote = False
                if dx != 0 or dy != 0:
                    ui.write(ecodes.EV_REL, ecodes.REL_X, dx)
                    ui.write(ecodes.EV_REL, ecodes.REL_Y, dy)
                    wrote = True

                scroll_dir = hat_y if hat_y != 0 else (1 if ly > 0.4 else (-1 if ly < -0.4 else 0))
                now = time.monotonic()
                if scroll_dir != 0 and (now - last_scroll) >= SCROLL_INTERVAL:
                    ui.write(ecodes.EV_REL, ecodes.REL_WHEEL, -scroll_dir * 2)
                    last_scroll = now
                    wrote = True

                if wrote:
                    ui.syn()
            has_motion = abs(rx) > 0.0 or abs(ry) > 0.0 or abs(ly) > 0.0 or hat_y != 0
            if active_webapp and ui and has_motion:
                await asyncio.sleep(0.016)
            else:
                await asyncio.sleep(0.25 if active_webapp else 0.5)

    try:
        await asyncio.gather(read_events(), cursor_tick())
    except OSError:
        pass
    finally:
        dev.close()


async def main():
    global ui
    ui = UInput(UINPUT_CAPS, name="Bazzite Bigscreen Webapp Pointer")
    asyncio.create_task(poll_active_window())

    attached = set()
    try:
        while True:
            for path in evdev.list_devices():
                if path in attached:
                    continue
                try:
                    dev = evdev.InputDevice(path)
                    caps = dev.capabilities().get(ecodes.EV_KEY, [])
                    name = (dev.name or "").lower()
                    dev.close()
                    if "virtual" not in name and "bazzite" not in name and ecodes.BTN_SOUTH in caps and ecodes.BTN_START in caps:
                        attached.add(path)
                        t = asyncio.create_task(handle_gamepad(path))
                        t.add_done_callback(lambda _, p=path: attached.discard(p))
                except Exception:
                    pass
            await asyncio.sleep(5.0)
    finally:
        if ui:
            ui.close()


if __name__ == "__main__":
    asyncio.run(main())


# --- btv-supervisor-guard ---
async def _release_held_inputs(ui) -> None:
    if not ui:
        return
    try:
        from evdev import ecodes
        for code in (
            ecodes.BTN_LEFT,
            ecodes.BTN_RIGHT,
            ecodes.KEY_LEFT,
            ecodes.KEY_RIGHT,
            ecodes.KEY_BACKSPACE,
            ecodes.KEY_TAB,
            ecodes.KEY_LEFTSHIFT,
        ):
            try:
                ui.write(ecodes.EV_KEY, code, 0)
            except Exception:
                pass
        try:
            ui.syn()
        except Exception:
            pass
    except Exception:
        pass
