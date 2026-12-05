"""Launch the server the way an MCP client does and call its tools over stdio."""

import json
import os
import sys

import pytest
from mcp.client import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from ..conftest import FAKES, write_wrapper

pytestmark = pytest.mark.anyio


async def test_stdio_session(tmp_path, fake_bin):
    (tmp_path / ".irsmith.toml").write_text(f'[toolchains.fake]\nbin = "{fake_bin}"\nkind = "llvm"\n')
    crash = tmp_path / "crash.ll"
    crash.write_text("define void @trigger() {\n  ; MARK\n  ret void\n}\n")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "irsmith"],
        cwd=tmp_path,
        env={"IRSMITH_STATE_DIR": str(tmp_path / "state"), "HOME": str(tmp_path), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.server_info.name == "irsmith" and init.server_info.version and "doctor" in (init.instructions or "")
        tools = {t.name for t in (await session.list_tools()).tools}
        assert tools == {"doctor", "run", "read_artifact", "diff_passes", "prove", "reduce", "bisect", "find_duplicates",
                         "from_clang_crash", "job_status", "job_cancel"}

        doctor = (await session.call_tool("doctor", {})).structured_content
        assert doctor["toolchains"][0]["name"] == "fake"

        result = await session.call_tool("run", {"command": ["opt", "-passes=instcombine", "{input}"], "input": str(crash)})
        run = result.structured_content
        assert not result.is_error and run["signal"] == "SIGABRT"
        assert run["signature"]["kind"] == "assertion" and run["signature"]["pass"] == "instcombine"

        lines = (await session.call_tool("read_artifact", {"handle": run["artifacts"]["stderr"], "limit": 1})).structured_content
        assert lines["lines"][0].startswith("opt: /src/llvm/include/llvm/Support/Casting.h")

        error = await session.call_tool("run", {"command": ["bash", "-c", "true"]})
        assert error.is_error
        text = error.content[0].text
        assert json.loads(text[text.index("{"):])["code"] == "tool_not_found"


async def test_stdio_reduce_job(tmp_path, fake_bin):
    (tmp_path / ".irsmith.toml").write_text(f'[toolchains.fake]\nbin = "{fake_bin}"\nkind = "llvm"\n')
    crash = tmp_path / "crash.ll"
    crash.write_text("".join(f"; filler {i}\n" for i in range(12)) + "define void @trigger() {\n; MARK\n")
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "irsmith"], cwd=tmp_path,
        env={"IRSMITH_STATE_DIR": str(tmp_path / "state"), "HOME": str(tmp_path), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        status = (await session.call_tool("reduce", {"input": str(crash), "command": ["opt", "{input}"], "wait_s": 0})).structured_content
        assert status["state"] == "running"
        status = (await session.call_tool("job_status", {"job_id": status["job_id"], "wait_s": 55})).structured_content
        assert status["state"] == "succeeded", status
        assert status["result"]["reproducer"] == "define void @trigger() {\n; MARK\n"


async def test_stdio_clang_crash(tmp_path, fake_bin):
    clang = fake_bin / "clang"
    write_wrapper(clang, FAKES / "fake_clang.py")
    (tmp_path / ".irsmith.toml").write_text(f'[toolchains.fake]\nbin = "{fake_bin}"\nkind = "llvm"\n')
    (tmp_path / "t-1a2b3c.c").write_text("".join(f"int x{i};\n" for i in range(12)) + "BACKEND_CRASH\nMARK\n")
    script = tmp_path / "t-1a2b3c.sh"
    script.write_text(f' "{clang}" "-cc1" "-O2" "-emit-obj" "-x" "c" "t-1a2b3c.c"\n')
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "irsmith"], cwd=tmp_path,
        env={"IRSMITH_STATE_DIR": str(tmp_path / "state"), "HOME": str(tmp_path), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("from_clang_crash", {"stderr": f"clang: note: diagnostic msg: {script}\n",
                                                              "reduce": True, "wait_s": 55})
        out = result.structured_content
        assert not result.is_error and out["stage"] == "backend" and out["reducer"] == "llvm-reduce"
        assert out["job"]["state"] == "succeeded", out["job"]
        assert out["job"]["result"]["reproducer"] == "BACKEND_CRASH\nMARK\n"


async def test_stdio_warns_about_a_build_dir_without_tools(tmp_path):
    errlog = tmp_path / "stderr.txt"
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "irsmith"], cwd=tmp_path,
        env={"IRSMITH_STATE_DIR": str(tmp_path / "state"), "HOME": str(tmp_path), "PATH": os.environ["PATH"],
             "IRSMITH_LLVM_BUILD": str(tmp_path / "build")},
    )
    with errlog.open("w") as err:
        async with stdio_client(params, errlog=err) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            await session.list_tools()
    assert f"irsmith: IRSMITH_LLVM_BUILD: no tools in {tmp_path / 'build' / 'bin'}" in errlog.read_text()
