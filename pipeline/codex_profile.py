"""Versioned candidate protocol. Qualification belongs to the framework, never to task cards."""
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

from . import codex_linux, codex_runtime

MODEL = "gpt-6.2-sol"
TOOLSET = "external:codex-cli"
PROFILE = "codex-macos-sci-v1"
CLI_VERSION = "codex-cli 0.174.0-alpha.17"
BUDGET = {"reasoningEffort": "high", "wallSeconds": 1500, "runtime": codex_runtime.DEFAULT}

# 看图不是另一档考生：仍是同一个前沿档、同一个模型，只是题卡 visionRequired=true 时预算多一个
# 内置 view_image。文本题继续用原 BUDGET，旧测量的 budget 逐字节仍成立；看图题用 VISION_BUDGET。
# 与网关看图档的差别要钉死在预算里：Codex 把原图字节直传（不缩长边），view_image 只有 path
# 一个参数（没有 crop），要裁切得先用 Pillow 写到 _scratch/。
#
# 平台事实（不写进预算，因为它对文本题同样成立、不是本档新增的考试条件）：
# code 模式的 `image(dataURL)` 也是一条送图通路，`--disable view_image` 关不掉它。
# 所以证据按「每张实际送达的图」归路由（view_image / code_mode），不按工具名猜；
# 签名报告里每轮带 `vision` 摘要，qc 对 visionRequired 的题要求逐轮都有送达证据。
VISION_BUDGET = {**BUDGET, "vision": {"tool": "view_image", "resize": "none", "crop": False,
                                      "scopes": ["input", "output", "_scratch"]}}
VISION_ROUTES = ("view_image", "code_mode")

# 2026-12-15 本地试点批次用过的旧名/旧工具集，只用于回放既有 campaign；新跑一律写 PROFILE。
LEGACY_VISION_PROFILE = "codex-macos-sci-vision-v1"
LEGACY_VISION_TOOLSET = "external:codex-cli-vision"
PROFILES = {
    codex_linux.PROFILE: {"toolset": TOOLSET},
    PROFILE: {"toolset": TOOLSET},
    LEGACY_VISION_PROFILE: {"toolset": LEGACY_VISION_TOOLSET},
}
_CANONICAL = {LEGACY_VISION_PROFILE: PROFILE}

# Each approved operator supplies a public key. The private key stays on their machine.
_PUBLIC_KEYS = {
    "z1641818653-blip": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEFtwcASAN3Z4VbocVDwG12zIB1WpSUITOXYUmkOkNr9 z1641818653-blip ale-n7",
    "original-runner": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBdupFxTKgtZCiYvxbum1rvYh6GQHIIC/VH2BxbBRR+j ale-n7-codex-macos-sci-v1",
    "reclear2621": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHpnRTMCR+hR9quuT09TJp1xrG6WxTlxiRKsEfX1JECB ale-n7-codex",
    "y6024980-jpg": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIP74IO0TM6JGxJroEmkOnmNrQ+bz98XRWzshubG15FIh y6024980-jpg",
    "Nora-ann": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIXUekbnV27+FD9ZGDWBsu3JMCpOqNSJSPd9V212O6LB ale-n7-codex",
    "BenZaiLIU": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOnm+fiAUIvEsJjI8JmAnWfFWQsNbUA2AinzZfA5lmYg BenZaiLIU",
}
QUALIFIED = {
    PROFILE: {"ruler": "frontier-v3", "publicKeys": _PUBLIC_KEYS},
    # Separate operator, approved image + resource digests and ruler. Never inherit Mac signers.
    codex_linux.PROFILE: {
        "ruler": codex_linux.PROFILE,
        "publicKeys": {"chenzhuohou1-byte": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICIHb1kA+CZEPLCKtM9lQqYxAetwysCTvrDeItUSqhgI chenzhuohou1-byte ALE Linux 1222"},
        "runtimes": {
            "linux-amd64-godot472-v1": "b481065208c4c8aaf2062c250e5908612635e5b6e526bc35962573ba40bdebbc",
            "linux-amd64-gis-v1": "d237f8de59a7b66d03c4599b3f0abedd0e57df486885f33245259178aadb16e2",
            "linux-amd64-web-v1": "4df428378e72866eea733fdeaf2000df70f2dc46d8bd9dd4ac2c8b8416dd2f07",
        },
    },
}
# 看图预算暂不登记进 QUALIFIED：签名可验，但只标试测，qc 会降推定；等锚点对齐/契约准入
# 后再决定是否转正。旧 `codex-macos-sci-vision-v1` 别名只用于回放既有 campaign。
VISION_RULER = "codex-frontier-vision-v1"
VISION_PILOT_RULER = "codex-frontier-vision-pilot"


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def budget(vision=False, runtime=None):
    """同一前沿档的考试条件：文本题原预算，看图题多一条 view_image；runtime 按任务卡选。"""
    base = VISION_BUDGET if vision else BUDGET
    tag = codex_runtime.DEFAULT if runtime is None else runtime
    result = {**base, "runtime": tag}
    spec = codex_runtime.get(tag)
    if codex_linux.enabled(spec):
        result["linux"] = codex_linux.identity(spec)
    return result


def runtime_profile(tag):
    return codex_linux.PROFILE if codex_linux.enabled(codex_runtime.get(tag)) else PROFILE


def registration(tag):
    # Linux approval pins the exact runtime spec separately from the operator's key.
    name = runtime_profile(tag)
    reg = QUALIFIED.get(name)
    if name == codex_linux.PROFILE:
        identity = codex_linux.identity(codex_runtime.require(tag))
        if (not reg or not reg.get("publicKeys") or not reg.get("ruler")
                or reg["ruler"] == QUALIFIED.get(PROFILE, {}).get("ruler")
                or reg.get("runtimes", {}).get(tag) != identity["runtimeSHA256"]):
            return None
    return reg


def canonical(name):
    """旧看图档名归一到当前前沿档；未登记的 profile 一律不认。"""
    if name in _CANONICAL:
        return _CANONICAL[name]
    return name if name in PROFILES else None


def profile_of(entry):
    """条目自带 profile 的规范名；没登记过的 profile 一律不认（防止手改卡上的 toolset 混进定级）。"""
    return canonical(entry.get("profile"))


def is_legacy(entry):
    """旧看图试点批次：只用于回放既有 campaign，不参与 qc 的测量选择。"""
    return entry.get("profile") == LEGACY_VISION_PROFILE


def has_vision(entry):
    """这条测量是否在看图预算下跑的（证据仍要看每轮 `vision` 摘要）。"""
    value = entry.get("budget")
    return isinstance(value, dict) and isinstance(value.get("vision"), dict)

def formal_vision(entry):
    """Codex 视觉正式标尺：同一 PROFILE、vision 预算、且已签名。
    未签名仍按 pilot 处理，避免把试测噪声写入 measuredDifficulty。"""
    return (profile_of(entry) == PROFILE and has_vision(entry)
            and isinstance(entry.get("signature"), str) and bool(entry["signature"]))


def _row_vision_ok(row):
    seen = row.get("vision")
    if not isinstance(seen, dict):
        return False
    images, routes = seen.get("images"), seen.get("routes")
    if type(images) is not int or images < 1:
        return False
    if not isinstance(routes, dict) or not routes:
        return False
    if any(name not in VISION_ROUTES for name in routes):
        return False
    if any(type(count) is not int or count < 0 for count in routes.values()):
        return False
    if sum(routes.values()) != images:
        return False
    return bool(re.fullmatch("[0-9a-f]{64}", str(seen.get("evidenceSHA256", ""))))


def matches(entry, task_id, version, wanted=None, vision=None, runtime=None):
    """`wanted` 只认规范 profile；`vision` 显式指定预算：True 只认看图，False 只认文本，
    None 时按条目自己的预算校验（看图条目仍会在 valid_entry 里要求逐轮证据）。

    `runtime` 指定考机环境；未显式给时取条目自己 `budget.runtime`（旧条目默认 sci-v3）。
    无论哪种，都必须在注册表里、`codex: true`，且 budget 与本框架生成的完全一致——
    防止手改 runtime 字段或混入别的环境。"""
    declared = entry.get("profile")
    found = profile_of(entry)
    if wanted is not None:
        wanted = canonical(wanted)
        if wanted is None:
            return False
    if found is None or (wanted is not None and found != wanted):
        return False
    if vision is not None and bool(vision) != has_vision(entry):
        return False
    declared_budget = entry.get("budget")
    if not isinstance(declared_budget, dict):
        return False
    tag = runtime if runtime is not None else declared_budget.get("runtime", codex_runtime.DEFAULT)
    spec = codex_runtime.get(tag)
    if spec is None or not spec.get("codex") or found != runtime_profile(tag):
        return False
    spec = PROFILES[declared]
    return (entry.get("model") == MODEL and entry.get("toolset") == spec["toolset"]
            and entry.get("cliVersion") == CLI_VERSION
            and entry.get("taskId") == task_id and entry.get("scorerVersion") == version
            and isinstance(entry.get("measuredAt"), str) and entry["measuredAt"]
            and entry.get("budget") == budget(has_vision(entry), tag))


def valid_entry(entry, task_id, version, wanted=None, vision=None, runtime=None):
    if not matches(entry, task_id, version, wanted, vision, runtime):
        return False
    need_vision = has_vision(entry) if vision is None else bool(vision)
    return valid_rounds(entry, need_vision)


def valid_rounds(entry, need_vision=False):
    rows = entry.get("rounds")
    if not isinstance(rows, list) or not rows or type(entry.get("nRuns")) is not int or len(rows) != entry["nRuns"]:
        return False
    threads = set()
    for row in rows:
        if not isinstance(row, dict):
            return False
        thread, score = row.get("thread"), row.get("score")
        if (not isinstance(thread, str) or not thread or thread in threads or
                type(row.get("passed")) is not bool or type(score) not in (int, float)
                or not math.isfinite(score) or not 0 <= score <= 1
                or not re.fullmatch("[0-9a-f]{64}", str(row.get("outputSHA256", "")))):
            return False
        if need_vision and not _row_vision_ok(row):
            return False
        if profile_of(entry) == codex_linux.PROFILE and not codex_linux.valid_receipt(row.get("linux")):
            return False
        threads.add(thread)
    return (bool(re.fullmatch("[0-9a-f]{64}", str(entry.get("taskSHA256", ""))))
            and entry.get("fullPassRate") == round(sum(r["passed"] for r in rows) / len(rows), 4)
            and entry.get("meanScore") == round(sum(r["score"] for r in rows) / len(rows), 4))


def signable(entry):
    return digest({k: v for k, v in entry.items() if k != "signature"}).encode()


def verified_ruler(entry):
    declared_budget = entry.get("budget")
    if not isinstance(declared_budget, dict):
        return None
    tag = declared_budget.get("runtime", codex_runtime.DEFAULT)
    if profile_of(entry) != runtime_profile(tag):
        return None
    if profile_of(entry) == codex_linux.PROFILE and not valid_entry(
            entry, entry.get("taskId"), entry.get("scorerVersion"), codex_linux.PROFILE):
        return None
    reg = registration(tag)
    if not reg or not isinstance(entry.get("signature"), str):
        return None
    with tempfile.TemporaryDirectory(prefix="n7_verify_") as tmp:
        allowed, signature = Path(tmp) / "allowed", Path(tmp) / "signature"
        allowed.write_text("".join("n7-codex " + key + "\n"
                                   for key in reg["publicKeys"].values()))
        signature.write_text(entry["signature"])
        try:
            result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed),
                                     "-I", "n7-codex", "-n", "ale-n7", "-s", str(signature)],
                                    input=signable(entry), capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
    if result.returncode != 0:
        return None
    return VISION_RULER if has_vision(entry) else reg["ruler"]
