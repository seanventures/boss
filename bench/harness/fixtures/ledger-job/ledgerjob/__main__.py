import argparse
import sys
from pathlib import Path

from .job import run


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m ledgerjob")
    ap.add_argument("--input", required=True, help="the folder the bank's files are in")
    ap.add_argument("--output", required=True, help="where daily.csv, rejects.csv and summary.json go")
    args = ap.parse_args(argv)
    if not Path(args.input).is_dir():
        print(f"ledgerjob: no input folder {args.input}", file=sys.stderr)
        return 2
    s = run(Path(args.input), Path(args.output))
    print(f"ledgerjob: {s['files']} file(s), {s['rows']} row(s): {s['accepted']} accepted, "
          f"{s['duplicates']} duplicate(s), {s['rejected']} rejected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
