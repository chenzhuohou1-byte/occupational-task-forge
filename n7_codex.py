"""Blind Codex CLI trials (text or vision). Run locally, retain outputs and replay the task scorer offline."""
import argparse
from datetime import datetime, timezone
import base64
import binascii
import fcntl
import hashlib
import io
import json
import os
import platform
from pathlib import Path
import re
import secrets
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from pipeline import codex_profile as profile, frontier, codex_linux, codex_runtime, harness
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


def runtime(work, spec):
    """按 runtime 注册项准备考生解释器、venv 和探针，返回沙箱只读放行目录。"""
    if codex_linux.enabled(spec):
        codex_linux.prepare(work)
        return []
    python = Path(spec["python"]).expanduser()
    version = spec["version"]
    if subprocess.check_output([str(python), "-IS", "--version"], text=True).strip() != "Python " + version:
        raise ValueError("missing candidate CPython %s for runtime" % version)
    venv = Path(spec["venv"]).expanduser()
    executable = venv / "bin/python"
    if executable.resolve() != python.resolve():
        raise ValueError("candidate venv does not use the pinned interpreter")
    packages = venv / ("lib/python%s/site-packages" % ".".join(version.split(".")[:2]))
    if not packages.is_dir():
        raise ValueError("candidate venv has no site-packages for Python %s" % version)
    with (work / "software/sitecustomize.py").open("x") as stream:
        stream.write("import site\nsite.addsitedir(" + repr(str(packages)) + ")\n")
    launcher = work / "software/python3"
    with launcher.open("x") as stream:
        stream.write("#!/bin/sh\nexport HOME=\"$PWD/_scratch\" TMPDIR=\"$PWD/_scratch\" PROJ_NETWORK=OFF PYTHONPATH=\"$PWD/software\" PYTHONDONTWRITEBYTECODE=1\n"
                     + "exec " + shlex.quote(str(python.resolve())) + ' -s "$@"\n')
    launcher.chmod(0o755)
    probe = work / "software/check-runtime"
    with probe.open("x") as stream:
        stream.write("#!/bin/sh\nexec software/python3 -c "
                     + shlex.quote(codex_runtime.probe_script(spec)) + "\n")
    probe.chmod(0o755)
    return [python.resolve().parent.parent, packages.resolve()]


def codex_bin():
    path = os.environ.get("N7_CODEX_BIN")
    if path:
        binary = Path(path).expanduser()
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("N7_CODEX_BIN must be an absolute executable path")
        return str(binary.resolve())
    binary = shutil.which("codex")
    if not binary:
        raise ValueError("Codex CLI not found; set N7_CODEX_BIN to the absolute path of the pinned executable")
    return binary


def codex_hash():
    with open(codex_bin(), "rb") as stream:
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024*1024), b""):
            h.update(block)
    return h.hexdigest()


def exam_filesystem(paths, linux=False):
    fs = ('{":root"="deny",":minimal"="read",":slash_tmp"="deny",'
          '":workspace_roots"={"."="read","output"="write","_scratch"="write"')
    if linux:
        if paths:
            raise ValueError("no host grants in Linux examinations")
        fs += ',"_linux"="write"}'
        if sys.platform == "linux":
            # Bubblewrap re-executes the pinned CLI inside the sandbox. Grant only
            # that file, never its parent, the user's home, or the credential store.
            fs += "," + json.dumps(str(Path(codex_bin()).resolve(strict=True))) + '="read"'
        return fs + "}"
    return fs + '},' + ",".join(json.dumps(str(path)) + '="read"' for path in paths) + '}'


def linux_sandbox(work, command):
    return [codex_bin(), "sandbox", "-C", str(work), "-P", "exam",
            "-c", "permissions.exam.filesystem=" + exam_filesystem([], linux=True),
            "-c", "permissions.exam.network.enabled=false", "--", *command]


def cli_env():
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "CODEX_HOME") if k in os.environ}
    # Opt in on Linux only. This is the examiner's transport, not a shell grant.
    # Child tools still inherit no environment and cannot access the network.
    if sys.platform == "linux" and os.environ.get("N7_CODEX_HTTPS_PROXY"):
        env["HTTPS_PROXY"] = os.environ["N7_CODEX_HTTPS_PROXY"]
    return env


def candidate(work, slot, prompt, paths, route, vision=False, budget=None):
    budget = budget or profile.budget(vision)
    scratch = json.dumps(str(work / "_scratch"), ensure_ascii=False)
    spec = codex_runtime.require(budget["runtime"])
    linux = codex_linux.enabled(spec)
    fs = exam_filesystem(paths, linux)
    cmd = [codex_bin(), "exec", "--ignore-user-config", "--ignore-rules",
           "--skip-git-repo-check", "--json", "-C", str(work), "--model", route.model,
           "-c", 'model_reasoning_effort=' + json.dumps(route.effort), "-c", 'approval_policy="never"',
           "-c", 'web_search="disabled"', "-c", "allow_login_shell=false",
           "-c", 'default_permissions="exam"', "-c", "permissions.exam.filesystem=" + fs,
           "-c", "permissions.exam.network.enabled=false", "-c", 'shell_environment_policy.inherit="none"',
           "-c", 'shell_environment_policy.set={PATH=' + json.dumps(str(work / "software") + ":/usr/bin:/bin")
           + ',TMPDIR=' + scratch + ',TMPPREFIX=' + json.dumps(str(work / "_scratch/zsh")) + '}']
    if not vision:
        # --ephemeral 不落 rollout；要看图的轮次必须留「模型确实看过图」的证据，所以照常落盘，
        # 跑完由 collect_vision() 从 rollout 里取 view_image 调用，原图不复制进题包。
        cmd.append("--ephemeral")
    for feature in ("apps", "plugins", "hooks", "computer_use", "browser_use", "in_app_browser",
                    "multi_agent", "image_generation", "memories", "shell_snapshot"):
        cmd.extend(["--disable", feature])
    env = cli_env()
    before = {p.name for p in _rollouts()} if vision else set()
    with (slot / "events.jsonl").open("w") as events, (slot / "cli.log").open("w") as log:
        proc = subprocess.Popen(cmd + ["-"], stdin=subprocess.PIPE, stdout=events, stderr=log,
                                cwd=work, env=env, text=True, start_new_session=True)
        try:
            if linux:
                deadline = time.monotonic() + budget["wallSeconds"]
                proc.stdin.write(prompt)
                proc.stdin.close()
                codex_linux.serve(proc, spec, work, slot / "linux.jsonl", deadline)
            else:
                proc.communicate(prompt, timeout=budget["wallSeconds"])
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if proc.returncode:
            raise ValueError("Codex exit %d (see cli.log)" % proc.returncode)
    thread = completed_thread(slot, budget["runtime"])
    if vision:
        collect_vision(slot, thread, before)
    return thread


def _rollouts():
    root = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "sessions"
    return sorted(root.rglob("rollout-*.jsonl")) if root.is_dir() else []


def route_of(body):
    """这张图是怎么进上下文的：view_image / code_mode / unknown。

    Codex 的 `code` 工具（code_mode）能在 JS 里读 PNG、base64 后调宿主 `image(dataURL)`，
    效果与 view_image 一样。模型还会先把这段逻辑 `store("view", …)` 存成命名函数，
    之后只写 `load("view")` / `eval(...)` 调用 —— 所以这几类写法都归 code_mode。
    只锁 view_image 的话，这条路会让「没看图」的证据变成假话，
    因此每张送达的图都要归到一条已登记的来源上（`profile.VISION_ROUTES`）；
    归不上的记 unknown，按故障处理。"""
    if body is None:
        return "unknown"
    if "view_image" in body:
        return "view_image"
    if any(token in body for token in ("image(", "base64", "store(", "load(", "eval(")):
        return "code_mode"
    return "unknown"


def vision_calls(paths):
    """从 rollout 里还原本轮看图：每次 exec 请求了哪些路径、真正进了上下文几张图、各走哪条路。

    三个陷阱，都不许糊弄过去：
    ① 一次 exec 可以并行看多张图（`Promise.allSettled([tools.view_image…])`），
       `custom_tool_call` 的条数 ≠ 看图次数；实际张数以送达的 `input_image` 块为准。
    ② 并行读图时 `ImageView` 事件按完成顺序落盘，与请求顺序可能相反（本机实测就是反的），
       所以**不把路径和图片按序号配对**，只分别记录：请求了哪几个文件、送达了几张图、各自尺寸与哈希。
    ③ 像素不止 view_image 一条路：code 模式的 `image(dataURL)` 同样会把图送进上下文，
       所以每张图按它所属的 `call_id` 归一次路由（见 `route_of`），不按工具名想当然。"""
    bodies, delivered, viewed = {}, [], []
    for path in paths:
        for line in path.read_text().splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            payload = record.get("payload") or {}
            kind = record.get("type")
            if kind == "response_item" and payload.get("type") == "custom_tool_call":
                bodies[payload.get("call_id")] = str(payload.get("input") or "")
            elif kind == "response_item" and payload.get("type") == "custom_tool_call_output":
                call = payload.get("call_id")
                output = payload.get("output")
                # 同一轮可能先落一条纯文本 output（如 "ok"），再落块列表；纯文本不是图，跳过即可。
                # 只把「看起来是图但解不出来」当成测量故障，不能把正常文本误报成故障。
                if output is None or isinstance(output, str):
                    continue
                if not isinstance(output, list):
                    raise ValueError("vision run: malformed tool output for call %s" % call)
                for out in output:
                    if not isinstance(out, dict) or out.get("type") != "input_image":
                        continue
                    url = out.get("image_url")
                    if not isinstance(url, str) or "," not in url:
                        raise ValueError("vision run: malformed input_image for call %s" % call)
                    from PIL import Image
                    try:
                        raw = base64.b64decode(url.split(",", 1)[1], validate=True)
                        with Image.open(io.BytesIO(raw)) as im:
                            im.verify()
                        with Image.open(io.BytesIO(raw)) as im:
                            im.load()
                            width, height = im.width, im.height
                    except (binascii.Error, ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
                        raise ValueError("vision run: malformed input_image for call %s: %s"
                                         % (call, exc))
                    delivered.append({"route": route_of(bodies.get(call)), "callId": call,
                                      "bytes": len(raw), "width": width, "height": height,
                                      "sha256": hashlib.sha256(raw).hexdigest()})
            elif kind == "event_msg" and (payload.get("item") or {}).get("type") == "ImageView":
                uri = (payload.get("item") or {}).get("path") or ""
                viewed.append(uri[7:] if uri.startswith("file://") else uri)
    return delivered, viewed, bodies


def collect_vision(slot, thread, before):
    """把本轮看过的图落成证据：请求路径、实际送达张数、每张的来源路由/宽高/字节/SHA-256。

    `--json` 事件流不输出 view_image（它包在 code 的 exec 里），rollout 才有。
    不复制原图、不把 base64 搬进题包 —— 只记「请求了哪些文件、真进了几张图、从哪条路进的」。
    出现归不了路由的图（unknown）说明有没登记的通路，记故障而不是打勾。"""
    new = [p for p in _rollouts() if p.name not in before]
    # 只认本轮 thread 的 rollout；不能回落到「本轮新增的所有 rollout」——并发跑分时那会把
    # 别人的图算到这一轮头上，证据就假了。
    mine = [p for p in new if thread in p.name]
    if not mine:
        raise ValueError("vision run: no rollout found for thread %s" % thread)
    images, viewed, bodies = vision_calls(mine)
    if not images:
        raise ValueError("vision run: the round never delivered an image to the model")
    unknown = [i for i in images if i["route"] not in profile.VISION_ROUTES]
    if unknown:
        raise ValueError("vision run: %d image(s) arrived through an unregistered route %s"
                         % (len(unknown), sorted({i["route"] for i in unknown})))
    routes = {}
    for image in images:
        routes[image["route"]] = routes.get(image["route"], 0) + 1
    # ImageView 事件只对应 view_image；code 模式送图不发这个事件，所以只有纯 view_image 轮次才对得上数
    if set(routes) == {"view_image"} and len(viewed) != len(images):
        raise ValueError("vision run: %d ImageView events but %d images delivered"
                         % (len(viewed), len(images)))
    execs = [{"paths": re.findall(r"view_image\(\{path:[`'\"]([^`'\"]+)", body)}
             for body in bodies.values() if "view_image" in body]
    save(slot / "view_image.json", {"images": len(images), "routes": dict(sorted(routes.items())),
                                    "execCalls": len(execs),
                                    "requested": [p for e in execs for p in e["paths"]],
                                    "viewed": viewed, "delivered": images,
                                    "rollout": [str(p) for p in mine]})


def vision_summary(slot):
    """一轮的看图证据摘要，进签名报告；`evidenceSHA256` 钉住 view_image.json 原件。

    不能直接信文件里手写的 `images` / `routes`：从逐图记录重算张数与路由分布，再逐张检查
    尺寸、字节数和哈希格式。缺项或自相矛盾就抛 ValueError，让 replay 记故障、不把这一轮
    算作有效轮。没有证据文件返回 None。

    报告里只放摘要，不把 base64/原图搬进卡片；评审需要复核时按摘要哈希对照批次目录里的
    `view_image.json`。本地记录范围：round 目录只留 result.json / view_image.json /
    events.jsonl / output/；rollout 留在 ~/.codex/sessions，仅用于生成摘要，不上传。
    原始会话和图片不进题包、不进卡片；签署后可删除 view_image.json 里记录的 rollout。"""
    path = slot / "view_image.json"
    if not path.is_file():
        return None
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode())
    except ValueError as exc:
        raise ValueError("vision evidence: invalid view_image.json: %s" % exc)
    if not isinstance(data, dict):
        raise ValueError("vision evidence: view_image.json is not an object")
    delivered = data.get("delivered")
    if not isinstance(delivered, list):
        raise ValueError("vision evidence: delivered is missing or not a list")
    routes = {}
    for index, item in enumerate(delivered):
        if not isinstance(item, dict):
            raise ValueError("vision evidence: delivered[%d] is not an object" % index)
        route = item.get("route")
        if route not in profile.VISION_ROUTES:
            raise ValueError("vision evidence: delivered[%d] has unregistered route %r" % (index, route))
        for key in ("bytes", "width", "height"):
            value = item.get(key)
            if type(value) is not int or value <= 0:
                raise ValueError("vision evidence: delivered[%d].%s is invalid" % (index, key))
        if not re.fullmatch("[0-9a-f]{64}", str(item.get("sha256", ""))):
            raise ValueError("vision evidence: delivered[%d].sha256 is invalid" % index)
        routes[route] = routes.get(route, 0) + 1
    declared_images = data.get("images")
    if type(declared_images) is not int or declared_images < 1 or declared_images != len(delivered):
        raise ValueError("vision evidence: images=%r but delivered has %d"
                         % (declared_images, len(delivered)))
    declared_routes = data.get("routes")
    if (not isinstance(declared_routes, dict) or declared_routes != routes
            or any(type(n) is not int for n in declared_routes.values())):
        raise ValueError("vision evidence: routes=%r but delivered routes=%r"
                         % (declared_routes, routes))
    return {"images": len(delivered), "routes": routes,
            "evidenceSHA256": hashlib.sha256(raw).hexdigest()}


def completed_thread(slot, tag=codex_runtime.DEFAULT):
    spec = codex_runtime.require(tag)
    if not spec.get("codex"):
        raise ValueError("runtime does not support Codex")
    marker = spec["probe"]["marker"]
    events = [json.loads(line) for line in (slot / "events.jsonl").read_text().splitlines() if line.strip()]
    other_tools = {"mcp_tool_call", "collab_tool_call", "web_search", "image_generation"}
    if any(e.get("item", {}).get("type") in other_tools for e in events):
        raise ValueError("tool outside the candidate profile")
    if not any(item.get("type") == "command_execution" and item.get("exit_code") == 0
               and isinstance(item.get("aggregated_output"), str)
               and any(line.strip() == marker for line in item["aggregated_output"].splitlines())
               for e in events for item in [e.get("item", {})]):
        raise ValueError("missing successful in-sandbox Python probe")
    starts = [e["thread_id"] for e in events if e.get("type") == "thread.started"]
    if (len(starts) != 1 or sum(e.get("type") == "turn.completed" for e in events) != 1
            or any(e.get("type") in ("turn.failed", "error") for e in events)):
        raise ValueError("missing clean completed CLI turn")
    return starts[0]


class JudgeUnavailable(ValueError):
    """The archive is readable, but the scorer did not produce a valid result."""


def submission(task, slot):
    """Bind the ungraded archive before an external judge can defer a result."""
    tag = codex_runtime.task_tag(task.card)
    spec = codex_runtime.require(tag)
    row = {"thread": completed_thread(slot, tag), "outputSHA256": tree_hash(slot / "output")}
    if codex_linux.enabled(spec):
        row["linux"] = codex_linux.receipt(slot, spec)
    return row


def judge(task, slot):
    row = submission(task, slot)
    if "linux" in row:
        frozen = slot / "submission.json"
        if (frozen.is_symlink() or not frozen.is_file()
                or json.loads(frozen.read_text()) != row):
            raise ValueError("submission differs from first archive: %s" % slot.name)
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
    return {**row, "score": raw["score"], "passed": raw["passed"]}


def exam_prompt(task, vision=None, spec=None, *, absolute_hint=True):
    if vision is None:
        vision = bool(task.card["evaluation"].get("visionRequired"))
    tag = codex_runtime.task_tag(task.card)
    spec = spec or codex_runtime.require(tag)
    if not spec.get("codex"):
        raise ValueError("runtime %s 不支持 Codex：%s" % (tag, spec.get("reason", "")))
    head = ("独立完成任务，读取 input/，把成果写入 output/，临时文件写入 _scratch/。"
            "开始前执行 software/check-runtime 验证环境；如果失败，报告错误并结束本轮。"
            "使用 software/python3（" + spec["prompt"] + "）。\n")
    if codex_linux.enabled(spec):
        head = ("独立完成任务。先执行 software/check-runtime 验证环境，失败则停止。"
                "必须用 software/linux <<'SH'\n…多行 shell 脚本…\nSH\n"
                "在 Linux x86 容器里运行命令或程序（" + spec["prompt"] + "）。"
                "每次新容器从 /work 启动，共享只读 input/ 和 software/、可写 output/ 和 _scratch/。"
                "无外网，临时目录和进程不跨命令保留。脚本最长 300 秒，输出最多 256 KiB。"
                "请将最终成果写入 output/，其他文件放 _scratch/。\n")
    if not vision:
        return head + task.card["prompt"] + "\n交付要求\n" + json.dumps(task.card.get("交付要求", {}), ensure_ascii=False)
    # 看图题：同一个前沿档，预算多一个内置 view_image。它只有 path，没有 crop，也不缩长边；
    # 题面里的 run_python / crop 参数在这个考场不存在，所以按预算改写这一段，不改题面本身。
    hint = "path 必须是绝对路径——相对路径会被解析到系统临时目录而找不到文件（2026-12-25 试测首轮前两次看图即因此失败）；工作目录的绝对路径可在 shell 里用 pwd 获取。" if absolute_hint else ""
    swap = ("看图用内置 view_image（参数只有 path；input/、output/、_scratch/ 下的图片都可读，"
            f"原图按原尺寸直传，不缩长边，也没有 crop 参数）。{hint}需要裁剪或放大时，先用 "
            "software/python3 + Pillow 把局部写到 _scratch/，再对裁好的文件调用 view_image。"
            "算术与像素处理一律用 software/python3。\n")
    if codex_linux.enabled(spec):
        swap = swap.replace("software/python3", "software/linux 内的 python3")
    return head + swap + task.card["prompt"] + "\n交付要求\n" + json.dumps(task.card.get("交付要求", {}), ensure_ascii=False)


def run_slot(task, slot, prompt, route, vision=None):
    if vision is None:
        vision = bool(task.card["evaluation"].get("visionRequired"))
    tag = codex_runtime.task_tag(task.card)
    spec = codex_runtime.require(tag)
    budget = profile.budget(vision, tag)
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
        paths = runtime(work, spec)
        candidate(work, slot, prompt, paths, route, vision, budget)
        tree_hash(work / "output")
        archived = slot / "output.partial"
        shutil.copytree(work / "output", archived)
        archived.rename(slot / "output")
    if codex_linux.enabled(spec):
        save(slot / "submission.json", submission(task, slot))
    row = judge(task, slot)
    save(slot / "result.json", row)
    if route == frontier.ROUTES[frontier.LEGACY_CODEX]:
        save(slot / "profile.json", {"profile": profile.runtime_profile(tag), "toolset": profile.TOOLSET,
                                     "budget": budget, "runtime": tag, "vision": vision})
    return row


def campaign_identity(name, vision=False, tag=codex_runtime.DEFAULT):
    route = frontier.ROUTES[name]
    if not route.cli:
        raise ValueError("not a Codex profile")
    if vision and name != frontier.LEGACY_CODEX:
        raise ValueError("vision pilot only available on codex-gpt62-sol")
    fields = dict(model=route.model, toolset=profile.TOOLSET, cliVersion=route.cli,
                  budget={**profile.budget(vision, tag), "reasoningEffort": route.effort})
    if name == frontier.LEGACY_CODEX:
        return dict(fields, profile=profile.runtime_profile(tag))
    if codex_linux.enabled(codex_runtime.get(tag)):
        raise ValueError("Linux runtime requires a pinned Codex profile")
    # CLI turn events do not attest to the backend. Never issue a v3 signature.
    return dict(fields, profile=name, pilot=True, responseModel=None)


def replay(task, folder, name=frontier.LEGACY_CODEX, *, defer_judge=()):
    header = json.loads((folder / "campaign.json").read_text())
    version = str(task.card["evaluation"]["scorerVersion"])
    tag = codex_runtime.task_tag(task.card)
    spec = codex_runtime.require(tag)
    vision = profile.has_vision(header)
    expected = campaign_identity(name, vision, tag)
    if profile.is_legacy(header) and name == frontier.LEGACY_CODEX:
        expected.update(profile=profile.LEGACY_VISION_PROFILE, toolset=profile.LEGACY_VISION_TOOLSET)
    if (any(header.get(k) != v for k, v in expected.items())
            or header.get("taskId") != task.task_id or header.get("scorerVersion") != version
            or not isinstance(header.get("measuredAt"), str) or not header["measuredAt"]
            or (name == frontier.LEGACY_CODEX and not profile.matches(header, task.task_id, version, runtime=tag))
            or tree_hash(Path(task.dir), task=True) != header["taskSHA256"]):
        raise ValueError("task contents, scorer, runtime or candidate profile changed")
    # 保存的考卷只能匹配现版提示，或看图题加入绝对路径说明前的完整原文。
    recorded = (folder / "prompt.txt").read_text()
    if recorded != exam_prompt(task, vision, spec) and not (
            vision and recorded == exam_prompt(task, vision, spec, absolute_hint=False)):
        raise ValueError("exam prompt changed")
    rows, faults, pending = [], [], []
    for slot in sorted(folder.glob("round-*")):
        if slot.is_symlink() or not slot.is_dir():
            raise ValueError("invalid round directory")
        result = slot / "result.json"
        if not result.exists() and codex_linux.enabled(spec) and (slot / "fault.json").is_file():
            fault = json.loads((slot / "fault.json").read_text())
            if not fault.get("judgeUnavailable"):
                faults.append(slot.name)
                continue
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
        if vision:
            try:
                seen = vision_summary(slot)
                if seen is None:
                    raise ValueError("missing view_image.json")
            except ValueError as exc:
                # 证据缺项或和汇总矛盾：这一轮不进有效轮，只记故障；不能拿它定级。
                faults.append("%s: %s" % (slot.name, exc))
                continue
            row = {**row, "vision": seen}
        rows.append(row)
    n = len(rows)
    if type(header["requested"]) is not int or not 0 < header["requested"] or n > header["requested"]:
        raise ValueError("invalid trial count")
    entry = {k: v for k, v in header.items() if k != "requested"}
    entry.update(rounds=rows, nRuns=n, fullPassRate=round(sum(r["passed"] for r in rows)/n, 4) if n else None,
                 meanScore=round(sum(r["score"] for r in rows)/n, 4) if n else None)
    if n and not profile.valid_rounds(entry, vision):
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


def check_host(spec=None, version=profile.CLI_VERSION):
    spec = spec or codex_runtime.get(codex_runtime.DEFAULT)
    host = codex_runtime.host_tag()
    if spec.get("platform") != host:
        raise ValueError("runtime requires %s, this host is %s"
                         % (spec.get("platform"), host))
    if codex_linux.enabled(spec) and "cliSHA256" in spec and codex_hash() != spec["cliSHA256"]:
        raise ValueError("Linux host CLI binary does not match its approved digest")
    actual = subprocess.check_output([codex_bin(), "--version"], text=True, timeout=15).strip()
    if actual != version:
        raise ValueError("requires %s; found %s" % (version, actual))


def check_runtime(tag):
    """验证一个已登记的 Codex runtime，不调用模型。"""
    spec = codex_runtime.require(tag)
    if not spec.get("codex"):
        raise ValueError("runtime %s 不支持 Codex：%s" % (tag, spec.get("reason", "")))
    check_host(spec)
    check_dependencies(spec)
    print("Runtime %s verified." % tag)


def check_dependencies(spec):
    if codex_linux.enabled(spec):
        return codex_linux.smoke(spec, sandbox=linux_sandbox)
    with tempfile.TemporaryDirectory(prefix="ale_codex_runtime_") as tmp:
        work = Path(tmp)
        (work / "software").mkdir()
        (work / "_scratch").mkdir()
        runtime(work, spec)
        subprocess.run(["software/check-runtime"], cwd=work, check=True)


def check_setup(public_key, runtime_tag=None):
    tag = runtime_tag or codex_runtime.DEFAULT
    keys = (profile.registration(tag) or {}).get("publicKeys", {})
    supplied = public_key.read_text().split()
    if len(supplied) < 2 or not any(supplied[:2] == key.split()[:2] for key in keys.values()):
        raise ValueError("public key is not registered for " + profile.runtime_profile(tag))
    check_runtime(tag)
    print("Registered key and CLI verified for runtime %s." % tag)


def probe_vision(public_key):
    """看图预算的准入探针：跑一次真实的 view_image，确认模型在 exam 权限下能读到像素。"""
    check_setup(public_key)
    with tempfile.TemporaryDirectory(prefix="ale_codex_vision_") as tmp:
        work = Path(tmp).resolve()
        for name in ("input", "output", "_scratch", "software"):
            (work / name).mkdir()
        from PIL import Image, ImageDraw, ImageFont
        expected = str(1000 + secrets.randbelow(9000))
        image = Image.new("RGB", (500, 200), "white")
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 120)
        except OSError:
            font = ImageFont.load_default()
        draw.text((250, 100), expected, anchor="mm", fill="black", font=font)
        image.save(work / "input/probe.png")
        with tempfile.TemporaryDirectory(prefix="ale_codex_vision_slot_") as slot_dir:
            slot = Path(slot_dir)
            spec = codex_runtime.get(codex_runtime.DEFAULT)
            grants = runtime(work, spec)
            prompt = ("用内置 view_image 读 input/probe.png，把看到的数字写入 output/answer.txt（只写数字）。"
                      "开始前执行 software/check-runtime。")
            candidate(work, slot, prompt, grants, frontier.ROUTES[frontier.LEGACY_CODEX], vision=True)
            answer = work / "output/answer.txt"
            if answer.is_symlink() or not answer.is_file() or answer.read_text().strip() != expected:
                raise ValueError("vision probe: the reported digits do not match the random image")
            seen = vision_summary(slot)
            if not seen or not seen["routes"].get("view_image"):
                raise ValueError("vision probe: missing view_image evidence")
    print("Vision budget verified: view_image round-tripped (%d image(s), routes=%s)."
          % (seen["images"], seen["routes"]))


def check_login(tag):
    """Read the selected CLI's local login status. Do not emit CLI output or account data."""
    spec = codex_runtime.require(tag)
    if not codex_linux.enabled(spec) or not spec.get("codex"):
        raise ValueError("a registered Linux runtime is required")
    check_host(spec)
    # Match candidate()'s login environment, including its refusal to inherit API keys.
    status = subprocess.run([codex_bin(), "login", "status"], env=cli_env(),
                            capture_output=True, timeout=20)
    if status.returncode:
        raise ValueError("CLI login unavailable for Linux examination")
    print("Pinned CLI and local login verified. No model call.")


def probe_linux(tag, folder):
    """One explicitly requested, non-gradable CLI trial over synthetic data only."""
    spec = codex_runtime.require(tag)
    check_login(tag)
    check = check_dependencies(spec)
    folder.mkdir(parents=True, mode=0o700, exist_ok=False)
    save(folder / "linux-check.json", check)
    fields = campaign_identity(frontier.LEGACY_CODEX, tag=tag)
    save(folder / "probe.json", dict(fields, pilot=True, notForGrading=True, synthetic=True))
    with tempfile.TemporaryDirectory(prefix="ale_linux_probe_") as tmp:
        work = Path(tmp).resolve()
        for d in codex_linux.DIRECTORIES:
            (work / d).mkdir()
        token = secrets.token_hex(20)
        (work / "input/nonce").write_text(token)
        paths = runtime(work, spec)
        prompt = ("这是一次合成工具检查。只顺序运行以下两条命令，先检查环境，再在 Linux 容器里转换一行文本。"
                  "环境检查失败则停止。不要调用其他工具。完成后只答 OK。\n"
                  "software/check-runtime\n"
                  "software/linux <<'SH'\ntr 'a-f' 'A-F' <input/nonce >output/answer\nSH\n")
        thread = candidate(work, folder, prompt, paths, frontier.ROUTES[frontier.LEGACY_CODEX],
                           budget=fields["budget"])
        answer = work / "output/answer"
        if (answer.is_symlink() or not answer.is_file() or answer.stat().st_size > 128
                or answer.read_text().strip() != token.upper()):
            raise ValueError("Linux sandbox round-trip failed")
        save(folder / "result.json", dict(thread=thread, synthetic=True, notForGrading=True,
             linux=codex_linux.receipt(folder, spec), outputSHA256=tree_hash(work / "output")))
        print("Synthetic Linux tool round-trip verified. Not for grading.")


def main():
    from pipeline.config import _load_dotenv
    _load_dotenv()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("task", type=Path, nargs="?")
    p.add_argument("campaign", type=Path, nargs="?")
    p.add_argument("--runs", type=int, default=10)
    p.add_argument("--profile", choices=[k for k,r in frontier.ROUTES.items() if r.cli], default=frontier.LEGACY_CODEX)
    p.add_argument("--policy", choices=["fixed", "reject4"], default="fixed")
    p.add_argument("--vision-pilot", action="store_true", help="opt in to the unqualified GPT-6.2 vision pilot")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--check-setup", type=Path, metavar="PUBLIC_KEY",
                        help="check registered public key and local runtime without a model call")
    action.add_argument("--check-runtime", metavar="TAG",
                        help="verify a registered Codex runtime without a model call")
    action.add_argument("--probe-vision", type=Path, metavar="PUBLIC_KEY",
                        help="run one view_image round-trip to qualify the vision budget")
    action.add_argument("--replay", action="store_true")
    action.add_argument("--resume", action="store_true")
    action.add_argument("--check-login", metavar="TAG", help="verify pinned Linux CLI login, no model call")
    action.add_argument("--probe-linux", metavar="TAG", help="buy one synthetic Linux tool trial, never a task")
    p.add_argument("--probe-out", type=Path, help="new directory for synthetic Linux probe evidence")
    p.add_argument("--setup-runtime", help="runtime tag for --check-setup")
    p.add_argument("--sign-key", type=Path, help="sign the offline-replayed report using a registered operator SSH key")
    args = p.parse_args()
    if args.profile != frontier.LEGACY_CODEX and (args.sign_key or args.check_setup or args.probe_vision):
        p.error("pilot profiles cannot use v3 signing/registration")
    if args.probe_out and not args.probe_linux:
        p.error("--probe-out requires --probe-linux")
    if args.check_login or args.probe_linux:
        if (args.task or args.campaign or args.sign_key or args.setup_runtime or args.vision_pilot
                or args.profile != frontier.LEGACY_CODEX):
            p.error("Linux check and probe do not take any task, signing key or alternative route")
        if args.check_login:
            check_login(args.check_login)
        else:
            if not args.probe_out:
                p.error("--probe-linux requires --probe-out")
            with codex_linux.operator_lock():
                probe_linux(args.probe_linux, args.probe_out.resolve())
        return 0
    if args.setup_runtime is not None and not args.check_setup:
        p.error("--setup-runtime requires --check-setup")
    if args.check_setup:
        if args.task or args.campaign or args.sign_key:
            p.error("--check-setup takes only a public key")
        check_setup(args.check_setup, args.setup_runtime)
        return 0
    if args.check_runtime:
        if args.task or args.campaign or args.sign_key:
            p.error("--check-runtime takes only a runtime tag")
        check_runtime(args.check_runtime)
        return 0
    if args.probe_vision:
        if args.task or args.campaign or args.sign_key:
            p.error("--probe-vision takes only a public key")
        probe_vision(args.probe_vision)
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
        spec = codex_runtime.get(codex_runtime.task_tag(task.card))
        if codex_linux.enabled(spec) and not args.replay:
            with codex_linux.operator_lock():
                return campaign(task, folder, args)
        return campaign(task, folder, args)


def campaign(task, folder, args):
    tag = codex_runtime.task_tag(task.card)
    spec = codex_runtime.require(tag)
    if not spec.get("codex"):
        raise ValueError("runtime %s 不支持 Codex：%s" % (tag, spec.get("reason", "")))
    linux = codex_linux.enabled(spec)
    if linux:
        declared = task.card["evaluation"].get("codexProfile")
        if declared != codex_linux.PROFILE or args.profile != frontier.LEGACY_CODEX:
            raise ValueError("Linux task requires the separate Linux profile and pinned CLI route")
        if (not args.replay or args.sign_key) and not profile.registration(tag):
            raise ValueError("Linux runtime and operator keys not qualified for measurement")
    route = frontier.ROUTES[args.profile]
    if args.policy != 'fixed' and args.runs != 10:
        raise ValueError("reject4 requires a ten-trial campaign")
    vision = bool(task.card["evaluation"].get("visionRequired"))
    if args.profile != frontier.LEGACY_CODEX and args.sign_key:
        raise ValueError("pilot profiles cannot use v3 signing")
    if not args.replay:
        if args.runs < 1 or (linux and args.runs > 10):
            raise ValueError("positive number of trials required (at most 10 for Linux)")
        if vision != bool(getattr(args, "vision_pilot", False)):
            raise ValueError("vision tasks require explicit --vision-pilot; omit it on text tasks")
        if vision and args.profile != frontier.LEGACY_CODEX:
            raise ValueError("vision pilot only available on codex-gpt62-sol")
        if linux:
            check_login(tag)
        else:
            check_host(spec, route.cli)
    if not (args.replay or args.resume):
        header = dict(**campaign_identity(args.profile, vision, tag), taskId=task.task_id,
                      measuredAt=datetime.now(timezone.utc).isoformat(), requested=args.runs,
                      scorerVersion=str(task.card["evaluation"]["scorerVersion"]), taskSHA256=tree_hash(Path(task.dir), task=True))
        if args.policy != "fixed":
            header["screenPolicy"] = args.policy
        save(folder / "campaign.json", header)
        prompt = exam_prompt(task, vision, spec)
        (folder / "prompt.txt").write_text(prompt)
    header = json.loads((folder / "campaign.json").read_text())
    if not args.replay or args.sign_key:
        if profile.has_vision(header) != vision or profile.is_legacy(header):
            raise ValueError("changed exam or legacy vision campaign: offline replay only")
    report = replay(task, folder, args.profile)
    if not args.replay:
        prompt = (folder / "prompt.txt").read_text()
        if (report["entry"].get("screenPolicy", "fixed") != args.policy
                or (report["_runsRequested"] != args.runs
                    and (vision or linux or args.profile != frontier.LEGACY_CODEX or args.policy != "fixed"
                         or os.getenv("N7_PROFILE")))):
            raise ValueError("resume must keep original Codex policy and trial budget")
        # A damaged vision record or abandoned slot is a review point, never a reason to buy a new turn.
        if (vision or linux) and report["_faults"]:
            save(folder / "report.json", report)
            return 1
        if not report.get("_pendingJudge") and report["_partial"] and not report.get("_screen"):
            checked = check_dependencies(spec)
            if linux:
                save(folder / "linux-check.json", checked)
            save(folder / "report.json", report)
            rows = report["entry"]["rounds"][:]
            offset = max((int(p.name.split("-")[1]) for p in folder.glob("round-*")), default=0)
            defer_judge = ()
            for i in range(report["_runsRequested"] - len(rows)):
                if frontier.screen(rows, args.policy):
                    break
                slot = folder / ("round-%03d" % (offset + i + 1))
                try:
                    row = run_slot(task, slot, prompt, route, vision)
                    if vision and vision_summary(slot) is None:
                        raise ValueError("missing view_image.json")
                    rows.append(row)
                except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    fault = {"reason": str(exc)}
                    if linux:
                        fault["judgeUnavailable"] = isinstance(exc, JudgeUnavailable)
                    save(slot / "fault.json", fault)
                    if isinstance(exc, JudgeUnavailable):
                        defer_judge = (slot.name,)
                    break
            report = replay(task, folder, args.profile, defer_judge=defer_judge)
    decision = report.get("_screen")
    if args.sign_key:
        if report["_partial"] or ((vision or linux) and report["_faults"]) or (linux and report["_runsRequested"] != 10):
            save(folder / "report.json", report)
            raise ValueError("cannot sign an incomplete campaign")
        result = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(args.sign_key), "-n", "ale-n7"],
                                input=profile.signable(report["entry"]), capture_output=True, check=True)
        report["entry"]["signature"] = result.stdout.decode()
        if not profile.verified_ruler(report["entry"]):
            raise ValueError("signing key is not registered for " + profile.runtime_profile(tag))
        save(folder / "signature.json", report["entry"]["signature"])
    elif (folder / "signature.json").is_file():
        report["entry"]["signature"] = json.loads((folder / "signature.json").read_text())
    save(folder / "report.json", report)
    print(folder / "report.json", report["entry"]["nRuns"], "/", report["_runsRequested"])
    return int(report["_partial"] and not decision)


if __name__ == "__main__":
    sys.exit(main())
