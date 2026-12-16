"""Versioned candidate protocol. Qualification belongs to the framework, never to task cards."""
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

MODEL = "gpt-6.2-sol"
TOOLSET = "external:codex-cli"
PROFILE = "codex-macos-sci-v1"
CLI_VERSION = "codex-cli 0.174.0-alpha.17"
BUDGET = {"reasoningEffort": "high", "wallSeconds": 1500, "runtime": "macos-arm64-py3.12-sci-v3"}
# Each approved operator supplies a public key. The private key stays on their machine.
QUALIFIED = {
    PROFILE: {"ruler": "frontier-v3",
              "publicKeys": {
                  "z1641818653-blip": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEFtwcASAN3Z4VbocVDwG12zIB1WpSUITOXYUmkOkNr9 z1641818653-blip ale-n7",
                  "original-runner": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBdupFxTKgtZCiYvxbum1rvYh6GQHIIC/VH2BxbBRR+j ale-n7-codex-macos-sci-v1",
                  "reclear2621": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHpnRTMCR+hR9quuT09TJp1xrG6WxTlxiRKsEfX1JECB ale-n7-codex",
                  "y6024980-jpg": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIP74IO0TM6JGxJroEmkOnmNrQ+bz98XRWzshubG15FIh y6024980-jpg",
                  "Nora-ann": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIXUekbnV27+FD9ZGDWBsu3JMCpOqNSJSPd9V212O6LB ale-n7-codex",
                  "BenZaiLIU": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOnm+fiAUIvEsJjI8JmAnWfFWQsNbUA2AinzZfA5lmYg BenZaiLIU",
              }},
}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def matches(entry, task_id, version):
    return (entry.get("model") == MODEL and entry.get("toolset") == TOOLSET
            and entry.get("profile") == PROFILE and entry.get("cliVersion") == CLI_VERSION
            and entry.get("taskId") == task_id and entry.get("scorerVersion") == version
            and isinstance(entry.get("measuredAt"), str) and entry["measuredAt"]
            and entry.get("budget") == BUDGET)


def valid_entry(entry, task_id, version):
    if not matches(entry, task_id, version):
        return False
    return valid_rounds(entry)


def valid_rounds(entry):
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
        threads.add(thread)
    return (bool(re.fullmatch("[0-9a-f]{64}", str(entry.get("taskSHA256", ""))))
            and entry.get("fullPassRate") == round(sum(r["passed"] for r in rows) / len(rows), 4)
            and entry.get("meanScore") == round(sum(r["score"] for r in rows) / len(rows), 4))


def signable(entry):
    return digest({k: v for k, v in entry.items() if k != "signature"}).encode()


def verified_ruler(entry):
    registration = QUALIFIED.get(PROFILE)
    if not registration or not isinstance(entry.get("signature"), str):
        return None
    with tempfile.TemporaryDirectory(prefix="n7_verify_") as tmp:
        allowed, signature = Path(tmp) / "allowed", Path(tmp) / "signature"
        allowed.write_text("".join("n7-codex " + key + "\n"
                                   for key in registration["publicKeys"].values()))
        signature.write_text(entry["signature"])
        try:
            result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed),
                                     "-I", "n7-codex", "-n", "ale-n7", "-s", str(signature)],
                                    input=signable(entry), capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
    return registration["ruler"] if result.returncode == 0 else None
