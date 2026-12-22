"""Codex 考机的运行时注册表。

任务卡只写 `evaluation.runtime` 的 tag；runner 从这里取解释器、venv、探针和题面提示。
tag 是「平台 + Python 版本 + 包集合」的稳定名字：改包/换版本就新增 tag，旧测量不回流。
注册表由框架维护，任务卡不能写任意路径。`codex: false` 表示该 runtime 只在网关/Docker
可用，Codex 的 macOS 考机应明确拒绝，而不是偷偷回落到默认 runtime。
"""
import json
import platform
import sys
from pathlib import Path

from . import codex_linux

_ROOT = Path(__file__).resolve().parents[1]
_PATH = _ROOT / "runtime" / "codex_runtimes.json"
_DATA = json.loads(_PATH.read_text(encoding="utf-8"))

SCHEMA = _DATA.get("schema")
DEFAULT = _DATA["default"]
RUNTIMES = _DATA["runtimes"]


def host_tag():
    """当前考机的平台标签；不把宿主、Docker 服务端和镜像的平台混用。"""
    machine = "arm64" if platform.machine() == "arm64" else platform.machine()
    return "%s-%s" % (sys.platform, machine)


def get(tag):
    """按 tag 取注册项；未登记返回 None。"""
    return RUNTIMES.get(tag) if isinstance(tag, str) else None


def task_tag(card):
    """任务卡声明的 runtime；缺省用注册表默认值（旧卡不迁移也继续有效）。"""
    evaluation = card.get("evaluation") or {}
    return evaluation.get("runtime", DEFAULT)


def require(tag):
    """取一个已登记 runtime；未登记直接报错，不允许静默回退。"""
    spec = get(tag)
    if spec is None:
        raise ValueError("未登记的 Codex runtime %r；已登记：%s"
                         % (tag, ", ".join(sorted(RUNTIMES))))
    return spec


def codex_ok(tag):
    """该 runtime 是否可由 Codex 调用。正式成绩还须通过相应档位的资格核验。"""
    spec = get(tag)
    return bool(spec and spec.get("codex"))


def probe_script(spec):
    """由 runtime 的 probe 生成 `software/check-runtime` 里的 Python 探针。"""
    probe = spec["probe"]
    version = tuple(int(x) for x in spec["version"].split(".")[:3])
    lines = [
        "import sys",
        "from importlib.metadata import version",
        "expected = " + json.dumps(probe["packages"], ensure_ascii=False, sort_keys=True),
        "assert sys.version_info[:3] == %r" % (version,),
        "assert all(version(k) == v for k, v in expected.items())",
    ]
    lines += list(probe.get("prelude") or [])
    imports = list(probe.get("imports") or [])
    if imports:
        lines.append("import " + ", ".join(imports))
    lines += ["assert " + item for item in (probe.get("asserts") or [])]
    lines.append("print(" + json.dumps(probe["marker"]) + ")")
    return "\n".join(lines)


def _validate():
    errors = []
    if SCHEMA != 1:
        errors.append("schema 必须是 1")
    if DEFAULT not in RUNTIMES:
        errors.append("default %r 不在 runtimes 里" % DEFAULT)
    for tag, spec in sorted(RUNTIMES.items()):
        if not isinstance(spec, dict):
            errors.append("%s 不是对象" % tag)
            continue
        if not isinstance(spec.get("platform"), str) or not spec["platform"]:
            errors.append("%s 缺 platform" % tag)
        if spec.get("codex"):
            if spec.get("backend") is not None:
                # A task card can select only a tag. Never take executable paths or Docker
                # settings from the card, or silently treat unknown backends as the Mac one.
                codex_linux.validate(spec)
                if not isinstance(spec.get("prompt"), str) or not spec["prompt"]:
                    errors.append("%s 缺 prompt" % tag)
                continue
            for key in ("python", "version", "venv", "prompt"):
                if not isinstance(spec.get(key), str) or not spec[key]:
                    errors.append("%s 缺 %s" % (tag, key))
            probe = spec.get("probe")
            if not isinstance(probe, dict) or not isinstance(probe.get("packages"), dict) \
                    or not isinstance(probe.get("marker"), str) or not probe["marker"]:
                errors.append("%s 的 probe 不完整" % tag)
        elif not isinstance(spec.get("reason"), str) or not spec["reason"]:
            errors.append("%s 标了 codex:false 但没写 reason" % tag)
    if errors:
        raise ValueError("runtime/codex_runtimes.json 不合法：" + "；".join(errors))


_validate()
