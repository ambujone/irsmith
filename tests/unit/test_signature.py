import re

import pytest

from irsmith.models import Signature
from irsmith.signature.normalize import clean_frame, signature_key
from irsmith.signature.parse import parse_crash

from ..conftest import FIXTURES

STDERR = FIXTURES / "stderr"
ASSERT_MSG = 'isa<To>(Val) && "cast<Ty>() argument of incompatible type!"'


def load(name: str) -> str:
    return (STDERR / name).read_text()


@pytest.mark.parametrize(
    "name, exit_code, sig, kind, message, where, pass_name, top",
    [
        ("fake_glibc.txt", None, 6, "assertion", ASSERT_MSG, "Casting.h", "instcombine", "llvm::InstCombinerImpl::foldSelectICmp"),
        ("fake_darwin.txt", None, 6, "assertion", ASSERT_MSG, "Casting.h", "instcombine", "llvm::InstCombinerImpl::foldSelectICmp"),
        ("fake_mlir.txt", None, 6, "assertion", "index < getNumSubFields()", "FieldRef.h", "InferWidthsPass", "circt::firrtl::FieldRef::getSubField"),
        ("darwin_trigger_crash.txt", None, 6, "signal", None, None, "trigger-crash-function", "llvm::TriggerCrashLoopPass::run"),
        ("darwin_verifier_error.txt", None, 6, "verifier_error", "Aliasee cannot be NULL!", None, "verify", "llvm::VerifierPass::run"),
        ("parse_error.txt", 1, None, "parse_error", "'%x' defined with type 'i32' but expected 'i64'", None, None, None),
        ("mlir_diagnostic.txt", 1, None, "parse_error", "use of value '%0' expects different type than prior uses: 'i32' vs 'i64'", None, None, None),
        ("mlir_op_verifier.txt", 1, None, "mlir_diagnostic", "'func.return' op has 0 operands, but enclosing function (@f) returns 1", None, None, None),
    ],
)
def test_corpus(name, exit_code, sig, kind, message, where, pass_name, top):
    r = parse_crash(load(name), exit_code, sig)
    assert (r.kind, r.message, r.where, r.pass_name) == (kind, message, where, pass_name)
    assert (r.frames[0] if r.frames else None) == top
    assert not any(f.startswith(("llvm::sys::", "SignalHandler", "_sigtramp", "abort", "pthread_kill")) for f in r.frames)


def test_pass_of_a_nested_pipeline_is_its_first_name():
    r = parse_crash(load("darwin_lcssa_nested_pipeline.txt"), None, 6)
    assert (r.kind, r.where, r.line, r.pass_name, r.function) == ("assertion", "LoopPassManager.cpp", 265, "loop-mssa", "d")


def test_darwin_frames_in_system_libraries_are_skipped():
    # Frame 6 is "libsystem_c.dylib ... err + 0": dladdr's name for the code behind __assert_rtn.
    r = parse_crash(load("darwin_lcssa_nested_pipeline.txt"), None, 6)
    assert "err" not in r.frames and r.frames[0] == "LoopPredication::runOnLoop"


def test_unreachable_and_fatal():
    r = parse_crash("Unknown opcode in fold!\nUNREACHABLE executed at /src/lib/Analysis/ConstantFolding.cpp:1234!\n", None, 6)
    assert (r.kind, r.message, r.where, r.line) == ("unreachable", "Unknown opcode in fold!", "ConstantFolding.cpp", 1234)
    r = parse_crash("LLVM ERROR: Cannot select: 0x7f8a1c0: i64 = fancy_op 0x7f8a2d0\n", 1, None)
    assert (r.kind, r.message) == ("fatal_error", "Cannot select: 0x7f8a1c0: i64 = fancy_op 0x7f8a2d0")
    # clang -cc1 turns LLVM fatal errors into a diagnostic and exits with 70.
    r = parse_crash("fatal error: error in backend: Cannot select: 0x7f8a1c0: i64 = fancy_op 0x7f8a2d0\n", 70, None)
    assert (r.kind, r.message) == ("fatal_error", "Cannot select: 0x7f8a1c0: i64 = fancy_op 0x7f8a2d0")


def test_clean_and_plain_error_exit():
    assert parse_crash("", 0, None).kind == "clean"
    r = parse_crash("opt: Unknown command line argument '-foo'.\n", 1, None)
    assert (r.kind, r.message) == ("error_exit", "opt: Unknown command line argument '-foo'.")


@pytest.mark.parametrize("name", ["fake_glibc.txt", "fake_darwin.txt", "fake_mlir.txt", "darwin_trigger_crash.txt"])
def test_key_ignores_addresses_and_line_numbers(name):
    text = load(name)
    moved = re.sub(r"0x[0-9a-f]+", lambda m: hex(int(m.group(), 16) + 0x40), text)
    moved = re.sub(r"(line |Casting\.h:|FieldRef\.h, line )(\d+)", lambda m: m.group(1) + str(int(m.group(2)) + 7), moved)
    assert moved != text
    for mode in ("strict", "default", "loose"):
        assert signature_key(parse_crash(text, None, 6), mode) == signature_key(parse_crash(moved, None, 6), mode)


def test_glibc_and_darwin_forms_of_one_assertion_match_by_default():
    glibc = parse_crash(load("fake_glibc.txt"), None, 6)
    darwin = parse_crash(load("fake_darwin.txt"), None, 6)
    assert signature_key(glibc) == signature_key(darwin)


def test_different_crashes_get_different_keys():
    keys = {signature_key(parse_crash(load(n), None, 6)) for n in ("fake_glibc.txt", "fake_mlir.txt", "darwin_trigger_crash.txt")}
    assert len(keys) == 3


def test_mlir_message_placeholders():
    a = parse_crash("x.mlir:3:3: error: 'arith.addi' op operand %arg0 at loc(\"x.mlir\":3:3)\n", 1, None)
    b = parse_crash("y.mlir:9:1: error: 'arith.addi' op operand %5 at loc(\"y.mlir\":9:1)\n", 1, None)
    assert signature_key(a) == signature_key(b)


@pytest.mark.parametrize(
    "raw, clean",
    [
        ("llvm::InstCombinerImpl::run() (/build/bin/opt+0x127d0d2)", "llvm::InstCombinerImpl::run"),
        ("combineInstructionsOverFunction(llvm::Function&, llvm::InstructionWorklist&) InstructionCombining.cpp:0:0", "combineInstructionsOverFunction"),
        ("llvm::PassManager<llvm::Function, llvm::AnalysisManager<llvm::Function>>::run(llvm::Function&)", "llvm::PassManager<>::run"),
        ("(anonymous namespace)::InferWidthsPass::runOnOperation()", "InferWidthsPass::runOnOperation"),
        ("void llvm::function_ref<void ()>::callback_fn<foo(int)::$_0>(long)", "void llvm::function_ref<>::callback_fn<>"),
        ("foo(int)::$_3::operator()(llvm::Value*) const", "foo::$_3::operator()"),
        ("(/lib/x86_64-linux-gnu/libc.so.6+0x2871b)", None),
    ],
)
def test_clean_frame(raw, clean):
    assert clean_frame(raw) == clean


def test_signature_summary():
    s = Signature.from_report(parse_crash(load("fake_glibc.txt"), None, 6))
    assert s.id.startswith("sig:") and len(s.id) == 12
    assert s.top_frames == [
        "llvm::InstCombinerImpl::foldSelectICmp",
        "llvm::InstCombinerImpl::visitSelectInst",
        "llvm::InstCombinerImpl::run",
    ]
    assert s.signal == "SIGABRT" and s.line is not None
