"""prove with the real alive-tv in IRSMITH_ALIVE_TV."""

import os
from pathlib import Path

import anyio
import pytest

from irsmith.app import App
from irsmith.config import Config, make_toolchain
from irsmith.proc import Limits
from irsmith.prove.driver import prove
from irsmith.store import Store

from ..conftest import LLVM_BUILD, has_tool

ALIVE_TV = Path(os.environ.get("IRSMITH_ALIVE_TV", "/nonexistent"))

pytestmark = [pytest.mark.anyio, pytest.mark.alive,
              pytest.mark.skipif(not os.access(ALIVE_TV, os.X_OK), reason="no alive-tv")]
needs_opt = pytest.mark.skipif(not has_tool(LLVM_BUILD, "opt"), reason="no LLVM build")

CORRECT = """\
define i32 @src(i32 %x) {
  %r = add nsw i32 %x, %x
  ret i32 %r
}

define i32 @tgt(i32 %x) {
  %r = shl i32 %x, 1
  ret i32 %r
}
"""

# tgt adds nsw, which makes INT_MAX + 1 poison.
INCORRECT = CORRECT.replace("add nsw i32 %x, %x", "add i32 %x, 1").replace("shl i32 %x, 1", "add nsw i32 %x, 1")


@pytest.fixture
def alive_app(tmp_path) -> App:
    chains = [make_toolchain("llvm", build_dir=LLVM_BUILD, kind="llvm")] if has_tool(LLVM_BUILD, "opt") else []
    config = Config(state_dir=tmp_path / "state", limits=Limits(timeout_s=60, memory_mb=4096), toolchains=chains,
                    alive_tv=ALIVE_TV)
    return App(config=config, store=Store(config.state_dir, min_free_mb=1), registry=None, light=anyio.Semaphore(2))


async def check(app: App, path: Path, text: str, pipeline: str | None = None):
    path.write_text(text)
    return await prove(app, str(path), None, pipeline, None, [], 60, 10000, 1024)


async def test_real_alive_tv_proves_and_refutes(alive_app, tmp_path):
    good = await check(alive_app, tmp_path / "good.ll", CORRECT)
    assert (good.verdict, good.functions.correct, good.counterexample) == ("correct", 1, None)

    bad = await check(alive_app, tmp_path / "bad.ll", INCORRECT)
    assert (bad.verdict, bad.function, bad.reason) == ("incorrect", "src", "Target is more poisonous than source")
    assert bad.counterexample.inputs == ["i32 %x = #x7fffffff (2147483647)"]
    assert (bad.counterexample.source_value, bad.counterexample.target_value) == (
        "#x80000000 (2147483648, -2147483648)", "poison")


@needs_opt
async def test_real_pipeline(alive_app, tmp_path):
    out = await check(alive_app, tmp_path / "f.ll", "define i32 @f(i32 %x) {\n  %r = mul i32 %x, 8\n  ret i32 %r\n}\n",
                      pipeline="instcombine")
    assert (out.verdict, out.functions.correct) == ("correct", 1)
    assert "shl i32 %x, 3" in alive_app.store.resolve(out.artifacts["target"]).read_text()

