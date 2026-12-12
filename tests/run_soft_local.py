"""Run the published checker against local real gateway + the published model fixture."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from time import monotonic, sleep

import httpx

ROOT = Path(__file__).resolve().parents[1]
PINS = {
    "soft_check.py": "43878383b810358a5dbd8a796c94acd3f6cb39fc8665929a2d5354f079eb65db",
    "credential_fixture.py": "ef860b68237f946d2394f00e48eb2f8d3c17bded84861542232cefbeed66d19c",
}


def ready(process, url):
    until = monotonic() + 30
    with httpx.Client(trust_env=False, timeout=.5) as client:
        while monotonic() < until:
            if process.poll() is not None:
                raise RuntimeError(f"Process exited ({process.returncode})")
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            sleep(.1)
    raise RuntimeError("Readiness probe failed")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--gateway-port", default="18000")
    parser.add_argument("--fixture-port", default="18001")
    args = parser.parse_args()
    source = args.tools.resolve()
    output = args.out.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        parser.error("Choose a new output path for each run")
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
    commit = git("rev-parse", "HEAD")
    repository = git("remote", "get-url", "origin").removesuffix(".git").replace(":", "/").split("github.com/")[-1]
    dirty = bool(git("status", "--porcelain", "--", "server", "control_plane", "migrations",
                     "agent", "console", "configs", "tests", "setup.sh", "requirements.lock"))
    for file, expected in PINS.items():
        if hashlib.sha256((source / file).read_bytes()).hexdigest() != expected:
            raise RuntimeError("Public tool SHA-256 mismatch: " + file)
    gateway = "http://127.0.0.1:" + args.gateway_port
    upstream = "http://127.0.0.1:" + args.fixture_port
    work = ROOT / ".runtime"
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work, prefix="soft-") as data, ExitStack() as cleanup:
        env = {
            **os.environ,
            **{key: secrets.token_urlsafe(32) for key in ("API_KEY", "ADMIN_API_KEY", "KEY_HASH_SECRET", "FIXTURE_CONTROL_KEY")},
            "DATA_DIR": data,
            "ENGINE_BASE_URL": upstream,
            "FIXTURE_PORT": args.fixture_port,
            "MODEL_ID": "Qwen/Qwen2.5-7B-Instruct",
            "FIXTURE_MODEL": "Qwen/Qwen2.5-7B-Instruct",
            "MODEL_REVISION": "a09a35458c702b33eeacc393d103063234e8bc28",
            "BENCH_PROFILE": "optimized",
            "LLM_CONTRACT_TEST": "1",
            "SOURCE_COMMIT": commit,
            "GITHUB_REPOSITORY": repository,
        }
        fixture = subprocess.Popen([sys.executable, str(source / "credential_fixture.py")], env=env)
        cleanup.callback(stop, fixture)
        ready(fixture, upstream + "/health")
        gateway_env = {k: v for k, v in env.items() if k != "FIXTURE_CONTROL_KEY"}
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:factory", "--factory",
                                   "--port", args.gateway_port, "--no-access-log"], cwd=ROOT, env=gateway_env)
        cleanup.callback(stop, server)
        ready(server, gateway + "/healthz")
        result = subprocess.run([sys.executable, str(source / "soft_check.py"), "--base-url", gateway,
                                 "--fixture-url", upstream, "--out", str(output)], env=env, cwd=ROOT, timeout=160)
        if output.exists():
            report = json.loads(output.read_text(encoding="utf-8"))
            report.update(execution="local_gateway_subprocess", setup_sh_tested=False, dirty_worktree=dirty)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
