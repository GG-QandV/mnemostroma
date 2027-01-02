# SPDX-License-Identifier: FSL-1.1-MIT
"""The daemon gives large blocks back, and the NER model does not take every core."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemostroma.config import ModelDefinition
from mnemostroma.core import ModelRegistry, allocator, bootstrap

SRC = str(Path(__file__).resolve().parents[1] / "src")
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="a habit of glibc")

# Frees one block of 8 MB, which raises the limit, then counts the blocks taken from the system.
_PROBE = """
import ctypes, sys
from mnemostroma.core.allocator import return_large_blocks
print(return_large_blocks() if sys.argv[1] == "on" else "off")
libc = ctypes.CDLL(None)
libc.malloc.restype = ctypes.c_void_p; libc.malloc.argtypes = [ctypes.c_size_t]; libc.free.argtypes = [ctypes.c_void_p]
class Info(ctypes.Structure):
    _fields_ = [(n, ctypes.c_size_t) for n in ("arena", "ordblks", "smblks", "hblks", "hblkhd", "a", "b", "c", "d", "e")]
libc.mallinfo2.restype = Info
libc.free(libc.malloc(8 << 20))
before = libc.mallinfo2().hblks
block = libc.malloc(4 << 20)
large = libc.mallinfo2().hblks - before
small = libc.malloc(512 << 10)
print(large, libc.mallinfo2().hblks - before - large)
"""


def _probe(switch, **env):
    clean = {k: v for k, v in os.environ.items() if k not in ("MALLOC_MMAP_THRESHOLD_", "LD_PRELOAD")}
    out = subprocess.run([sys.executable, "-c", _PROBE, switch], env={**clean, "PYTHONPATH": SRC, **env},
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.split()


@linux
def test_large_blocks_keep_coming_from_the_system():
    assert _probe("off") == ["off", "0", "0"]  # the habit is there
    assert _probe("on") == ["True", "1", "0"]  # half a megabyte is not worth a call to the system


@linux
def test_the_limit_of_the_user_wins():
    assert _probe("on", MALLOC_MMAP_THRESHOLD_="33554432") == ["False", "0", "0"]


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_nothing_is_called_on_other_systems(monkeypatch, platform):
    monkeypatch.setattr(allocator.sys, "platform", platform)
    monkeypatch.setattr(allocator.ctypes, "CDLL", lambda *_: pytest.fail("libc was opened"))
    assert allocator.return_large_blocks() is False


@pytest.mark.parametrize("platform, asked", [
    ("linux", [("malloc_trim", 0)]), ("darwin", [("malloc_zone_pressure_relief", None, 0)]), ("win32", [])])
def test_free_memory_is_returned_the_way_of_the_system(monkeypatch, platform, asked):
    calls = []
    libc = SimpleNamespace(malloc_trim=lambda *a: calls.append(("malloc_trim", *a)),
                           malloc_zone_pressure_relief=lambda *a: calls.append(("malloc_zone_pressure_relief", *a)))
    monkeypatch.setattr(allocator.sys, "platform", platform)
    monkeypatch.setattr(allocator.ctypes, "CDLL", lambda *_: libc)
    allocator.return_free_memory()
    assert calls == asked


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_library_without_the_call_is_no_error(monkeypatch, platform):
    monkeypatch.setattr(allocator.sys, "platform", platform)
    monkeypatch.setattr(allocator.ctypes, "CDLL", lambda *_: SimpleNamespace())
    allocator.return_free_memory()


@pytest.mark.parametrize("libc", [SimpleNamespace(mallopt=lambda *_: pytest.fail("musl")), OSError("no libc")])
def test_other_linux_libraries_are_left_alone(monkeypatch, libc):
    def opened(_):
        if isinstance(libc, Exception):
            raise libc
        return libc
    monkeypatch.setattr(allocator.sys, "platform", "linux")
    monkeypatch.delenv("MALLOC_MMAP_THRESHOLD_", raising=False)
    monkeypatch.setattr(allocator.ctypes, "CDLL", opened)
    assert allocator.return_large_blocks() is False


def test_it_is_set_before_the_models_load(monkeypatch):
    calls = []

    class Stop(Exception):
        pass

    class FakeConductor:
        async def start(self, **_):
            calls.append("start")
            raise Stop

    monkeypatch.setattr(bootstrap, "return_large_blocks", lambda: calls.append("allocator"))
    monkeypatch.setattr(bootstrap, "Conductor", FakeConductor)
    with pytest.raises(Stop):
        asyncio.run(bootstrap.bootstrap("c", "d", "m"))
    assert calls == ["allocator", "start"]


@pytest.mark.parametrize("engine, passed", [("gliner", {"intra_threads": 3}), ("bert", {}), (None, {})])
def test_threads_of_the_ner_model_come_from_the_config(monkeypatch, engine, passed):
    """BertNER does not take the argument: the way back to it must stay open."""
    from mnemostroma.models import ner_observer
    seen = {}
    monkeypatch.setattr(ner_observer, "GLiNERObserver", lambda *_, **kw: seen.update(kw) or object())
    config = SimpleNamespace(
        resources=SimpleNamespace(onnx_inter_threads=2, onnx_intra_threads=3),
        manifest=SimpleNamespace(active_models={"ner": ModelDefinition(path="m", tokenizer_path="t", engine=engine)}))
    assert ModelRegistry(config=config).ner is not None
    assert {k: v for k, v in seen.items() if "threads" in k} == passed
