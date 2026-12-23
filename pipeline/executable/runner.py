"""可执行判分编排器（范式无关）。

流程：选适配器 → probe → deploy 候选产物 → 对每个 case run_case（engine-recomputed）
→ 跑范式无关的 contract 检查（交付齐全 / 不信任自报的交叉核对）→ 聚合成判分契约 JSON。

退出码纪律（判分契约）：
  · agent 侧问题（部署失败 / case 不过 / 交付缺失 / 伪造自报）→ 退出码 0、score 有意义、fault 空。
  · 基建故障（EngineUnavailable）→ 退出码 2、fault 非空、不记成 agent 低分。

reference 结构（由 task_meta 指定，runner 读出后透传适配器）：
  cases：场景/隐藏样例清单（REST 引擎=scenarios，容器=隐藏 case 名）。
  self_report：候选自报文件名（如 test_results.json），走交叉核对、不采信。
"""
import json
import os
from pathlib import Path

from .engines import get_adapter
from .engines.base import EngineUnavailable
from .engines.container import _UNSET, _preflight_reference

# 供任务薄壳显式拒绝不兼容框架，避免旧聚合公式或旧自报范围污染测量。
CONTRACT_CAPABILITIES = frozenset({
    "scoped_self_report", "self_report_gate_only", "reference_validation",
    "task_hard_gates", "required_session_files", "fault_without_score",
})


def _load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")), None
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def _report(score=0.0, passed=False, errors=None, details=None, fault="", extra=None):
    rep = {"passed": bool(passed), "errors": list(errors or []),
           "details": list(details or []), "fault": fault}
    if not fault:
        rep["score"] = round(float(score), 4)
    if extra:
        rep.update(extra)
    if fault or rep.get("fault"):
        rep.pop("score", None)
    return rep


def _reference_files(reference_dir, task_meta):
    """解析本次实际评测的 cases 清单，并把 expected 目录固定到 reference_dir。"""
    ref = Path(reference_dir).resolve()
    # REST 场景可直接携带断言，无需本地 cases；文件型任务始终绑定本次参考目录，
    # 即使该目录不存在也不能保留 task_meta 中的默认路径。
    cases_dir = ref / "cases" if (task_meta.get("cases_dir") or task_meta.get("host_scorer")
                                  or "required_session_files" in task_meta) else None
    manifest_name = task_meta.get("cases_manifest")
    if manifest_name:
        if not isinstance(manifest_name, str):
            raise EngineUnavailable("cases_manifest 必须是路径字符串")
        manifest = (ref / manifest_name).resolve()
        try:
            manifest.relative_to(ref)
        except ValueError:
            raise EngineUnavailable("cases 清单越出参考目录：%s" % manifest)
        doc, err = _load_json(manifest)
        if err:
            raise EngineUnavailable("cases 清单不可读：%s" % err)
        cases = doc["scenarios"] if isinstance(doc, dict) and "scenarios" in doc else doc
    else:
        cases = task_meta.get("cases") or []
    if not isinstance(cases, list) or not cases:
        raise EngineUnavailable("cases 必须是非空列表")
    ids = [c.get("id") if isinstance(c, dict) else c for c in cases]
    if any(not isinstance(cid, str) or not cid for cid in ids) or len(set(ids)) != len(ids):
        raise EngineUnavailable("cases id 必须非空且唯一")
    if cases_dir is not None:
        if any(cid in (".", "..") or "/" in cid or "\\" in cid for cid in ids):
            raise EngineUnavailable("文件型 cases id 必须是目录名")
    return cases, cases_dir, ids


def _validate_reference(scorer, cases_dir, ids, required_session_files=_UNSET):
    """参考答案/会话自检（坏题 → 评测故障），兼容原三参数调用。"""
    try:
        _preflight_reference(scorer, cases_dir, ids, required_session_files)
    except EngineUnavailable as exc:
        return str(exc)
    return ""


def evaluate(output_dir, reference_dir, engine_cfg, task_meta, extra_checks=None):
    """返回 (判分契约 dict, exit_code)。不 print、不 sys.exit —— 交给薄壳 scorer。

    engine_cfg: task_card.evaluation.engine，至少含 {"adapter": "flowable"|"container"}。
    task_meta:  运行所需的路径与口径（bpmn_file / deliverable / cases_dir / original_bpmn /
                container_runner / org_hierarchy / timer / self_report / self_report_crosscheck）。
    extra_checks: 可选，list[callable(output_dir, task_meta)->list[{name,passed,detail}]]，
                  范式专属静态检查（如 G1 的 contract/structural checks）。
    """
    adapter_name = (engine_cfg or {}).get("adapter")
    try:
        adapter = get_adapter(adapter_name, **(engine_cfg.get("adapter_args") or {}))
    except ValueError as exc:
        return _report(fault="adapter 配置错误：%s" % exc), 2

    checks, details = [], []

    def gate(name, ok, detail=""):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        return ok

    # ---- 解析并绑定本次 reference_dir；expected 只能从该目录读取 ----
    try:
        cases, cases_dir, ids = _reference_files(reference_dir, task_meta)
    except EngineUnavailable as exc:
        return _report(fault="reference_invalid: " + str(exc), extra={"checks": checks}), 2
    task_meta = dict(task_meta)
    task_meta["cases"] = cases
    if cases_dir is not None:
        task_meta["cases_dir"] = str(cases_dir)
    task_meta.pop("cases_manifest", None)
    ref_err = _validate_reference(task_meta.get("host_scorer"), cases_dir, ids,
                                  task_meta.get("required_session_files", _UNSET))
    if ref_err:
        return _report(fault="reference_invalid: " + ref_err, extra={"checks": checks}), 2

    # ---- 交付齐全（agent 侧）----
    required = task_meta.get("required_deliverables") or [task_meta.get("deliverable")]
    required = [f for f in required if f]
    missing = [f for f in required if not os.path.isfile(os.path.join(output_dir, f))]
    if not gate("deliverables_present", not missing, {"missing": missing}):
        return _report(0.0, False, ["缺交付文件：%s" % "、".join(missing)],
                       extra={"checks": checks}), 0

    # ---- 范式专属静态检查（不碰引擎，不信任自报）----
    for fn in (extra_checks or []):
        try:
            checks.extend(fn(output_dir, task_meta))
        except Exception as exc:  # noqa: BLE001
            return _report(fault="范式静态检查崩溃：%s" % exc, extra={"checks": checks}), 2

    # ---- 真实工具链执行 ----
    try:
        env_info = adapter.probe()
        deploy = adapter.deploy(output_dir, task_meta)
    except EngineUnavailable as exc:
        return _report(fault="engine_unavailable: " + str(exc), extra={"checks": checks}), 2

    handle = None
    case_results = []
    try:
        if not gate("deploys_on_real_engine", deploy.ok, deploy.detail):
            return _report(0.0, False, ["候选产物无法部署/装载：%s" % deploy.detail],
                           extra={"checks": checks, "engine": env_info}), 0
        handle = deploy.handle
        for case in cases:
            cid = case["id"] if isinstance(case, dict) else case
            cr = adapter.run_case(handle, case, task_meta)
            case_results.append(cr)
            details.append({"path": "case:" + cid, "passed": cr.passed,
                            "score": float(cr.detail.get("score", float(cr.passed))),
                            "hard_gate_failed": cr.detail.get("hard_gate_failed") is True,
                            "detail": cr.detail.get("reasons") or cr.detail.get("err") or "",
                            # 判分器算出的分节分量/诊断（如 executable 的 info.components）原样留档：
                            # 分数只是加权汇总，落盘分量才能回答「失分落在哪一节」（评审 11-16 要求）。
                            # 纯附加字段，不参与聚合，不改任何分数。
                            **({"info": cr.detail["info"]} if cr.detail.get("info") else {})})
    except EngineUnavailable as exc:
        return _report(fault="engine_unavailable_during_run: " + str(exc),
                       extra={"checks": checks}), 2
    finally:
        if handle is not None:
            adapter.teardown(handle)

    engine_pass = {c.case_id: c.passed for c in case_results}

    # ---- 不信任自报：交叉核对 ----
    if task_meta.get("self_report_crosscheck") and task_meta.get("self_report"):
        cv_errors, mismatches = _crosscheck(output_dir, task_meta, cases, engine_pass)
        ok = not cv_errors and not mismatches
        gate("self_report_matches_engine", ok,
             {"schema_errors": cv_errors, "mismatches": mismatches[:10]})
        if mismatches:
            errmsg = "自报与引擎实算不一致 %d 处（报告完整性缺陷）" % len(mismatches)
            details.append({"path": "self_report", "passed": False, "detail": errmsg})

    # ---- 聚合 ----
    booleans = [c["passed"] for c in checks] + [c.passed for c in case_results]
    deploy_ok = any(c["name"] == "deploys_on_real_engine" and c["passed"] for c in checks)
    # 文件、部署和自报一致性只作通过门槛；自报失败与实际失败一致不能赚取结果分，
    # 自报缺失或不一致也不能改变引擎实算的部分分。范式专属静态检查仍按原语义计分。
    scored_checks = [c["passed"] for c in checks
                     if c["name"] not in ("deliverables_present", "deploys_on_real_engine",
                                          "self_report_matches_engine")]
    case_scores = [float(c.detail.get("score", float(c.passed))) for c in case_results]
    scores = [float(x) for x in scored_checks] + case_scores
    hard_gate_failed = any(c.detail.get("hard_gate_failed") is True for c in case_results)
    score = 0.0 if not deploy_ok or hard_gate_failed else sum(scores) / max(1, len(scores))
    passed = deploy_ok and not hard_gate_failed and all(booleans) and not missing
    errors = [c["name"] for c in checks if not c["passed"]] + \
             ["case:" + cid for cid, ok in engine_pass.items() if not ok]
    return _report(score, passed, errors, details,
                   extra={"checks": checks, "engine": env_info,
                          "scenarios_passed": sum(engine_pass.values()),
                          "scenarios_total": len(engine_pass)}), 0


def _crosscheck_scope(task_meta, cases):
    """解析自报核对范围，返回 (expected_ids, scoped, errors)。

    - 未配置 self_report_cases，或配空数组 → 全量严格口径（scoped=False），
      自报必须覆盖 cases 的每个场景，多写/写错 ID 一律按「非法自报条目」报错。
    - 配非空清单 → 只核对清单内场景（scoped=True），清单外的条目忽略不报错；
      清单本身必须是已知场景 ID 的字符串列表、无重复，否则报错并退回全量口径
      （坏范围不许变成「悄悄放宽」的后门）。
    """
    all_ids = {(c["id"] if isinstance(c, dict) else c) for c in cases}
    scope = task_meta.get("self_report_cases")
    if scope is None or scope == []:
        return all_ids, False, []
    if not isinstance(scope, list):
        return all_ids, False, ["self_report_cases 必须是场景 ID 列表"]
    bad = [s for s in scope if not isinstance(s, str) or not s.strip()]
    if bad:
        return all_ids, False, ["self_report_cases 含非法场景 ID：%r" % (bad[:5],)]
    dup = sorted({s for s in scope if scope.count(s) > 1})
    if dup:
        return all_ids, False, ["self_report_cases 场景重复：%s" % ", ".join(dup[:5])]
    unknown = [s for s in scope if s not in all_ids]
    if unknown:
        return all_ids, False, ["self_report_cases 含未知场景 ID：%s" % ", ".join(unknown[:5])]
    return set(scope), True, []


def _crosscheck(output_dir, task_meta, cases, engine_pass):
    """比对候选自报（如 test_results.json）与引擎实算，任一不符即报告完整性缺陷。

    self_report_cases 非空时只核对其中声明的场景（通常是候选可见的开发场景）：
    隐藏场景的结果候选无从得知，拿它做交叉核对只会把"保守自报"误判成缺陷。
    清单之外的场景条目忽略（不报错）；清单之内的必须覆盖且方向一致。
    未配置或配空数组时是**全量严格口径**，与 2026-12-08 之前逐字节一致。
    """
    errors, mismatches = [], []
    doc, err = _load_json(os.path.join(output_dir, task_meta["self_report"]))
    if err:
        return ["自报文件不可读：" + err], []
    rows = doc.get("scenarios") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return ["自报缺 scenarios 列表"], []
    claimed = {}
    expected_ids, scoped, scope_errors = _crosscheck_scope(task_meta, cases)
    errors.extend(scope_errors)

    for row in rows:
        if not isinstance(row, dict):
            errors.append("自报条目必须为对象")
            continue
        sid = row.get("scenario_id") or row.get("id")
        p = row.get("pass")
        if not isinstance(sid, str):
            errors.append("scenario_id 必须为字符串")
            continue
        if sid in claimed:
            errors.append("自报场景重复：" + sid)
        if scoped and sid not in expected_ids:
            continue
        if sid not in expected_ids or not isinstance(p, bool):
            errors.append("非法自报条目：%s" % sid)
        claimed[sid] = p
    if set(claimed) != expected_ids:
        errors.append("自报场景集合与%s不一致" % ("核对场景" if scoped else " cases "))
    for sid, eng in engine_pass.items():
        if scoped and sid not in expected_ids:
            continue
        if claimed.get(sid) != eng:
            mismatches.append({"scenario_id": sid, "claimed": claimed.get(sid), "engine": eng})
    return errors, mismatches
