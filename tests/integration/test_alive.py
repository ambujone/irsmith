"""prove and the alive2 reduce oracle with the real alive-tv in IRSMITH_ALIVE_TV."""

import os
from pathlib import Path

import anyio
import pytest

from irsmith.app import App
from irsmith.config import Config, make_toolchain
from irsmith.models import OracleRequest
from irsmith.proc import Limits
from irsmith.prove.driver import prove
from irsmith.store import Store

from ..conftest import LLVM_BUILD, has_tool, write_wrapper
from ..unit.test_reduce import start_reduce

ALIVE_TV = Path(os.environ.get("IRSMITH_ALIVE_TV", "/nonexistent"))

pytestmark = [pytest.mark.anyio, pytest.mark.alive,
              pytest.mark.skipif(not os.access(ALIVE_TV, os.X_OK), reason="no alive-tv")]
needs_opt = pytest.mark.skipif(not has_tool(LLVM_BUILD, "opt"), reason="no LLVM build")
needs_reduce = pytest.mark.skipif(not has_tool(LLVM_BUILD, "llvm-reduce"), reason="no LLVM build")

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

# An opt that adds nsw to every add it writes.
BAD_OPT = """\
import subprocess, sys
args = sys.argv[1:]
code = subprocess.run([{opt!r}, *args]).returncode
out = args[args.index("-o") + 1]
with open(out) as f:
    text = f.read().replace("= add i32", "= add nsw i32")
with open(out, "w") as f:
    f.write(text)
sys.exit(code)
"""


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


async def test_real_alive_tv_names_the_ub(alive_app, tmp_path):
    out = await check(alive_app, tmp_path / "ub.ll", CORRECT.replace("add nsw i32 %x, %x", "add i32 %x, 0")
                      .replace("%r = shl i32 %x, 1", "%r = udiv i32 %x, %x"))
    assert (out.verdict, out.reason) == ("incorrect", "Source is more defined than target")
    assert out.counterexample.inputs == ["i32 %x = #x00000000 (0)"]
    assert (out.counterexample.source_value, out.counterexample.target_value) == (None, "i32 %r = UB triggered!")


@needs_opt
async def test_real_pipeline(alive_app, tmp_path):
    out = await check(alive_app, tmp_path / "f.ll", "define i32 @f(i32 %x) {\n  %r = mul i32 %x, 8\n  ret i32 %r\n}\n",
                      pipeline="instcombine")
    assert (out.verdict, out.functions.correct) == ("correct", 1)
    assert "shl i32 %x, 3" in alive_app.store.resolve(out.artifacts["target"]).read_text()


@needs_opt
@needs_reduce
async def test_real_reduce_with_alive2_oracle(alive_app, tmp_path):
    bin_dir = tmp_path / "bad-bin"
    bin_dir.mkdir()
    (tmp_path / "bad_opt.py").write_text(BAD_OPT.format(opt=str(LLVM_BUILD / "bin" / "opt")))
    write_wrapper(bin_dir / "opt", tmp_path / "bad_opt.py")
    (bin_dir / "llvm-reduce").symlink_to(LLVM_BUILD / "bin" / "llvm-reduce")
    alive_app.config.toolchains = [make_toolchain("bad", bin_dir=bin_dir, kind="llvm")]
    source = tmp_path / "big.ll"
    fillers = "".join(f"define i32 @g{i}(i32 %x) {{\n  %r = mul i32 %x, {i + 2}\n  ret i32 %r\n}}\n\n" for i in range(8))
    source.write_text(fillers + "define i32 @f(i32 %x, i32 %y) {\n  %s = sub i32 %x, %y\n  %r = add i32 %s, 1\n"
                      "  ret i32 %r\n}\n")
    status = await start_reduce(alive_app, source, ["opt", "-passes=verify", "{input}"], OracleRequest(kind="alive2"))
    assert status.state == "succeeded", status.error
    result = status.result
    assert result["verify"]["reproduces"] and result["reduced"]["lines"] < 10
    assert "add i32" in result["reproducer"] and "@g" not in result["reproducer"]
