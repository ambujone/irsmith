"""The irsmith command. With no arguments it serves MCP over stdio, which is how clients start it."""

from __future__ import annotations

import argparse
import sys
from importlib.metadata import version

import anyio

from . import config as config_module
from .models import DoctorOutput


def format_doctor(report: DoctorOutput) -> str:
    lines = [f"config file: {report.config_file or 'none'}", ""]
    for t in report.toolchains:
        if not t.tools:
            lines.append(f"toolchain {t.name} ({t.kind}): {t.bin}, no tools")
            continue
        facts = [t.version or "version unknown"]
        if t.git_rev:
            facts.append(f"git {t.git_rev}")
        facts.append({True: "assertions on", False: "assertions off", None: "assertions unknown"}[t.assertions])
        if t.generator:
            facts.append(t.generator)
        lines += [f"toolchain {t.name} ({t.kind}): {t.bin}", f"  {', '.join(facts)}", f"  tools: {', '.join(t.tools)}"]
    if not report.toolchains:
        lines.append("no toolchains")
    lines += ["", "optional tools:"]
    for name, tool in report.optional.items():
        lines.append(f"  {name}: {tool.path}" if tool.found else f"  {name}: missing. To get it: {tool.install_hint}")
    s = report.state_dir
    lines += ["", f"state dir: {s.path} ({s.jobs} jobs, {s.bytes / 2**20:.1f} MiB)"]
    if report.warnings:
        lines += ["", "warnings:", *(f"  {w}" for w in report.warnings)]
    return "\n".join(lines)


def doctor() -> int:
    """Print the doctor report. Returns 0 when at least one toolchain has tools."""
    from .store import Store

    config = config_module.load_config()
    used, jobs = Store(config.state_dir).usage()
    report = anyio.run(config_module.doctor, config, used, jobs)
    print(format_doctor(report))
    return 0 if any(t.tools for t in report.toolchains) else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="irsmith",
        description="MCP server for debugging LLVM and CIRCT crashes with your own builds.",
        epilog="With no command, irsmith serves MCP on stdin and stdout. That is how MCP clients start it.",
    )
    parser.add_argument("--version", action="version", version=f"irsmith {version('irsmith')}")
    parser.add_argument("command", nargs="?", choices=["doctor"],
                        help="doctor prints the toolchains and tools irsmith finds and what is missing. It exits 1 "
                             "when no toolchain has any tools.")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        sys.exit(doctor())
    from .server import serve

    serve()
