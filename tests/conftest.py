import os
import stat
import sys
from pathlib import Path

import anyio
import pytest

from irsmith.app import App
from irsmith.config import Config, make_toolchain
from irsmith.proc import Limits
from irsmith.store import Store

FAKES = Path(__file__).parent / "fakes"
FIXTURES = Path(__file__).parent / "fixtures"
LLVM_BUILD = Path(os.environ.get("IRSMITH_LLVM_BUILD", "/nonexistent"))
CIRCT_BUILD = Path(os.environ.get("IRSMITH_CIRCT_BUILD", "/nonexistent"))


def has_tool(build: Path, tool: str) -> bool:
    return os.access(build / "bin" / tool, os.X_OK)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def write_wrapper(path: Path, script: Path) -> None:
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    for name in ("opt", "circt-opt"):
        write_wrapper(bin_dir / name, FAKES / "fake_opt.py")
    write_wrapper(bin_dir / "llvm-reduce", FAKES / "fake_llvm_reduce.py")
    write_wrapper(bin_dir / "alive-tv", FAKES / "fake_alive_tv.py")
    return bin_dir


@pytest.fixture
def app(tmp_path: Path, fake_bin: Path) -> App:
    config = Config(
        state_dir=tmp_path / "state",
        limits=Limits(timeout_s=20, memory_mb=1024, poll_s=0.2, grace_s=0.5),
        toolchains=[make_toolchain("fake", bin_dir=fake_bin, kind="llvm")],
    )
    return App(config=config, store=Store(config.state_dir, min_free_mb=1), registry=None, light=anyio.Semaphore(4))
