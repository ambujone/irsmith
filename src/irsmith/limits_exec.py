"""Apply resource limits to this process, then exec the target command.

Usage: python -I -m irsmith.limits_exec [--cpu S] -- argv...

Running limits here, instead of in a preexec_fn, keeps the server free of
fork-time callbacks, which are unsafe in a threaded process.
"""

import os
import resource
import sys


def _lower(limit: int, value: int) -> None:
    _, hard = resource.getrlimit(limit)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(limit, (value, hard))


def _die_with_parent() -> None:
    import ctypes
    import signal

    PR_SET_PDEATHSIG = 1
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, signal.SIGKILL)


def limit(cpu_s: int | None) -> None:
    """Lower this process's core and CPU limits. Children inherit them, so the
    reducer's oracle calls this on itself before it spawns the tool."""
    _lower(resource.RLIMIT_CORE, 0)
    if cpu_s:
        _lower(resource.RLIMIT_CPU, cpu_s)


def main(args: list[str]) -> None:
    if "--" not in args:
        sys.exit("usage: python -m irsmith.limits_exec [--cpu S] -- argv...")
    split = args.index("--")
    options, argv = args[:split], args[split + 1 :]
    flags = dict(zip(options[::2], map(int, options[1::2])))

    limit(flags.get("--cpu"))
    if sys.platform == "linux":
        _die_with_parent()

    try:
        os.execvp(argv[0], argv)
    except OSError as e:
        print(f"irsmith: cannot execute {argv[0]}: {e.strerror}", file=sys.stderr)
        os._exit(127 if isinstance(e, FileNotFoundError) else 126)


if __name__ == "__main__":
    main(sys.argv[1:])
