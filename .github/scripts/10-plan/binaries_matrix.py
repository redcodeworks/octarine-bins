#!/usr/bin/env python3
"""Export the component matrix of the binaries build as JSON.

Usage: binaries_matrix.py <dir>   (dir: src; run in the repository root; env GITHUB_OUTPUT)

The names come from <dir>/components.tsv, the one list of components (also read by
assemble.sh and the layout check): `{"component":["scx","extest","ghostty","sunshine"]}` is what
the `component` job's matrix reads, so a new component is a line in that file plus its
stage and its `<NAME>_FROM` argument in the Containerfile. Exported as `matrix`.
Returns 1 when the list is empty.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "00-lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "20-build"))
import ci  # noqa: E402
from binaries_layout import table_names  # noqa: E402


def main(argv=None):
    """Export the matrix of the components named in <dir>/components.tsv."""
    ap = ci.arg_parser(__doc__)
    ap.add_argument("dir", choices=["src"], help="the image directory")
    args = ap.parse_args(argv)
    names = table_names(f"{args.dir}/components.tsv")

    # an empty matrix would build nothing and still look green
    if not names:
        ci.log.error(f"{args.dir}/components.tsv names no component")
        return 1
    ci.emit("matrix", json.dumps({"component": names}, separators=(",", ":")))
    return 0


# run only as a script, not when a test imports the module
if __name__ == "__main__":
    sys.exit(main())
