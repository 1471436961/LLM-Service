"""Fetch a fresh, version-matched public client bundle, verifying each SHA-256."""
import hashlib
import json
from pathlib import Path
import tempfile
from urllib.request import urlopen

BASE = "https://agentist.org/lab/llm-lab/"
FILES = {"selftest.py", "serving_benchmark.py", "measurement.py", "acceptance.json",
         "prose_workload.py", "prose-bank.txt", "acceptance-v3.pending.json",
         "acceptance-v4.pending.json", "acceptance-v5.pending.json"}
PIN = "d5cd2fdc90056e710cf741ac1eec4c5b042ea3818d505e4a3975697f1df9241f"


def fetch(name):
    with urlopen(BASE + name, timeout=30) as response:
        data = response.read(2000001)
        if len(data) > 2000000 or response.status != 200 or response.geturl() != BASE + name:
            raise RuntimeError("Unexpected download response for " + name)
        return data


def main():
    base = Path(".runtime")
    base.mkdir(exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix="tools-v5-", dir=base)).resolve()
    raw = fetch("tools-manifest.json")
    manifest = json.loads(raw)
    hashes = manifest["files_sha256"]
    if (manifest.get("schema") != "llm-public-tools/1" or set(hashes) != FILES
            or hashes["acceptance.json"] != PIN
            or manifest.get("workload_version") != "typed-json-numbered-records-prose-exact-input/5"):
        raise RuntimeError("Public tool version changed. Review the new contract before running.")
    for name in sorted(FILES):
        data = fetch(name)
        if hashlib.sha256(data).hexdigest() != hashes[name]:
            raise RuntimeError("Unexpected public tool digest: " + name)
        (path / name).write_bytes(data)
    (path / "tools-manifest.json").write_bytes(raw)
    print(path)


if __name__ == "__main__":
    main()
