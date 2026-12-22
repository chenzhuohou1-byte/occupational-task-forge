"""Offline Linux/amd64 application runtime for N7. The host CLI never gets Docker access.

Only the examiner reads this queue. Requests carry bytes for /bin/sh *stdin*
in a disposable guest, never host argv, paths, environment or Docker options.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pkgutil
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from .dockercli import docker_bin


@contextlib.contextmanager
def operator_lock():
    """One foreground Linux campaign or synthetic model probe per operator."""
    directory = Path.home() / ".cache" / "ale"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "codex-linux.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another Linux campaign is running") from exc
        yield
    finally:
        os.close(fd)



BACKEND = "docker-linux-amd64-v1"
PROFILE = "codex-linux-amd64-v1"
GUEST = "linux/amd64"
DIRECTORIES = ("input", "output", "_scratch", "software")
MAX_REQUEST = 1024 * 1024
MAX_REPLY = 256 * 1024
MAX_SECONDS = 300
SUITES = {
    "python": "python3 -I -S --version",
    "godot": """command -v godot
command -v xvfb-run
godot --version
xvfb-run -a /bin/sh -ec 'test -n "$DISPLAY" && test -S "/tmp/.X11-unix/X${DISPLAY#:}"'""",
    "web": """node --version
npm --version
chromium --version
python3 -I -c 'import venv'""",
    "gis": """command -v qgis_process
command -v pdal_wrench
pdal --version
gdalinfo --version
QT_QPA_PLATFORM=offscreen qgis_process --version
python3 -s -c 'from qgis.core import Qgis; assert Qgis.QGIS_VERSION_INT >= 34000; print(Qgis.QGIS_VERSION)'""",
}

# Only the broker can run this probe. Never pass a command from the task card.
_PROBE = r"""set -eu
python3 -I -S - <<'PYTHON'
import os, platform, socket, sys
assert sys.platform == 'linux' and platform.machine() == 'x86_64'
assert os.geteuid() != 0 and os.getcwd() == '/work'
assert not any(os.path.exists(p) for p in ('/var/run/docker.sock','/work/reference','/work/_linux','/work/.git'))
assert not any(k in os.environ for k in ('OPENAI_API_KEY','CODEX_HOME','ALE_LLM_API_KEY','DOCKER_HOST'))
assert os.statvfs('/').f_flag & os.ST_RDONLY
for root in ('input','software'):
    assert os.statvfs(root).f_flag & os.ST_RDONLY
for root in ('output','_scratch'):
    assert os.access(root, os.W_OK)
# Docker Desktop may expose dormant kernel tunnels. Reject every *up* non-loopback interface.
for _, dev in socket.if_nameindex():
    if dev != 'lo':
        with open('/sys/class/net/'+dev+'/flags') as f:
            assert int(f.read(),16) & 1 == 0
with socket.socket() as sock:
    sock.bind(('127.0.0.1',0))
    sock.listen()
    with socket.create_connection(sock.getsockname(), timeout=2) as client:
        sock.accept()[0].close()
print('Linux/amd64 non-root, isolated mounts, loopback OK')
PYTHON
"""


def enabled(spec):
    return bool(spec and spec.get("backend") == BACKEND)


def validate(spec):
    if (not enabled(spec) or spec.get("platform") not in ("darwin-arm64", "linux-x86_64")
            or spec.get("dockerPlatform") not in ("linux/arm64", GUEST)
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", str(spec.get("imageID")))
            or not isinstance(spec.get("suite"), str) or spec["suite"] not in SUITES):
        raise ValueError("invalid Linux runtime (host, Docker platform, image ID or suite)")
    for k, lo, hi in (("cpus", 1, 128), ("memoryMiB", 256, 1048576)):
        if type(spec.get(k)) is not int or not lo <= spec[k] <= hi:
            raise ValueError("invalid Linux runtime " + k)
    marker = spec["probe"].get("marker") if isinstance(spec.get("probe"), dict) else None
    if not isinstance(marker, str) or not re.fullmatch("ALE-[A-Z0-9-]+", marker):
        raise ValueError("invalid Linux runtime marker")


def identity(spec):
    validate(spec)
    result = {k: spec[k] for k in ("backend", "platform", "dockerPlatform", "imageID",
                                   "suite", "cpus", "memoryMiB")}
    return {**result,
        "guest": GUEST, "commandSeconds": MAX_SECONDS, "replyBytes": MAX_REPLY,
        "runtimeSHA256": hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest(),
    }


def inspect_image(spec):
    validate(spec)
    host = sys.platform + "-" + os.uname().machine
    if host != spec["platform"]:
        raise ValueError("expected %s CLI host, got %s" % (spec["platform"], host))
    if os.getuid() == 0 or os.getgid() == 0:
        raise ValueError("a non-root operator is required")
    def inspect(*args):
        return json.loads(subprocess.check_output([docker_bin(), *args], text=True, timeout=30))
    info = inspect("info", "--format", "{{json .}}")
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(info["Architecture"], info["Architecture"])
    if info["OSType"] + "/" + arch != spec["dockerPlatform"]:
        raise ValueError("Docker server architecture mismatch, refusing implicit emulation")
    if info["NCPU"] < spec["cpus"] or info["MemTotal"] < spec["memoryMiB"] * 1024**2:
        raise ValueError("Docker capacity insufficient: %s CPUs, %s MiB" %
                         (info["NCPU"], info["MemTotal"] // 1024**2))
    image, = inspect("image", "inspect", spec["imageID"])
    if image["Id"] != spec["imageID"] or image["Os"] + "/" + image["Architecture"] != GUEST:
        raise ValueError("image identity or architecture mismatch")
    if image["Config"].get("Volumes"):
        raise ValueError("unexpected image volumes")
    return {"dockerVersion": info["ServerVersion"], "dockerCPUs": info["NCPU"],
            "dockerMemoryMiB": info["MemTotal"] // 1024**2, "emulation": spec["dockerPlatform"] != GUEST}


def docker_command(spec, work, name, timeout):
    validate(spec)
    cmd = [docker_bin(), "run", "--rm", "--pull=never", "-i", "--name", name, "--platform", GUEST,
           "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
           "--user", "%s:%s" % (os.getuid(), os.getgid()), "--workdir=/work",
           "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=700m," + ("exec" if spec["suite"] == "web" else "noexec"),
           "--shm-size=256m",
           "--cpus", str(spec["cpus"]), "--memory", "%dm" % spec["memoryMiB"],
           "--memory-swap", "%dm" % spec["memoryMiB"], "--pids-limit=512",
           "--env", "HOME=/tmp/ale-home", "--env", "XDG_RUNTIME_DIR=/tmp/ale-rundir",
           "--env", "TMPDIR=/tmp", "--env", "PROJ_NETWORK=OFF",
           "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "LC_ALL=C.UTF-8"]
    for d in DIRECTORIES:
        source = work / d
        if (source != source.resolve(strict=True) or not source.is_dir()
                or any(c in str(source) for c in ',\n\r"')):
            raise ValueError("invalid Linux bind source")
        ro = ",readonly" if d in ("input", "software") else ""
        cmd.extend(["--mount", f"type=bind,src={source},dst=/work/{d}{ro}"])
    return cmd + ["--entrypoint", "/usr/bin/timeout", spec["imageID"],
                  "--kill-after=5", str(timeout), "/bin/sh", "-ec",
                  'mkdir -m 700 "$HOME" "$XDG_RUNTIME_DIR"; exec /bin/sh -s']


def execute(spec, work, script, timeout=MAX_SECONDS, *, wall_deadline=None):
    """Drain even excessive stdout without buffering it all in examiner memory."""
    name = "ale-n7-" + uuid.uuid4().hex
    cmd = docker_command(spec, work, name, timeout)
    deadline = time.monotonic() + timeout + 30
    if wall_deadline is not None:
        deadline = min(deadline, wall_deadline)
    response = bytearray()
    with tempfile.TemporaryFile() as stdin, selectors.DefaultSelector() as sel:
        stdin.write(script)
        stdin.seek(0)
        child = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            sel.register(child.stdout, selectors.EVENT_READ)
            while True:
                if time.monotonic() >= deadline or not sel.select(max(0, deadline-time.monotonic())):
                    raise RuntimeError("Docker unresponsive during Linux tool call")
                data = os.read(child.stdout.fileno(), 65536)
                if not data:
                    break
                response.extend(data[:MAX_REPLY + 1 - len(response)])
            code = child.wait(timeout=max(0, deadline-time.monotonic()))
        finally:
            child.stdout.close()
            if child.poll() is None:
                child.kill()
                child.wait()
                subprocess.run([docker_bin(), "rm", "-f", name], capture_output=True, timeout=20)
    if code < 0 or code in (125, 137) or (code in (126, 127) and b"docker:" in response):
        raise RuntimeError("Linux examiner infrastructure fault (status %s)" % code)
    if len(response) > MAX_REPLY:
        response = response[:MAX_REPLY] + b"\n[output truncated]\n"
    return code, bytes(response)


def prepare(work):
    (work / "_linux").mkdir(mode=0o700)
    for name, content in (("linux", pkgutil.get_data(__package__, "codex_linux_client.sh").decode()),
                          ("check-runtime", "#!/bin/sh\nexec software/linux --probe\n")):
        launcher = work / "software" / name
        with launcher.open("x") as stream:
            stream.write(content)
        launcher.chmod(0o755)


def _request(qfd, name):
    # CLI controls the directory. Only open single-link regular files, relative to the pinned fd.
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=qfd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid Linux request type")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(MAX_REQUEST + 1)
        if len(data) > MAX_REQUEST:
            raise ValueError("Linux request too large")
        return data
    finally:
        os.close(fd)


def _reply(qfd, name, payload):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=qfd)
    with os.fdopen(fd, "wb") as f:
        f.write(payload)


def _early_script_timeout(call):
    """An inner timeout can exit 124 long before Docker's timeout fires.

    The monotonic interval includes container startup and teardown. Only
    accept unambiguous cases, leaving a second of margin for clock skew.
    """
    seconds = call.get("limitSeconds")
    elapsed = call.get("elapsedMs")
    return (call.get("kind") == "run" and call.get("exit") == 124
            and type(seconds) is int and 1 < seconds <= MAX_SECONDS
            and type(elapsed) is int and 0 <= elapsed < (seconds - 1) * 1000)


def serve(child, spec, work, journal, deadline):
    """Broker only the fixed container operation until CLI exit or budget expiry."""
    seen = set()
    calls = []
    marker = spec["probe"]["marker"]
    qfd = os.open(work / "_linux", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with journal.open("x") as audit:
            while child.poll() is None:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Linux tool wall budget expired")
                ready = [s for s in os.listdir(qfd) if re.fullmatch(r"[a-zA-Z0-9]{10}\.req", s)]
                if not ready:
                    time.sleep(0.08)
                    continue
                for name in sorted(ready):
                    if name in seen:
                        raise ValueError("duplicate Linux request")
                    seen.add(name)
                    raw = _request(qfd, name)
                    os.unlink(name, dir_fd=qfd)
                    mode, sep, body = raw.partition(b"\n")
                    if not sep or mode not in (b"probe", b"run"):
                        raise ValueError("invalid Linux request")
                    probe = mode == b"probe"
                    if not probe and not calls:
                        raise ValueError("Linux runtime probe required first")
                    script = (_PROBE + SUITES[spec["suite"]] + "\n").encode() if probe else body
                    start = time.monotonic()
                    seconds = min(MAX_SECONDS, int(deadline - start))
                    if seconds < 1:
                        raise RuntimeError("Linux tool wall budget expired")
                    code, reply = execute(spec, work, script, seconds, wall_deadline=deadline)
                    record = dict(kind=mode.decode(), exit=code, elapsedMs=round(1000*(time.monotonic()-start)),
                                  scriptSHA256=hashlib.sha256(script).hexdigest(),
                                  replySHA256=hashlib.sha256(reply).hexdigest())
                    if code == 124:
                        record["limitSeconds"] = seconds
                    audit.write(json.dumps(record) + "\n")
                    audit.flush()
                    calls.append(record)
                    if code == 124 and not _early_script_timeout(record):
                        raise RuntimeError("Linux command timeout, stopping measurement")
                    if probe:
                        if code:
                            raise RuntimeError("Linux tool probe failed: " + reply.decode(errors="replace")[-500:])
                        reply = (marker + "\n").encode()
                    prefix = name[:-4]
                    _reply(qfd, prefix+".out", reply)
                    _reply(qfd, prefix+".code", str(code).encode() + b"\n")
                    _reply(qfd, prefix+".ready", b"")
    finally:
        os.close(qfd)
    if time.monotonic() >= deadline:
        raise RuntimeError("Linux tool wall budget expired")
    return calls


def valid_receipt(value):
    if not isinstance(value, dict):
        return False
    usage = value.get("usage")
    return (isinstance(usage, dict)
            and all(type(usage.get(k)) is int and usage[k] > 0 for k in ("input_tokens", "output_tokens"))
            and all(type(n) is int and n >= 0 for n in usage.values())
            and usage.get("cached_input_tokens", 0) <= usage["input_tokens"]
            and usage.get("reasoning_output_tokens", 0) <= usage["output_tokens"]
            and type(value.get("commands")) is int and value["commands"] > 0
            and all(re.fullmatch("[0-9a-f]{64}", str(value.get(k, "")))
                    for k in ("eventsSHA256", "callsSHA256")))


def receipt(slot, spec):
    """Executed tools and token usage become part of each signed, replayable row."""
    events = (slot / "events.jsonl").read_bytes()
    completed = [e for line in events.splitlines() if line.strip()
                 for e in [json.loads(line)] if e.get("type") == "turn.completed"]
    if len(completed) != 1:
        raise ValueError("expected exactly one Linux CLI usage receipt")
    usage = completed[0].get("usage")
    journal = (slot / "linux.jsonl").read_bytes()
    calls = [json.loads(line) for line in journal.splitlines()]
    if not calls or not all(isinstance(c, dict) for c in calls):
        raise ValueError("missing or invalid Linux tool call records")
    first = calls[0]
    probe = (_PROBE + SUITES[spec["suite"]] + "\n").encode()
    if (first.get("kind") != "probe" or first.get("exit") != 0
            or first.get("scriptSHA256") != hashlib.sha256(probe).hexdigest()):
        raise ValueError("missing successful Linux runtime probe")
    for call in calls:
        if (call.get("kind") not in ("probe", "run") or type(call.get("exit")) is not int
                or call["exit"] in (125, 137) or (call["kind"] == "probe" and call["exit"] != 0)
                or (call["exit"] == 124 and not _early_script_timeout(call))
                or type(call.get("elapsedMs")) is not int or call["elapsedMs"] < 0
                or not all(re.fullmatch("[0-9a-f]{64}", str(call.get(k, "")))
                           for k in ("scriptSHA256", "replySHA256"))):
            raise ValueError("invalid Linux evidence")
    result = {"commands": sum(c["kind"] == "run" for c in calls), "usage": usage,
              "eventsSHA256": hashlib.sha256(events).hexdigest(),
              "callsSHA256": hashlib.sha256(journal).hexdigest()}
    if not valid_receipt(result):
        raise ValueError("missing or inconsistent Linux command/usage evidence")
    return result


def smoke(spec, *, sandbox=None):
    """Synthetic preflight. Never invoke a model, load a task or read a signing key."""
    system = inspect_image(spec)
    with tempfile.TemporaryDirectory(prefix="ale_linux_") as tmp:
        work = Path(tmp).resolve() / "exam"
        for d in DIRECTORIES:
            (work / d).mkdir(parents=True)
        prepare(work)
        token = secrets.token_hex(16)
        (work / "input/nonce").write_text(token)
        (work.parent / "examiner-only").write_text("not candidate material")
        # This client runs the same scripts as the CLI. Also exercise Unicode paths and heredocs.
        script = """set -eu
if test "$1" = sandbox; then
    if cat ../examiner-only >/dev/null 2>&1; then exit 21; fi
    if touch input/invalid 2>/dev/null || touch software/invalid 2>/dev/null; then exit 22; fi
fi
software/check-runtime
software/linux <<'LINUX'
set -eu
test ! -e /work/../examiner-only
test "$(cat input/nonce)" != ""
python3 -I -S - <<'PYTHON'
from pathlib import Path
p = Path('_scratch') / ('long 目录 ' * 12)
p.write_bytes(Path('input/nonce').read_bytes())
Path('output/result').write_bytes(p.read_bytes())
PYTHON
LINUX
"""
        cmd = ["/bin/sh", "-c", script, "test", "sandbox" if sandbox else "plain"]
        if sandbox:
            cmd = sandbox(work, cmd)
        log = work.parent / "calls.jsonl"
        with subprocess.Popen(cmd, cwd=work, start_new_session=True, stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"},
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            try:
                calls = serve(child, spec, work, log, time.monotonic()+MAX_SECONDS)
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
            output = child.communicate(timeout=10)[0]
        if (child.returncode or len(calls) != 2 or any(c["exit"] for c in calls)
                or (work / "output/result").read_text() != token):
            raise RuntimeError("Linux queue round-trip failed: " + output.decode(errors="replace")[-500:])
    return {**system, **identity(spec), "calls": calls, "hostSandbox": bool(sandbox),
            "modelCalls": 0, "qualified": False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--image", required=True, help="exact local image ID, sha256:…")
    p.add_argument("--suite", choices=SUITES, required=True)
    p.add_argument("--docker-platform", choices=[GUEST, "linux/arm64"], required=True)
    p.add_argument("--cpus", type=int, default=2)
    p.add_argument("--memory-mib", type=int, default=2048)
    p.add_argument("--codex-sandbox", action="store_true", help="also use the pinned CLI sandbox (no model)")
    p.add_argument("--spec", type=Path, help="save candidate spec separately, never register it")
    args = p.parse_args()
    spec = dict(backend=BACKEND, platform=sys.platform+"-"+os.uname().machine, imageID=args.image,
                suite=args.suite, dockerPlatform=args.docker_platform, cpus=args.cpus,
                memoryMiB=args.memory_mib, probe={"marker": "ALE-LINUX-PREFLIGHT"})
    spec.update(codex=True, prompt={"python":"Python 3", "godot":"Godot / Xvfb",
                    "gis":"QGIS / PDAL", "web":"Node / npm / Chromium / Python 3"}[args.suite])
    spec["probe"]["marker"] = "ALE-LINUX-" + args.suite.upper() + "-" + args.image[7:23].upper()
    sandbox = None
    if args.codex_sandbox:
        import n7_codex
        n7_codex.check_host(spec)
        spec["cliSHA256"] = n7_codex.codex_hash()
        sandbox = n7_codex.linux_sandbox
    evidence = smoke(spec, sandbox=sandbox)
    if args.spec:
        with args.spec.open("x") as f:
            json.dump(spec, f, indent=2)
            f.write("\n")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    main()
