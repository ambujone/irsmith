"""Shared server state and the helpers every tool uses to start a child."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

import anyio

from .config import Config, Toolchain
from .jobs import JobManager
from .errors import IrsmithError
from .proc import GroupRegistry, RunResult, run
from .store import JobDir, Store

_PASS_THROUGH = ("PATH", "HOME", "LANG")
_PLUGIN_FLAGS = ("load", "load-pass-plugin", "load-dialect-plugin", "fpass-plugin", "fplugin")


def child_env(config: Config, job: JobDir, toolchain: Toolchain | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """An allowlisted environment: no tokens or other ambient secrets reach the child."""
    env = {k: v for k, v in os.environ.items() if k in _PASS_THROUGH or k.startswith("CCACHE_")}
    env |= {"LC_ALL": "C", "TMPDIR": str(job.tmp), "LLVM_DISABLE_CRASH_REPORT": "1"}
    if toolchain and "llvm-symbolizer" in toolchain.tools:
        env["LLVM_SYMBOLIZER_PATH"] = str(toolchain.tools["llvm-symbolizer"])
    return env | config.env | (extra or {})


def substitute(argv: list[str], values: dict[str, str]) -> list[str]:
    out = []
    for arg in argv:
        for key, value in values.items():
            arg = arg.replace("{" + key + "}", value)
        out.append(arg)
    return out


def refuse_plugins(config: Config, args: list[str]) -> None:
    """Refuse flags such as -load that make a tool load a plugin and run its code, unless the config allows them."""
    if config.allow_plugins:
        return
    for arg in args:
        if arg.startswith("-") and arg.lstrip("-").split("=", 1)[0] in _PLUGIN_FLAGS:
            raise IrsmithError("invalid_argument", f"{arg} makes the tool load a plugin and run its code, so irsmith "
                               "refuses it", hint="if you trust the plugin, set allow_plugins = true at the top of "
                               "the irsmith config file")


def existing_file(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise IrsmithError("invalid_argument", f"input file {path!r} does not exist")
    return p.resolve()


@dataclass
class App:
    config: Config
    store: Store
    registry: GroupRegistry | None
    light: anyio.Semaphore
    jobs: JobManager | None = None

    async def run_tool(self, job: JobDir, argv: list[str], *, toolchain: Toolchain | None, name: str,
                       timeout_s: float | None = None, env: dict[str, str] | None = None) -> RunResult:
        limits = self.config.limits if timeout_s is None else replace(self.config.limits, timeout_s=timeout_s)
        return await run(
            argv,
            cwd=job.path,
            env=child_env(self.config, job, toolchain, env),
            limits=limits,
            stdout=job.file(f"{name}.stdout"),
            stderr=job.file(f"{name}.stderr"),
            registry=self.registry,
        )
