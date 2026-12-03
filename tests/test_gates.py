#!/usr/bin/env python3
"""难度分级 / 用途闸门 / 大模型判分多数票 的单元自测（纯函数，不触网、不花钱）。

为什么要有：2026-10-14 口径变更把「难度门槛」改成「难度标签」、把 §7 的 scoringBasis
闸门按 `用途` 拆开、给大模型判分项的「判分两次必须一致」开了多数票例外。这三处都是
**判定逻辑**，错了的后果是静默的 —— 水题被当成 L4、训练集闸门把测试集也放宽了、
不稳定的判分器被当成稳定。qc --all 只覆盖 tasks/ 里实际存在的那几种组合，
分级函数的边界（2/3、1/3、擦线、单发不算、判分器改版）一条都碰不到，所以单独写。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pipeline import qc  # noqa: E402

FAILURES = []


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        FAILURES.append(label)


class FakeTask:
    """difficulty_tier / task_purpose 只读 task.card 与 task.task_id，不碰磁盘。"""

    def __init__(self, card, task_id="fake-001"):
        self.card = card
        self.task_id = task_id
        self.dir = os.path.join(ROOT, "tasks", "_demo")


def md(model, fpr, n=3, toolset="agent-file-python", sv="1.0", at="2026-10-14"):
    return {"model": model, "toolset": toolset, "budget": {"maxSteps": 20},
            "scorerVersion": sv, "nRuns": n, "fullPassRate": fpr,
            "meanScore": 0.5, "measuredAt": at}


def card(entries, sv="1.0", **extra):
    return {"evaluation": {"scorerVersion": sv}, "measuredDifficulty": entries, **extra}


def tier_of(entries, **kw):
    ok, d = qc.difficulty_tier(FakeTask(card(entries, **kw)))
    return ok, d.get("tier"), d.get("级别来源"), d


def test_tiers():
    print("难度分级（契约 §6.3 第二版：便宜档只认 L1，前沿档按 ALE 刻度切）")
    CHEAP, FRONT = "glm-5.3-flash", "Claude Sonnet 5.5"

    ok, t, src, _ = tier_of([md(CHEAP, 1.0)])
    check((ok, t, src) == (True, "L1", "实测"), "便宜档 fpr=1.0 → L1 实测（前沿档不必跑）")

    ok, t, src, d = tier_of([md(CHEAP, 1.0 / 3)])
    check((ok, t, src) == (True, "L2", "推定") and d.get("待补"),
          "便宜档 fpr=1/3、缺前沿档 → L2 推定（便宜档不再单独定 L2）")

    ok, t, src, d = tier_of([md(CHEAP, 2.0 / 3)])
    check((ok, t, src) == (True, "L1", "推定") and d.get("待补"),
          "便宜档 fpr 正落在 L1|L2 边界 2/3 且 nRuns=3 → L1 但降为推定级、带待补")

    ok, t, src, _ = tier_of([md(CHEAP, 2.0 / 3, n=6)])
    check((ok, t, src) == (True, "L1", "实测"), "同上但补到 6 跑 → L1 实测")

    ok, t, src, _ = tier_of([md(CHEAP, 0.0), md(FRONT, 0.8, n=10)])
    check((ok, t, src) == (True, "L2", "实测"), "便宜档 0 + 前沿档 80% > 30% → L2（≈ ALE 最易层）")

    ok, t, src, _ = tier_of([md(CHEAP, 1.0 / 3), md(FRONT, 0.2, n=10)])
    check((ok, t, src) == (True, "L3", "实测"), "前沿档 20%（10%–30%）→ L3，便宜档非 0 也不挡")

    ok, t, src, _ = tier_of([md(CHEAP, 0.0), md(FRONT, 0.3, n=10)])
    check((ok, t, src) == (True, "L3", "实测"), "前沿档正好 30% → L3（边界含）")

    ok, t, src, _ = tier_of([md(CHEAP, 0.0), md(FRONT, 0.1, n=10)])
    check((ok, t, src) == (True, "L4", "实测"), "前沿档正好 10% → L4（边界含）")

    ok, t, src, d = tier_of([md(CHEAP, 0.0), md(FRONT, 0.0, n=3)])
    check((ok, t, src) == (True, "L4", "推定") and "nRuns" in str(d.get("待补")),
          "前沿档只有 3 跑 → 照给 L4 但降推定、要求补到 10 跑")

    ok, t, src, d = tier_of([md(CHEAP, 0.0)])
    check((ok, t, src) == (True, "L3+", "推定"),
          "便宜档 0、缺前沿档 → 推定级 L3+（不是未测）")

    # 只有前沿档（2026-10-23）：冲 L3/L4 的新题跳过便宜档
    ok, t, src, _ = tier_of([md(FRONT, 0.0, n=10)])
    check((ok, t, src) == (True, "L4", "实测"), "只有前沿档 0/10 → L4 实测（便宜档不会强过前沿档）")

    ok, t, src, _ = tier_of([md(FRONT, 0.2, n=10)])
    check((ok, t, src) == (True, "L3", "实测"), "只有前沿档 20% → L3 实测")

    ok, t, src, d = tier_of([md(FRONT, 0.9, n=10)])
    check((ok, t, src) == (True, "L2", "推定") and "便宜档" in str(d.get("待补")),
          "只有前沿档 90% → 推定 L2，提示补便宜档切 L1|L2")

    ok, t, src, d = tier_of([md(FRONT, 0.0, n=3)])
    check((ok, t, src) == (True, "L4", "推定") and "nRuns" in str(d.get("待补")),
          "只有前沿档且不足 10 跑 → 推定")


def test_tier_rejects():
    print("难度分级：不算数的测量条目（三条规矩一个字没放松）")
    CHEAP, FRONT = "glm-5.3-flash", "Claude Sonnet 5.5"

    ok, t, _, d = tier_of([])
    check((ok, t) == (False, None) and "未测" in d["说明"], "measuredDifficulty 为空 → 未测，定不出级")

    ok, t, _, d = tier_of([md(CHEAP, 0.0, toolset="single-shot-blind")])
    check((ok, t) == (False, None) and "单发" in str(d), "只有单发盲解 → 定不出级（§6.3 只认 agent 档）")

    ok, t, _, d = tier_of([md(CHEAP, 0.0, sv="1.0")], sv="1.1")
    check((ok, t) == (False, None) and "改版" in str(d), "判分器已改版（1.0 vs 1.1）→ 旧数字作废")

    bad = md(CHEAP, 0.0)
    bad.pop("budget")
    ok, t, _, _ = tier_of([bad])
    check((ok, t) == (False, None), "条目缺 budget → 不算数（换预算就不可比，§6.2）")

    ok, t, _, _ = tier_of([md(CHEAP, 0.0), md(FRONT, 0.0, n=10, sv="0.9")])
    check((ok, t) == (True, "L3+"), "前沿档是旧判分器版本 → 只当缺前沿档，退推定级 L3+")

    ok, t, _, d = tier_of([md(CHEAP, 0.0, at="2026-10-01"), md(CHEAP, 1.0, at="2026-10-14")])
    check((ok, t) == (True, "L1"), "同档多次测量取 measuredAt 最近的一条")

    ok, t, src, d = tier_of([md(CHEAP, 0.0, toolset="agent-file-tools")])
    check((ok, t, src) == (True, "L3+", "推定") and "旧考法" in str(d.get("待补")),
          "只有旧考法 agent-file-tools（不能跑代码）→ 照样定级但降推定、提示重测")

    ok, t, src, _ = tier_of([md(CHEAP, 1.0, toolset="agent-file-python", at="2026-10-01"),
                             md(CHEAP, 0.0, toolset="agent-file-tools", at="2026-10-14")])
    check((ok, t, src) == (True, "L1", "实测"),
          "现行考法与旧考法并存 → 优先现行考法（哪怕旧考法更新）")

    ok, t, src, d = tier_of([md(CHEAP, 0.0), md(FRONT, 0.0, n=10, toolset="agent-file-tools")])
    check((ok, t, src) == (True, "L4", "推定") and "前沿档" in str(d.get("待补")),
          "前沿档是旧考法 → L4 但降推定")

    # 看图考法 agent-file-vision（2026-11-05）
    ok, t, src, _ = tier_of([md(CHEAP, 0.0, toolset="agent-file-vision"),
                             md(FRONT, 0.2, n=10, toolset="agent-file-vision")])
    check((ok, t, src) == (True, "L3", "实测"), "两档都是看图考法 → 与 python 档同等定级（L3 实测）")
    vis = {"evaluation": {"scorerVersion": "1.0", "visionRequired": True}}
    ok, d = qc.difficulty_tier(FakeTask({**vis, "measuredDifficulty": [
        md(CHEAP, 0.0), md(FRONT, 0.0, n=10)]}))
    check(ok and d.get("tier") == "L4" and d.get("级别来源") == "推定" and "看图" in str(d.get("待补")),
          "visionRequired 的题只有 python 档测量 → L4 降推定、提示按看图考法重测")
    ok, d = qc.difficulty_tier(FakeTask({**vis, "measuredDifficulty": [
        md(CHEAP, 0.0), md(FRONT, 0.0, n=10, at="2026-11-10"),
        md(FRONT, 0.3, n=10, toolset="agent-file-vision", at="2026-11-05")]}))
    check(ok and d.get("tier") == "L3" and d.get("级别来源") == "实测"
          and d["前沿档"].get("toolset") == "agent-file-vision",
          "visionRequired 的题看图档与 python 档并存 → 优先看图档（哪怕 python 档更新）")
    ok, d = qc.difficulty_tier(FakeTask({**vis, "measuredDifficulty": [md(CHEAP, 1.0)]}))
    check(ok and d.get("tier") == "L1" and d.get("级别来源") == "实测",
          "visionRequired 的题便宜档不看图都满分 → L1 照给实测（看图只会更容易）")

    # 外部 agent 测量 external:<agent>（2026-11-11，§6.3 校准附注 6）
    ok, d = qc.difficulty_tier(FakeTask({**vis, "measuredDifficulty": [
        md(FRONT, 0.0, n=10, toolset="external:zulu")]}))
    check(ok and d.get("tier") == "L4" and d.get("级别来源") == "推定"
          and "外部 agent" in str(d.get("待补")) and "看图" not in str(d.get("待补")),
          "只有外部 agent 前沿档 → 照常定 L4、降推定，不重复提示看图")
    ok, d = qc.difficulty_tier(FakeTask({**vis, "measuredDifficulty": [
        md(CHEAP, 0.0, toolset="agent-file-vision"), md(FRONT, 0.3, n=10, toolset="agent-file-vision", at="2026-11-01"),
        md(FRONT, 0.0, n=10, toolset="external:zulu", at="2026-11-10")]}))
    check(ok and d["前沿档"].get("toolset") == "agent-file-vision" and d.get("级别来源") == "实测",
          "我们的考法与外部 agent 并存 → 优先我们的考法（哪怕外部更新）")
    ok, _, _, d = tier_of([md(FRONT, 0.0, n=10, toolset="external:")])
    check(ok and d.get("级别来源") == "推定", "toolset 只写 external: 也按外部处理，降推定")
    ok, _, _, d = tier_of([md(FRONT, 0.0, n=10, toolset="zulu")])
    check(not ok, "toolset 写成裸 agent 名（没有 external: 前缀）→ 不认，定不出级")


def test_rulers():
    print("考生模型（契约 §6.3.1）：便宜档名单任选且合并跑数，前沿档按版本、老题退回旧版")
    GLM, DS, ERNIE, FRONT = "GLM-5.3-Flash", "DeepSeek-V4.1-Flash", "ERNIE-5.5-Flash-Preview", "Claude Sonnet 5.5"

    ok, t, src, _ = tier_of([md(DS, 1.0)])
    check((ok, t, src) == (True, "L1", "实测"), "只有 DeepSeek 便宜档 3/3 → L1 实测（名单内任选）")

    ok, t, _, d = tier_of([md(GLM, 2.0 / 3), md(DS, 1.0 / 3)])
    check((ok, t) == (True, "L2") and d["便宜档"]["nRuns"] == 6 and d["便宜档"]["fullPassRate"] == 0.5,
          "GLM 2/3 + DeepSeek 1/3 → 合并 3/6=0.5 → 非 L1（不许挑满分的那条）")

    ok, t, _, d = tier_of([md(GLM, 0.0), md(ERNIE, 1.0), md(DS, 1.0)])
    check((ok, t) == (True, "L1") and d["便宜档"]["nRuns"] == 9, "三个便宜模型 6/9 → 合并 2/3 → L1")

    ok, t, _, d = tier_of([md(GLM, 0.0, at="2026-10-01"), md(GLM, 1.0, at="2026-11-01"), md(DS, 1.0)])
    check((ok, t) == (True, "L1") and d["便宜档"]["nRuns"] == 6, "同一模型多条只取最近一条再合并")

    ok, t, src, d = tier_of([md(GLM, 1.0, toolset="agent-file-tools"), md(DS, 0.0)])
    check((ok, t, src) == (True, "L3+", "推定") and d["便宜档"]["nRuns"] == 3,
          "旧考法与现行考法不合并，只用现行考法那组")

    ok, t, _, _ = tier_of([md("kimi-k3", 1.0)])
    check((ok, t) == (False, None), "不在便宜档名单里的模型 → 不参与定级")

    saved = qc.FRONTIER_RULERS
    qc.FRONTIER_RULERS = saved + ({"id": "frontier-test", "since": "2026-11-16", "model": "gpt-6.1-sol",
                                   "aliases": ("gpt-6.1-sol-满血版",)},)
    try:
        ok, t, _, d = tier_of([md(GLM, 0.0), md(FRONT, 0.0, n=10)])
        check((ok, t) == (True, "L4") and d["前沿档"]["前沿档版本"] == "frontier-v1",
              "老题只有旧前沿档 → 照认 L4，明细记 frontier-v1")
        ok, t, _, d = tier_of([md(GLM, 0.0), md(FRONT, 0.0, n=10, at="2026-11-20"),
                               md("gpt-6.1-sol", 0.5, n=10, at="2026-11-01")])
        check((ok, t) == (True, "L2") and d["前沿档"]["前沿档版本"] == "frontier-test",
              "新旧前沿档并存 → 用现行那个（哪怕旧的那条更新）")
        ok, t, src, d = tier_of([md("GPT-6.1-SOL", 0.2, n=10, at="2026-11-01")])
        check((ok, t, src) == (True, "L3", "实测") and d["前沿档"]["前沿档版本"] == "frontier-test",
              "登记后认可此前 GPT 测量（大小写匹配、不要求重跑、只有前沿档也可定级）")
        ok, t, src, d = tier_of([md("gpt-6.1-sol-满血版", 0.2, n=10, at="2026-11-01")])
        check((ok, t, src) == (True, "L3", "实测") and d["前沿档"]["前沿档版本"] == "frontier-test",
              "登记名的显式别名（同一后端模型）照认，不单开一档")
        ok, t, src, d = tier_of([md(FRONT, 0.0, n=10), md("gpt-6.1-sol", 0.0, n=3)])
        check((ok, t, src) == (True, "L4", "推定") and d["前沿档"]["前沿档版本"] == "frontier-test",
              "新版不足10跑 → 推定，不挑旧版10跑冒充新版实测")
        ok, t, src, d = tier_of([md(FRONT, 0.0, n=10, sv="1.1"),
                                 md("gpt-6.1-sol", 0.5, n=10, sv="1.0")], sv="1.1")
        check((ok, t, src) == (True, "L4", "实测") and d["前沿档"]["前沿档版本"] == "frontier-v1",
              "GPT判分器版本失效 → 仍认可当前版本Sonnet，不改写旧测量")
        ok, t, _, d = tier_of([md(GLM, 0.0), md("gpt-6.2-other", 0.0, n=10)])
        check((ok, t) == (True, "L3+") and "缺" in d["前沿档"],
              "登记一个GPT不等于放开整个系列：其他型号仍不参与定级")
        ok, t, _, d = tier_of([md(FRONT, 0.0, n=10, sv="1.0")], sv="1.1")
        check((ok, t) == (False, None) and "改版" in str(d), "前沿档缺测时报「改版」而不是「未测」")
    finally:
        qc.FRONTIER_RULERS = saved

    # 2026-12-02 登记 frontier-v2：现行前沿档就是它，v1 必须还在、可回退
    ids = [r["id"] for r in qc.FRONTIER_RULERS]
    check(ids[-2:] == ["frontier-v1", "frontier-v2"] and qc.FRONTIER_MODEL == "gpt-6.1-sol",
          "现行前沿档是 frontier-v2=gpt-6.1-sol，frontier-v1 保留供老题回退")


def test_purpose():
    print("§7 用途：训练集放宽 / 测试集严格 / 漏填按严的来")
    check(qc.task_purpose(FakeTask({})) == ("测试集", False),
          "未声明 用途 → 按测试集严判，且标出「未声明」")
    check(qc.task_purpose(FakeTask({"用途": "训练集"})) == ("训练集", True), "声明训练集 → 训练集")
    check(qc.task_purpose(FakeTask({"用途": "瞎写"})) == ("测试集", False),
          "用途 取值非法 → 不静默接受，按测试集严判")
    check(qc.purpose_tier_ok("测试集", "L1", "实测")[0] is False, "§6.5 测试集 + L1 → 不相符")
    check(qc.purpose_tier_ok("测试集", "L3+", "推定")[0] is False, "§6.5 测试集 + 推定级 → 不相符")
    check(qc.purpose_tier_ok("测试集", "L2", "实测") == (True, ""), "§6.5 测试集 + 实测 L2 → 相符")
    check(qc.purpose_tier_ok("训练集", "L1", "实测") == (True, ""), "§6.5 训练集不限级别")


def test_majority_repro():
    """大模型判分项的「多数票稳定」（§9.4 例外）。stub 掉 harness，不真跑判分器。"""
    print("§9.4 大模型判分：判分两次一致 → 多数票稳定")

    class R:
        def __init__(self, s):
            self.score, self.fault = s, ""

    def stub(seq):
        box = {"i": -1}

        def _ev(task, wd):
            box["i"] += 1
            return R(seq[box["i"] % len(seq)])
        return _ev

    orig = (qc.harness.setup_env, qc.harness.golden_solver, qc.harness.evaluate)
    qc.harness.setup_env = lambda *a, **k: None
    qc.harness.golden_solver = lambda *a, **k: None
    try:
        qc.harness.evaluate = stub([0.8, 0.9])
        ok, d = qc._check_reproducible(FakeTask({}))
        check(not ok and len(d["score"]) == 2,
              "纯代码判分两判不同分 → 不通过（这道闸门对代码判分原样保留）")

        qc.harness.evaluate = stub([0.8, 0.8])
        ok, _ = qc._check_reproducible(FakeTask({}))
        check(ok, "纯代码判分两判同分 → 通过")

        llm = {"evaluation": {"llmJudged": True}}
        qc.harness.evaluate = stub([0.8, 0.9, 0.8])
        ok, d = qc._check_reproducible(FakeTask(llm))
        check(ok and d["票数"] == 2 and len(d["score"]) == 3,
              "大模型判分 3 判 2 胜 → 通过（旧闸门会在这里把它判成不合格）")

        qc.harness.evaluate = stub([0.1, 0.5, 0.9])
        ok, _ = qc._check_reproducible(FakeTask(llm))
        check(not ok, "大模型判分 3 判全不同 → 仍不通过（放宽的是判据、不是纪律）")
    finally:
        qc.harness.setup_env, qc.harness.golden_solver, qc.harness.evaluate = orig


def test_source():
    """§3 材料来源两轴：不猜、已声明严查、未声明只记账不阻断、兼容早期键名。"""
    print("\n[材料来源]")
    # 未声明（无字段 / 非 dict / 枚举非法）一律记 未声明，且**本项不阻断**
    for bad in ({}, {"材料来源": "B类"}, {"材料来源": {"class": "B"}}):
        src, gen, declared = qc.task_source(FakeTask(bad))
        check((src, gen, declared) == ("未声明", "", False), "未声明不猜：%r → 未声明" % (bad,))
        ok, _ = qc._check_source_evidence(FakeTask(bad))
        check(ok, "未声明只记账不阻断：%r → 本项通过" % (bad,))
    # 兼容早期键名 sourceClass（E1 写法）
    src, _, _ = qc.task_source(FakeTask({"材料来源": {"sourceClass": "real_public"}}))
    check(src == "real_public", "兼容早期键名 sourceClass")
    # 合成类：生成方式必填，不要求 license/doi
    ok, d = qc._check_source_evidence(FakeTask({"材料来源": {"class": "synthetic"}}))
    check(not ok and any("生成方式" in x for x in d), "synthetic 缺生成方式 → 不通过")
    ok, _ = qc._check_source_evidence(FakeTask(
        {"材料来源": {"class": "synthetic", "生成方式": "pipeline_auto"}}))
    check(ok, "synthetic + pipeline_auto → 通过（不要求 license/doi）")
    # 真实源：dataset/license/抓取日期 + doi|url 齐了才过
    full = {"class": "real_public", "生成方式": "handmade", "dataset": "X",
            "license": "CC0-1.0", "抓取日期": "2026-10-19", "url": "https://example.org/x"}
    ok, _ = qc._check_source_evidence(FakeTask({"材料来源": dict(full)}))
    check(ok, "real_public 溯源齐 → 通过")
    for drop in ("dataset", "license", "抓取日期"):
        m = dict(full)
        m.pop(drop)
        ok, d = qc._check_source_evidence(FakeTask({"材料来源": m}))
        check(not ok and any(drop in x for x in d), "real_public 缺 %s → 不通过" % drop)
    m = dict(full)
    m.pop("url")
    ok, d = qc._check_source_evidence(FakeTask({"材料来源": m}))
    check(not ok and any("doi 或 url" in x for x in d), "real_public 既无 doi 也无 url → 不通过")
    m = dict(full, doi="10.x/y")
    m.pop("url")
    ok, _ = qc._check_source_evidence(FakeTask({"材料来源": m}))
    check(ok, "real_public 给 doi 可替代 url")
    # real_derived 还要标明哪部分是构造的
    m = dict(full, **{"class": "real_derived"})
    ok, d = qc._check_source_evidence(FakeTask({"材料来源": m}))
    check(not ok and any("synthetic_overlays" in x for x in d),
          "real_derived 缺 synthetic_overlays → 不通过")
    ok, _ = qc._check_source_evidence(FakeTask(
        {"材料来源": dict(m, synthetic_overlays=True)}))
    check(ok, "real_derived + synthetic_overlays → 通过")


def test_tacit_sources():
    """§6.6 合法隐性知识：元数据.隐性知识出处 只查结构；没写不报错（旧卡不受影响）。"""
    print("\n[隐性知识出处]")
    T = lambda meta: FakeTask({"元数据": meta} if meta is not None else {})  # noqa: E731
    # 没写 → 不适用、通过（旧卡、无 元数据、元数据 不是 dict 都一样）
    for c in ({}, {"元数据": "x"}, {"元数据": {"机器规格": "2C4G"}}):
        ok, _ = qc._check_tacit_sources(FakeTask(c))
        check(ok, "未声明不报错：%r → 通过" % (c,))
    urdf = {"考点": "pinocchio centerOfMass/computeTotalMass 不含固连世界系的根 link",
            "出处": "pinocchio issue #1394 维护者答复：base link 固连惯性系、不进动力学方程",
            "url": "https://github.com/stack-of-tasks/pinocchio/issues/1394"}
    ok, d = qc._check_tacit_sources(T({"隐性知识出处": [urdf]}))
    check(ok, "URDF 范例（考点+出处+url）→ 通过")
    for url in ("", None):
        ok, _ = qc._check_tacit_sources(T({"隐性知识出处": [dict(urdf, url=url)]}))
        check(ok, "url=%r（教科书无链接）→ 通过" % (url,))
    no_url = dict(urdf)
    no_url.pop("url")
    ok, _ = qc._check_tacit_sources(T({"隐性知识出处": [no_url]}))
    check(ok, "省略 url 键 → 通过（url 可空）")
    # 写了就得写对
    for bad, why in (([], "空数组"), ({"考点": "x"}, "不是数组"), (["x"], "数组项不是对象")):
        ok, _ = qc._check_tacit_sources(T({"隐性知识出处": bad}))
        check(not ok, "%s → 不通过" % why)
    for k in ("考点", "出处"):
        for v in (None, "", "  ", 3):
            it = dict(urdf, **{k: v}) if v is not None else {x: y for x, y in urdf.items() if x != k}
            ok, d = qc._check_tacit_sources(T({"隐性知识出处": [it]}))
            check(not ok and any(k in x for x in d), "%s=%r → 不通过" % (k, v))
    for url in ("github.com/x", "ftp://x/y", 42):
        ok, d = qc._check_tacit_sources(T({"隐性知识出处": [dict(urdf, url=url)]}))
        check(not ok and any("url" in x for x in d), "url=%r → 不通过" % (url,))
    # 多项：一项坏整体不过，且报出是第几项
    ok, d = qc._check_tacit_sources(T({"隐性知识出处": [urdf, dict(urdf, 出处="")]}))
    check(not ok and any("第 2 项" in x for x in d), "多项中第 2 项缺出处 → 不通过并定位到第 2 项")


def test_basis_ref_suffix():
    """§7 依据可定位：ref 里的文件名不限后缀（真实软件题的 .kicad_pcb/.net.xml/.vcf），
    但仍须真能在 input 下找到同名文件。"""
    import tempfile
    print("\n[依据可定位·后缀]")
    d = tempfile.mkdtemp(prefix="basis_sfx_")
    os.makedirs(os.path.join(d, "assets", "input", "工程"))
    for f in ("工程/板.kicad_pcb", "路网.net.xml", "规程.md"):
        open(os.path.join(d, "assets", "input", f), "w").close()
    t = FakeTask({})
    t.dir = d
    for ref, want in (("input/工程/板.kicad_pcb", True),
                      ("input/路网.net.xml#junction", True),
                      ("input/规程.md的第3节", True),      # 扩展名后紧跟中文：中文不能吞进扩展名
                      ("input/规程.md 第3节", True),
                      ("input/不存在.kicad_pcb", False)):
        e = {"point": "p", "source": "material", "ref": ref}
        t.card = {"scoringBasis": [e]}
        ok, _ = qc._check_basis_traceable(t)
        check(ok == want, "ref %r → %s" % (ref, "可定位" if want else "指不到"))
    import shutil
    shutil.rmtree(d, ignore_errors=True)


def _mk_task_dir(files):
    """临时任务目录：files = {相对任务目录的路径: 内容(str 或 bytes)}。"""
    import tempfile
    d = tempfile.mkdtemp(prefix="gates_")
    for rel, content in files.items():
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
    t = FakeTask({})
    t.dir = d
    return t


def test_spec_defects():
    """§6.7 设计缺陷登记：按首道试点卡的写法查结构，gold 路径必须真实存在且不在 input/。"""
    import copy
    import shutil
    print("\n[设计缺陷登记]")
    t = _mk_task_dir({
        "assets/input/01_规程.md": "4.2 按月取费率",
        "assets/input/04_公告.csv": "a,b",
        "assets/input/sub/05_明细.csv": "x",
        "assets/reference/expected/combos/D1A_D2A/汇总.csv": "1",
        "assets/reference/expected/combos/D1B_D2A/汇总.csv": "2",
        "assets/reference/expected/combos/D1A_D2B/汇总.csv": "3",
    })
    good = [
        {"编号": "D1", "类型": "矛盾", "位置": {"文件": "01_规程.md", "条款": "4.2"},
         "读法": [{"代码": "D1A", "读法": "全月取第一期", "gold": "assets/reference/expected/combos/D1A_*"},
                  {"代码": "D1B", "读法": "按生效日期分段", "gold": "assets/reference/expected/combos/D1B_*"}],
         "命中锚点": {"条款": ["4.2"]}, "影响": "燃油附加费"},
        {"编号": "D2", "类型": "歧义", "位置": {"文件": "sub/05_明细.csv", "行": "3"},
         "读法": [{"读法": "实重", "gold": "assets/reference/expected/combos/*_D2A"},
                  {"读法": "计费重", "gold": "assets/reference/expected/combos/*_D2B"}]},
    ]
    T = lambda items: (setattr(t, "card", {"元数据": {"设计缺陷": items}}), t)[1]  # noqa: E731
    try:
        for c in ({}, {"元数据": {"机器规格": "2C4G"}}):
            t.card = c
            ok, _ = qc._check_spec_defects(t)
            check(ok, "未声明 设计缺陷 → 不适用、通过：%r" % (c,))
        ok, d = qc._check_spec_defects(T([]))
        check(ok and "0 处" in d[0], "空数组（对照题显式声明 0 处）→ 通过")
        ok, d = qc._check_spec_defects(T(good))
        check(ok, "试点卡写法（位置对象+类型+读法列表+通配 gold，input 子目录相对路径）→ 通过：%s" % d)

        def broken(mut, label, needle):
            items = copy.deepcopy(good)
            mut(items)
            ok, d = qc._check_spec_defects(T(items))
            check(not ok and any(needle in x for x in d), "%s → 不通过（%s）" % (label, d[:2]))

        broken(lambda x: x[0].update(类型="错误"), "类型不在 矛盾/歧义/缺漏", "类型")
        broken(lambda x: x[0]["读法"].pop(), "只有一种读法", "至少两种")
        broken(lambda x: x[0]["读法"][1].update(gold="assets/reference/expected/combos/D1C_*"),
               "gold 通配匹配不到任何文件", "不存在")
        broken(lambda x: x[0]["读法"][1].update(gold="assets/input/01_规程.md"),
               "gold 落在考生可读的 input/", "assets/input")
        broken(lambda x: x[0]["读法"][1].update(gold="../outside"), "gold 越出任务目录", "相对路径")
        broken(lambda x: x[0]["读法"][1].pop("gold"), "读法缺 gold", "gold")
        broken(lambda x: x[0]["读法"][0].update(读法=""), "读法文字为空", "读法 文字")
        broken(lambda x: x[0].update(位置="01_规程.md 4.2"), "位置不是对象", "位置")
        broken(lambda x: x[0]["位置"].update(文件="不存在.md"), "位置.文件 不在 input/", "不在 assets/input")
        broken(lambda x: x[0]["位置"].pop("条款"), "位置只有文件、没有条款/字段/行", "定位")
        broken(lambda x: x[1].update(编号="D1"), "编号重复", "编号 重复")
        broken(lambda x: x[0]["读法"][1].update(代码="D1A"), "同一缺陷的读法代码重复", "代码 重复")
        items = copy.deepcopy(good)
        items[0]["位置"]["文件"] = "题面"
        ok, _ = qc._check_spec_defects(T(items))
        check(ok, "缺陷在题面里（位置.文件=题面）→ 通过")
        ok, _ = qc._check_spec_defects(T({"D1": good[0]}))
        check(not ok, "不是数组 → 不通过")
    finally:
        shutil.rmtree(t.dir, ignore_errors=True)


def test_leak_scan_skip():
    """泄答案闸：reference 下二进制（NUL/网格扩展名）与超过阈值的大文件不逐字扫，并列进明细。"""
    import shutil
    print("\n[泄答案闸·跳过大文件与二进制]")
    big = "x" * (qc.LEAK_SCAN_MAX_BYTES + 10) + "\n7777777\n"
    t = _mk_task_dir({
        "assets/reference/expected/答案.csv": "合计,123456\n",
        "assets/reference/model/link.stl": "solid x\nvertex 5555555 1 2\nendsolid\n",
        "assets/reference/grid.bin2": b"\x00\x01" + b"6666666" + b"\x00",
        "assets/reference/big.txt": big,
        "assets/reference/fixtures/output_test_pos/a.csv": "9999999",
    })
    try:
        gold, skipped = qc._gold_numbers(t)
        check(123456.0 in gold, "普通文本 reference 照常扫出 gold 大数")
        check(not ({5555555.0, 6666666.0, 7777777.0} & gold),
              "网格扩展名 / 含 NUL / 超阈值 三类文件里的数不进 gold：%s" % sorted(gold))
        why = {os.path.basename(x["文件"]): x["原因"] for x in skipped}
        check(set(why) == {"link.stl", "grid.bin2", "big.txt"}, "跳过清单恰为三个文件：%s" % why)
        check("网格" in why.get("link.stl", "") and "NUL" in why.get("grid.bin2", "")
              and "超过" in why.get("big.txt", ""), "跳过原因分别写明：%s" % why)
        t.card = {"prompt": "请核对合计 123456 与 5555555", "交付要求": {}}
        ok, d = qc._check_no_answer_leak(t)
        check(not ok and any("123456" in x for x in d), "题面印了文本 gold → 照样拦下")
        check(any("未逐字扫" in x and "link.stl" in x for x in d), "明细里列出跳过了哪些文件")
        check(not any("5555555" in x for x in d if x.startswith("题面出现")),
              "网格顶点坐标不当 gold 报泄答案")
    finally:
        shutil.rmtree(t.dir, ignore_errors=True)


def test_leak_num_forms():
    """泄答案闸：一次扫出文本里的数再按集合查，命中口径必须与逐个 gold 正则扫全文一致。"""
    import re
    print("\n[泄答案闸·集合查找与逐个正则同口径]")

    def by_regex(g, text):
        return bool(re.search(r"(?<![\d.])%s(?![\d])" % re.escape("%g" % g), text))

    golds = [1234.0, -1500.0, 1500.0, 12345.67, 1e6, 1234567.0, 2.5e12, 1001.0]
    texts = ["合计 1234 元", "1234.5", "12345.7", "-1500", "x-1500.0y", "e-1500", "15000",
             "21500", "1.5001500", "1e+06", "1e+060", "9E1.23457e+06cc", "2.5e+12",
             "12345.76e1001  x0", "150012345.7e-1500.0848", "1234-1500", "0.1234", "a1001b"]
    bad = [(g, s) for s in texts for g in golds
           if by_regex(g, s) != ("%g" % g in qc._num_forms(s))]
    check(not bad, "负号/小数/指数/重叠写法 %d 种 × gold %d 个 命中一致：%s"
          % (len(texts), len(golds), bad[:5]))


def main():
    for fn in (test_tiers, test_tier_rejects, test_rulers, test_purpose, test_majority_repro, test_source,
               test_tacit_sources, test_basis_ref_suffix, test_spec_defects, test_leak_scan_skip,
               test_leak_num_forms):
        fn()
    if FAILURES:
        print("\n✗ %d 项不符预期：\n  - %s" % (len(FAILURES), "\n  - ".join(FAILURES)))
        return 1
    print("\n✓ 难度分级/用途/多数票/材料来源/隐性知识出处/设计缺陷/泄答案闸跳过 全部符合预期")
    return 0


if __name__ == "__main__":
    sys.exit(main())
