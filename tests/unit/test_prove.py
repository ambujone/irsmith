import pytest

from irsmith.errors import IrsmithError
from irsmith.models import OracleRequest
from irsmith.prove.alive import parse
from irsmith.prove.driver import prove

from ..conftest import FIXTURES
from .test_reduce import start_reduce

pytestmark = pytest.mark.anyio


@pytest.fixture
def alive_app(app, fake_bin, tmp_path):
    app.config.alive_tv = fake_bin / "alive-tv"
    app.config.env["FAKE_ALIVE_ARGS"] = str(tmp_path / "alive-args")
    return app


def ir(tmp_path, name, fixture, extra=""):
    path = tmp_path / name
    path.write_text(f"; FAKE_ALIVE={fixture}\n{extra}define i32 @src(i32 %x) {{\n  ret i32 %x\n}}\n@tgt\n")
    return path


async def run(app, source, target=None, pipeline=None, timeout_s=20.0):
    return await prove(app, str(source), str(target) if target else None, pipeline, None, [], timeout_s, 10000, 1024)


def test_parse_reads_each_function():
    results = parse((FIXTURES / "alive" / "three_functions.txt").read_text())
    assert [(r.name, r.verdict) for r in results] == [("times8", "correct"), ("bump", "error"), ("mask", "incorrect")]
    assert results[1].reason.startswith("Unsupported instruction:")
    assert results[2].reason == "Value mismatch"
    assert results[2].inputs == ["i8 %x = #x20 (32)"]
    assert (results[2].source_value, results[2].target_value) == ("#x10 (16)", "#x30 (48)")


def test_parse_reads_a_side_with_no_return_value():
    # From llvm/llvm-project#248396: the target is UB and the source call does not return.
    results = parse((FIXTURES / "alive" / "ub.txt").read_text())
    assert [(r.name, r.verdict) for r in results] == [("callee", "correct"), ("caller", "incorrect")]
    assert results[1].reason == "Source is more defined than target" and results[1].inputs == []
    assert (results[1].source_value, results[1].target_value) == ("i64 %r = function did not return!",
                                                                  "void = UB triggered!")


async def test_counterexample_for_a_wrong_transformation(alive_app, tmp_path):
    out = await run(alive_app, ir(tmp_path, "a.ll", "incorrect"))
    assert (out.verdict, out.function, out.reason) == ("incorrect", "src", "Target is more poisonous than source")
    assert out.counterexample.inputs == ["i32 %x = #x7fffffff (2147483647)"]
    assert out.counterexample.target_value == "poison"
    assert out.functions.incorrect == 1 and len(out.output_tail) <= 12
    args = (tmp_path / "alive-args").read_text().splitlines()
    assert args[1:] == ["--smt-to=10000", "--smt-max-mem=1024"]


async def test_correct_with_a_target_file(alive_app, tmp_path):
    source, target = ir(tmp_path, "a.ll", "correct"), tmp_path / "b.ll"
    target.write_text("")
    out = await run(alive_app, source, target)
    assert (out.verdict, out.function, out.counterexample, out.functions.correct) == ("correct", None, None, 1)
    assert out.output_tail == []
    assert (tmp_path / "alive-args").read_text().splitlines()[:2] == [str(source), str(target)]


async def test_pipeline_runs_opt_for_the_target(alive_app, tmp_path):
    out = await run(alive_app, ir(tmp_path, "a.ll", "incorrect"), pipeline="instcombine")
    assert out.verdict == "incorrect"
    target = alive_app.store.resolve(out.artifacts["target"])
    assert "FAKE_ALIVE=incorrect" in target.read_text()
    assert (tmp_path / "alive-args").read_text().splitlines()[1] == str(target)


async def test_pipeline_that_crashes_opt(alive_app, tmp_path):
    out = await run(alive_app, ir(tmp_path, "a.ll", "correct", "define void @trigger() {\n; MARK\n"),
                    pipeline="instcombine")
    assert out.verdict == "error" and out.crash and out.crash.kind == "assertion"
    assert not (tmp_path / "alive-args").exists()


@pytest.mark.parametrize("fixture, verdict, reason", [
    ("timeout", "unknown", "Timeout"),
    ("unsupported", "error", "Unsupported instruction:   %v = atomicrmw add ptr %p, i32 1 seq_cst, align 4"),
    ("broken", "error", "Could not read bitcode from 'broken.ll'"),
])
async def test_undecided_and_failed_checks(alive_app, tmp_path, fixture, verdict, reason):
    out = await run(alive_app, ir(tmp_path, "a.ll", fixture))
    assert out.verdict == verdict and out.counterexample is None
    assert reason is None or out.reason == reason


async def test_timeout_is_unknown(alive_app, tmp_path):
    out = await run(alive_app, ir(tmp_path, "a.ll", "correct", "; HANG\n"), timeout_s=1)
    assert out.verdict == "unknown" and out.reason == "alive-tv did not finish within 1 s"


async def test_argument_errors(alive_app, tmp_path):
    source = tmp_path / "f.ll"
    source.write_text("define void @f() {\n  ret void\n}\n")
    for target, pipeline, code in [(source, "instcombine", "invalid_argument"), (None, None, "invalid_argument")]:
        with pytest.raises(IrsmithError) as e:
            await run(alive_app, source, target, pipeline)
        assert e.value.info.code == code
    alive_app.config.alive_tv = None
    with pytest.raises(IrsmithError) as e:
        await run(alive_app, source, pipeline="instcombine")
    assert e.value.info.code == "optional_tool_missing"


async def test_reduce_keeps_the_miscompile(alive_app, tmp_path):
    source = tmp_path / "big.ll"
    source.write_text("".join(f"; filler {i}\n" for i in range(40)) + "; FAKE_ALIVE=incorrect\n")
    status = await start_reduce(alive_app, source, ["opt", "-passes=instcombine", "{input}"], OracleRequest(kind="alive2"))
    assert status.state == "succeeded", status.error
    assert status.result["reproducer"] == "; FAKE_ALIVE=incorrect\n"
    assert status.result["verify"]["reproduces"] and status.result.get("signature") is None


async def test_reduce_needs_a_miscompile_to_start(alive_app, tmp_path):
    source = tmp_path / "fine.ll"
    source.write_text("define void @f() {\n  ret void\n}\n")
    status = await start_reduce(alive_app, source, ["opt", "{input}"], OracleRequest(kind="alive2"))
    assert status.state == "failed" and status.error.code == "not_reproducible"
