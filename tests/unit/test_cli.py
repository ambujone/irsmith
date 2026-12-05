import subprocess
import sys

import pytest

from irsmith import cli, config as config_module


def test_version_and_help_exit_without_serving(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0 and capsys.readouterr().out.startswith("irsmith ")
    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])
    assert e.value.code == 0 and "doctor" in capsys.readouterr().out


def test_version_does_not_wait_for_stdin():
    with subprocess.Popen([sys.executable, "-m", "irsmith", "--version"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as proc:
        assert proc.wait(timeout=30) == 0  # stdin is still open, so a server would still be running
        assert proc.stdout and proc.stdout.read().startswith("irsmith ")


def test_doctor_prints_toolchains(tmp_path, fake_bin, monkeypatch, capsys):
    (tmp_path / ".irsmith.toml").write_text(f'[toolchains.fake]\nbin = "{fake_bin}"\nkind = "llvm"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IRSMITH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("IRSMITH_LLVM_BUILD", raising=False)
    monkeypatch.delenv("IRSMITH_CIRCT_BUILD", raising=False)
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor"])
    out = capsys.readouterr().out
    assert e.value.code == 0
    assert f"toolchain fake (llvm): {fake_bin}" in out and "tools: circt-opt, llvm-reduce, opt" in out
    assert "alive_tv: " in out


def test_doctor_fails_and_says_why_when_the_build_dir_is_wrong(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("IRSMITH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("IRSMITH_LLVM_BUILD", str(tmp_path / "llvm-project"))
    monkeypatch.setattr(config_module, "_fallback_toolchains", lambda: [])
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor"])
    out = capsys.readouterr().out
    assert e.value.code == 1
    assert f"IRSMITH_LLVM_BUILD: no tools in {tmp_path / 'llvm-project' / 'bin'}. Set it to the build dir that " \
           "contains bin/opt" in out
    assert "no toolchain found" in out
