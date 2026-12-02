"""iohid.create() must release every CoreFoundation object it creates, except the returned device."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ghostdeck import iohid  # noqa: E402


class _Fn:
    def __init__(self, fn):
        self.fn = fn
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        return self.fn(*args)


class _FakeCF:
    def __init__(self):
        self.next = 0
        self.live = set()
        for name in ("CFStringCreateWithCString", "CFNumberCreate", "CFDataCreate", "CFDictionaryCreate"):
            setattr(self, name, _Fn(self._make))
        self.CFRelease = _Fn(self.live.remove)
        self.CFRunLoopGetCurrent = _Fn(lambda: 1)

    def _make(self, *_args):
        self.next += 1
        self.live.add(self.next)
        return self.next


class _FakeIOKit:
    def __init__(self, device):
        self.IOHIDUserDeviceCreate = _Fn(lambda *_a: device)
        self.IOHIDUserDeviceScheduleWithRunLoop = _Fn(lambda *_a: None)


@pytest.mark.parametrize("device", [None, 0xBEEF])
def test_create_releases_all_cf_objects(monkeypatch, device):
    cf = _FakeCF()
    monkeypatch.setattr(iohid, "_cf", lambda: cf)
    monkeypatch.setattr(iohid, "_iokit", lambda: _FakeIOKit(device))
    monkeypatch.setattr(ctypes.c_char, "in_dll", staticmethod(lambda _lib, _name: ctypes.c_char()))
    monkeypatch.setattr(ctypes.c_void_p, "in_dll", staticmethod(lambda _lib, _name: ctypes.c_void_p()))
    assert iohid.create() == device
    assert cf.live == set()
