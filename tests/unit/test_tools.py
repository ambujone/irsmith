import threading
from dataclasses import replace

import pytest

from irsmith.errors import IrsmithError
from irsmith.pipeline import passes
from irsmith.pipeline.diff import pass_changes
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


@pytest.mark.parametrize("flags", [["-load", "p.so"], ["--load=p.so"], ["-load-pass-plugin=p.so"],
                                   ["--load-dialect-plugin", "p.so"], ["-fpass-plugin=p.so"], ["-Xclang", "-load"],
                                   ["-cc1", "-load", "p.so"], ["-fplugin=p.so"]])
@pytest.mark.anyio
async def test_plugin_flags_are_refused(app, tmp_path, flags):
    source = tmp_path / "ok.ll"
    source.write_text("define void @f() {\n  ret void\n}\n")
    with pytest.raises(IrsmithError) as e:
        await run_command(app, ["opt", *flags, "{input}"], str(source), None, 20)
    assert e.value.info.code == "invalid_argument" and "load a plugin" in e.value.info.message
    assert e.value.info.hint and "allow_plugins = true" in e.value.info.hint
    with pytest.raises(IrsmithError, match="load a plugin"):
        await diff_passes(app, str(source), "instcombine", "opt", None, None, flags, 2000, 2, 20)
    assert not list(app.store.jobs.iterdir())


@pytest.mark.anyio
async def test_plugin_flags_run_when_allowed(app, tmp_path):
    source = tmp_path / "ok.ll"
    source.write_text("define void @f() {\n  ret void\n}\n")
    app.config.allow_plugins = True
    out = await run_command(app, ["opt", "-load-pass-plugin=p.so", "-fplugin-arg-x-y", "{input}"], str(source), None, 20)
    assert out.exit_code == 0


@pytest.mark.anyio
async def test_diff_passes_with_fake_opt(app, tmp_path):
    app.config.env["FAKE_PRINT_CHANGED"] = str(FIXTURES / "print_changed.txt")
    source = tmp_path / "in.bc"
    source.write_text("")
    out = await diff_passes(app, str(source), "instcombine,simplifycfg", "opt", None, None, [], 2000, 2, 20)
    assert (out.passes_run, out.passes_changed, out.omitted_hunks, out.truncated) == (4, 2, 0, False)
    first = out.changes[0]
    assert (first.pass_name, first.scope, first.idx, first.added, first.removed) == ("InstCombinePass", "f", 0, 1, 2)
    assert "-  %a = add i32 %x, 0" in first.hunk and "+  %b = shl i32 %x, 1" in first.hunk


@pytest.mark.anyio
async def test_diff_passes_shows_passes_that_finished_before_a_crash(app, tmp_path):
    app.config.env["FAKE_PRINT_CHANGED"] = str(FIXTURES / "print_changed.txt")
    source = tmp_path / "in.bc"
    source.write_text("define void @trigger() {\n; MARK\n")
    out = await diff_passes(app, str(source), "instcombine,simplifycfg", "opt", None, None, [], 2000, 2, 20)
    assert [(c.pass_name, c.scope) for c in out.changes] == [("InstCombinePass", "f"), ("InstCombinePass", "g")]
    assert not any("Assertion" in c.hunk or "Stack dump" in c.hunk for c in out.changes)
    assert out.crash and (out.crash.kind, out.crash.pass_name) == ("assertion", "instcombine")
    assert out.notes[-1].endswith("The last one was SimplifyCFGPass on g.")
    assert app.store.recall_signature(out.crash.id)["tool"] == "opt"


def test_budget_keeps_counts_for_hunks_that_do_not_fit():
    start, dumps = parse_llvm((FIXTURES / "print_changed.txt").read_text())
    full = pass_changes(start, dumps, context=2, budget=40_000).changes
    budget = len(full[0].model_dump_json()) + 120
    fit = pass_changes(start, dumps, context=2, budget=budget + min(budget // 8, 800))
    assert fit.changes[0].hunk == full[0].hunk
    assert (fit.changes[1].hunk, fit.changes[1].added, fit.changes[1].removed) == (None, 1, 2)
    assert (fit.omitted_hunks, fit.omitted_changes) == (1, 0)


def many_changes(passes: int, functions: int = 40) -> str:
    """-print-changed output where each pass changes one function of a module."""
    consts = [0] * functions

    def module() -> str:
        return "\n\n".join(f"define i32 @f{i}(i32 %x) {{\n  %r = add i32 %x, {c}\n  ret i32 %r\n}}"
                           for i, c in enumerate(consts))

    out = ["*** IR Dump At Start ***", module()]
    for k in range(passes):
        consts[k % functions] = k + 1
        out += [f"*** IR Dump After {('InstCombine', 'SROA', 'GVN')[k % 3]}Pass on f{k % functions} ***", module()]
    return "\n".join(out) + "\n"


@pytest.mark.parametrize("max_tokens", [400, 2000, 6000])
@pytest.mark.anyio
async def test_diff_passes_keeps_the_whole_result_within_max_tokens(app, tmp_path, max_tokens):
    (tmp_path / "dumps.txt").write_text(many_changes(300))
    app.config.env["FAKE_PRINT_CHANGED"] = str(tmp_path / "dumps.txt")
    source = tmp_path / "in.bc"
    source.write_text("")
    out = await diff_passes(app, str(source), "default<O2>", "opt", None, None, [], max_tokens, 2, 20)
    assert len(out.model_dump_json()) <= max_tokens * 4
    assert out.passes_changed == 300 and out.truncated
    assert len(out.changes) + out.omitted_changes == 300 and out.omitted_changes > 0
    assert [c.idx for c in out.changes] == list(range(len(out.changes)))
    assert sum(out.omitted_by_pass.values()) == out.omitted_changes
    assert "To see more, pass function or a shorter pipeline, or raise max_tokens" in out.notes[-1]


def test_after_a_crash_the_last_passes_are_listed_first():
    start, dumps = parse_llvm(many_changes(100))
    fit = pass_changes(start, dumps, context=2, budget=3000, latest_first=True)
    assert fit.changes and fit.changes[-1].idx == 99
    assert [c.idx for c in fit.changes] == list(range(100 - len(fit.changes), 100))
    assert fit.omitted_changes == 100 - len(fit.changes) == sum(fit.omitted_by_pass.values())


@pytest.mark.anyio
async def test_diff_passes_diffs_off_the_event_loop(app, tmp_path, monkeypatch):
    threads = []
    real = passes.pass_changes

    def spy(*args, **kwargs):
        threads.append(threading.current_thread())
        return real(*args, **kwargs)

    monkeypatch.setattr(passes, "pass_changes", spy)
    app.config.env["FAKE_PRINT_CHANGED"] = str(FIXTURES / "print_changed.txt")
    source = tmp_path / "in.bc"
    source.write_text("")
    await diff_passes(app, str(source), "instcombine", "opt", None, None, [], 2000, 2, 20)
    assert threads and threads[0] is not threading.main_thread()


@pytest.mark.anyio
async def test_diff_passes_reports_output_cut_at_the_cap(app, tmp_path):
    dumps = many_changes(50)
    (tmp_path / "dumps.txt").write_text(dumps)
    app.config.env["FAKE_PRINT_CHANGED"] = str(tmp_path / "dumps.txt")
    app.config.limits = replace(app.config.limits, output_cap=len(dumps) // 2)
    source = tmp_path / "in.bc"
    source.write_text("")
    out = await diff_passes(app, str(source), "default<O2>", "opt", None, None, [], 20000, 2, 20)
    assert out.truncated and out.passes_run is None
    assert 0 < out.passes_changed < 25
    assert not any("irsmith: output truncated" in (c.hunk or "") for c in out.changes)
    assert any(n.startswith(f"opt printed more than 0 MiB of IR, so the output was cut after {out.passes_changed} "
                            "passes") for n in out.notes)


@pytest.mark.anyio
async def test_diff_passes_timeout_is_a_timeout_error(app, tmp_path):
    app.config.env["FAKE_PRINT_CHANGED"] = str(FIXTURES / "print_changed.txt")
    source = tmp_path / "in.bc"
    source.write_text("; HANG\n")
    with pytest.raises(IrsmithError) as e:
        await diff_passes(app, str(source), "instcombine", "opt", None, None, [], 2000, 2, 1)
    assert e.value.info.code == "timeout"
    assert e.value.info.message == "opt did not finish the dumps step within 1 s"
    assert e.value.info.hint and e.value.info.hint.startswith("raise timeout_s")


@pytest.mark.anyio
async def test_listed_schemas_drop_titles_and_output_defaults():
    from irsmith.server import mcp

    tools = {t.name: t for t in await mcp.list_tools()}

    def keywords(schema, found):
        if isinstance(schema, dict):
            for key, value in schema.items():
                if key in ("properties", "$defs"):
                    for sub in value.values():
                        keywords(sub, found)
                else:
                    found.add(key)
                    keywords(value, found)
        elif isinstance(schema, list):
            for sub in schema:
                keywords(sub, found)
        return found

    for tool in tools.values():
        assert "title" not in keywords(tool.input_schema, set())
        assert not {"title", "default"} & keywords(tool.output_schema, set())
    duplicates = tools["find_duplicates"]
    assert "title" in duplicates.output_schema["$defs"]["DuplicateCandidate"]["required"]
    assert duplicates.input_schema["properties"]["limit"]["default"] == 5
    assert tools["diff_passes"].input_schema["properties"]["timeout_s"]["default"] == 120
