import sys
from pathlib import Path

import anyio

from .spec import OracleSpec, evaluate


async def main(spec_path: str, candidate: str) -> int:
    spec = OracleSpec.model_validate_json(Path(spec_path).read_text())
    interesting, _ = await evaluate(spec, Path(candidate).resolve())
    return 0 if interesting else 1


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit("usage: python -m irsmith.oracle oracle.json [test args...] candidate")
    sys.exit(anyio.run(main, sys.argv[1], sys.argv[-1]))
