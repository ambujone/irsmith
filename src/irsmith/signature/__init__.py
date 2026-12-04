"""Crash signatures. Import the submodules directly: the reducer's oracle loads
this package for `exited_cleanly` alone, and the parser only when a candidate fails."""


def exited_cleanly(exit_code: int | None, signal: int | None) -> bool:
    return exit_code == 0 and signal is None
