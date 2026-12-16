"""Blind Codex CLI text trials. Run locally, retain outputs and replay the task scorer offline."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import platform
from pathlib import Path
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile

from pipeline import codex_profile as profile, frontier, harness
from pipeline.tasks import load_task


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    tmp.replace(path)


def tree_hash(path, task=False):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("missing or linked directory: %s" % path)
    files = []
    for file in sorted(path.rglob("*")):
        rel = file.relative_to(path)
        if task and any(p in (".git", "__pycache__") for p in rel.parts):
            continue
        if file.is_symlink() or not (file.is_file() or file.is_dir()):
            raise ValueError("unexpected file type: %s" % rel)
        if file.is_dir() or (task and str(rel) == "task_card.json"):
            continue
        h = hashlib.sha256()
        with file.open("rb") as src:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                h.update(block)
        files.append([str(rel), h.hexdigest()])
    if task:
        card = load_task(path).card
        files.append(["task_card.json", profile.digest({k: v for k, v in card.items()
                      if k not in ("measuredDifficulty", "tier", "用途", "元数据")})])
    return profile.digest(files)


def runtime(work):
    # Limit the extra read grant to the pinned standalone interpreter tree.
    base = Path.home() / ".local/share/uv/python/cpython-3.12.14-macos-aarch64-none"
    python = base / "bin/python3.12"
    if subprocess.check_output([str(python), "-IS", "--version"], text=True).strip() != "Python 3.12.14":
        raise ValueError("missing candidate CPython 3.12.14")
    venv = Path.home() / "ale-runtime/py312"
    executable = venv / "bin/python"
    if executable.resolve() != python.resolve():
        raise ValueError("candidate venv does not use the pinned interpreter")
    packages = venv / "lib/python3.12/site-packages"
    with (work / "software/sitecustomize.py").open("x") as stream:
        stream.write("import site\nsite.addsitedir(" + repr(str(packages)) + ")\n")
    launcher = work / "software/python3"
    with launcher.open("x") as stream:
        stream.write("#!/bin/sh\nexport HOME=\"$PWD/_scratch\" TMPDIR=\"$PWD/_scratch\" PROJ_NETWORK=OFF PYTHONPATH=\"$PWD/software\" PYTHONDONTWRITEBYTECODE=1\n"
                     + "exec " + shlex.quote(str(python.resolve())) + ' -s "$@"\n')
    launcher.chmod(0o755)
    probe = work / "software/check-runtime"
    with probe.open("x") as stream:
        stream.write("#!/bin/sh\nexec software/python3 -c " + shlex.quote(PROBE) + "\n")
    probe.chmod(0o755)
    return [base.resolve(), packages.resolve()]


PROBE = """import sys
from importlib.metadata import version
expected = {"numpy":"2.5.4","scipy":"1.18.1","pandas":"3.0.6","pin":"4.1.0","rdkit":"2026.9.1",
            "geopandas":"1.2.0","shapely":"2.2.0","pyproj":"3.8.0","pyogrio":"0.13.0","openpyxl":"3.1.5"}
assert sys.version_info[:3] == (3,12,14)
assert all(version(k) == v for k,v in expected.items())
from rdkit import Chem
import geopandas, pyogrio, pyproj, openpyxl, pinocchio, scipy.optimize, pandas
assert Chem.MolFromSmiles('CC').GetNumAtoms() == 2
assert pyproj.CRS.from_epsg(4326).is_geographic and pinocchio.SE3.Identity().isIdentity()
print("ALE-SCI-V3-READY")
"""


def codex_bin():
    path = os.environ.get("N7_CODEX_BIN")
    if path:
        binary = Path(path).expanduser()
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("N7_CODEX_BIN must be an absolute executable path")
        return str(binary.resolve())
    return shutil.which("codex") or "codex"


def candidate(work, slot, prompt, paths, route):
    scratch = json.dumps(str(work / "_scratch"), ensure_ascii=False)
    fs = ('{":root"="deny",":minimal"="read",":slash_tmp"="deny",'
          '":workspace_roots"={"."="read","output"="write","_scratch"="write"},'
          + ",".join(json.dumps(str(path)) + '="read"' for path in paths) + '}')
    cmd = [codex_bin(), "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
           "--skip-git-repo-check", "--json", "-C", str(work), "--model", route.model,
           "-c", 'model_reasoning_effort=' + json.dumps(route.effort), "-c", 'approval_policy="never"',
           "-c", 'web_search="disabled"', "-c", "allow_login_shell=false",
           "-c", 'default_permissions="exam"', "-c", "permissions.exam.filesystem=" + fs,
           "-c", "permissions.exam.network.enabled=false", "-c", 'shell_environment_policy.inherit="none"',
           "-c", 'shell_environment_policy.set={PATH=' + json.dumps(str(work / "software") + ":/usr/bin:/bin")
           + ',TMPDIR=' + scratch + ',TMPPREFIX=' + json.dumps(str(work / "_scratch/zsh")) + '}']
    for feature in ("apps", "plugins", "hooks", "computer_use", "browser_use", "in_app_browser",
                    "multi_agent", "image_generation", "memories", "shell_snapshot"):
        cmd.extend(["--disable", feature])
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "CODEX_HOME") if k in os.environ}
    with (slot / "events.jsonl").open("w") as events, (slot / "cli.log").open("w") as log:
        proc = subprocess.Popen(cmd + ["-"], stdin=subprocess.PIPE, stdout=events, stderr=log,
                                cwd=work, env=env, text=True, start_new_session=True)
        try:
            proc.communicate(prompt, timeout=profile.BUDGET["wallSeconds"])
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if proc.returncode:
            raise ValueError("Codex exit %d (see cli.log)" % proc.returncode)
    return completed_thread(slot)


def completed_thread(slot):
    events = [json.loads(line) for line in (slot / "events.jsonl").read_text().splitlines() if line.strip()]
    other_tools = {"mcp_tool_call", "collab_tool_call", "web_search", "image_generation"}
    if any(e.get("item", {}).get("type") in other_tools for e in events):
        raise ValueError("tool outside the candidate profile")
    if not any(item.get("type") == "command_execution" and item.get("exit_code") == 0
               and "ALE-SCI-V3-READY" in item.get("aggregated_output", "")
               for e in events for item in [e.get("item", {})]):
        raise ValueError("missing successful in-sandbox Python probe")
    starts = [e["thread_id"] for e in events if e.get("type") == "thread.started"]
    if (len(starts) != 1 or sum(e.get("type") == "turn.completed" for e in events) != 1
            or any(e.get("type") in ("turn.failed", "error") for e in events)):
        raise ValueError("missing clean completed CLI turn")
    return starts[0]


class JudgeUnavailable(ValueError):
    """The archive is readable, but the scorer did not produce a valid result."""


def judge(task, slot):
    output_hash = tree_hash(slot / "output")
    thread = completed_thread(slot)
    # Some scorers execute the submitted program. Keep the original answer immutable on replay.
    with tempfile.TemporaryDirectory(prefix="ale_codex_judge_") as tmp:
        shutil.copytree(slot / "output", Path(tmp) / "output")
        try:
            judged = harness.evaluate(task, tmp)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise JudgeUnavailable(str(exc)) from exc
    raw = judged.raw
    if (judged.fault or type(raw.get("passed")) is not bool or
            type(raw.get("score")) not in (int, float) or not 0 <= raw["score"] <= 1):
        raise JudgeUnavailable(judged.fault or "invalid scorer response")
    return {"thread": thread, "outputSHA256": output_hash,
            "score": raw["score"], "passed": raw["passed"]}


def run_slot(task, slot, prompt, route):
    slot.mkdir()
    with tempfile.TemporaryDirectory(prefix="ale_codex_") as tmp:
        work = Path(tmp).resolve()
        harness.setup_env(task, str(work))
        if (not (work / "input").is_dir() or set(p.name for p in work.iterdir()) - {"input", "software", "output"}
                or any((work / "output").iterdir())):
            raise ValueError("unexpected exam layout")
        tree_hash(work)
        (work / "_scratch").mkdir()
        (work / "software").mkdir(exist_ok=True)
        candidate(work, slot, prompt, runtime(work), route)
        tree_hash(work / "output")
        archived = slot / "output.partial"
        shutil.copytree(work / "output", archived)
        archived.rename(slot / "output")
    row = judge(task, slot)
    save(slot / "result.json", row)
    return row


def exam_prompt(task):
    return ("独立完成任务，读取 input/，把成果写入 output/，临时文件写入 _scratch/。开始前执行 software/check-runtime 验证环境；如果失败，报告错误并结束本轮。使用 software/python3（Python 3.12，含 NumPy、SciPy、pandas、RDKit、Pinocchio、GeoPandas、pyproj、openpyxl）。\n"
                  + task.card["prompt"] + "\n交付要求\n" + json.dumps(task.card.get("交付要求", {}), ensure_ascii=False))


def campaign_identity(name):
    route = frontier.ROUTES[name]
    if not route.cli:
        raise ValueError("not a Codex profile")
    fields = dict(model=route.model, toolset=profile.TOOLSET, cliVersion=route.cli,
                  budget={**profile.BUDGET, "reasoningEffort": route.effort})
    if name == frontier.LEGACY_CODEX:
        return dict(fields, profile=profile.PROFILE)
    # CLI turn events do not attest to the backend. Never issue a v3 signature.
    return dict(fields, profile=name, pilot=True, responseModel=None)


def replay(task, folder, name=frontier.LEGACY_CODEX, *, defer_judge=()):
    header = json.loads((folder / "campaign.json").read_text())
    version = str(task.card["evaluation"]["scorerVersion"])
    if (any(header.get(k) != v for k, v in campaign_identity(name).items())
            or header.get("taskId") != task.task_id or header.get("scorerVersion") != version
            or not isinstance(header.get("measuredAt"), str) or not header["measuredAt"]
            or (name == frontier.LEGACY_CODEX and not profile.matches(header, task.task_id, version))
            or tree_hash(Path(task.dir), task=True) != header["taskSHA256"]):
        raise ValueError("task contents, scorer or candidate profile changed")
    if (folder / "prompt.txt").read_text() != exam_prompt(task):
        raise ValueError("exam prompt changed")
    rows, faults, pending = [], [], []
    for slot in sorted(folder.glob("round-*")):
        if slot.is_symlink() or not slot.is_dir():
            raise ValueError("invalid round directory")
        result = slot / "result.json"
        if not result.exists() and not (slot / "output").is_dir():
            faults.append(slot.name)
            continue
        try:
            if slot.name in defer_judge:
                raise JudgeUnavailable("judge retry deferred to the next invocation")
            row = judge(task, slot)
        except JudgeUnavailable:
            faults.append(slot.name)
            pending.append(slot.name)
            continue
        if result.exists():
            if row != json.loads(result.read_text()):
                raise ValueError("replayed result differs: %s" % slot.name)
        else:
            # A judge outage can leave a completed answer. Regrade it before buying a replacement.
            save(result, row)
        rows.append(row)
    n = len(rows)
    if type(header["requested"]) is not int or not 0 < header["requested"] or n > header["requested"]:
        raise ValueError("invalid trial count")
    entry = {k: v for k, v in header.items() if k != "requested"}
    entry.update(rounds=rows, nRuns=n, fullPassRate=round(sum(r["passed"] for r in rows)/n, 4) if n else None,
                 meanScore=round(sum(r["score"] for r in rows)/n, 4) if n else None)
    if n and not profile.valid_rounds(entry):
        raise ValueError("invalid or duplicate trial")
    policy = header.get("screenPolicy", "fixed")
    if policy not in ("fixed", "reject4") or (policy == "reject4" and header["requested"] != 10):
        raise ValueError("invalid campaign policy")
    report = {"task_id": task.task_id, "_partial": n != header["requested"], "_runsRequested": header["requested"],
              "_faults": faults, "entry": entry}
    if pending:
        report["_pendingJudge"] = pending
    decision = frontier.screen(rows, policy) if not pending else None
    if decision:
        report["_screen"] = decision
    return report


def check_host(version=profile.CLI_VERSION):
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise ValueError("this profile requires an Apple Silicon macOS host")
    actual = subprocess.check_output([codex_bin(), "--version"], text=True, timeout=15).strip()
    if actual != version:
        raise ValueError("requires %s; found %s" % (version, actual))


def check_setup(public_key):
    keys = profile.QUALIFIED[profile.PROFILE]["publicKeys"]
    supplied = public_key.read_text().split()
    if len(supplied) < 2 or not any(supplied[:2] == key.split()[:2] for key in keys.values()):
        raise ValueError("public key is not registered for " + profile.PROFILE)
    check_host()
    with tempfile.TemporaryDirectory(prefix="ale_codex_setup_") as tmp:
        work = Path(tmp)
        (work / "software").mkdir()
        (work / "_scratch").mkdir()
        runtime(work)
        subprocess.run(["software/check-runtime"], cwd=work, check=True)
    print("Registered key, CLI and local science runtime verified.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("task", type=Path, nargs="?")
    p.add_argument("campaign", type=Path, nargs="?")
    p.add_argument("--runs", type=int, default=10)
    p.add_argument("--profile", choices=[k for k,r in frontier.ROUTES.items() if r.cli], default=frontier.LEGACY_CODEX)
    p.add_argument("--policy", choices=["fixed", "reject4"], default="fixed")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--check-setup", type=Path, metavar="PUBLIC_KEY",
                        help="check registered public key and local runtime without a model call")
    action.add_argument("--replay", action="store_true")
    action.add_argument("--resume", action="store_true")
    p.add_argument("--sign-key", type=Path, help="sign the offline-replayed report using a registered operator SSH key")
    args = p.parse_args()
    if args.profile != frontier.LEGACY_CODEX and (args.sign_key or args.check_setup):
        p.error("pilot profiles cannot use v3 signing/registration")
    if args.check_setup:
        if args.task or args.campaign or args.sign_key:
            p.error("--check-setup takes only a public key")
        check_setup(args.check_setup)
        return 0
    if not args.task or not args.campaign:
        p.error("task and campaign are required")
    if args.sign_key and not args.replay:
        p.error("--sign-key requires --replay")
    task, folder = load_task(args.task), args.campaign.resolve()
    if folder.is_relative_to(Path(task.dir)) or Path(task.dir).is_relative_to(folder):
        p.error("campaign must be separate from task")
    if not (args.resume or args.replay):
        folder.mkdir(parents=True, exist_ok=False)
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return campaign(task, folder, args)


def campaign(task, folder, args):
    route = frontier.ROUTES[args.profile]
    if args.policy != 'fixed' and args.runs != 10:
        raise ValueError("reject4 requires a ten-trial campaign")
    if not args.replay:
        if args.runs < 1 or task.card["evaluation"].get("visionRequired"):
            raise ValueError("requires macOS, a text task, and a positive number of trials")
        check_host(route.cli)
    if not (args.replay or args.resume):
        header = dict(**campaign_identity(args.profile), taskId=task.task_id,
                      measuredAt=datetime.now(timezone.utc).isoformat(), requested=args.runs,
                      scorerVersion=str(task.card["evaluation"]["scorerVersion"]), taskSHA256=tree_hash(Path(task.dir), task=True))
        if args.policy != "fixed":
            header["screenPolicy"] = args.policy
        save(folder / "campaign.json", header)
        prompt = exam_prompt(task)
        (folder / "prompt.txt").write_text(prompt)
    report = replay(task, folder, args.profile)
    if not args.replay:
        prompt = (folder / "prompt.txt").read_text()
        if (report["entry"].get("screenPolicy", "fixed") != args.policy
                or (report["_runsRequested"] != args.runs
                    and (args.profile != frontier.LEGACY_CODEX or args.policy != "fixed" or os.getenv("N7_PROFILE")))):
            raise ValueError("resume must keep original Codex policy and trial budget")
        if not report.get("_pendingJudge") and report["_partial"] and not report.get("_screen"):
            save(folder / "report.json", report)
            rows = report["entry"]["rounds"][:]
            offset = max((int(p.name.split("-")[1]) for p in folder.glob("round-*")), default=0)
            defer_judge = ()
            for i in range(report["_runsRequested"] - len(rows)):
                if frontier.screen(rows, args.policy):
                    break
                slot = folder / ("round-%03d" % (offset + i + 1))
                try:
                    rows.append(run_slot(task, slot, prompt, route))
                except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    save(slot / "fault.json", {"reason": str(exc)})
                    if isinstance(exc, JudgeUnavailable):
                        defer_judge = (slot.name,)
                    break
            report = replay(task, folder, args.profile, defer_judge=defer_judge)
    decision = report.get("_screen")
    if args.sign_key:
        if report["_partial"]:
            save(folder / "report.json", report)
            raise ValueError("cannot sign an incomplete campaign")
        result = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(args.sign_key), "-n", "ale-n7"],
                                input=profile.signable(report["entry"]), capture_output=True, check=True)
        report["entry"]["signature"] = result.stdout.decode()
        if not profile.verified_ruler(report["entry"]):
            raise ValueError("signing key is not registered for " + profile.PROFILE)
        save(folder / "signature.json", report["entry"]["signature"])
    elif (folder / "signature.json").is_file():
        report["entry"]["signature"] = json.loads((folder / "signature.json").read_text())
    save(folder / "report.json", report)
    print(folder / "report.json", report["entry"]["nRuns"], "/", report["_runsRequested"])
    return int(report["_partial"] and not decision)


if __name__ == "__main__":
    sys.exit(main())
