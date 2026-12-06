"""Load local settings and start the app or recover an interrupted email."""
import argparse
import os
import runpy
from contextlib import closing
from pathlib import Path

settings = Path(__file__).with_name(".env")
if settings.exists():
    for line in settings.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, separator, value = line.partition("=")
            if not separator or not key.strip():
                raise SystemExit("Each setting in .env must use NAME=value.")
            os.environ.setdefault(key.strip(), value.strip())

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--retry-stuck", type=int, metavar="NUMBER")
args = parser.parse_args()

if args.retry_stuck is None:
    runpy.run_module("app", run_name="__main__")
else:
    from app import connect

    with closing(connect()) as db, db:
        changed = db.execute(
            "UPDATE participant SET delivery = 'Retry' WHERE number = ? AND delivery = 'Sending'",
            (args.retry_stuck,),
        ).rowcount
    print("Email marked for retry." if changed else "No stuck email was found for that number.")
