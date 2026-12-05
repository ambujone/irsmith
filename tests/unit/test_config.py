import pytest

from irsmith.config import doctor, load_config, make_toolchain
from irsmith.errors import IrsmithError

from ..conftest import CIRCT_BUILD, LLVM_BUILD, has_tool


def test_config_file_and_env(tmp_path, fake_bin):
    (tmp_path / "sub").mkdir()
    (tmp_path / ".irsmith.toml").write_text(
        f'allow_plugins = true\n\n[limits]\ntimeout_s = 30\n\n[toolchains.mine]\nbin = "{fake_bin}"\nkind = "circt"\n\n[env]\nFOO = "1"\n'
    )
    config = load_config(tmp_path / "sub", {"HOME": str(tmp_path), "PATH": "", "IRSMITH_STATE_DIR": str(tmp_path / "s")})
    assert config.source == tmp_path / ".irsmith.toml"
    assert config.limits.timeout_s == 30 and config.env == {"FOO": "1"} and config.allow_plugins
    assert config.toolchains[0].name == "mine" and config.toolchains[0].kind == "circt"
    assert config.state_dir == tmp_path / "s"


def test_toolchain_tools_table_adds_tool_names(tmp_path, fake_bin):
    (fake_bin / "my-opt").symlink_to(fake_bin / "opt")
    (tmp_path / ".irsmith.toml").write_text(f'[toolchains.mine]\nbin = "{fake_bin}"\n\n[toolchains.mine.tools]\n'
                                            'my-opt = true\n')
    config = load_config(tmp_path, {"HOME": str(tmp_path), "PATH": ""})
    assert config.resolve("my-opt") == (config.toolchains[0], fake_bin / "my-opt")


def test_resolve_prefers_toolchain_by_extension(tmp_path, fake_bin):
    config = load_config(tmp_path, {"HOME": str(tmp_path), "PATH": ""})
    llvm = make_toolchain("a", bin_dir=fake_bin, kind="llvm")
    circt = make_toolchain("b", bin_dir=fake_bin, kind="circt")
    config.toolchains = [llvm, circt]
    assert config.resolve("opt")[0] is llvm
    assert config.resolve("opt", input_path=tmp_path / "x.mlir")[0] is circt
    assert config.resolve("opt", toolchain="b")[0] is circt
    with pytest.raises(IrsmithError) as e:
        config.resolve("llc")
    assert e.value.info.code == "tool_not_found"


@pytest.mark.anyio
async def test_warns_when_a_build_dir_has_no_tools(tmp_path, fake_bin):
    (tmp_path / ".irsmith.toml").write_text(f'[toolchains.empty]\nbin = "{tmp_path}"\n')
    config = load_config(tmp_path, {"HOME": str(tmp_path), "PATH": "", "IRSMITH_CIRCT_BUILD": str(tmp_path / "circt")})
    assert config.warnings == [f"IRSMITH_CIRCT_BUILD: no tools in {tmp_path / 'circt' / 'bin'}. Set it to the build "
                               "dir that contains bin/circt-opt", f"toolchain empty: no tools in {tmp_path}"]
    assert config.warnings == (await doctor(config, 0, 0)).warnings[:2]


@pytest.mark.anyio
async def test_doctor_says_when_no_toolchain_can_bisect(tmp_path, fake_bin):
    config = load_config(tmp_path, {"HOME": str(tmp_path), "PATH": ""})
    config.toolchains = [make_toolchain("a", bin_dir=fake_bin, kind="llvm")]
    assert any(w.startswith("no toolchain can bisect") for w in (await doctor(config, 0, 0)).warnings)


@pytest.mark.anyio
async def test_doctor_warns_when_frames_cannot_be_symbolized(tmp_path, fake_bin, monkeypatch):
    monkeypatch.setenv("PATH", "")
    config = load_config(tmp_path, {"HOME": str(tmp_path), "PATH": ""})
    config.toolchains = [make_toolchain("a", bin_dir=fake_bin, kind="llvm")]
    assert any(w.startswith("a: no llvm-symbolizer") for w in (await doctor(config, 0, 0)).warnings)
    (fake_bin / "llvm-symbolizer").symlink_to(fake_bin / "opt")
    config.toolchains = [make_toolchain("a", bin_dir=fake_bin, kind="llvm")]
    assert not any("llvm-symbolizer" in w for w in (await doctor(config, 0, 0)).warnings)


@pytest.mark.anyio
@pytest.mark.skipif(not has_tool(LLVM_BUILD, "opt"), reason="no LLVM build")
async def test_doctor_finds_real_llvm_build(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "IRSMITH_LLVM_BUILD": str(LLVM_BUILD)}
    if has_tool(CIRCT_BUILD, "circt-opt"):
        env["IRSMITH_CIRCT_BUILD"] = str(CIRCT_BUILD)
    config = load_config(tmp_path, env)
    report = await doctor(config, 0, 0)
    llvm = report.toolchains[0]
    assert llvm.name == "llvm" and llvm.assertions is True and llvm.generator == "Ninja"
    assert {"opt", "llvm-reduce", "FileCheck"} <= set(llvm.tools)
    assert llvm.version and "LLVM version" in llvm.version
    assert llvm.git_rev and len(llvm.git_rev) == 12
    assert report.optional["alive_tv"].found is False and report.optional["alive_tv"].install_hint
    assert report.optional["cvise"].found is False
