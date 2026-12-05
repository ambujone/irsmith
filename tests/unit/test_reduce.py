import anyio
import pytest

from irsmith.jobs import JobManager
from irsmith.models import OracleRequest
from irsmith.reduce.driver import reduce

pytestmark = pytest.mark.anyio


def crashing_input(path, lines=200):
    body = [f"  ; filler {i}\n" for i in range(lines)]
    body[lines // 5] = "define void @trigger() {\n"
    body[lines * 3 // 4] = "  ; MARK\n"
    path.write_text("".join(body))


async def start_reduce(app, source, command, oracle=None, budget_s=120.0, wait_s=55.0):
    async with anyio.create_task_group() as tg:
        app.jobs = JobManager(tg, max_heavy=1, disk_quota_mb=512)
        job_dir = app.store.new_job("reduce")
        status = await app.jobs.start(
            job_dir, "reduce", lambda job: reduce(app, job, str(source), command, oracle or OracleRequest(), "auto", 2),
            budget_s=budget_s, wait_s=wait_s)
        tg.cancel_scope.cancel()
    return status


async def test_fake_reduction_reaches_two_lines(app, tmp_path):
    source = tmp_path / "big.ll"
    crashing_input(source)
    status = await start_reduce(app, source, ["opt", "-passes=instcombine", "{input}", "-o", "/dev/null"])
    assert status.state == "succeeded", status.error
    result = status.result
    assert result["reducer"] == "llvm-reduce"
    assert result["reduced"]["lines"] == 2 and result["original"]["lines"] == 200
    assert result["reproducer"] == "define void @trigger() {\n  ; MARK\n"
    assert result["verify"] == {"reproduces": True, "signal": "SIGABRT", "runs": 3}
    assert result["signature"]["kind"] == "assertion" and result["tests_run"] > 10
    assert app.store.resolve(result["artifacts"]["reduced"]).read_text() == result["reproducer"]


async def test_reducer_rejects_a_different_crash(app, tmp_path):
    source = tmp_path / "two.ll"
    crashing_input(source, 40)
    source.write_text(source.read_text() + "; UNREACHABLE\n")
    status = await start_reduce(app, source, ["opt", "{input}"])
    assert status.state == "succeeded", status.error
    assert status.result["signature"]["kind"] == "assertion"
    assert "UNREACHABLE" not in status.result["reproducer"]


async def test_input_that_does_not_crash_is_not_reproducible(app, tmp_path):
    source = tmp_path / "fine.ll"
    source.write_text("define void @f() {\n  ret void\n}\n")
    status = await start_reduce(app, source, ["opt", "{input}"])
    assert status.state == "failed" and status.error.code == "not_reproducible", status.error


async def test_unsupported_inputs(app, tmp_path):
    source = tmp_path / "x.c"
    source.write_text("int main() { return 0; }\n")
    status = await start_reduce(app, source, ["opt", "{input}"])
    assert status.state == "failed" and status.error.code in ("optional_tool_missing", "unsupported_input")
    alive = await start_reduce(app, tmp_path / "x.c", ["opt", "{input}"], OracleRequest(kind="alive2"))
    assert alive.error.code == "optional_tool_missing"


async def test_plugin_flags_are_refused(app, tmp_path):
    source = tmp_path / "big.ll"
    crashing_input(source)
    status = await start_reduce(app, source, ["opt", "-load-pass-plugin=p.so", "{input}"])
    assert status.state == "failed" and status.error.code == "invalid_argument" and "plugin" in status.error.message
    custom = OracleRequest(kind="custom", custom_command=["opt", "-load", "p.so", "{input}"])
    status = await start_reduce(app, source, ["opt", "{input}"], custom)
    assert status.state == "failed" and "plugin" in status.error.message


async def test_wait_returns_running_then_cancel_stops_job(app, tmp_path):
    source = tmp_path / "big.ll"
    crashing_input(source)
    async with anyio.create_task_group() as tg:
        app.jobs = JobManager(tg, max_heavy=1, disk_quota_mb=512)
        job_dir = app.store.new_job("reduce")
        status = await app.jobs.start(
            job_dir, "reduce", lambda job: reduce(app, job, str(source), ["opt", "{input}"], OracleRequest(), "auto", 1),
            budget_s=120, wait_s=1)
        assert status.state == "running"
        cancelled = await app.jobs.cancel(status.job_id)
        assert cancelled.state == "cancelled"
        tg.cancel_scope.cancel()
