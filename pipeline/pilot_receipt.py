"""Minimal per-call pilot evidence, excluding messages, raw headers and prices."""
import hashlib
import json
from pathlib import Path
import os
from .llm import GatewayMeasurementFault, PilotBudgetExceeded, PilotFrameLimit


def enabled():
    flag = os.getenv("ALE_PILOT_REQUIRE_USAGE", "0")
    if flag not in ("0", "1"):
        raise ValueError("ALE_PILOT_REQUIRE_USAGE must be 0 or 1")
    return flag == "1"


def record(client, trace_dir, step, attempt, save, messages):
    expected = getattr(client, "expected_response", None)
    if not expected or not enabled():
        return client.chat(messages)
    if not trace_dir:
        raise GatewayMeasurementFault("pilot receipt requires trace directory")
    key = "step_%02d_attempt_%02d_usage" % (step, attempt)
    folder = Path(trace_dir)
    folder.mkdir(parents=True, exist_ok=True)
    # Persist intent before transport. An interrupted call may already have incurred cost.
    with (folder / (key + ".json")).open("x", encoding="utf-8") as marker:
        json.dump({"status": "pending"}, marker)
        marker.flush()
        os.fsync(marker.fileno())
    try:
        result = client.chat(messages)
    except Exception as exc:
        failure = {"status": "request_failed", "errorType": type(exc).__name__}
        if isinstance(exc, PilotFrameLimit):
            failure.update(frameLimit=exc.limit, acceptedFrames=exc.limit)
        if isinstance(exc, PilotBudgetExceeded):
            # An early stream frame can precede the model identity and final usage.
            # Preserve numbers for reconciliation only. Never treat this as a receipt.
            failure.update(limit=exc.limit, observedCompletionTokens=exc.used,
                           observedPromptTokens=exc.prompt)
            field = getattr(client, "strict_limit_field", None)
            if field in ("max_tokens", "max_completion_tokens"):
                failure["limitField"] = field
        save(trace_dir, **{key: failure})
        raise
    raw = result.raw or {}
    if not isinstance(raw, dict) or not isinstance(raw.get("usage", {}), dict):
        save(trace_dir, **{key: {"status":"unverified"}})
        raise GatewayMeasurementFault("invalid pilot token evidence")
    usage = raw.get("usage") or {}
    request = raw.get("request") or {}
    field = "max_completion_tokens" if "max_completion_tokens" in request else "max_tokens"
    cap = request.get(field)
    def count(value):
        return value if type(value) is int and value >= 0 else None
    prompt = count(usage.get("prompt_tokens"))
    completion = count(usage.get("completion_tokens"))
    headers = raw.get("headers") or {}
    rid = next((v for k, v in headers.items() if k.lower() in ("request-id","x-request-id")
                and isinstance(v, str) and v), None)
    ok = (result.model == expected and count(cap) and prompt is not None and
          completion is not None and completion <= cap and
          (completion > 0 or not result.text))
    receipt = {"status": "reported" if ok else "unverified",
               "modelMatches": result.model == expected, "limitField": field,
               "limit": count(cap), "promptTokens": prompt, "completionTokens": completion,
               "chars": len(result.text),
               "finish": result.finish_reason if result.finish_reason in ("stop","length") else None,
               "requestIdSHA256": hashlib.sha256(rid.encode()).hexdigest() if rid else None}
    save(trace_dir, **{key: receipt})
    if not ok:
        raise GatewayMeasurementFault("missing or invalid pilot token evidence")
    return result


def usage_digest(folder, row):
    """Bind each saved call to the corresponding scored slot, even after a restart."""
    folder = Path(folder)
    count = row.get("步数")
    extra = row.get("步内重采样", 0)
    if (type(count) is not int or count < 1 or type(extra) is not int or extra < 0
            or folder.is_symlink() or not folder.is_dir()):
        raise ValueError("invalid slot or step count")
    receipts = sorted(folder.glob("step_*_attempt_*_usage.json"))
    if len(receipts) != count + extra:
        raise ValueError("missing or extra usage file")
    digest = hashlib.sha256()
    names = {item.name for item in receipts}
    for step in range(1, count + 1):
        attempt = 1
        while True:
            name = "step_%02d_attempt_%02d_usage.json" % (step, attempt)
            if name not in names:
                if attempt == 1:
                    raise ValueError("missing step evidence")
                break
            item = folder / name
            if item.is_symlink() or not item.is_file():
                raise ValueError("unexpected usage file")
            raw = item.read_bytes()
            evidence = json.loads(raw)
            if (not isinstance(evidence, dict) or evidence.get("status") != "reported"
                    or evidence.get("modelMatches") is not True):
                raise ValueError("incomplete usage")
            digest.update(name.encode("ascii") + b"=" + hashlib.sha256(raw).digest())
            names.remove(name)
            attempt += 1
    if names:
        raise ValueError("unexpected usage filename or non-contiguous attempt")
    return digest.hexdigest()


def check_resume(trace, runs, slots_done, faults, errors):
    """Only resume at a clean checkpoint. Keep uncertain calls for manual reconciliation."""
    try:
        if faults or errors or slots_done != len(runs):
            raise ValueError("unresolved measurement fault")
        folder = Path(trace)
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise ValueError("unexpected trace path")
        slots = ["run%d" % (i + 1) for i in range(len(runs))]
        present = {item.name for item in folder.glob("run*")}
        if slots != [row.get("slot") for row in runs] or present != set(slots):
            raise ValueError("uncheckpointed or missing slot")
        for row in runs:
            if usage_digest(folder / row["slot"], row) != row.get("usageSHA256"):
                raise ValueError("usage digest changed")
    except (ValueError, OSError) as exc:
        raise SystemExit("N7_RESUME: verify prior calls before continuing (%s)" % exc) from exc
