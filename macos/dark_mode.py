"""Make every screen of this Mac black while it stays awake and unlocked (macOS).

    python macos/dark_mode.py on [--for SECONDS]
    python macos/dark_mode.py off | status

With the display really off the Mac locks, and then no app can be seen or
controlled. Here the picture is only made black, and the backlights of the
built-in screen and the keyboard set to 0: screenshots and clicks go on working. A touch of the real keyboard, mouse
or trackpad ends it, and so does the end of this program, however it comes.

The Mac is UNLOCKED meanwhile: only for places where nobody else can use it.
"""

from __future__ import annotations

import ctypes as c
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

STATE = Path(f"/tmp/dark_mode_{os.getuid()}.json")
LOG = Path.home() / "Library/Logs/dark-mode.log"
LOOK_SECONDS = 0.5
# Whoever switches it on by hand gets the time to let go of the keys.
GRACE_SECONDS = 3

CG = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
CG.CGMainDisplayID.restype = c.c_uint32
CG.CGSetDisplayTransferByFormula.argtypes = [c.c_uint32] + [c.c_float] * 9
CF = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
DS = c.CDLL(
    "/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices"
)
DS.DisplayServicesGetBrightness.argtypes = [c.c_uint32, c.POINTER(c.c_float)]
DS.DisplayServicesSetBrightness.argtypes = [c.c_uint32, c.c_float]


def displays() -> list[int]:
    found, count = (c.c_uint32 * 16)(), c.c_uint32()
    CG.CGGetOnlineDisplayList(16, found, c.byref(count))
    return list(found[: count.value])


def brightness(display: int) -> float | None:
    value = c.c_float()
    if DS.DisplayServicesGetBrightness(display, c.byref(value)):
        return None  # an external screen without it
    return value.value


class Keyboard:
    """The keyboard's backlight. Does nothing on a Mac where it is not found."""

    def __init__(self) -> None:
        self.before: dict[int, float] = {}
        try:
            c.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
            c.CDLL(
                "/System/Library/PrivateFrameworks/CoreBrightness.framework"
                "/CoreBrightness"
            )
            self._objc = c.CDLL("/usr/lib/libobjc.A.dylib")
            self._objc.objc_getClass.restype = c.c_void_p
            self._objc.objc_getClass.argtypes = [c.c_char_p]
            self._objc.sel_registerName.restype = c.c_void_p
            self._objc.sel_registerName.argtypes = [c.c_char_p]
            kind = self._objc.objc_getClass(b"KeyboardBrightnessClient")
            self._client = self._send(self._send(kind, "alloc"), "init")
            ids = self._send(self._client, "copyKeyboardBacklightIDs")
            for i in range(self._send(ids, "count", c.c_ulong) if ids else 0):
                item = self._send(ids, "objectAtIndex:", c.c_void_p, (c.c_ulong, i))
                number = self._send(item, "unsignedLongLongValue", c.c_uint64)
                self.before[number] = self.level(number)
        except (OSError, AttributeError) as exc:
            print("no keyboard light:", exc, flush=True)

    def _send(self, to, message: str, result=c.c_void_p, *args):
        types = [kind for kind, _ in args]
        call = c.CFUNCTYPE(result, c.c_void_p, c.c_void_p, *types)(
            ("objc_msgSend", self._objc)
        )
        name = self._objc.sel_registerName(message.encode())
        return call(to, name, *[value for _, value in args])

    def level(self, number: int) -> float:
        return self._send(
            self._client, "brightnessForKeyboard:", c.c_float, (c.c_uint64, number)
        )

    def _set(self, number: int, level: float) -> None:
        self._send(
            self._client, "setBrightness:forKeyboard:", c.c_bool,
            (c.c_float, level), (c.c_uint64, number),
        )

    def dark(self) -> None:
        for number in self.before:
            if self.level(number):  # macOS may light it again by itself
                self._set(number, 0.0)

    def restore(self) -> None:
        for number, level in self.before.items():
            self._set(number, level)


class Touch:
    """Notices the real keyboard, mouse and trackpad.

    Keys and clicks that programs make look the same to macOS's idle time, but
    carry the number of the process that made them. Hardware's is 0.
    """

    # mouse buttons, moves and drags, keys, modifiers, scrolling
    EVENTS = (1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 22, 25, 26, 27)
    SENDER = 41  # kCGEventSourceUnixProcessID
    SWITCHED_OFF = (0xFFFFFFFE, 0xFFFFFFFF)  # by macOS, when it was slow

    def __init__(self) -> None:
        self.seen = False
        kind = c.CFUNCTYPE(c.c_void_p, c.c_void_p, c.c_uint32, c.c_void_p, c.c_void_p)
        self._keep = kind(self._event)
        CG.CGEventTapCreate.restype = c.c_void_p
        CG.CGEventTapCreate.argtypes = [
            c.c_uint32, c.c_uint32, c.c_uint32, c.c_uint64, kind, c.c_void_p,
        ]
        CG.CGEventTapEnable.argtypes = [c.c_void_p, c.c_bool]
        CG.CGEventGetIntegerValueField.restype = c.c_int64
        CG.CGEventGetIntegerValueField.argtypes = [c.c_void_p, c.c_uint32]
        mask = sum(1 << event for event in self.EVENTS)
        # session tap, at the end, listening only
        self.tap = CG.CGEventTapCreate(1, 1, 1, mask, self._keep, None)
        if not self.tap:
            sys.exit("macOS does not let this program see input; not going dark")
        CF.CFMachPortCreateRunLoopSource.restype = c.c_void_p
        CF.CFMachPortCreateRunLoopSource.argtypes = [c.c_void_p, c.c_void_p, c.c_long]
        CF.CFRunLoopGetCurrent.restype = c.c_void_p
        CF.CFRunLoopAddSource.argtypes = [c.c_void_p] * 3
        CF.CFRunLoopRunInMode.argtypes = [c.c_void_p, c.c_double, c.c_bool]
        self.mode = c.c_void_p.in_dll(CF, "kCFRunLoopDefaultMode")
        source = CF.CFMachPortCreateRunLoopSource(None, self.tap, 0)
        CF.CFRunLoopAddSource(CF.CFRunLoopGetCurrent(), source, self.mode)

    def _event(self, _proxy, event_type, event, _info):
        if event_type in self.SWITCHED_OFF:
            CG.CGEventTapEnable(self.tap, True)
        elif CG.CGEventGetIntegerValueField(event, self.SENDER) == 0:
            self.seen = True
        return event

    def wait(self, seconds: float) -> None:
        end = time.time() + seconds
        while (left := end - time.time()) > 0:
            CF.CFRunLoopRunInMode(self.mode, left, False)


def running() -> dict | None:
    try:
        state = json.loads(STATE.read_text())
        command = subprocess.run(
            ["ps", "-o", "command=", "-p", str(state["pid"])],
            capture_output=True, text=True,
        ).stdout
        return state if "dark_mode.py" in command else None
    except (OSError, ValueError, KeyError):
        return None


def hold(seconds: float) -> None:
    """Keep it dark until told, touched, or time is up."""
    touch = Touch()
    before = {d: b for d in displays() if (b := brightness(d)) is not None}
    keyboard = Keyboard()
    awake = subprocess.Popen(["/usr/bin/caffeinate", "-dis", "-w", str(os.getpid())])
    stop: list[str] = []
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda *_: stop.append("switched off"))
    STATE.write_text(
        json.dumps({"pid": os.getpid(), "since": time.time(), "brightness": before})
    )
    start = time.time()
    print(time.strftime("%F %T"), "dark", before, flush=True)
    try:
        while not stop:
            for display in displays():  # again and again: macOS may reset it
                CG.CGSetDisplayTransferByFormula(display, 0, 0, 1, 0, 0, 1, 0, 0, 1)
                if brightness(display):
                    DS.DisplayServicesSetBrightness(display, 0.0)
            keyboard.dark()
            touch.seen = touch.seen and time.time() - start > GRACE_SECONDS
            touch.wait(LOOK_SECONDS)
            gone = time.time() - start
            if gone > GRACE_SECONDS and touch.seen:
                stop.append("touched")
            elif seconds and gone > seconds:
                stop.append("time is up")
    finally:
        CG.CGDisplayRestoreColorSyncSettings()
        for display, value in before.items():
            DS.DisplayServicesSetBrightness(display, max(value, 0.2))
        keyboard.restore()
        STATE.unlink(missing_ok=True)
        awake.terminate()
        print(time.strftime("%F %T"), "back:", stop[:1], flush=True)


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else "status"
    seconds = float(sys.argv[sys.argv.index("--for") + 1]) if "--for" in sys.argv else 0
    now = running()
    if what == "hold":
        hold(seconds)
    elif what == "on" and not now:
        with open(LOG, "a") as log:
            subprocess.Popen(
                [sys.executable, "-u", __file__, "hold", "--for", str(seconds)],
                stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        time.sleep(1.5)
        print("dark" if running() else f"did not start, see {LOG}")
    elif what == "off" and now:
        os.kill(now["pid"], signal.SIGTERM)
        time.sleep(1.5)
        print("screens are back")
    else:
        print(f"dark since {time.ctime(now['since'])}" if now else "not dark")


if __name__ == "__main__":
    main()
