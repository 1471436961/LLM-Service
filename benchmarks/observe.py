"""Sample the first GPU on the single-GPU host, or snapshot this gateway's state."""
import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import subprocess
import time

import httpx


def query(kind, columns):
    return subprocess.check_output(["nvidia-smi", f"--query-{kind}={columns}",
                                    "--format=csv,noheader,nounits"], text=True, timeout=5).splitlines()


def sample(path):
    with path.open("x", encoding="utf8") as out:
        print("utc,card_mib,largest_process_mib,processes", file=out)
        while True:
            card = query("gpu", "memory.used")[0]
            apps = query("compute-apps", "used_memory")
            print(datetime.now(UTC).isoformat(), card, max(map(int, apps), default=0), len(apps),
                  sep=",", file=out, flush=True)
            time.sleep(2)


def snapshot(out, profile):
    headers = {"Authorization": "Bearer " + os.environ["API_KEY"]}
    with httpx.Client(base_url=f"http://127.0.0.1:{int(os.getenv('PORT', '8000'))}",
                      headers=headers, trust_env=False) as api:
        for name in ("metrics", "info"):
            data = api.get("/" + name).raise_for_status().json()
            (out / f"{profile}-{name}.json").write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("profile", choices=("baseline", "optimized"))
    parser.add_argument("--sample", action="store_true")
    args = parser.parse_args()
    if args.sample:
        sample(args.out / f"{args.profile}-memory.csv")
    else:
        snapshot(args.out, args.profile)
