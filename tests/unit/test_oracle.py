import os
import subprocess
import sys
from pathlib import Path

import pytest

import irsmith
from irsmith.oracle.check import Expect, Spec
from irsmith.oracle.spec import run_candidate
from irsmith.signature.normalize import signature_key

pytestmark = pytest.mark.anyio

CRASH = "define void @trigger() {\n  ; MARK\n}\n"
SRC = str(Path(irsmith.__file__).resolve().parents[1])


@pytest.fixture
async def oracle(tmp_path: Path, fake_bin: Path):
    """A test script whose expected crash is the fake opt's assertion on CRASH."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {"PATH": os.environ["PATH"], "TMPDIR": str(tmp), "LC_ALL": "C"}
    spec = Spec(argv=[str(fake_bin / "opt"), "{input}"], env=env, timeout_s=1.0, memory_mb=1024,
                log=str(tmp_path / "oracle.log"))
    source = tmp_path / "crash.ll"
    source.write_text(CRASH)
    _, report = await run_candidate(spec, source)
    assert report.kind == "assertion"
    spec.expect = Expect(kind=report.kind, key=signature_key(report), match="default")

    def test(text: str, **changes) -> tuple[int, str]:
        for name, value in changes.items():
            setattr(spec, name, value)
        script = spec.write_test(tmp_path)
        candidate = tmp_path / "candidate.ll"
        candidate.write_text(text)
        code = subprocess.run([str(script), str(candidate)], timeout=30).returncode
        return code, Path(spec.log).read_text().splitlines()[-1]

    return test


async def test_same_crash_is_interesting(oracle):
    assert oracle(CRASH + "; another line, so the assertion's line number moves\n") == (0, "interesting")


async def test_clean_exit_is_rejected(oracle):
    assert oracle("define void @f() {\n}\n") == (1, "rejected:clean")


async def test_different_crash_is_rejected(oracle):
    assert oracle("; UNREACHABLE\n") == (1, "other_signature")
    assert oracle("; SEGV\n") == (1, "other_signature")


def running(path: Path) -> bool:
    return subprocess.run(["pgrep", "-f", str(path)], capture_output=True).returncode == 0


async def test_timeout_is_rejected_and_the_tool_killed(oracle, tmp_path):
    assert oracle(CRASH + "; HANG\n") == (1, "rejected:timeout")
    assert not running(tmp_path / "candidate.ll")
    assert not any((tmp_path / "tmp").iterdir()), "the oracle's working directory was left behind"


async def test_memory_limit_is_rejected_as_oom(oracle, tmp_path):
    assert oracle(CRASH + "; ALLOC\n", memory_mb=300, timeout_s=30.0) == (1, "rejected:oom")
    assert not running(tmp_path / "candidate.ll")


def test_a_clean_run_loads_no_heavy_modules(tmp_path):
    """Most candidates exit cleanly, so their oracle must stay cheap to start."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    spec = Spec(argv=["/usr/bin/true", "{input}"], env={"TMPDIR": str(tmp)}, timeout_s=5.0, memory_mb=1024,
                log=str(tmp_path / "oracle.log"), expect=Expect(kind="assertion", key="0", match="default"))
    heavy = ("re", "json", "typing", "enum", "subprocess", "pydantic", "anyio", "irsmith.signature.parse")
    code = ("import sys, atexit; sys.path.insert(0, sys.argv[1]); from irsmith.oracle.check import main; "
            f"atexit.register(lambda: print(sorted(m for m in {heavy!r} if m in sys.modules))); "
            f"main({spec.fields()!r}, sys.argv[2:])")
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code, SRC, str(tmp_path / "x.ll")],
                         capture_output=True, text=True)
    assert (out.returncode, out.stdout.strip()) == (1, "[]"), out.stderr
    assert Path(spec.log).read_text() == "rejected:clean\n"
