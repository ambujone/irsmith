"""Debug a real opt crash through irsmith over MCP stdio, the way an agent would.

Steps: doctor, run (crash signature), reduce (as a job), diff_passes on the
reduced file, find_duplicates (a live, read-only GitHub search).

    uv run python demo/run_demo.py [input.ll] --build /path/to/llvm-project/build

The build can also come from IRSMITH_LLVM_BUILD. The state dir is a fresh
temporary directory unless --state-dir is given, so the GitHub search is not
answered from an earlier run's cache.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import anyio
from mcp.client import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

HERE = Path(__file__).resolve().parent
DEFAULT_INPUT = HERE / "pr248058.ll"
_PASS_ENV = ("PATH", "HOME", "LANG", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "XDG_CONFIG_HOME")


class StepFailed(Exception):
    pass


class Demo:
    def __init__(self, session: ClientSession):
        self.session = session
        self.log: list[dict] = []

    async def call(self, tool: str, args: dict) -> dict:
        start = time.monotonic()
        result = await self.session.call_tool(tool, args)
        elapsed = time.monotonic() - start
        if result.is_error:
            text = result.content[0].text if result.content else "no details"
            self.log.append({"tool": tool, "args": args, "elapsed_s": round(elapsed, 2), "error": text})
            raise StepFailed(f"{tool} failed: {text}")
        self.log.append({"tool": tool, "args": args, "elapsed_s": round(elapsed, 2), "result": result.structured_content})
        return result.structured_content

    def elapsed(self) -> float:
        return self.log[-1]["elapsed_s"]


def say(text: str = "", indent: int = 0) -> None:
    print(textwrap.indent(text, " " * indent) if indent else text, flush=True)


async def demo(d: Demo, input: Path, passes: str, jobs: int) -> None:
    command = ["opt", f"-passes={passes}", "-disable-output", "{input}"]
    say(f"input: {input.name} ({input.read_text().count(chr(10))} lines)")
    say(f"command: {' '.join(command)}")

    doctor = await d.call("doctor", {})
    say(f"\n[doctor] {d.elapsed():.1f}s")
    for chain in doctor["toolchains"]:
        say(f"{chain['name']}: {chain['version']}, rev {chain['git_rev']}, assertions {'on' if chain['assertions'] else 'off'}", 2)
    for warning in doctor["warnings"]:
        say(f"warning: {warning}", 2)

    run = await d.call("run", {"command": command, "input": str(input)})
    sig = run["signature"]
    say(f"\n[run] {d.elapsed():.1f}s")
    if sig is None:
        raise StepFailed(f"opt did not crash (exit {run['exit_code']})")
    say(f"{run['signal'] or 'exit ' + str(run['exit_code'])}, {sig['kind']} at {sig['where']}:{sig['line']}, pass {sig['pass']}", 2)
    say(f"message: {sig['message']}", 2)
    say(f"signature: {sig['id']}", 2)

    status = await d.call("reduce", {"input": str(input), "command": command, "jobs": jobs, "wait_s": 50})
    reduce_s = d.elapsed()
    while status["state"] == "running":
        status = await d.call("job_status", {"job_id": status["job_id"], "wait_s": 50})
        reduce_s += d.elapsed()
    say(f"\n[reduce] {reduce_s:.1f}s, job {status['job_id']} {status['state']}")
    if status["state"] != "succeeded":
        raise StepFailed(f"reduce {status['state']}: {status.get('error')}")
    result = status["result"]
    same = "same signature" if result["signature"]["id"] == sig["id"] else "signature changed"
    say(f"{result['original']['lines']} -> {result['reduced']['lines']} lines, {result['tests_run']} tests, "
        f"{result['rejected_other_signature']} rejected for another crash", 2)
    say(f"verified {result['verify']['runs']} times: {'crashes' if result['verify']['reproduces'] else 'does not crash'}, {same}", 2)
    reduced = Path(result["paths"]["reduced"])
    say(reduced.read_text().rstrip(), 4)

    diff = await d.call("diff_passes", {"input": str(reduced), "pipeline": passes, "max_tokens": 600, "context": 1})
    say(f"\n[diff_passes] {d.elapsed():.1f}s, {diff['passes_run']} passes finished, {diff['passes_changed']} changed the IR")
    if diff["crash"]:
        say(f"crash: {diff['crash']['kind']} in {diff['crash']['pass']}, {diff['crash']['id']}", 2)
    for note in diff["notes"]:
        say(f"note: {note}", 2)
    say("last passes that changed the IR:", 2)
    for change in diff["changes"][-3:]:
        say(f"{change['pass']} on {change['scope']}: +{change['added']} -{change['removed']}", 4)

    dups = await d.call("find_duplicates", {"signature_id": sig["id"], "limit": 5})
    say(f"\n[find_duplicates] {d.elapsed():.1f}s, {dups['repo']} via {dups['source']}{', cached' if dups['cached'] else ''}")
    for query in dups["queries"]:
        say(f"query: {query}", 2)
    for c in dups["candidates"]:
        say(f"#{c['number']} {c['score']:.2f} {c['state']:6} {c['title'][:90]}", 2)
        say(f"matched: {', '.join(c['matched']) or 'words only'}", 6)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input", nargs="?", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--build", default=os.environ.get("IRSMITH_LLVM_BUILD"), help="LLVM build dir (IRSMITH_LLVM_BUILD)")
    parser.add_argument("--passes", default="default<O2>", help="opt -passes= value")
    parser.add_argument("--jobs", type=int, default=3, help="llvm-reduce workers (default 3)")
    parser.add_argument("--state-dir", type=Path, help="irsmith state dir (default: a fresh temporary dir)")
    parser.add_argument("--server-log", default=os.devnull, help="where the server's stderr goes (default: discarded)")
    parser.add_argument("--json", type=Path, help="write every call's arguments, timing and structured result here")
    args = parser.parse_args()
    if not args.build:
        parser.error("pass --build or set IRSMITH_LLVM_BUILD")
    input = args.input.resolve()

    with tempfile.TemporaryDirectory(prefix="irsmith-demo-") as tmp:
        state = (args.state_dir or Path(tmp) / "state").resolve()
        env = {k: v for k, v in os.environ.items() if k in _PASS_ENV}
        env |= {"IRSMITH_LLVM_BUILD": args.build, "IRSMITH_STATE_DIR": str(state)}
        params = StdioServerParameters(command=sys.executable, args=["-m", "irsmith"], cwd=tmp, env=env)
        start = time.monotonic()
        d = None
        try:
            with open(args.server_log, "w") as errlog:
                async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                    await session.initialize()
                    d = Demo(session)
                    await demo(d, input, args.passes, args.jobs)
        except StepFailed as e:
            say(f"\nstopped: {e}")
            return 1
        finally:
            if args.json and d is not None:
                args.json.write_text(json.dumps(d.log, indent=1))
        say(f"\ntotal {time.monotonic() - start:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(anyio.run(main))
