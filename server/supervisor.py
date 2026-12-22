"""Linux-owned process lifecycle. This bootstrap imports only the standard library."""
import argparse
from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import sysconfig
import tempfile
from time import monotonic, sleep
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / ".runtime"
STATE = RUN / "services.json"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
HTTP = build_opener(ProxyHandler({}))


def python_headers(env):
    """Triton compiles extensions at runtime. Minimal Daytona images omit Python.h."""
    if (Path(sysconfig.get_path("include")) / "Python.h").is_file():
        return
    if sys.version_info[:2] != (3, 12) or sysconfig.get_platform() != "linux-x86_64":
        raise RuntimeError("Install matching Python development headers before starting SGLang")
    package = "pool/main/p/python3.12/libpython3.12-dev_3.12.3-1ubuntu0.19_amd64.deb"
    expected = "a62aa289e3fdf2654fab72b10573cd05ba0a6a5bded9abdb9442fe87bddeb26f"
    root = RUN / ("headers-" + expected[:16])
    include = root / "usr/include"
    if not (include / "python3.12/Python.h").is_file():
        if not shutil.which("dpkg-deb"):
            raise RuntimeError("Python.h missing. Install python3.12-dev or provide dpkg-deb")
        with tempfile.TemporaryDirectory(dir=RUN) as directory:
            deb = Path(directory) / "headers.deb"
            for base in ("https://archive.ubuntu.com/ubuntu/", "https://snapshot.ubuntu.com/ubuntu/20261222T000000Z/"):
                try:
                    with urlopen(base + package, timeout=25) as response:
                        content = response.read(6_000_000)
                    if hashlib.sha256(content).hexdigest() == expected:
                        break
                except OSError:
                    continue
            else:
                raise RuntimeError("Cannot verify Ubuntu Python headers. Install python3.12-dev")
            deb.write_bytes(content)
            extracted = Path(directory) / "unpacked"
            subprocess.run(["dpkg-deb", "-x", deb, extracted], check=True, timeout=15)
            extracted.rename(root)
    paths = [include / "python3.12", include / "x86_64-linux-gnu", include]
    env["CPATH"] = os.pathsep.join([str(p) for p in paths] + ([env["CPATH"]] if env.get("CPATH") else []))


def proc(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return {"state": fields[0], "pgid": int(fields[2]), "session": int(fields[3]), "start": int(fields[19])}
    except (OSError, ValueError, IndexError):
        return None


def group_is_owned(record):
    entry = proc(record["pid"])
    return bool(entry and entry["start"] == record["start"] and entry["session"] == record["pid"])


def group_alive(record):
    pid = record["pid"]
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            status = proc(entry.name)
            if status and status["pgid"] == status["session"] == pid and status["state"] not in ("Z", "X"):
                return True
    return False


def stop_process(record):
    if not group_is_owned(record):
        if proc(record["pid"]) is None and group_alive(record):
            # Linux retains the PID number while an original session/group still exists.
            # After a reboot the caller ignores this state entirely.
            pass
        else:
            return
    with suppress(ProcessLookupError):
        os.killpg(record["pid"], signal.SIGTERM)
    deadline = monotonic() + 10
    while group_alive(record) and monotonic() < deadline:
        sleep(.1)
    if group_alive(record):
        with suppress(ProcessLookupError):
            os.killpg(record["pid"], signal.SIGKILL)
        deadline = monotonic() + 5
        while group_alive(record) and monotonic() < deadline:
            sleep(.1)
        if group_alive(record):
            raise RuntimeError("Could not stop managed process group")


def stop(state):
    if state and state.get("boot") == BOOT_ID.read_text().strip():
        for entry in reversed(state["children"]):
            stop_process(entry)
        pidfile = Path(state["data_dir"]) / "gateway.pid"
        if pidfile.is_file() and pidfile.read_text().strip() == str(state.get("gateway_pid")):
            pidfile.unlink()
    STATE.unlink(missing_ok=True)


def launch(argv, env, name, state):
    with (RUN / f"{name}.log").open("ab") as log:
        child = subprocess.Popen(argv, env=env, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    entry = proc(child.pid)
    if entry is None:
        raise RuntimeError(f"{name} exited at launch")
    state["children"].append({"pid": child.pid, "start": entry["start"]})
    save_state(state)
    return child


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(STATE)


def ready(url, timeout=5):
    try:
        with HTTP.open(url, timeout=timeout) as response:
            return response.status == 200
    except OSError:
        return False


def wait_ready(url, process, deadline, name):
    while monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{name} exited. See .runtime/{name}.log")
        if ready(url):
            return
        sleep(.25)
    raise RuntimeError(f"{name} readiness timeout. See .runtime/{name}.log")


def install(mode, deadline):
    lock = ROOT / ("requirements.lock" if mode else "requirements-gpu.lock")
    venv = ROOT / (".venv-cpu" if mode else ".venv-gpu")
    executable = venv / "bin" / "python"
    stamp = venv / ".llm-requirements-sha"
    wanted = hashlib.sha256(lock.read_bytes()).hexdigest()
    if not executable.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=max(1, deadline-monotonic()))
    if not stamp.is_file() or stamp.read_text() != wanted:
        install_env = {k: v for k, v in os.environ.items() if k not in {
            "API_KEY", "ADMIN_API_KEY", "KEY_HASH_SECRET", "FIXTURE_CONTROL_KEY",
        }}
        subprocess.run([str(executable), "-m", "pip", "install", "--disable-pip-version-check",
                        "--timeout", "15", "--retries", "2", "-r", str(lock)], check=True,
                       timeout=max(1, deadline-monotonic()), env=install_env)
        subprocess.run([str(executable), "-m", "pip", "check"], check=True, timeout=30, env=install_env)
        stamp.write_text(wanted)
    return executable


def engine_command(executable, env):
    python_headers(env)
    # Resolve YAML using the installed environment. Use exactly the same config as /info.
    cmd = [str(executable), "-c", "import json; from server.config import Settings; print(json.dumps(Settings().options))"]
    config = json.loads(subprocess.check_output(cmd, env=env, text=True, timeout=10))
    engine = [str(executable), "-m", "sglang.launch_server", "--model-path", env["MODEL_ID"],
              "--revision", env["MODEL_REVISION"], "--served-model-name", env["MODEL_ID"],
              "--host", "127.0.0.1", "--port", str(urlsplit(env["ENGINE_BASE_URL"]).port),
              "--enable-metrics", "--enable-cache-report", "--stream-interval", "1"]
    for field in ("dtype", "context_length", "mem_fraction_static", "max_running_requests",
                  "max_total_tokens", "max_prefill_tokens", "attention_backend", "sampling_defaults"):
        engine.extend(("--" + field.replace("_", "-"), str(config[field])))
    if not config["prefix_cache"]:
        engine += ["--disable-radix-cache"]
    if config["cuda_graph"]:
        engine += ["--cuda-graph-max-bs", str(config["max_running_requests"])]
    else:
        engine += ["--disable-cuda-graph"]
    return engine


def start(args, state, begun):
    env = dict(os.environ)
    for field, default in {
        "HOST": "127.0.0.1", "PORT": "8000", "BENCH_PROFILE": "optimized",
        "MODEL_ID": "Qwen/Qwen2.5-7B-Instruct", "MODEL_REVISION": "a09a35458c702b33eeacc393d103063234e8bc28",
        "DATA_DIR": str(ROOT / ".data"), "ENGINE_BASE_URL": "http://127.0.0.1:30001",
    }.items():
        env.setdefault(field, default)
    if env["HOST"] != "127.0.0.1" or not env["PORT"].isdecimal() or not 1 <= int(env["PORT"]) <= 65535:
        raise RuntimeError("Use HOST=127.0.0.1 and a valid TCP PORT")
    if not env.get("API_KEY"):
        raise RuntimeError("Set API_KEY before starting the service")
    if not env.get("ADMIN_API_KEY") or not env.get("KEY_HASH_SECRET"):
        print("Management disabled: configure ADMIN_API_KEY and KEY_HASH_SECRET together", file=sys.stderr)
    if env["API_KEY"] == env.get("ADMIN_API_KEY"):
        raise RuntimeError("API_KEY and ADMIN_API_KEY must be different")
    if env["BENCH_PROFILE"] not in ("baseline", "optimized") or not re.fullmatch("[a-f0-9]{40}", env["MODEL_REVISION"]):
        raise RuntimeError("Configure a known profile and a full model revision")
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", env["ENGINE_BASE_URL"]):
        raise RuntimeError("ENGINE_BASE_URL must be an internal loopback HTTP URL")
    env["LLM_CONTRACT_TEST"] = "1" if args.contract_test else "0"
    env["DATA_DIR"] = str(Path(env["DATA_DIR"]).resolve())
    health = "http://127.0.0.1:" + env["PORT"] + "/healthz"
    config = ROOT / "configs" / (env["BENCH_PROFILE"] + ".yaml")
    parts = [env.get(k, "") for k in ("HOST", "PORT", "BENCH_PROFILE", "MODEL_ID", "MODEL_REVISION",
                                      "DATA_DIR", "ENGINE_BASE_URL", "HF_HOME", "LLM_CONTRACT_TEST")]
    source = hashlib.sha256(config.read_bytes() + json.dumps(parts).encode())
    for folder, extension in (("server", "py"), ("agent", "py"), ("control_plane", "py"), ("migrations", "sql")):
        for path in sorted((ROOT / folder).glob("*." + extension)):
            source.update(path.read_bytes())
    source.update((ROOT / ("requirements.lock" if args.contract_test else "requirements-gpu.lock")).read_bytes())
    signature = source.hexdigest()
    # Credential changes require a restart. A keyed digest detects them without preserving the secrets.
    import hmac
    secret = env.get("KEY_HASH_SECRET") or env["API_KEY"]
    credential_signature = hmac.new(secret.encode(), json.dumps([env["API_KEY"], env.get("ADMIN_API_KEY")]).encode(),
                                    hashlib.sha256).hexdigest()
    signature = hashlib.sha256((signature + credential_signature).encode()).hexdigest()
    if (state.get("boot") == BOOT_ID.read_text().strip() and state.get("signature") == signature
            and state.get("gateway_pid") and all(group_is_owned(p) for p in state["children"]) and ready(health)):
        print(f"Ready (reused) after {monotonic()-begun:.2f}s")
        return
    switched = bool(state.get("signature") and state["signature"] != signature)
    deadline = begun + (590 if args.contract_test else 175 if switched else 890)
    stop(state)
    if args.contract_test:
        if not ready(env["ENGINE_BASE_URL"] + "/health"):
            raise RuntimeError("External CPU fixture unavailable at ENGINE_BASE_URL")
    elif not shutil.which("nvidia-smi") or subprocess.run(["nvidia-smi", "-L"], timeout=10).returncode:
        raise RuntimeError("CUDA driver and GPU are required")
    executable = install(args.contract_test, deadline)
    env["PATH"] = str(executable.parent) + os.pathsep + env["PATH"]
    if not args.contract_test and not (shutil.which("cc", path=env["PATH"]) and shutil.which("c++", path=env["PATH"])):
        raise RuntimeError("C and C++ compilers are required for GPU kernel compilation")
    new = {"boot": BOOT_ID.read_text().strip(), "signature": signature,
           "children": [], "data_dir": env["DATA_DIR"], "gateway_pid": None}
    try:
        if not args.contract_test:
            engine_env = {k: v for k, v in env.items() if k not in {
                "API_KEY", "ADMIN_API_KEY", "KEY_HASH_SECRET", "FIXTURE_CONTROL_KEY",
            }}
            engine = launch(engine_command(executable, engine_env), engine_env, "engine", new)
            wait_ready(env["ENGINE_BASE_URL"] + "/health", engine, deadline, "engine")
        env.pop("FIXTURE_CONTROL_KEY", None)
        gateway = launch([str(executable), "-m", "uvicorn", "server.app:factory", "--factory",
                          "--host", env["HOST"], "--port", env["PORT"], "--workers", "1",
                          "--no-access-log", "--timeout-graceful-shutdown", "7"], env, "gateway", new)
        new["gateway_pid"] = gateway.pid
        save_state(new)
        wait_ready(health, gateway, deadline, "gateway")
        directory = Path(env["DATA_DIR"])
        pidfile = directory / "gateway.pid"
        tmp = directory / "gateway.pid.tmp"
        tmp.write_text(f"{gateway.pid}\n")
        tmp.replace(pidfile)
        print(f"Ready after {monotonic()-begun:.2f}s")
    except BaseException:
        stop(new)
        raise


def main():
    begun = monotonic()
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--contract-test", action="store_true")
    group.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    RUN.mkdir(mode=0o700, exist_ok=True)
    with (RUN / "setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(STATE.read_text()) if STATE.exists() else {}
        if args.stop:
            stop(state)
            print("Stopped managed services")
        else:
            start(args, state, begun)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        sys.exit(1)
