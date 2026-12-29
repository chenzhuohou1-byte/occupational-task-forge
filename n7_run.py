#!/usr/bin/env python3
"""N7 实测难度 runner —— 判分契约 §6.3 入库门槛的测量端。

把一条任务当「单发盲解」交给指定模型跑 N 次，统计 fullPassRate / meanScore，
产出判分契约 §6.2 形状的 measuredDifficulty 条目。

重建自丢失的 /tmp/n7_run.py —— 这次落在仓库里（交接坑：/tmp 会被清）。
核心逻辑复用 pipeline.qc.n7_blind_solve（它已按契约返回 passed(bool)），
本脚本只负责「跑 N 次 + 统计 + 按契约 §6.2 成形 + 对门槛 §6.3」。

用法（真跑，花钱）：
    ALE_LLM_PROVIDER=openai ALE_LLM_MODEL=glm-5.3-flash N7_RUNS=10 \
    N7_TASK=zaojia-biangeng-suopei-jiesuan-001 N7_TIER=便宜档 \
    N7_OUT=runs/n7/glm.json python3 n7_run.py

自测（离线、不花钱、只验证控制流）：
    python3 n7_run.py --selftest

N7_RUNS（2026-10-30 起）＝要凑够的**有效跑**数：某槽位补跑 N7_FAULT_RETRY 次仍是测量故障
就放弃、不算有效跑，另开槽位补；放弃数达 N7_MAX_ABANDONED（默认 max(3, N7_RUNS)）就停、
结果标 _partial、退出码 3。续跑（N7_RESUME=1）自动把旧文件里放弃的槽位补齐。
`--write-card` 只在凑够后回填，并按 qc.difficulty_tier 同时回填卡上 tier。
签名看图试测使用 `--write-card --from` 复核原卷后仅存入元数据，不改 tier 或用途。
结果 json 里 `_faults` 是每次测量故障的结构化记录，`_noise` 是协议噪声步数合计（只计数、不改解析）。

门槛（§6.3）：便宜档 fullPassRate 必须 = 0；前沿档 ≤ 1/3。
默认只测量、只写 N7_OUT；加 `--write-card`（或 N7_WRITE_CARD=1）才把 entry 追加进
task_card.measuredDifficulty —— 原来全靠手抄，抄错/漏抄 qc 都发现不了。
"""
import datetime
import fcntl
import json
import os
import sys
import time
from pathlib import Path

from pipeline import agentsolve, codex_profile, frontier, qc, tasks, llm, vision
from pipeline.config import PipelineConfig
from pipeline.cost import CostTracker

DEFAULT_TASK = "zaojia-biangeng-suopei-jiesuan-001"
TIERS = ("便宜档", "前沿档")


def tier_hint(tier, full_pass, n_runs):
    """按契约 §6.3 刻度给「本档这次测量指向哪个级别」的即时提示，返回 (提示文本, 指向级别)。

    2026-10-14 口径变更后**难度是标签、不是门槛**：便宜档满分就是合法的 L1，不再退回。
    此前这里是一张写死的门槛表（便宜档 `== 0` 才算"过"、前沿档 `<= 1/3` 才算"过"），
    于是 E1 便宜档 fpr=0.7 被打印成「不过 ✗」——而它其实是正常的 L1、qc 判可进库，纯误导。
    阈值一律引用 qc 的常量，不再在这里复制一份口径；最终 tier 仍由 qc.difficulty_tier
    按卡上 measuredDifficulty 重算，本提示只为跑完当场有个判断。
    """
    if tier == "便宜档":
        if full_pass >= qc.L1_FLOOR:
            return "→ L1（便宜模型就能做出来，前沿档不必跑）", "L1"
        if full_pass > 0:
            return "→ 便宜档 0 < fpr < 2/3：按契约只能给 L2 推定，要定死需补前沿档", "L2(推定)"
        return "→ 便宜档 0 分：级别由前沿档切 L2/L3/L4，去跑前沿档", None
    if full_pass <= qc.L4_CEIL:
        t = "L4"
    elif full_pass <= qc.L3_CEIL:
        t = "L3"
    else:
        t = "L2"
    short = "" if n_runs >= qc.FRONT_MIN_RUNS else (
        "；但有效 run 只有 %d < %d，只能算推定，补足才算实测" % (n_runs, qc.FRONT_MIN_RUNS))
    return "→ %s（ALE 刻度：≤10%% L4 / ≤30%% L3 / >30%% L2）%s" % (t, short), t


def frontier_model_notice(model):
    """现行模型无需提示；登记过的旧版照认，只有未登记型号不参与定级。
    `aliases` 是同一后端模型的网关计费别名，按登记名同等对待（见 qc.FRONTIER_RULERS 注释）。"""
    name = str(model or "").lower()

    def _hit(r):
        return name == r["model"] or name in {str(a).lower() for a in r.get("aliases") or ()}

    if name == codex_profile.MODEL:
        return "ℹ️  Codex 前沿跑分使用 n7_codex.py，由独立考场原卷重判、维护方签名后回填"
    current = qc.FRONTIER_RULERS[-1]
    if _hit(current):
        return ""
    registered = next((r for r in reversed(qc.FRONTIER_RULERS) if _hit(r)), None)
    if registered:
        return ("ℹ️  %s 已登记为 %s，qc 仍认可；同题有现行 %s 测量时优先现行版"
                % (model, registered["id"], current["model"]))
    return ("⚠️  %s 未登记为前沿档（现行 %s）：测量照记，但 qc 不拿它定级"
            % (model, current["model"]))


def canonical_model(model):
    """网关别名 → 登记名；认不出就原样返回。

    卡上 `measuredDifficulty.model` 的作用是「和哪条标尺比对」，不是「走了网关哪条计费路由」：
    写登记名，任何一版框架都认得；别名只在我们的网关里存在，写进去会让拿旧框架的人
    对不上标尺、把一次有效测量当成「未测」。原始名字另存 `gatewayModel`，要追计费路由能追到。
    """
    name = str(model or "").lower()
    for r in reversed(qc.FRONTIER_RULERS):
        if name in {str(a).lower() for a in r.get("aliases") or ()}:
            return r["model"]
    return model


def resolve_task(cfg, ident):
    """ident 可以是 task_id、或相对/绝对任务目录路径。

    宁可报错也不猜：空 ident、匹配不到、匹配到多条，一律退出并列出候选。
    原来空字符串会命中 `t.dir.endswith("")`（任何字符串都以空串结尾），静默测了排第一的任务——
    实测一次 `N7_TASK="$T"` 而 T 未赋值，难度体检被测到了一条无关任务上；同一 task_id
    出现在多个目录时也只取第一个。路径后缀匹配现在要求落在目录边界上。
    """
    ident = (ident or "").strip()
    if not ident:
        sys.exit("N7_TASK 为空：没指定要测哪条任务（多半是 shell 变量没赋值，"
                 "如 N7_TASK=\"$T\" 而 T 未定义）")
    if os.path.isdir(ident):
        if os.path.isfile(os.path.join(ident, "task_card.json")):
            return tasks.load_task(ident)
        sys.exit("N7_TASK 是目录但不是任务目录（缺 task_card.json）：%s" % ident)
    found = tasks.discover_tasks(cfg.tasks_dir)
    hits = [t for t in found if t.task_id == ident]
    if not hits:
        tail = os.sep + ident.strip(os.sep)
        hits = [t for t in found if t.dir.rstrip(os.sep).endswith(tail)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        sys.exit("N7_TASK=%r 匹配到 %d 条任务，不知道该测哪条——请改用任务目录的绝对路径：\n%s"
                 % (ident, len(hits), "\n".join("  - %s  %s" % (t.task_id, t.dir) for t in hits)))
    ids = "\n".join("  - %s" % t.task_id for t in found)
    sys.exit("找不到任务 %r。可选：\n%s" % (ident, ids))


def _frontier_model_notice_selftest():
    saved = qc.FRONTIER_RULERS
    qc.FRONTIER_RULERS = (
        {"id": "frontier-v1", "since": "2026-10-16", "model": "claude sonnet 5.5"},
        {"id": "frontier-test", "since": "2026-12-02", "model": "gpt-6.1-sol",
         "aliases": ("gpt-6.1-sol-满血版",)},
    )
    try:
        assert frontier_model_notice("GPT-6.1-SOL") == ""
        # 别名与登记名同一档：不报警、不提示「未登记」
        assert frontier_model_notice("gpt-6.1-sol-满血版") == ""
        old = frontier_model_notice("Claude Sonnet 5.5")
        assert old.startswith("ℹ️") and "仍认可" in old and "frontier-v1" in old
        assert "不拿它定级" not in old
        assert frontier_model_notice("Claude Sonnet 5.6").startswith("⚠️")
        assert frontier_model_notice("gpt-6.2-other").startswith("⚠️")
        # 登记别名不放开整个系列；非别名原样保留
        assert canonical_model("gpt-6.1-sol-满血版") == "gpt-6.1-sol"
        assert canonical_model("GPT-6.1-SOL-满血版") == "gpt-6.1-sol"
        assert canonical_model("gpt-6.1-sol") == "gpt-6.1-sol"
        assert canonical_model("claude sonnet 5.5") == "claude sonnet 5.5"
        assert canonical_model("gpt-6.2-other") == "gpt-6.2-other"
    finally:
        qc.FRONTIER_RULERS = saved
    print("[selftest] 前沿档提示：新版优先、已登记旧版仍认可、别名同档不报警、未登记型号不算",
          file=sys.stderr)


def _tier_hint_selftest():
    """分级提示对齐契约 §6.3 刻度：便宜档只切 L1，前沿档切 L2/L3/L4，跑数不足标推定。"""
    assert tier_hint("便宜档", 0.7, 10)[1] == "L1", "便宜档 ≥2/3 → L1（E1 就是这档，旧门槛表会误报不过）"
    assert tier_hint("便宜档", 2.0 / 3, 10)[1] == "L1", "正好 2/3 应算 L1"
    assert tier_hint("便宜档", 0.3, 10)[1] == "L2(推定)", "0<fpr<2/3 → L2 推定"
    assert tier_hint("便宜档", 0.0, 10)[1] is None, "便宜档 0 分 → 级别交给前沿档"
    assert tier_hint("前沿档", 0.10, 10)[1] == "L4", "≤10% → L4（H3 就是这档）"
    assert tier_hint("前沿档", 0.20, 10)[1] == "L3", "10–30% → L3"
    assert tier_hint("前沿档", 0.50, 10)[1] == "L2", ">30% → L2"
    assert "推定" in tier_hint("前沿档", 0.10, 3)[0], "前沿档跑数 <10 必须提示只能推定"
    print("[selftest] 分级提示：便宜档切 L1 / 前沿档切 L2L3L4 / 跑数不足标推定", file=sys.stderr)


# 真实测量开跑前必须显式给的环境变量。不给时框架照样能跑，但口径是错的：
# 11-16 一批里 4 组测量因此作废——没 source ~/ale-runtime/env.sh 时考生代码跑在产线解释器上
# （没有 xarray/sumo，照常记 0 分）；没给超时与 max_tokens 时实际 120 s / 16000，题面写的却是 600 s。
PREFLIGHT_TOOLSETS = ("python", "engine", "vision")   # 会调 run_python 的工具集


def preflight(mode, tools, env=None):
    """返回开跑前缺的设置（空表＝可以跑）。N7_ALLOW_DEFAULTS=1 可显式放行（只为复现旧口径）。"""
    env = os.environ if env is None else env
    miss = []
    if not env.get("ALE_LLM_MAX_TOKENS", "").strip():
        miss.append("ALE_LLM_MAX_TOKENS 未设（默认 16000，推理模型常写满；标准命令用 32000）")
    if mode == "agent" and tools in PREFLIGHT_TOOLSETS:
        if not env.get("ALE_RUN_PYTHON_TIMEOUT", "").strip():
            miss.append("ALE_RUN_PYTHON_TIMEOUT 未设（默认 120 s；标准命令用 600，题面按 600 s 写）")
        if (env.get("ALE_RUN_SANDBOX", "").strip().lower() or "sandbox-exec") == "sandbox-exec":
            for k in ("ALE_RUN_PYTHON", "ALE_RUN_RUNTIME"):
                if not env.get(k, "").strip():
                    miss.append("%s 未设（考生代码会跑在产线解释器上，没有考生软件；先 source ~/ale-runtime/env.sh）" % k)
    return miss


def _preflight_selftest():
    full = {"ALE_LLM_MAX_TOKENS": "32000", "ALE_RUN_PYTHON_TIMEOUT": "600",
            "ALE_RUN_PYTHON": "/x/py", "ALE_RUN_RUNTIME": "py3.12-sci-v3"}
    assert preflight("agent", "python", full) == [], "标准命令齐全应放行"
    assert len(preflight("agent", "python", {})) == 4, "什么都没设：四项都要报"
    assert len(preflight("agent", "python", {k: v for k, v in full.items() if k != "ALE_RUN_PYTHON_TIMEOUT"})) == 1
    docker = {"ALE_LLM_MAX_TOKENS": "32000", "ALE_RUN_PYTHON_TIMEOUT": "600", "ALE_RUN_SANDBOX": "docker"}
    assert preflight("agent", "python", docker) == [], "docker 后端不看宿主解释器变量"
    assert preflight("agent", "file", {"ALE_LLM_MAX_TOKENS": "32000"}) == [], "不跑代码的工具集不查超时与解释器"
    assert len(preflight("blind", "python", {})) == 1, "单发盲解只查 max_tokens"
    print("[selftest] 开跑前检查：缺 env.sh / 超时 / max_tokens 拒跑，docker 与非代码工具集不误拦", file=sys.stderr)


RESUME_KEYS = ("model", "toolset", "budget", "scorerVersion", "profile", "taskSHA256",
               "expectedResponseModel", "selectorConfig")


def _load_resume(path, task_id, entry, requested=None):
    """读 N7_OUT 里的半截结果，返回 (runs, errors, 已完成槽位数, 已花费, 结构化故障)。

    旧文件（2026-10-30 前）没有 `_faults`，返回空表；放弃的槽位数照样能从
    已完成槽位数 − 有效跑数 算出来，续跑会自动把它们补成有效跑。

    口径（model/toolset/budget/scorerVersion）任一项不同就拒绝续跑：拼起来的数字不可比。
    """
    with open(path, encoding="utf-8") as f:
        rep = json.load(f)
    if rep.get("task_id") != task_id:
        sys.exit("N7_RESUME：%s 是任务 %r 的结果，不是 %r" % (path, rep.get("task_id"), task_id))
    old = rep.get("entry") or {}
    diff = [k for k in RESUME_KEYS if old.get(k) != entry.get(k)]
    if diff:
        sys.exit("N7_RESUME：%s 的测量口径与本次不同（%s），不能拼接；换个 N7_OUT 重跑"
                 % (path, "、".join(diff)))
    runs = list(rep.get("_perRun") or [])
    slots = rep.get("_slotsDone", len(runs))
    if entry.get("expectedResponseModel"):
        expected = entry["expectedResponseModel"]
        if runs and (old.get("responseModel") != expected
                     or any(r.get("responseModel") != expected for r in runs)):
            sys.exit("N7_RESUME: missing or mismatched responseModel")
        if requested is not None and (rep.get("_runsRequested") != requested or len(runs) > requested):
            sys.exit("N7_RESUME: keep the original requested trial count")
        if not old.get("pilot") or old.get("nRuns") != len(runs) or type(slots) is not int or not slots >= len(runs):
            sys.exit("N7_RESUME: invalid pilot report")
    return (runs, list(rep.get("_errors") or []), int(slots), float(rep.get("_costRMB") or 0),
            list(rep.get("_faults") or []))


def _resume_selftest():
    """续跑只接同口径的半截结果；口径不同必须拒绝。"""
    import tempfile
    e = {"model": "m", "toolset": "agent-file-python", "budget": {"maxSteps": 20}, "scorerVersion": "1.0"}
    fd, p = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"task_id": "t", "entry": e, "_slotsDone": 3, "_costRMB": 1.5,
                       "_perRun": [{"score": 1.0, "passed": True}] * 2, "_errors": ["x"]}, f)
        runs, errs, done, c, faults = _load_resume(p, "t", dict(e))
        assert (len(runs), len(errs), done, c, faults) == (2, 1, 3, 1.5, []), "续跑应原样接回槽位/逐跑/花费"
        try:
            _load_resume(p, "t", {**e, "budget": {"maxSteps": 40}})
        except SystemExit:
            pass
        else:
            raise AssertionError("预算不同也被续跑了")
    finally:
        os.remove(p)
    print("[selftest] 续跑：同口径接回、口径不同拒绝", file=sys.stderr)


def _scorer_version(task):
    """本条测量该记哪个 scorerVersion，返回 (取用值, 卡上声明值)。

    优先级：`N7_SCORER_VERSION` 显式覆盖 > 任务卡 `evaluation.scorerVersion` > `"1.0"`。

    为什么必须取卡上的值：qc 的难度闸按「条目 sv == 卡上 sv」判断判分器有没有改版，
    不等就把这条测量当旧数字作废、级别降为「推定」。此前这里硬编码默认 `"1.0"`，于是凡
    `evaluation.scorerVersion` 不是字面 `"1.0"` 的题（如 H3 的 `h3-1.0`），一次真金白银的
    测量回填进卡当场被降级，而且只在「级别没变实测」这个弱信号上体现，极易漏掉。
    """
    card_sv = str(((task.card.get("evaluation") or {}).get("scorerVersion") or "")).strip()
    return (os.environ.get("N7_SCORER_VERSION") or card_sv or "1.0"), card_sv


def _scorer_version_selftest():
    """scorerVersion 取值优先级：卡上值 > 兜底 1.0；环境变量可显式覆盖。"""
    class _T:
        def __init__(self, sv):
            self.card = {"evaluation": {"scorerVersion": sv}} if sv is not None else {}

    saved = os.environ.pop("N7_SCORER_VERSION", None)
    try:
        assert _scorer_version(_T("h3-1.0")) == ("h3-1.0", "h3-1.0"), "应取卡上的 h3-1.0"
        assert _scorer_version(_T("  2.0  ")) == ("2.0", "2.0"), "卡上值应 strip"
        assert _scorer_version(_T(None)) == ("1.0", ""), "卡未声明 → 兜底 1.0 且回报空"
        assert _scorer_version(_T("")) == ("1.0", ""), "卡上为空 → 兜底 1.0"
        os.environ["N7_SCORER_VERSION"] = "forced-9"
        assert _scorer_version(_T("h3-1.0"))[0] == "forced-9", "环境变量应显式覆盖卡上值"
    finally:
        os.environ.pop("N7_SCORER_VERSION", None)
        if saved is not None:
            os.environ["N7_SCORER_VERSION"] = saved
    print("[selftest] scorerVersion：取卡上值 / 兜底 1.0 / 环境变量可覆盖", file=sys.stderr)


def _resolve_selftest(cfg):
    """resolve_task 的离线回归：空 / 不存在 / 多重匹配一律退出，唯一匹配才返回。"""
    import shutil
    import tempfile

    def exits(ident, c=cfg):
        try:
            resolve_task(c, ident)
            return False
        except SystemExit:
            return True

    found = tasks.discover_tasks(cfg.tasks_dir)
    assert found, "selftest 需要 ALE_TASKS_DIR 下至少有一条任务"
    t0 = found[0]
    assert exits(""), "空 N7_TASK 应报错退出"
    assert exits("   "), "空白 N7_TASK 应报错退出"
    assert exits("no-such-task-xyz"), "不存在的任务应报错退出"
    assert resolve_task(cfg, t0.task_id).dir == t0.dir, "唯一 task_id 应命中"
    assert resolve_task(cfg, t0.dir).dir == t0.dir, "任务目录路径应命中"
    tmp = tempfile.mkdtemp(prefix="n7_resolve_")
    try:
        for i in (1, 2):
            shutil.copytree(t0.dir, os.path.join(tmp, "copy%d" % i))

        class _Cfg:
            tasks_dir = tmp
        assert exits(t0.task_id, _Cfg), "同一 task_id 出现在两个目录应报错退出（不许静默取第一个）"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("[selftest] resolve_task：空/不存在/多重匹配均报错退出，唯一匹配命中", file=sys.stderr)


def archive_vision(task, entry):
    """只留存与本题同版的完整签名试测。原始签名保留，正式测量和用途不变。"""
    from n7_codex import tree_hash
    from pipeline import codex_runtime

    path = Path(task.dir) / "task_card.json"
    raw = path.read_text(encoding="utf-8")
    card = json.loads(raw)
    ev = card.get("evaluation") or {}
    tag = codex_runtime.task_tag(card)
    declared = ev.get("codexProfile")
    if (ev.get("visionRequired") is not True or frontier.not_for_grading(entry)
            or codex_profile.is_legacy(entry)
            or (declared is not None and codex_profile.canonical(declared) != codex_profile.runtime_profile(tag))
            or not codex_profile.valid_entry(entry, task.task_id, str(ev.get("scorerVersion")),
                                             vision=True, runtime=tag)
            or entry["nRuns"] < qc.FRONT_MIN_RUNS
            or codex_profile.verified_ruler(entry) != codex_profile.VISION_RULER
            or entry["taskSHA256"] != tree_hash(path.parent, task=True)):
        raise ValueError("看图试测不可归档，请核对任务版本、运行环境、签名及逐轮证据")
    meta = card.setdefault("元数据", {})
    if not isinstance(meta, dict) or not isinstance(meta.setdefault("看图试测", []), list):
        raise ValueError("元数据或看图试测格式不符，拒绝覆盖")
    records = meta["看图试测"]
    if entry in records:
        return False, "看图试测已归档"
    records.append(entry)
    path.write_text(json.dumps(card, ensure_ascii=False, indent=2)
                    + ("\n" if raw.endswith("\n") else ""), encoding="utf-8")
    task.card = card
    return True, "看图试测已存入元数据，定级和用途未变"


def write_card(task, entry):
    """把一条测量 entry 追加进 task_card.measuredDifficulty（§6.2：每次测量追加一条），
    并按卡上全部测量重算 `tier` 写回（契约 §3：tier 由 measuredDifficulty 机器派生）。

    只追加、不改旧条目；完全相同的 entry 已在卡上就不再追加（同一结果文件重复回填），
    但 tier 与重算结果不一致时照样刷新。nRuns=0（全是测量故障）不写：那不是一次测量。
    tier 用的就是 qc 的 `difficulty_tier`——qc 每次照旧按 measuredDifficulty 重算，卡上的值
    只作展示与统计，这里不另写一份定级逻辑。定不出级时写 null。
    返回 (卡片是否被改写, 说明)。
    """
    if frontier.not_for_card(entry):
        return False, "试测或提前筛退结果不可回填"
    if not entry.get("nRuns"):
        return False, "nRuns=0（全是测量故障），不回填"
    path = os.path.join(task.dir, "task_card.json")
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    card = json.loads(raw)
    md = card.get("measuredDifficulty")
    if md is None:
        md = card["measuredDifficulty"] = []
    if not isinstance(md, list):
        return False, "卡上 measuredDifficulty 不是数组，拒绝改写：%s" % path
    # 回填时再把 scorerVersion 对一遍：`--write-card --from <旧结果文件>` 会原样replay
    # 文件里存的 entry，而旧文件可能是修复前跑的（硬编码 "1.0"）。不同就**响亮地报**，
    # 不静默改——真有可能是判分器确实改版了，那该重测而不是替作者改数字。
    card_sv = str(((card.get("evaluation") or {}).get("scorerVersion") or "")).strip()
    ent_sv = str(entry.get("scorerVersion") or "").strip()
    if card_sv and ent_sv and ent_sv != card_sv:
        print("⚠️  本条测量 scorerVersion=%r 与卡上 %r 不一致：qc 会把它当「判分器已改版、"
              "旧数字作废」而降为推定。要么重测，要么确认判分器未变后用 "
              "N7_SCORER_VERSION=%s 重跑回填。" % (ent_sv, card_sv, card_sv), file=sys.stderr)
    appended = entry not in md
    if appended:
        md.append(entry)
    task.card = card
    ok, d = qc.difficulty_tier(task)
    tier = d.get("tier") if ok else None
    # §6.5 测试集只收实测 L2+：卡上是测试集、新算出来是 L1 或推定级 → 用途跟着改训练集。
    # 只降不升：训练集挪测试集还要看家族与溯源，由人决定。定不出级时不动。
    # 例外：本函数自己降的（元数据.用途自动降级 有记录），补测到实测 L2+ 时改回测试集。
    # 便宜档、前沿档分两次回填，先写的那条总会让 qc 给推定级，不改回就要人每次手动挪。
    purpose, _ = qc.task_purpose(task)
    meta = card.get("元数据") if isinstance(card.get("元数据"), dict) else None
    auto = bool(meta and meta.get("用途自动降级"))
    fit, why = qc.purpose_tier_ok(purpose, tier, d.get("级别来源")) if ok else (True, "")
    moved = ""
    if not fit:
        card["用途"] = "训练集"
        if d.get("级别来源") != "实测":   # 实测 L1 是定论，不留改回的口子
            card.setdefault("元数据", {})["用途自动降级"] = "%s %s" % (tier, d.get("级别来源"))
        moved = "；用途 测试集 → 训练集（%s %s）" % (tier, d.get("级别来源"))
        print("ℹ️  %s：卡上用途是测试集，但 qc 定级为 %s %s，测试集只收实测 L2 及以上，"
              "已改成训练集。补测到实测 L2+ 后 --write-card 会自动改回。"
              % (task.task_id, tier, d.get("级别来源")), file=sys.stderr)
    elif auto and purpose == "训练集" and ok and d.get("级别来源") == "实测":
        del meta["用途自动降级"]
        if tier in ("L2", "L3", "L4"):
            card["用途"] = "测试集"
            moved = "；用途 训练集 → 测试集（自动降级后补测到实测 %s）" % tier
            print("ℹ️  %s：用途曾因推定级被自动降为训练集，现补测到实测 %s，已改回测试集。"
                  % (task.task_id, tier), file=sys.stderr)
    if not appended and card.get("tier") == tier and not moved:
        return False, "完全相同的条目已在卡上、tier 已是 %s，跳过" % tier
    card["tier"] = tier
    with open(path, "w", encoding="utf-8") as f:   # 保持原文件是否带结尾换行，减少无关 diff
        f.write(json.dumps(card, ensure_ascii=False, indent=2) + ("\n" if raw.endswith("\n") else ""))
    return True, "%s；tier=%s%s%s" % (
        "已追加到 %s（第 %d 条）" % (path, len(md)) if appended else "条目已在卡上，只刷新 tier",
        tier if ok else "定不出（写 null）", "（%s）" % d.get("级别来源") if ok else "", moved)


def _write_card_selftest(task):
    """write_card 的离线回归：在临时副本上追加、去重、拒写 nRuns=0，原卡不动。"""
    import shutil
    import tempfile
    orig = open(os.path.join(task.dir, "task_card.json"), encoding="utf-8").read()
    tmp = tempfile.mkdtemp(prefix="n7_card_")
    try:
        d = os.path.join(tmp, "t")
        shutil.copytree(task.dir, d)
        t = tasks.load_task(d)
        n0 = len(t.card.get("measuredDifficulty") or [])
        e = {"model": "selftest", "nRuns": 2, "fullPassRate": 0.5, "meanScore": 0.5}
        assert write_card(t, e)[0], "首次回填应写入"
        assert not write_card(t, dict(e))[0], "相同条目应跳过"
        assert not write_card(t, {**e, "nRuns": 0})[0], "nRuns=0 不应写入"
        c = tasks.load_task(d).card
        md = c["measuredDifficulty"]
        assert len(md) == n0 + 1 and md[-1] == e, "卡上应恰好多一条且内容一致"
        ok, dd = qc.difficulty_tier(tasks.load_task(d))
        assert "tier" in c and c["tier"] == (dd.get("tier") if ok else None), \
            "卡上 tier 应等于 qc.difficulty_tier 的结果：%r vs %r" % (c.get("tier"), dd.get("tier"))

        # tier 跟着测量走：补一条前沿档 10 跑 2/10 → qc 定 L3，卡上同步成 L3
        sv = str((c.get("evaluation") or {}).get("scorerVersion") or "1.0")
        front = {"model": "Claude Sonnet 5.5", "toolset": "agent-file-python",
                 "budget": {"maxSteps": 30}, "scorerVersion": sv, "nRuns": 10,
                 "fullPassRate": 0.2, "meanScore": 0.6, "measuredAt": "2026-10-30"}
        assert write_card(t, front)[0]
        c = tasks.load_task(d).card
        assert c["tier"] == "L3" == qc.difficulty_tier(tasks.load_task(d))[1]["tier"], c.get("tier")
        # 卡上 tier 被手改过：重复回填同一条也要刷回派生值
        c["tier"] = "L1"
        with open(os.path.join(d, "task_card.json"), "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=2)
        t = tasks.load_task(d)
        assert write_card(t, dict(front))[0], "tier 与派生值不符时应刷新"
        c = tasks.load_task(d).card
        assert c["tier"] == "L3" and len(c["measuredDifficulty"]) == n0 + 2, c.get("tier")

        # 用途跟着定级走（§6.5）：测试集 + 实测 L3 不动；测试集 + L1 → 训练集；训练集不会被改回测试集
        def _set(**kv):
            cc = tasks.load_task(d).card
            cc.update(kv)
            with open(os.path.join(d, "task_card.json"), "w", encoding="utf-8") as f:
                json.dump(cc, f, ensure_ascii=False, indent=2)
        _set(用途="测试集")
        write_card(tasks.load_task(d), dict(front))
        assert tasks.load_task(d).card["用途"] == "测试集", "实测 L3 的测试集题不该被改"
        cheap = {"model": "glm-5.3-flash", "toolset": "agent-file-python", "budget": {"maxSteps": 20},
                 "scorerVersion": sv, "nRuns": 3, "fullPassRate": 1.0, "meanScore": 1.0, "measuredAt": "2026-11-11"}
        changed, msg = write_card(tasks.load_task(d), cheap)
        c = tasks.load_task(d).card
        assert changed and c["tier"] == "L1" and c["用途"] == "训练集" and "训练集" in msg, (c.get("用途"), msg)
        _set(用途="训练集", measuredDifficulty=c["measuredDifficulty"][:-1])
        write_card(tasks.load_task(d), dict(front))
        assert tasks.load_task(d).card["用途"] == "训练集", "训练集不该被自动改成测试集"
        # 推定级同样不许留在测试集：前沿档只有 3 跑 → L4 推定 → 训练集
        _set(用途="测试集", measuredDifficulty=c["measuredDifficulty"][:n0])
        write_card(tasks.load_task(d), {**front, "nRuns": 3, "fullPassRate": 0.0})
        c = tasks.load_task(d).card
        assert c["用途"] == "训练集", (c.get("tier"), c.get("用途"))
        assert c["元数据"].get("用途自动降级"), "推定级自动降级要留记录"
        # 自动降级后补测到实测 L2+ → 改回测试集（便宜档、前沿档分两次回填的常见顺序）
        _set(measuredDifficulty=c["measuredDifficulty"][:n0])
        write_card(tasks.load_task(d), {**front, "fullPassRate": 0.2})   # 只有前沿档 10 跑 2/10 → 实测 L3
        c = tasks.load_task(d).card
        assert c["用途"] == "测试集" and "用途自动降级" not in c["元数据"], (c.get("tier"), c.get("用途"))
        # 人手设的训练集（无自动降级记录）补测到实测 L3 仍不动
        _set(用途="训练集")
        write_card(tasks.load_task(d), {**front, "fullPassRate": 0.2, "measuredAt": "2026-11-23"})
        assert tasks.load_task(d).card["用途"] == "训练集", "人手设的训练集不该被改回测试集"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert open(os.path.join(task.dir, "task_card.json"), encoding="utf-8").read() == orig, "原卡被改了"
    print("[selftest] write_card：追加/去重/拒写 nRuns=0、tier 按 qc.difficulty_tier 回填与刷新、测试集定出 L1/推定级自动改训练集、自动降级后补测到实测 L2+ 改回，原卡未动",
          file=sys.stderr)


def _trace_base(cfg, task, mode):
    """每次测量的轨迹目录。默认放在 N7_OUT 旁边的 `<同名>_trace/`，没给 N7_OUT 就
    放 runs/n7-trace/<task>/<model>-<mode>/。设 N7_NO_TRACE=1 关掉（省磁盘）。

    留轨迹的理由：难度数字是入库门槛的依据，而原来只留 score —— 分数看着不对时
    既查不到喂了什么、也查不到它交了什么。轨迹含模型表现，**一律不进公开仓**。
    """
    if os.environ.get("N7_NO_TRACE") == "1":
        return ""
    explicit = os.environ.get("N7_TRACE_DIR")
    if explicit:
        return os.path.abspath(explicit)
    out = os.environ.get("N7_OUT")
    if out:
        return os.path.splitext(os.path.abspath(out))[0] + "_trace"
    return os.path.join(cfg.runs_dir, "n7-trace", task.task_id,
                        "%s-%s" % (os.environ.get("ALE_LLM_MODEL", "model"), mode))


def collect_runs(one, n_runs, st, fault_retry, max_abandoned, flush=None, before_call=None,
                 log=None, policy="fixed"):
    """凑够 `n_runs` 个**有效跑**为止（2026-10-30 起的 N7_RUNS 语义）。

    每个槽位先跑一次，是测量故障（finish_reason=length / 504 / 断流…）就补跑，最多
    `fault_retry` 次；补跑用尽仍是故障 → 该槽位**放弃、不算有效跑**，再开一个新槽位补上。
    原来放弃的槽位也占一个 N7_RUNS 名额，于是「N7_RUNS=10」常常只测出 9 跑，而前沿档要
    满 10 跑才算实测，只能手工把 N7_RUNS 调成 11 再续跑。

    `st` 是可续跑的状态（原地修改）：runs / errors / faults / slots_done。放弃的槽位数
    = slots_done − len(runs)，达到 `max_abandoned` 就停（多半是网关或题本身出了系统性问题，
    再跑只是烧钱），这时有效跑不足、结果标 _partial，调用方不许回填卡片。
    `one(tag)` 跑一次并返回逐跑结果；抛异常即测量故障（异常带 .info 就一并记下）。
    返回是否凑够。
    """
    log = log or (lambda m: print(m, file=sys.stderr))
    while len(st["runs"]) < n_runs:
        if n_runs == 10 and frontier.screen(st["runs"], policy):
            return False
        abandoned = st["slots_done"] - len(st["runs"])
        if abandoned >= max_abandoned:
            log("  ✗ 已放弃 %d 个槽位（上限 N7_MAX_ABANDONED=%d），停止：只凑到 %d/%d 个有效跑"
                % (abandoned, max_abandoned, len(st["runs"]), n_runs))
            return False
        slot = st["slots_done"] + 1
        label = "槽位%d（有效 %d/%d）" % (slot, len(st["runs"]), n_runs)
        got = False
        for attempt in range(fault_retry + 1):
            tag = "run%d" % slot if attempt == 0 else "run%d_retry%d" % (slot, attempt)
            if before_call:
                before_call()
            try:
                r = one(tag)
            except Exception as e:   # noqa: BLE001 网关 504 / 断流 / finish_reason=length 等 = 测量故障
                st["errors"].append("%s: %s: %s" % (tag, type(e).__name__, e))
                st["faults"].append({"slot": tag, "error": "%s: %s" % (type(e).__name__, e),
                                     **(getattr(e, "info", None) or {})})
                log("  %s%s  ✗ 测量故障：%s%s" % (label, "" if attempt == 0 else "(补跑%d)" % attempt, e,
                                                  "，补跑…" if attempt < fault_retry else "，补跑预算用尽"))
                continue
            r = dict(r, slot=tag)
            st["runs"].append(r)
            log("  %s%s  score=%.4f passed=%s 写出文件=%s%s"
                % (label, "" if attempt == 0 else "(补跑%d)" % attempt, r["score"], r["passed"],
                   r.get("写出文件数"),
                   "  步数=%s 协议噪声步=%s 工具标记步=%s" % (r.get("步数"), r.get("协议噪声步"),
                                                              r.get("工具标记步"))
                   if "步数" in r else ""))
            got = True
            break
        if not got:
            log("  %s  ✗ 补跑 %d 次仍全是测量故障，放弃（不算有效跑，另开槽位补）" % (label, fault_retry))
        st["slots_done"] = slot
        if flush:
            flush()
    return True


def noise_summary(runs, faults):
    """协议噪声计数（只计数、不改解析）：有效跑与故障跑分开合计，逐跑数字在 _perRun / _faults 里。"""
    def tot(rows):
        return {k: sum(int(x.get(k) or 0) for x in rows) for k in ("步数", "协议噪声步", "工具标记步")}
    return {"有效跑": tot(runs), "故障跑": tot(faults)}


def complete_report(rep):
    """结果文件是不是一次凑够了的测量（`--write-card` 只回填这种）。"""
    n = (rep.get("entry") or {}).get("nRuns") or 0
    return not rep.get("_partial") and n >= int(rep.get("_runsRequested") or 0) and n > 0


def _collect_selftest():
    """凑够 N 个有效跑：放弃的槽位另开补上、续跑接着补、放弃到上限就停且不算凑够。"""
    class Fault(RuntimeError):
        def __init__(self, m):
            super().__init__(m)
            self.info = {"步数": 7, "协议噪声步": 2, "工具标记步": 3, "故障步": 7}

    def scripted(outcomes):
        it = iter(outcomes)

        def one(tag):
            if next(it) == "F":
                raise Fault("第 7 步无有效产出")
            return {"score": 1.0, "passed": True, "写出文件数": 1, "步数": 5,
                    "协议噪声步": 1, "工具标记步": 1}
        return one

    quiet = lambda m: None  # noqa: E731
    # 槽位 2 连挂 2 次（fault_retry=1 → 放弃），另开槽位 4 补上：3 个有效跑、4 个槽位
    st = {"runs": [], "errors": [], "faults": [], "slots_done": 0}
    assert collect_runs(scripted("OFFOO"), 3, st, 1, 3, log=quiet)
    assert [r["slot"] for r in st["runs"]] == ["run1", "run3", "run4"], st["runs"]
    assert st["slots_done"] == 4 and len(st["errors"]) == 2, st
    assert st["faults"][0]["slot"] == "run2" and st["faults"][0]["故障步"] == 7, st["faults"]
    ns = noise_summary(st["runs"], st["faults"])
    assert ns == {"有效跑": {"步数": 15, "协议噪声步": 3, "工具标记步": 3},
                  "故障跑": {"步数": 14, "协议噪声步": 4, "工具标记步": 6}}, ns
    # 续跑：旧文件已有 1 个有效跑、2 个槽位（1 个放弃）→ 再补 2 个有效跑
    st = {"runs": [{"score": 1.0, "passed": True}], "errors": ["x"], "faults": [], "slots_done": 2}
    assert collect_runs(scripted("OO"), 3, st, 0, 3, log=quiet)
    assert len(st["runs"]) == 3 and st["slots_done"] == 4 and st["runs"][-1]["slot"] == "run4"
    # 已凑够的旧文件续跑：一跑都不发
    assert collect_runs(scripted(""), 3, st, 0, 3, log=quiet) and st["slots_done"] == 4
    # 全是故障：放弃到上限就停，不算凑够
    st = {"runs": [], "errors": [], "faults": [], "slots_done": 0}
    assert not collect_runs(scripted("F" * 99), 10, st, 2, 2, log=quiet)
    assert st["slots_done"] == 2 and len(st["errors"]) == 6 and not st["runs"]
    # 回填闸：半截 / 有效跑不足 都不回填
    assert complete_report({"entry": {"nRuns": 10}, "_partial": False, "_runsRequested": 10})
    assert not complete_report({"entry": {"nRuns": 9}, "_partial": False, "_runsRequested": 10}), \
        "旧语义下放弃一个槽位的结果（9/10）不许回填"
    assert not complete_report({"entry": {"nRuns": 10}, "_partial": True, "_runsRequested": 10})
    assert not complete_report({"entry": {"nRuns": 0}, "_partial": False, "_runsRequested": 0})
    print("[selftest] 凑够有效跑：放弃槽位另开补、续跑接着补、放弃到上限即停、半截不回填", file=sys.stderr)


def main():
    selftest = "--selftest" in sys.argv
    write = "--write-card" in sys.argv or os.environ.get("N7_WRITE_CARD") == "1"
    cfg = PipelineConfig()
    if "--from" in sys.argv:
        # 补填已有结果：python3 n7_run.py --write-card --from runs/n7/x.json（不触网、不花钱）
        i = sys.argv.index("--from")
        if not write or i + 1 >= len(sys.argv):
            sys.exit("用法：n7_run.py --write-card --from <N7_OUT 结果文件>")
        with open(sys.argv[i + 1], encoding="utf-8") as f:
            rep = json.load(f)
        entry = dict(rep["entry"])
        # 只有签名看图报告可进入下方的原卷重放与归档分支。write_card 仍拒写试测。
        archive = (codex_profile.has_vision(entry) and not frontier.not_for_grading(entry)
                   and not codex_profile.is_legacy(entry)
                   and entry.get("toolset") == codex_profile.TOOLSET
                   and codex_profile.verified_ruler(entry) == codex_profile.VISION_RULER)
        if (frontier.not_for_card(entry) and not archive) or rep.get("_screen"):
            sys.exit("试测或提前筛退结果不可回填")
        # 旧结果文件可能是 scorerVersion 修复前跑的（硬编码 "1.0"）。允许用
        # N7_SCORER_VERSION 显式重盖一次——必须人为确认"判分器真没改过"才该这么做，
        # 所以只认显式环境变量，绝不自动按卡上值悄悄改写别人的测量数字。
        forced = os.environ.get("N7_SCORER_VERSION")
        if entry.get("toolset") == codex_profile.TOOLSET or entry.get("model") == codex_profile.MODEL:
            from n7_codex import replay
            task = resolve_task(cfg, rep["task_id"])
            verified = replay(task, Path(sys.argv[i + 1]).resolve().parent)
            if "signature" in entry:
                signature_file = Path(sys.argv[i + 1]).resolve().parent / "signature.json"
                verified["entry"]["signature"] = json.loads(signature_file.read_text())
            if rep != verified or forced or not complete_report(verified):
                sys.exit("Codex 回填要求完整、可离线重判的同版本原始轮次")
            if archive:
                print(archive_vision(task, entry)[1], file=sys.stderr)
                return
        if forced and str(entry.get("scorerVersion") or "") != forced:
            print("· 按 N7_SCORER_VERSION 把本条 scorerVersion 由 %r 重盖为 %r"
                  % (entry.get("scorerVersion"), forced), file=sys.stderr)
            entry["scorerVersion"] = forced
        if not complete_report(rep):
            sys.exit("拒绝回填：%s 不是凑够了的测量（有效跑 %s / 请求 %s，_partial=%s）。"
                     "用同一个 N7_OUT 加 N7_RESUME=1 续跑补齐后再回填"
                     % (sys.argv[i + 1], entry.get("nRuns"), rep.get("_runsRequested"), rep.get("_partial")))
        print(write_card(resolve_task(cfg, rep["task_id"]), entry)[1], file=sys.stderr)
        return
    if selftest:
        cfg.llm.provider = "mock"   # 离线，不触网
        print("[selftest] provider=mock —— 只验证控制流，分数无意义", file=sys.stderr)

    if cfg.llm.provider == "mock" and not selftest:
        print("⚠️  provider=mock：这不是真实测量。真跑请设 ALE_LLM_PROVIDER=openai + ALE_LLM_MODEL",
              file=sys.stderr)

    # 默认 10 跑（原 3）。3 跑的满分率只能落在 0 / ⅓ / ⅔ / 1 四个值上，而 L1-L4 的门槛是
    # ≥2/3、(0,2/3)、=0、≤1/3——L2 的「0<满分率<2/3」只能由 ⅓ 这一个取值命中。实算误判率：
    # 真实满分率 0.5 的题在 n=3 下有 50% 概率被误标 L4，n=10 降到 17%。定级全靠这个数。
    n_runs = int(os.environ.get("N7_RUNS", "2" if selftest else "10"))
    if selftest:
        _resolve_selftest(cfg)
        _scorer_version_selftest()
        _tier_hint_selftest()
        _frontier_model_notice_selftest()
        _preflight_selftest()
        _resume_selftest()
        _collect_selftest()
    profile_id = os.getenv("N7_PROFILE", "") if not selftest else ""
    route = frontier.ROUTES.get(profile_id)
    policy = os.getenv("N7_POLICY", "fixed") if profile_id else "fixed"
    if (not selftest and cfg.llm.provider != "mock"
            and cfg.llm.model.strip().lower().startswith("gpt-6.1-sol")):
        sys.exit("6.1 网关已漂移，只保留历史结果；新试测请用 n7.py --list")
    if profile_id:
        if (not route or route.cli or route.model != cfg.llm.model or cfg.llm.provider != "openai"
                or not route.response or not cfg.llm.api_key or not os.getenv("ALE_LLM_API_BASE")
                or write or not os.getenv("N7_OUT") or not os.getenv("N7_TASK") or n_runs < 1
                or os.getenv("N7_NO_TRACE") == "1" or os.getenv("N7_TRACE_DIR")
                or os.getenv("N7_ALLOW_DEFAULTS") == "1" or os.getenv("N7_SCORER_VERSION")
                or os.getenv("N7_MODE") != "agent" or policy not in ("fixed", "reject4")
                or (policy == "reject4" and n_runs != 10)):
            sys.exit("网关试测必须通过 n7.py 选择正确的路由、任务和输出，显式配置网关，不可回填")
    if route:
        out = Path(os.environ["N7_OUT"]).resolve()
        if out.suffix != ".json" or out.exists() != (os.environ.get("N7_RESUME") == "1"):
            sys.exit("试测要求 .json 输出；已有输出必须显式续跑")
        task_path = Path(os.environ["N7_TASK"]).resolve()
        if not (task_path / "task_card.json").is_file() or not (task_path / "main.py").is_file():
            sys.exit("试测要求显式任务目录")
        if task_path == out or task_path in out.parents or out in task_path.parents:
            sys.exit("试测输出与任务目录必须分开")
        # flock follows the lifetime of this runner, including an interrupted run.
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.with_name(out.name + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit("试测输出正在被另一测量使用")
            resume = os.environ.get("N7_RESUME") == "1"
            trace = out.with_name(out.stem + "_trace")
            if out.exists() != resume or (not resume and trace.exists()):
                sys.exit("试测输出或轨迹已存在，不能覆盖")
            return run_measurement(cfg, write, selftest, n_runs, profile_id, route, policy)
    return run_measurement(cfg, write, selftest, n_runs, profile_id, route, policy)


def run_measurement(cfg, write, selftest, n_runs, profile_id, route, policy):
    task = resolve_task(cfg, os.environ.get("N7_TASK", DEFAULT_TASK))
    if selftest:
        _write_card_selftest(task)
    if write and cfg.llm.provider == "mock":
        sys.exit("--write-card 拒绝在 provider=mock 下回填：mock 分数不是测量")
    tier = os.environ.get("N7_TIER", "").strip()
    mode = os.environ.get("N7_MODE", "blind").strip()    # blind=单发盲解 / agent=多步带文件工具
    max_steps = int(os.environ.get("N7_MAX_STEPS", "20"))
    # agent 档工具集：python（默认，可跑代码，对齐 ALE 沙箱的 run_command）/ file（旧考法，仅对照）
    tools = os.environ.get("N7_TOOLS", "python").strip()
    if mode not in ("blind", "agent"):
        sys.exit("N7_MODE 只认 blind / agent，给的是 %r" % mode)
    if tools not in agentsolve.TOOLSETS:
        sys.exit("N7_TOOLS 只认 %s，给的是 %r" % (list(agentsolve.TOOLSETS), tools))
    if cfg.llm.provider != "mock":
        miss = preflight(mode, tools)
        if miss and os.environ.get("N7_ALLOW_DEFAULTS") == "1":
            print("⚠️  N7_ALLOW_DEFAULTS=1：带默认值跑，测量口径与标准命令不同：\n  " + "\n  ".join(miss),
                  file=sys.stderr)
        elif miss:
            sys.exit("拒跑：开跑前检查没过（标准命令见 docs/新增一条数据-playbook.md）：\n  " + "\n  ".join(miss)
                     + "\n确要复现旧口径时加 N7_ALLOW_DEFAULTS=1")
    client = llm.get_client(cfg.llm)
    if route:
        if (task.card.get("evaluation") or {}).get("visionRequired") and tools != "vision":
            sys.exit("视觉题需要 vision")
        if tools == "vision" and not vision.available():
            sys.exit("视觉试测要求产线解释器安装 Pillow")
        from n7_codex import tree_hash
        task_hash = tree_hash(Path(task.dir), task=True)
        client.expected_response = route.response
        from pipeline import pilot_receipt
        selector_config = {
            "policy": policy,
            "endpointSHA256": codex_profile.digest(cfg.llm.api_base.rstrip("/")),
            "stream": os.getenv("ALE_LLM_STREAM", "1") != "0",
            "requestTimeoutSeconds": int(os.getenv("ALE_LLM_TIMEOUT", "900")),
            "streamLineDeadlineSeconds": llm.pilot_stream_seconds() if os.getenv("ALE_LLM_STREAM", "1") != "0" else 0,
            "verifyReportedCompletionBudget": True,
            "requireReportedUsage": pilot_receipt.enabled(),
            "pythonTimeoutSeconds": int(os.environ["ALE_RUN_PYTHON_TIMEOUT"]),
            "sandbox": agentsolve.sandbox_backend(),
        }
        if selector_config["stream"]:
            frame_limit = llm.pilot_frame_limit()
            if frame_limit:
                selector_config["streamFrameLimit"] = frame_limit
        if selector_config["requireReportedUsage"] and os.getenv("ALE_LLM_RETRIES") != "1":
            sys.exit("逐次用量试测要求 ALE_LLM_RETRIES=1，防止自动重发")
        if selector_config["requireReportedUsage"]:
            field = os.getenv("ALE_PILOT_LIMIT_FIELD", "max_tokens")
            if field not in ("max_tokens", "max_completion_tokens"):
                sys.exit("ALE_PILOT_LIMIT_FIELD 只认 max_tokens 或 max_completion_tokens")
            selector_config["strictLimitField"] = field
            client.strict_limit_field = field
        if selector_config["sandbox"] == "docker":
            from pipeline import docker_sandbox
            selector_config.update(imageId=docker_sandbox.probe()["imageId"], memory=os.getenv("ALE_RUN_DOCKER_MEMORY", "2g"),
                                   cpus=os.getenv("ALE_RUN_DOCKER_CPUS", "2"), pids=os.getenv("ALE_RUN_DOCKER_PIDS", "256"),
                                   platform=os.getenv("ALE_RUN_DOCKER_PLATFORM", ""), grace=os.getenv("ALE_RUN_DOCKER_GRACE", "60"))
        else:
            py, read, path, _ = agentsolve.runtime()
            selector_config["runtimePathsSHA256"] = codex_profile.digest([os.path.realpath(py), read, path])
    cost = CostTracker()

    out = os.environ.get("N7_OUT")
    runs, errors, faults = [], [], []
    gap = float(os.environ.get("ALE_LLM_INTER_RUN_SLEEP", "0"))
    fault_retry = int(os.environ.get("N7_FAULT_RETRY", "2"))   # 每个槽位遇测量故障最多补跑几次
    # N7_RUNS 是要凑够的**有效跑**数；放弃的槽位另开补，最多放弃这么多个就停（防系统性故障烧钱）
    max_abandoned = int(os.environ.get("N7_MAX_ABANDONED", str(max(3, n_runs))))
    trace_base = _trace_base(cfg, task, mode)

    scorer_version, card_sv = _scorer_version(task)
    if not card_sv:
        print("⚠️  任务卡未声明 evaluation.scorerVersion，本条测量记为 %r；qc 的难度闸要求"
              "两者相等，建议先把卡补上再测" % scorer_version, file=sys.stderr)

    # 判分契约 §6.2 形状：model/toolset/budget/scorerVersion/nRuns 必须钉住
    def _entry():
        n_ok = len(runs)
        scores = [r["score"] for r in runs]
        return {
            # 记登记名（别名归一），原始名字只在与登记名不同时记进 gatewayModel：
            # 卡上的 model 要跨框架版本可读，网关计费路由是内部细节
            "model": canonical_model(cfg.llm.model),
            **({"profile": profile_id, "pilot": True, "taskSHA256": task_hash,
                "expectedResponseModel": route.response, "responseModel": runs[0]["responseModel"] if n_ok else None,
                "selectorConfig": selector_config}
               if route else {}),
            **({"gatewayModel": cfg.llm.model}
               if canonical_model(cfg.llm.model) != cfg.llm.model else {}),
            # 换工具数字就不可比（§6.2）：单发盲解 vs 多步带文件工具是两种考法
            "toolset": "single-shot-blind" if mode == "blind" else agentsolve.TOOLSETS[tools],
            "budget": {"maxSteps": 1 if mode == "blind" else max_steps,
                       "maxTokens": int(os.environ.get("ALE_LLM_MAX_TOKENS", "16000")),
                       "reasoningEffort": os.environ.get("ALE_LLM_REASONING_EFFORT", "") or None,
                       **({"temperature": cfg.llm.temperature}
                          if "ALE_LLM_TEMPERATURE" in os.environ else {}),
                       # 附件单文件读取上限也是「换了就不可比」的一项（§6.4）：材料被截断过
                       # 和材料完整，对考生是两道题。不记下来，两条测量就没法对照。
                       "inputLimit": agentsolve.PAGE_CHARS if (mode == "agent" and tools in ("python", "engine", "vision"))
                       else int(os.environ.get("ALE_N7_INPUT_LIMIT", "8000")),
                        "wallClockMin": None,
                        # 考生 run_python 的环境（解释器+可调软件）。None = 产线默认解释器、无外部软件
                        "runtime": agentsolve.runtime()[3],
                        # 看图考法的两个口径：显示长边上限、上下文保留张数（换了就不可比）
                        **({"vision": {"maxSide": vision.MAX_SIDE, "keepImages": vision.KEEP}}
                           if (mode == "agent" and tools == "vision") else {}),
                        # 步内重采样/标记失控早停（agentsolve.MARKUP_RESAMPLE、ALE_LLM_ABORT_MARKUP）：
                        # 只在开了时记，没开的测量 budget 与之前逐字节一致
                        **({"markupResample": agentsolve.MARKUP_RESAMPLE}
                           if (mode == "agent" and agentsolve.MARKUP_RESAMPLE) else {}),
                        **({"abortMarkup": int(os.environ["ALE_LLM_ABORT_MARKUP"])}
                           if int(os.environ.get("ALE_LLM_ABORT_MARKUP", "0") or 0) else {})},
            "scorerVersion": scorer_version,
            "nRuns": n_ok,
            "fullPassRate": round(sum(1 for r in runs if r["passed"]) / n_ok, 4) if n_ok else None,
            "meanScore": round(sum(scores) / n_ok, 4) if n_ok else None,
            "measuredAt": datetime.date.today().isoformat(),
        }

    # 断点续跑（N7_RESUME=1）：N7_OUT 里已有同一口径的逐跑结果就接着跑，不重花钱。
    # 每跑完一个槽位都落盘一次（_partial=true），进程被杀也只丢正在跑的那一次。
    slots_done, prev_cost = 0, 0.0
    previous_unpriced = []
    if os.environ.get("N7_RESUME") == "1" and out and os.path.isfile(out):
        runs, errors, slots_done, prev_cost, faults = _load_resume(out, task.task_id, _entry(), n_runs if route else None)
        if route:
            previous_unpriced = json.loads(Path(out).read_text()).get("_unpricedModels") or []
            if selector_config["requireReportedUsage"]:
                pilot_receipt.check_resume(trace_base, runs, slots_done, faults, errors)
        print("· 续跑：%s 里已有 %d 个槽位（有效 %d 跑、放弃 %d 个），从第 %d 个槽位接着补到 %d 个有效跑"
              % (out, slots_done, len(runs), slots_done - len(runs), slots_done + 1, n_runs),
              file=sys.stderr)
    if route:
        # Stop on the first new failed slot, not the first failure in the entire history.
        fault_retry = 0
        max_abandoned = slots_done - len(runs) + 1
    st = {"runs": runs, "errors": errors, "faults": faults, "slots_done": slots_done}

    def _report(partial):
        rep = {
            "task_id": task.task_id,
            "entry": _entry(),
            "_partial": partial,
            "_slotsDone": st["slots_done"],
            "_runsRequested": n_runs,
            "_abandonedSlots": st["slots_done"] - len(runs),
            "_maxAbandoned": max_abandoned,
            "_faultRetryBudget": fault_retry,
            "_perRun": runs,
            "_errors": errors,
            # 每次测量故障的结构化记录（槽位、走到第几步、噪声计数、留证文件名）
            "_faults": faults,
            # 协议噪声只计数、不改解析（改了新旧测量不可比）
            "_noise": noise_summary(runs, faults),
            "_traceDir": trace_base or "(未留轨迹，N7_NO_TRACE=1)",
            "_costRMB": round(prev_cost + cost.total(), 6),
            "_unpricedModels": sorted(set(previous_unpriced).union(cost.unpriced_models())),
        }
        return rep

    def _flush(partial, rep=None):
        if not out:
            return
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(rep or _report(partial), ensure_ascii=False, indent=2))
        os.replace(tmp, out)

    def _one(tag):
        td = os.path.join(trace_base, tag) if trace_base else None
        # An interrupted call may have traces but no checkpoint. Keep those traces separate.
        if route and os.path.lexists(td):
            i, original = 1, td
            while os.path.lexists(td):
                td = "%s_restart%d" % (original, i)
                i += 1
        if route:
            client.response_model = None  # attestation must come from this slot, not a prior success
        if mode == "agent":
            _, r = agentsolve.agent_solve(task, client, cost, max_steps, trace_dir=td, tools=tools)
        else:
            _, r = qc.n7_blind_solve(task, client, cost, trace_dir=td)
        if route:
            if client.response_model != route.response:
                raise llm.GatewayMeasurementFault("试测没有可核验的实际模型响应")
            if tree_hash(Path(task.dir), task=True) != task_hash:
                raise RuntimeError("任务内容在试测中改变；该槽位隔离，不可续拼")
            r["responseModel"] = client.response_model
            if selector_config["requireReportedUsage"]:
                r["usageSHA256"] = pilot_receipt.usage_digest(td, r)
        return r

    slept = [False]   # 控制跑间 gap：除第一次外，每次真实调用前留白

    def _sleep_between():
        if slept[0] and gap:
            time.sleep(gap)   # 跑间留白，躲限流严的模型（如 gpt-5.5）的突发 429
        slept[0] = True

    # 首次试测在请求前就留断点；首槽中断也可恢复且保留半截轨迹。
    if route and os.environ.get("N7_RESUME") != "1":
        _flush(True)
    # 补跑不改 maxSteps/maxTokens，口径不变；每个槽位跑完都落盘（_partial=true 直到凑够）
    done = collect_runs(_one, n_runs, st, fault_retry, max_abandoned,
                        flush=lambda: _flush(partial=len(runs) < n_runs), before_call=_sleep_between, policy=policy)

    report = _report(partial=not done)
    decision = frontier.screen(runs, policy)
    if decision:
        report["_screen"] = decision
        _flush(True, report)
        print("筛退，不回填：", decision, file=sys.stderr)
        return
    entry = report["entry"]
    n_ok, full_pass, mean_score = entry["nRuns"], entry["fullPassRate"], entry["meanScore"]

    # 门槛判定（§6.3）—— 只在给了 N7_TIER 时判
    if route:
        print("候选试测不参与定级或回填", file=sys.stderr)
    elif tier in TIERS and full_pass is not None:
        hint, points_to = tier_hint(tier, full_pass, n_ok)
        report["_tierHint"] = {"tier": tier, "fullPassRate": full_pass,
                               "nRuns": n_ok, "指向": points_to}
        print("\n分级提示[%s] fullPassRate=%.4f（%d 跑）%s"
              "\n（难度是标签不是门槛；最终 tier 由 qc 按卡上 measuredDifficulty 重算）"
              % (tier, full_pass, n_ok, hint), file=sys.stderr)
    elif tier and tier not in TIERS:
        print("⚠️  N7_TIER=%r 不认识，只认 便宜档/前沿档" % tier, file=sys.stderr)
    # 契约 §6.3.1：便宜档名单任选；前沿档新版优先，已登记的旧版仍可用于定级。
    m = str(entry.get("model", "")).lower()
    if tier == "便宜档" and m not in qc.CHEAP_MODELS:
        print("⚠️  %s 不在便宜档名单 %s 里：测量照记，但 qc 不拿它定级"
              % (entry.get("model"), sorted(qc.CHEAP_MODELS)), file=sys.stderr)
    elif tier == "前沿档" and not route:
        notice = frontier_model_notice(entry.get("model"))
        if notice:
            print(notice, file=sys.stderr)

    if out:
        _flush(False, report)
        print("\n已写入 %s" % out, file=sys.stderr)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))

    print("\nnRuns=%d(请求%d) fullPassRate=%s meanScore=%s 成本RMB=%s%s%s"
          % (n_ok, n_runs, full_pass, mean_score, "未计价" if report["_unpricedModels"] else report["_costRMB"],
             "  ⚠️有%d次测量故障" % len(errors) if errors else "",
             "（放弃 %d 个槽位，已另开补齐）" % report["_abandonedSlots"]
             if report["_abandonedSlots"] and done else ""), file=sys.stderr)
    if not done and route and selector_config["requireReportedUsage"]:
        print("试测中断，保留所有槽位。请先核对用量与故障记录，不自动补跑。", file=sys.stderr)
    elif not done:
        print("⚠️  只凑到 %d/%d 个有效跑（放弃槽位达上限 %d），结果标 _partial；"
              "查清故障后用同一个 N7_OUT 加 N7_RESUME=1 续跑补齐" % (n_ok, n_runs, max_abandoned),
              file=sys.stderr)
    if write:
        if complete_report(report):
            print("回填卡片：%s" % write_card(task, entry)[1], file=sys.stderr)
        else:
            print("回填卡片：跳过——有效跑 %d < 请求 %d，不写半截测量" % (n_ok, n_runs), file=sys.stderr)
    if not done:
        sys.exit(3)


if __name__ == "__main__":
    main()
