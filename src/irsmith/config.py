"""Configuration, toolchain discovery and the doctor report."""

from __future__ import annotations

import glob
import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import anyio

from .models import DoctorOutput, OptionalTool, StateDirInfo, ToolchainInfo
from .errors import IrsmithError
from .proc import Limits

ToolchainKind = Literal["llvm", "circt", "mlir"]

LLVM_TOOLS = ["opt", "llc", "clang", "clang++", "llvm-reduce", "llvm-as", "llvm-dis", "llvm-link",
              "llvm-extract", "llvm-symbolizer", "FileCheck", "mlir-opt", "mlir-reduce", "mlir-translate"]
CIRCT_TOOLS = ["circt-opt", "firtool", "circt-reduce", "circt-translate", "circt-verilog", "arcilator"]
_GITHUB_REPOS = {"llvm": "llvm/llvm-project", "circt": "llvm/circt"}
_PRIMARY = ["opt", "circt-opt", "firtool", "mlir-opt", "clang", "llc"]
INSTALL_HINTS = {
    "alive_tv": "build alive2 with -DBUILD_TV=1 against an LLVM built with RTTI and EH on, then set IRSMITH_ALIVE_TV "
                "or [tools] alive_tv",
    "alive_plugin": "build alive2 with the tv plugin, then set [tools] alive_plugin",
    "cvise": "brew install cvise, or apt install cvise",
    "gh": "brew install gh, then gh auth login",
}


@dataclass
class Toolchain:
    name: str
    kind: ToolchainKind
    bin: Path
    tools: dict[str, Path]
    source_dir: Path | None = None
    assertions: bool | None = None
    generator: str | None = None
    github_repo: str | None = None
    build_dir: Path | None = None
    make_program: Path | None = None


@dataclass
class Config:
    state_dir: Path
    limits: Limits
    disk_quota_mb: int = 4096
    max_heavy_jobs: int = 2
    toolchains: list[Toolchain] = field(default_factory=list)
    alive_tv: Path | None = None
    alive_plugin: Path | None = None
    gh: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    allow_any_executable: bool = False
    allow_plugins: bool = False
    source: Path | None = None
    warnings: list[str] = field(default_factory=list)

    def resolve(self, tool: str, toolchain: str | None = None, input_path: Path | None = None) -> tuple[Toolchain | None, Path]:
        """Find `tool` in a toolchain. Explicit `toolchain` wins, then the input's extension, then config order."""
        pool = self.toolchains
        if toolchain:
            pool = [t for t in pool if t.name == toolchain]
            if not pool:
                raise IrsmithError("tool_not_found", f"no toolchain named {toolchain!r}", hint="run doctor to list toolchains")
        matches = [t for t in pool if tool in t.tools]
        if input_path and len(matches) > 1:
            preferred = {".mlir": ("circt", "mlir"), ".fir": ("circt",)}.get(input_path.suffix, ("llvm",))
            matches = [t for t in matches if t.kind in preferred] or matches
        if matches:
            return matches[0], matches[0].tools[tool]
        if self.allow_any_executable and (found := shutil.which(tool)):
            return None, Path(found)
        raise IrsmithError(
            "tool_not_found",
            f"{tool!r} is not in any configured toolchain",
            hint="set IRSMITH_LLVM_BUILD or add a [toolchains.<name>] table, or allow_any_executable = true",
        )


def read_cmake_cache(build_dir: Path) -> dict[str, str]:
    path = build_dir / "CMakeCache.txt"
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(errors="replace").splitlines():
        if line and not line.startswith(("#", "//")) and ":" in line and "=" in line:
            name_type, _, value = line.partition("=")
            values[name_type.split(":", 1)[0]] = value
    return values


def _scan(bin_dir: Path, names: list[str]) -> dict[str, Path]:
    return {n: bin_dir / n for n in names if os.access(bin_dir / n, os.X_OK)}


def make_toolchain(name: str, *, build_dir: Path | None = None, bin_dir: Path | None = None,
                   kind: ToolchainKind | None = None, github_repo: str | None = None,
                   tool_map: dict[str, object] | None = None) -> Toolchain:
    bin_dir = bin_dir or (build_dir / "bin" if build_dir else None)
    assert bin_dir is not None
    cache = read_cmake_cache(build_dir) if build_dir else {}
    tools = _scan(bin_dir, LLVM_TOOLS + CIRCT_TOOLS + list(tool_map or {}))
    if kind is None:
        kind = "circt" if any(t in tools for t in CIRCT_TOOLS) else "mlir" if "mlir-opt" in tools and "opt" not in tools else "llvm"
    assertions = cache.get("LLVM_ENABLE_ASSERTIONS")
    source = cache.get("CMAKE_HOME_DIRECTORY")
    make_program = cache.get("CMAKE_MAKE_PROGRAM")
    return Toolchain(
        name=name,
        kind=kind,
        bin=bin_dir,
        tools=tools,
        source_dir=Path(source) if source else None,
        assertions=assertions.upper() in ("ON", "TRUE", "1", "YES") if assertions else None,
        generator=cache.get("CMAKE_GENERATOR"),
        github_repo=github_repo,
        build_dir=build_dir,
        make_program=Path(make_program) if make_program else None,
    )


def _fallback_toolchains() -> list[Toolchain]:
    found = []
    for prefix in ("/opt/homebrew/opt/llvm/bin", "/usr/local/opt/llvm/bin"):
        if Path(prefix, "opt").exists():
            found.append(make_toolchain("homebrew-llvm", bin_dir=Path(prefix), kind="llvm"))
    for prefix in sorted(glob.glob("/usr/lib/llvm-*/bin"), key=lambda p: int(p.split("-")[-1].split("/")[0]), reverse=True):
        found.append(make_toolchain(Path(prefix).parent.name, bin_dir=Path(prefix), kind="llvm"))
    path_tools = {n: Path(p) for n in LLVM_TOOLS + CIRCT_TOOLS if (p := shutil.which(n))}
    if path_tools:
        found.append(Toolchain(name="path", kind="llvm", bin=next(iter(path_tools.values())).parent, tools=path_tools))
    return [t for t in found if t.tools]


def find_config_file(cwd: Path, environ: dict[str, str]) -> Path | None:
    if explicit := environ.get("IRSMITH_CONFIG"):
        return Path(explicit).expanduser()
    for directory in [cwd, *cwd.parents]:
        if (candidate := directory / ".irsmith.toml").is_file():
            return candidate
    home = Path(environ.get("HOME", "~")).expanduser() / ".config" / "irsmith" / "config.toml"
    return home if home.is_file() else None


def load_config(cwd: Path | None = None, environ: dict[str, str] | None = None) -> Config:
    environ = dict(os.environ if environ is None else environ)
    source = find_config_file(cwd or Path.cwd(), environ)
    data = tomllib.loads(source.read_text()) if source else {}
    limits = data.get("limits", {})
    tools = data.get("tools", {})

    toolchains = []
    warnings = []
    for name, build in (("llvm", environ.get("IRSMITH_LLVM_BUILD")), ("circt", environ.get("IRSMITH_CIRCT_BUILD"))):
        if build:
            chain = make_toolchain(name, build_dir=Path(build).expanduser(), kind=name,  # type: ignore[arg-type]
                                   github_repo=_GITHUB_REPOS[name])
            if not chain.tools:
                main_tool = "opt" if name == "llvm" else "circt-opt"
                warnings.append(f"IRSMITH_{name.upper()}_BUILD: no tools in {chain.bin}. Set it to the build dir "
                                f"that contains bin/{main_tool}")
            toolchains.append(chain)
    for name, table in data.get("toolchains", {}).items():
        if any(t.name == name for t in toolchains):
            continue
        build_dir = Path(table["build_dir"]).expanduser() if "build_dir" in table else None
        bin_dir = Path(table["bin"]).expanduser() if "bin" in table else None
        chain = make_toolchain(name, build_dir=build_dir, bin_dir=bin_dir, kind=table.get("kind"),
                               github_repo=table.get("github_repo"), tool_map=table.get("tools"))
        if not chain.tools:
            warnings.append(f"toolchain {name}: no tools in {chain.bin}")
        toolchains.append(chain)
    toolchains += _fallback_toolchains()

    alive_tv = environ.get("IRSMITH_ALIVE_TV") or tools.get("alive_tv") or shutil.which("alive-tv")
    gh = tools.get("gh") or shutil.which("gh")
    return Config(
        state_dir=Path(environ.get("IRSMITH_STATE_DIR", "~/.cache/irsmith")).expanduser(),
        limits=Limits(timeout_s=limits.get("timeout_s", 120), memory_mb=limits.get("memory_mb", 8192)),
        disk_quota_mb=limits.get("disk_quota_mb", 4096),
        max_heavy_jobs=limits.get("max_heavy_jobs", 2),
        toolchains=toolchains,
        alive_tv=Path(alive_tv).expanduser() if alive_tv else None,
        alive_plugin=Path(tools["alive_plugin"]).expanduser() if "alive_plugin" in tools else None,
        gh=Path(gh).expanduser() if gh else None,
        env=data.get("env", {}),
        allow_any_executable=data.get("allow_any_executable", False),
        allow_plugins=data.get("allow_plugins", False),
        source=source,
        warnings=warnings,
    )


async def _first_line(argv: list[str], match: str = "") -> str | None:
    with anyio.move_on_after(10):
        result = await anyio.run_process(argv, check=False, stderr=-2)
        lines = [line.strip() for line in result.stdout.decode(errors="replace").splitlines() if line.strip()]
        picked = [line for line in lines if match in line] if match else lines
        if result.returncode == 0 and picked:
            return picked[0]
    return None


async def _describe(t: Toolchain) -> ToolchainInfo:
    primary = next((t.tools[n] for n in _PRIMARY if n in t.tools), None)
    version = await _first_line([str(primary), "--version"], "version") if primary else None
    git_rev = None
    if t.source_dir and shutil.which("git"):
        git_rev = await _first_line(["git", "-C", str(t.source_dir), "rev-parse", "--short=12", "HEAD"])
    assertions = t.assertions
    if assertions is None and primary:
        assertions = (await _first_line([str(primary), "--version"], "assertions")) is not None
    return ToolchainInfo(
        name=t.name, kind=t.kind, bin=str(t.bin), source_dir=str(t.source_dir) if t.source_dir else None,
        version=version, git_rev=git_rev, assertions=assertions, generator=t.generator, tools=sorted(t.tools),
    )


async def doctor(config: Config, state_bytes: int, state_jobs: int) -> DoctorOutput:
    infos = [await _describe(t) for t in config.toolchains]
    optional = {
        "alive_tv": config.alive_tv,
        "alive_plugin": config.alive_plugin,
        "cvise": shutil.which("cvise"),
        "gh": config.gh,
    }
    warnings = list(config.warnings)
    if not any(info.tools for info in infos):
        warnings.append("no toolchain found: set IRSMITH_LLVM_BUILD or add [toolchains.<name>] to the config")
    elif not any(info.git_rev and info.generator == "Ninja" for info in infos):
        warnings.append("no toolchain can bisect: it needs a Ninja build dir in a git checkout, set as "
                        "IRSMITH_LLVM_BUILD or build_dir")
    for info in infos:
        if info.assertions is False:
            warnings.append(f"{info.name}: assertions are off, so most assertion crashes will not show up")
    unsymbolized = [t.name for t in config.toolchains if "llvm-symbolizer" not in t.tools]
    if unsymbolized and not shutil.which("llvm-symbolizer"):
        warnings.append(f"{', '.join(unsymbolized)}: no llvm-symbolizer in the bin dir or on PATH, so stack frames are "
                        "unnamed, or on macOS often name the wrong function. Build it with ninja llvm-symbolizer")
    return DoctorOutput(
        config_file=str(config.source) if config.source else None,
        toolchains=infos,
        optional={
            name: OptionalTool(found=True, path=str(path)) if path and Path(path).exists()
            else OptionalTool(found=False, install_hint=INSTALL_HINTS[name])
            for name, path in optional.items()
        },
        state_dir=StateDirInfo(path=str(config.state_dir), bytes=state_bytes, jobs=state_jobs),
        warnings=warnings,
    )
