import pytest

from irsmith.errors import IrsmithError
from irsmith.pipeline.diff import CHARS_PER_TOKEN, pass_changes
from irsmith.pipeline.dumps import parse_llvm
from irsmith.pipeline.passes import diff_passes
from irsmith.pipeline.run import run_command

from ..conftest import FIXTURES




@pytest.mark.anyio
async def test_run_returns_signature_for_fake_crash(app, tmp_path):
    source = tmp_path / "crash.ll"
    source.write_text("define void @trigger() {\n  ; MARK\n  ret void\n}\n")
    out = await run_command(app, ["opt", "-passes=instcombine", "{input}", "-o", "{out}"], str(source), None, 20)
    assert out.signal == "SIGABRT" and out.exit_code is None
    sig = out.signature
    assert sig and sig.kind == "assertion" and sig.pass_name == "instcombine" and sig.where == "Casting.h"
    assert out.stderr_excerpt[0].startswith("opt: /src/llvm/include/llvm/Support/Casting.h")
    assert len(out.stderr_excerpt) <= 8
    assert "Assertion" in app.store.read(out.artifacts["stderr"]).lines[0]


@pytest.mark.anyio
async def test_run_clean_has_no_signature(app, tmp_path):
    source = tmp_path / "ok.ll"
    source.write_text("define void @f() {\n  ret void\n}\n")
    out = await run_command(app, ["opt", "{input}", "-o", "{out}"], str(source), None, 20)
    assert out.exit_code == 0 and out.signature is None
    assert app.store.read(out.artifacts["out"]).lines[0] == "define void @f() {"


@pytest.mark.anyio
async def test_run_timeout(app, tmp_path):
    source = tmp_path / "hang.ll"
    source.write_text("; HANG\n")
    out = await run_command(app, ["opt", "{input}"], str(source), None, 1)
    assert out.timed_out and out.signature and out.signature.kind == "timeout"


@pytest.mark.anyio
async def test_run_rejects_unknown_tool_and_missing_input(app, tmp_path):
    with pytest.raises(IrsmithError) as e:
        await run_command(app, ["bash", "-c", "true"], None, None, 5)
    assert e.value.info.code == "tool_not_found"
    with pytest.raises(IrsmithError) as e:
        await run_command(app, ["opt", "{input}"], str(tmp_path / "nope.ll"), None, 5)
    assert e.value.info.code == "invalid_argument"


@pytest.mark.anyio
async def test_diff_passes_with_fake_opt(app, tmp_path):
    app.config.env["FAKE_PRINT_CHANGED"] = str(FIXTURES / "print_changed.txt")
    source = tmp_path / "in.bc"
    source.write_text("")
    out = await diff_passes(app, str(source), "instcombine,simplifycfg", "opt", None, None, [], 2000, 2)
    assert (out.passes_run, out.passes_changed, out.omitted_hunks, out.truncated) == (4, 2, 0, False)
    first = out.changes[0]
    assert (first.pass_name, first.scope, first.idx, first.added, first.removed) == ("InstCombinePass", "f", 0, 1, 2)
    assert "-  %a = add i32 %x, 0" in first.hunk and "+  %b = shl i32 %x, 1" in first.hunk


@pytest.mark.anyio
async def test_diff_passes_shows_passes_that_finished_before_a_crash(app, tmp_path):
    app.config.env["FAKE_PRINT_CHANGED"] = str(FIXTURES / "print_changed.txt")
    source = tmp_path / "in.bc"
    source.write_text("define void @trigger() {\n; MARK\n")
    out = await diff_passes(app, str(source), "instcombine,simplifycfg", "opt", None, None, [], 2000, 2)
    assert [(c.pass_name, c.scope) for c in out.changes] == [("InstCombinePass", "f"), ("InstCombinePass", "g")]
    assert not any("Assertion" in c.hunk or "Stack dump" in c.hunk for c in out.changes)
    assert out.crash and (out.crash.kind, out.crash.pass_name) == ("assertion", "instcombine")
    assert out.notes[-1].endswith("The last one was SimplifyCFGPass on g.")
    assert app.store.recall_signature(out.crash.id)["tool"] == "opt"


def test_budget_keeps_counts_for_hunks_that_do_not_fit():
    start, dumps = parse_llvm((FIXTURES / "print_changed.txt").read_text())
    full, _, _ = pass_changes(start, dumps, context=2, max_tokens=10_000)
    tokens = len(full[0].hunk) // CHARS_PER_TOKEN + 1
    changes, omitted, truncated = pass_changes(start, dumps, context=2, max_tokens=tokens)
    assert changes[0].hunk == full[0].hunk
    assert (changes[1].hunk, changes[1].added, changes[1].removed) == (None, 1, 2)
    assert (omitted, truncated) == (1, True)
