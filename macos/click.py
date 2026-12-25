"""Click somewhere on the screen (macOS): python macos/click.py X Y [--double]

X and Y are points, not pixels, counted from the main screen's top left corner.
A screenshot of a Retina screen has two pixels per point. The pointer goes back
to where it was. Works in dark mode too (dark_mode.py), but not when locked.
"""

import ctypes as c
import sys
import time


class Point(c.Structure):
    _fields_ = [("x", c.c_double), ("y", c.c_double)]


CG = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
CG.CGEventCreate.restype = CG.CGEventCreateMouseEvent.restype = c.c_void_p
CG.CGEventCreate.argtypes = [c.c_void_p]
CG.CGEventCreateMouseEvent.argtypes = [c.c_void_p, c.c_uint32, Point, c.c_uint32]
CG.CGEventGetLocation.restype = Point
CG.CGEventGetLocation.argtypes = [c.c_void_p]
CG.CGEventPost.argtypes = [c.c_uint32, c.c_void_p]
CG.CGEventSetIntegerValueField.argtypes = [c.c_void_p, c.c_uint32, c.c_int64]
MOVE, DOWN, UP, CLICK_COUNT = 5, 1, 2, 1


def send(kind: int, at: Point, count: int = 0) -> None:
    event = CG.CGEventCreateMouseEvent(None, kind, at, 0)
    if count:
        CG.CGEventSetIntegerValueField(event, CLICK_COUNT, count)
    CG.CGEventPost(0, event)
    time.sleep(0.06)


def main() -> None:
    at = Point(float(sys.argv[1]), float(sys.argv[2]))
    before = CG.CGEventGetLocation(CG.CGEventCreate(None))
    send(MOVE, at)
    for count in (1, 2) if "--double" in sys.argv else (1,):
        send(DOWN, at, count)
        send(UP, at, count)
    send(MOVE, before)


if __name__ == "__main__":
    main()
