"""Turn crash details into keys that survive rebuilds and unrelated edits."""

from __future__ import annotations

import hashlib
import json
import re

from ..models import CrashReport, MatchMode, Signature

_RUNTIME = re.compile(
    r"^(llvm::sys::|SignalHandler|_sigtramp|__restore_rt|abort$|__assert|raise$|gsignal|pthread_kill|"
    r"__pthread_kill|llvm_unreachable_internal|llvm::llvm_unreachable_internal|llvm::report_fatal_error|"
    r"report_fatal_error|llvm::CrashRecoveryContext|CrashRecoverySignalHandler|__libc_start|_start$|start$|main$|"
    r"__GI_|_?__cxa_|std::terminate|PrintStackTraceSignalHandler)"
)


def _drop_balanced(text: str, open_: str, close: str, keep: str = "") -> str:
    out, depth = [], 0
    for ch in text:
        if ch == open_:
            if depth == 0:
                out.append(keep)
            depth += 1
        elif ch == close and depth:
            depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def clean_frame(sym: str) -> str | None:
    """Reduce a stack frame to its qualified function name, or None if it has no symbol."""
    sym = re.sub(r" \(/?[^()]*\+0x[0-9a-fA-F]+\)$", "", sym.strip())  # (binary+0xoff)
    sym = re.sub(r" \+ \d+$", "", sym)
    sym = re.sub(r" (?:\S+/)?\S+\.\w+:\d+(?::\d+)?$", "", sym)  # file:line:col from llvm-symbolizer
    sym = sym.replace("(anonymous namespace)::", "")
    if not sym or sym.startswith("0x") or sym.startswith("("):
        return None
    sym = sym.replace("operator()", "operator\x00")
    sym = _drop_balanced(sym, "<", ">", "<>")
    sym = _drop_balanced(sym, "(", ")")
    sym = sym.replace("operator\x00", "operator()")
    sym = re.sub(r"\s+(const|volatile|&&|&)\s*$", "", sym).strip()
    return sym or None


def is_runtime_frame(sym: str) -> bool:
    return bool(_RUNTIME.match(sym))


def normalize_message(message: str | None) -> str | None:
    if message is None:
        return None
    message = re.sub(r"loc\([^)]*\)", "loc(?)", message)
    message = re.sub(r"\S+:\d+:\d+", "?:?:?", message)
    message = re.sub(r"%[\w.#]+", "%?", message)
    message = re.sub(r"0x[0-9a-fA-F]+", "0x?", message)
    return message.strip()


def key_fields(r: CrashReport, mode: MatchMode) -> dict:
    fields: dict = {"kind": r.kind, "message": normalize_message(r.message)}
    if mode == "strict":
        fields |= {"where": r.where, "pass": r.pass_name, "frames": r.frames[:3]}
    elif mode == "default":
        if r.message:
            fields["pass"] = r.pass_name
        else:
            fields |= {"frames": r.frames[:3], "signal": r.signal}
    return fields


def signature_key(r: CrashReport, mode: MatchMode = "default") -> str:
    blob = json.dumps(key_fields(r, mode), sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:8]


def to_signature(r: CrashReport) -> Signature:
    return Signature(
        id=f"sig:{signature_key(r)}",
        kind=r.kind,
        message=r.message,
        where=r.where,
        line=r.line,
        pass_name=r.pass_name,
        function=r.function,
        top_frames=r.frames[:3],
        signal=r.signal,
    )
