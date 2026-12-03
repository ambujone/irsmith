import anyio
import pytest

from irsmith.app import App
from irsmith.config import Config, make_toolchain
from irsmith.pipeline.passes import diff_passes
from irsmith.pipeline.run import run_command
from irsmith.proc import Limits
from irsmith.store import Store

from ..conftest import CIRCT_BUILD, FIXTURES, LLVM_BUILD, has_tool

pytestmark = pytest.mark.anyio
needs_llvm = pytest.mark.skipif(not has_tool(LLVM_BUILD, "opt"), reason="no LLVM build")
needs_circt = pytest.mark.skipif(not has_tool(CIRCT_BUILD, "circt-opt"), reason="no CIRCT build")


@pytest.fixture
def real_app(tmp_path) -> App:
    chains = [make_toolchain("llvm", build_dir=LLVM_BUILD, kind="llvm")]
    if has_tool(CIRCT_BUILD, "circt-opt"):
        chains.append(make_toolchain("circt", build_dir=CIRCT_BUILD, kind="circt"))
    config = Config(state_dir=tmp_path / "state", limits=Limits(timeout_s=60, memory_mb=4096), toolchains=chains)
    return App(config=config, store=Store(config.state_dir, min_free_mb=1), registry=None, light=anyio.Semaphore(2))


@needs_llvm
@pytest.mark.llvm
async def test_run_real_opt_crash(real_app):
    out = await run_command(real_app, ["opt", "-passes=trigger-crash-function", "-disable-output", "{input}"],
                            str(FIXTURES / "small.ll"), None, 60)
    assert out.signal == "SIGABRT"
    sig = out.signature
    assert sig and sig.kind == "signal" and sig.pass_name == "trigger-crash-function" and sig.function == "f"
    assert sig.top_frames and not sig.top_frames[0].startswith("llvm::sys::")


@needs_llvm
@pytest.mark.llvm
async def test_diff_passes_real_opt(real_app):
    out = await diff_passes(real_app, str(FIXTURES / "two_functions.ll"), "instcombine,simplifycfg", "opt", None,
                            None, [], 2000, 2)
    assert (out.passes_run, out.passes_changed) == (4, 2)
    assert [(c.pass_name, c.scope) for c in out.changes] == [("InstCombinePass", "f"), ("InstCombinePass", "g")]
    assert "+  %b = shl i32 %x, 1" in out.changes[0].hunk
    assert len(out.model_dump_json()) < 2000 * 4

    only_g = await diff_passes(real_app, str(FIXTURES / "two_functions.ll"), "instcombine", "opt", None, "g", [], 2000, 2)
    assert [c.scope for c in only_g.changes] == ["g"]


@needs_circt
@pytest.mark.circt
async def test_diff_passes_real_circt_opt(real_app, tmp_path):
    source = tmp_path / "m.mlir"
    source.write_text("func.func @f(%a: i32) -> i32 {\n  %c0 = arith.constant 0 : i32\n"
                      "  %b = arith.addi %a, %c0 : i32\n  return %b : i32\n}\n")
    out = await diff_passes(real_app, str(source), "canonicalize,cse", "circt-opt", None, None, [], 2000, 2)
    assert out.passes_run is None
    assert [c.pass_name for c in out.changes] == ["canonicalize"]
    assert "arith.addi" in out.changes[0].hunk and out.changes[0].removed >= 2
