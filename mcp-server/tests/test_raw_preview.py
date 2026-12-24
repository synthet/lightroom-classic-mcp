"""lrcmcp-sb3e3: rawpy brings in numpy, which must not reserve memory for every processor thread."""

import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(SERVER_DIR)

from PIL import Image

import server

NAME = "OPENBLAS_NUM_THREADS"


def small_dng(width=256, height=192):
    """A minimal raw file: a red JPEG preview in the first directory, sensor data in the second."""
    preview = io.BytesIO()
    Image.new("RGB", (160, 120), (200, 30, 30)).save(preview, "JPEG", quality=90)
    preview = preview.getvalue()
    sensor = struct.pack("<H", 1000) * (width * height)
    SHORT, LONG, BYTE, ASCII = 3, 4, 1, 2
    sizes = {SHORT: "H", LONG: "I", BYTE: "B"}

    def directory(at, entries):
        """The bytes of a directory at this place in the file, with the long values behind it."""
        behind = at + 2 + 12 * len(entries) + 4
        table, extra = b"", b""
        for tag, kind, values in sorted(entries):
            if kind == ASCII:
                data, count = values, len(values)
            else:
                data, count = struct.pack("<%d%s" % (len(values), sizes[kind]), *values), len(values)
            if len(data) > 4:
                place = struct.pack("<I", behind + len(extra))
                extra += data + b"\0" * (len(data) % 2)
            else:
                place = data.ljust(4, b"\0")
            table += struct.pack("<HHI", tag, kind, count) + place
        return struct.pack("<H", len(entries)) + table + struct.pack("<I", 0) + extra

    def first(second_at, preview_at):
        return directory(8, [
            (254, LONG, [1]), (256, LONG, [160]), (257, LONG, [120]), (258, SHORT, [8, 8, 8]),
            (259, SHORT, [7]), (262, SHORT, [6]), (271, ASCII, b"Test\0"), (272, ASCII, b"Test Camera\0"),
            (273, LONG, [preview_at]), (274, SHORT, [1]), (277, SHORT, [3]), (278, LONG, [120]),
            (279, LONG, [len(preview)]), (330, LONG, [second_at]), (50706, BYTE, [1, 4, 0, 0]),
            (50708, ASCII, b"Test Camera\0"),
        ])

    def second(at, sensor_at):
        return directory(at, [
            (254, LONG, [0]), (256, LONG, [width]), (257, LONG, [height]), (258, SHORT, [16]),
            (259, SHORT, [1]), (262, SHORT, [32803]), (273, LONG, [sensor_at]), (277, SHORT, [1]),
            (278, LONG, [height]), (279, LONG, [len(sensor)]), (33421, SHORT, [2, 2]),
            (33422, BYTE, [0, 1, 1, 2]), (50717, LONG, [16383]),
        ])

    second_at = 8 + len(first(0, 0))
    preview_at = second_at + len(second(second_at, 0))
    sensor_at = preview_at + len(preview) + len(preview) % 2
    body = first(second_at, preview_at) + second(second_at, sensor_at) + preview
    return b"II*\0" + struct.pack("<I", 8) + body.ljust(sensor_at - 8, b"\0") + sensor


def run_with_server(code, *args, first_on_path=None, **env):
    """Runs the code in a new process after "import server", without the variable unless it is given."""
    given = {k: v for k, v in os.environ.items() if k != NAME}
    given["PYTHONPATH"] = os.pathsep.join(filter(None, [first_on_path, SERVER_DIR]))
    given.update(env)
    done = subprocess.run(
        [sys.executable, "-c", "import os, sys, server\n" + code, *args],
        env=given, capture_output=True, text=True, timeout=120,
    )
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.split()


class RawPreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.raw = os.path.join(folder.name, "photo.dng")
        with open(self.raw, "wb") as f:
            f.write(small_dng())

    @unittest.skipUnless(server.HAS_RAWPY, "rawpy is not installed")
    def test_a_raw_file_gives_a_preview(self):
        jpeg, error = server._generate_preview_from_path(self.raw, 80, 80)
        self.assertIsNone(error)
        with Image.open(io.BytesIO(jpeg)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (80, 60)))
            red, green, blue = image.convert("RGB").getpixel((40, 30))
        self.assertGreater(red, 150)
        self.assertLess(max(green, blue), 80)

    @unittest.skipUnless(sys.platform == "win32" and server.HAS_RAWPY, "measures memory on Windows")
    def test_little_memory_is_reserved_also_after_a_raw_preview(self):
        code = """
import ctypes
from ctypes import wintypes
class Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in "abcdefg"] + [("private", ctypes.c_size_t)]
def private_mb():
    ask = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    ask.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    counters = Counters(cb=ctypes.sizeof(Counters))
    current = ctypes.WinDLL("kernel32").GetCurrentProcess
    current.restype = wintypes.HANDLE
    assert ask(current(), ctypes.byref(counters), counters.cb)
    return counters.private // 2**20
before = private_mb()
jpeg, error = server._generate_preview_from_path(sys.argv[1])
assert jpeg, error
print(before, private_mb())
"""
        before, after = map(int, run_with_server(code, self.raw))
        self.assertGreater(before, 10)
        self.assertLess(before, 150)
        self.assertLess(after, 150)


class ThreadSettingTests(unittest.TestCase):
    """A stand-in for rawpy tells what the variable is while it is imported."""

    def seen(self, stand_in="", **env):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "rawpy.py"), "w") as f:
                f.write("import os\nprint(os.environ.get('%s', 'none'))\n%s" % (NAME, stand_in))
            code = "print(os.environ.get('%s', 'none'), server.HAS_RAWPY)" % NAME
            return run_with_server(code, first_on_path=folder, **env)

    def test_one_thread_while_rawpy_loads_and_nothing_left_for_the_broker(self):
        self.assertEqual(self.seen(), ["1", "none", "True"])

    def test_the_value_of_the_user_is_kept(self):
        self.assertEqual(self.seen(**{NAME: "4"}), ["4", "4", "True"])

    def test_nothing_is_left_when_rawpy_is_missing(self):
        self.assertEqual(self.seen("raise ImportError('missing')"), ["1", "none", "False"])


if __name__ == "__main__":
    unittest.main()
