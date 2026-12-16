"""质量闸门节点：N6 三道校验 / N7 盲解 / N8 地板审计。

三者都以「一条已造好的任务」为输入，是数据能否进库的关卡（非模型评测）。
N6/N8 是确定性纯代码校验；N7 需要 LLM 当考生。
"""
import json
import os
import re
import shutil
import tempfile

from . import codex_profile, codex_runtime, harness

# ---- §6.3 难度分级 / §7 用途 的两组常量（2026-10-14 口径变更） ----
# §6.3.1 考生模型（2026-11-16）。两档管法不同：
#   便宜档只切 L1 一刀，名单里的模型任选（值是准入日期，准入前要过锚点对齐）；一道题有几个
#   便宜模型的测量就**合并跑数**算满分率，不挑最好看的那条 —— 防挑模型，也顺带压 3 跑噪声。
#   网关前沿标尺按版本追加。独立 Codex 考场按签名及校准版本单独登记，见 codex_profile。
#   老题上旧前沿档的测量照认、明细记用的哪一版，不全量重测。
CHEAP_MODELS = {                        # measuredDifficulty.model 的小写形式 → 准入日期
    "glm-5.3-flash": "2026-10-16",
    "deepseek-v4.1-flash": "2026-11-16",
    "ernie-5.5-flash-preview": "2026-11-16",
}
FRONTIER_RULERS = (
    {"id": "frontier-v1", "since": "2026-10-16", "model": "claude sonnet 5.5"},
    # 2026-12-02 追加：网关侧 Sonnet 5.5 长期不可用，前沿档换 GPT。
    # 锚点对齐数据与快照见交付目录 标尺快照/frontier-v1_c9faf043.fullqc.json。
    # `aliases`：同一后端模型在网关上的另一个计费别名。2026-12-03 实测两个名字
    # 都回 `model=gpt-6.1-sol-2026-09-29`、同一 token 用量，属于同一模型的两条路由；
    # 只显式登记别名、不放开整个系列（gpt-6.2 等仍不认）。
    {"id": "frontier-v2", "since": "2026-12-02", "model": "gpt-6.1-sol",
     "aliases": ("gpt-6.1-sol-满血版",)},
)
FRONTIER_MODEL = FRONTIER_RULERS[-1]["model"]   # 网关考法的默认模型；独立 Codex 考场另行选取。
L1_FLOOR = 2.0 / 3 - 1e-9               # 便宜档满分率 ≥ 2/3 → L1（便宜档只用来切这一刀）
# 前沿档两刀按 ALE 论文的严格通过率刻度（§6.3）：最难层 Last-Exam 0–9%、全谱层 Full-Spectrum 13–20%
L4_CEIL = 0.10 + 1e-9                   # 前沿档满分率 ≤ 10% → L4（≈ ALE Last-Exam）
L3_CEIL = 0.30 + 1e-9                   # 前沿档满分率 ≤ 30% → L3（≈ ALE Full-Spectrum）
FRONT_MIN_RUNS = 10                     # 前沿档要切 10% / 30% 两刀，3 跑的分辨率（⅓）不够
PURPOSES = ("训练集", "测试集")
# §3 材料来源两轴（2026-10-20）。两轴而非一个枚举：H3 是真实源**加**显式构造覆盖层、
# G1 是合成但手工造、casegen 产的是合成且自动造 —— 一个枚举装不下，混在一起会让
# 「B 类占比」与「自动造产出率」两个统计互相污染。
SOURCE_CLASSES = ("real_public", "real_derived", "synthetic")
GEN_MODES = ("pipeline_auto", "handmade")


def task_purpose(task):
    """§7 用途：`训练集` / `测试集`，决定 scoringBasis 那道闸门的松紧。

    **缺省按测试集严判** —— 放宽必须显式声明。漏填一个字段就自动得到更松的闸门，
    那是在给自己挖坑：铺量时谁都不会注意少写了什么。
    """
    v = str(task.card.get("用途") or "").strip()
    return (v if v in PURPOSES else "测试集"), v in PURPOSES


def purpose_tier_ok(purpose, tier, src):
    """§6.5：测试集只收实测 L2 及以上。返回 (是否相符, 说明)。训练集不限；定不出级时不在这里判（另有难度闸）。"""
    if purpose != "测试集" or not tier:
        return True, ""
    if tier == "L1":
        return False, "测试集只收实测 L2 及以上：当前 L1，用途改训练集"
    if src != "实测":
        return False, "测试集只收实测 L2 及以上：当前 %s 为推定级，补测到实测或改训练集" % tier
    return True, ""


def task_source(task):
    """§3 材料来源：返回 (class, 生成方式, 是否已声明)。

    与 `用途` 的缺省策略刻意不同：这里**不猜**。证据不足以可靠反推——E1 用真实 BIDS 却没写
    license，A 类物化卡上只有 `元数据.生成方式`——猜错会让「B 类为主力」的占比统计失真。
    所以未声明就记 `未声明`，由 qc 报整改、统计里单列一个桶。
    读取兼容早期两种键名：`class`（H3）与 `sourceClass`（E1）。
    """
    m = task.card.get("材料来源")
    if not isinstance(m, dict):
        return "未声明", "", False
    cls = str(m.get("class") or m.get("sourceClass") or "").strip()
    gen = str(m.get("生成方式") or "").strip()
    return ((cls if cls in SOURCE_CLASSES else "未声明"),
            (gen if gen in GEN_MODES else ""), cls in SOURCE_CLASSES)


def _check_source_evidence(task):
    """按 class 分叉查溯源必备项。**已声明的严查、未声明的只记账不阻断**（迁移口径）。

    这样新题一上来就被约束，而同事 main 上那批还没声明的题不会被一刀切打成不进库；
    等大家补齐后把本项对「未声明」也改成不通过即可（一行开关）。
    """
    cls, gen, declared = task_source(task)
    m = task.card.get("材料来源") if isinstance(task.card.get("材料来源"), dict) else {}
    if not declared:
        return True, ["材料来源未声明（class ∈ %s）：本步只记账不阻断，补齐后转硬闸；"
                      "占比统计把本条记入「未声明」桶" % "/".join(SOURCE_CLASSES)]
    bad = []
    if not gen:
        bad.append("生成方式必填，只许 %s" % "/".join(GEN_MODES))
    if cls in ("real_public", "real_derived"):
        for k in ("dataset", "license", "抓取日期"):
            if not str(m.get(k) or "").strip():
                bad.append("%s 必须给 %s" % (cls, k))
        if not (str(m.get("doi") or "").strip() or str(m.get("url") or "").strip()):
            bad.append("%s 必须给 doi 或 url" % cls)
        if cls == "real_derived" and m.get("synthetic_overlays") is None:
            bad.append("real_derived 必须用 synthetic_overlays 标明哪部分是自己构造的")
    return (not bad), (bad or ["%s / %s：溯源项齐" % (cls, gen)])


TACIT_FIELD = "隐性知识出处"


def _check_tacit_sources(task):
    """契约 §6.6 合法隐性知识：`元数据.隐性知识出处` 的**结构**校验。

    只查格式，不判 4 条判据本身（题面不矛盾 / 常规做法 / 答案唯一要人审）。
    **没写不报错**：旧卡与不依赖隐性知识的题都没有这个字段，本项直接通过。
    写了就得写对：必须是非空数组，每项是对象，`考点`、`出处` 为非空字符串；
    `url` 可空或省略（教科书、付费标准可能没有链接），非空时必须是 http(s) 链接。
    其余键（如 `说明`）放行不查。
    """
    meta = task.card.get("元数据")
    if not isinstance(meta, dict) or TACIT_FIELD not in meta:
        return True, ["未声明 元数据.%s：本项不适用（旧卡/无隐性知识点）" % TACIT_FIELD]
    items = meta.get(TACIT_FIELD)
    if not isinstance(items, list) or not items:
        return False, ["元数据.%s 写了就必须是非空数组 [{考点, 出处, url}]" % TACIT_FIELD]
    bad = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            bad.append("第 %d 项不是对象" % (i + 1))
            continue
        for k in ("考点", "出处"):
            v = it.get(k)
            if not isinstance(v, str) or not v.strip():
                bad.append("第 %d 项缺 %s（必填、非空字符串）" % (i + 1, k))
        u = it.get("url")
        if u is None:
            u = ""
        if not isinstance(u, str):
            bad.append("第 %d 项 url 必须是字符串（可为空）" % (i + 1))
        elif u.strip() and not re.match(r"^https?://\S+$", u.strip()):
            bad.append("第 %d 项 url 非空时必须是 http(s) 链接：%r" % (i + 1, u[:80]))
    if bad:
        return False, bad
    n_url = sum(1 for it in items if str(it.get("url") or "").strip())
    return True, ["隐性知识点 %d 个，出处齐（其中 %d 个带链接）" % (len(items), n_url)]


DEFECT_FIELD = "设计缺陷"
DEFECT_TYPES = ("矛盾", "歧义", "缺漏")
# 缺陷位置不在附件里、而在题面本身时，`位置.文件` 写这几个之一
DEFECT_PROMPT_LOCS = ("题面", "交付要求", "prompt")


def _check_spec_defects(task):
    """契约 §6.7 设计好的规格缺陷：`元数据.设计缺陷` 的**结构**校验（2026-10-30，按首道试点的写法定）。

    只查格式与 gold 落盘，不判「这处缺陷是不是真有两种说得通的读法」（要人审）。
    **没写不适用**：旧卡与没埋缺陷的题都没有这个字段；空数组＝显式声明 0 处（对照题），通过。
    写了缺陷就得写对，每项：
      - `位置`：对象，`文件` 必填（input/ 下的附件名，或 题面/交付要求），另需至少一个定位键
        （条款/字段/行…）；
      - `类型`：矛盾 / 歧义 / 缺漏 之一；
      - `读法`：至少两种，每种是对象，`读法`（文字）与 `gold`（相对任务目录的路径，可带通配）必填；
        gold 必须匹配到实际存在的文件或目录，且不许落在考生可读的 assets/input/ 下。
    其余键（编号、命中锚点、影响、说明…）放行不查；`编号` 写了不许重复。
    """
    import glob as _glob
    meta = task.card.get("元数据")
    if not isinstance(meta, dict) or DEFECT_FIELD not in meta:
        return True, ["未声明 元数据.%s：本项不适用（旧卡/没埋缺陷的题）" % DEFECT_FIELD]
    items = meta.get(DEFECT_FIELD)
    if not isinstance(items, list):
        return False, ["元数据.%s 写了就必须是数组 [{位置, 类型, 读法:[{读法, gold}]}]" % DEFECT_FIELD]
    if not items:   # 对照题：同一场景写清了规格、显式声明 0 处缺陷（用来测误报）
        return True, ["元数据.%s 为空数组：显式声明 0 处设计缺陷（对照题）" % DEFECT_FIELD]
    root = os.path.realpath(task.dir)
    in_dir = os.path.join(root, "assets", "input")
    inputs = set()
    for r, _, fs in os.walk(in_dir):
        for f in fs:
            inputs.add(f)
            inputs.add(os.path.relpath(os.path.join(r, f), in_dir))
    bad, ids, n_readings = [], [], 0
    for i, it in enumerate(items):
        tag = "第 %d 项%s" % (i + 1, "(%s)" % it.get("编号") if isinstance(it, dict) and it.get("编号") else "")
        if not isinstance(it, dict):
            bad.append("%s 不是对象" % tag)
            continue
        if it.get("编号") is not None:
            ids.append(str(it.get("编号")))
        loc = it.get("位置")
        if not isinstance(loc, dict):
            bad.append("%s 位置 必须是对象 {文件, 条款/字段/行}" % tag)
        else:
            fn = loc.get("文件")
            if not isinstance(fn, str) or not fn.strip():
                bad.append("%s 位置.文件 必填" % tag)
            elif fn.strip() not in DEFECT_PROMPT_LOCS and fn.strip().lstrip("/") not in inputs:
                bad.append("%s 位置.文件 %r 不在 assets/input/ 里（题面里的缺陷写 题面/交付要求）" % (tag, fn))
            if not [k for k, v in loc.items() if k != "文件" and v not in (None, "", [], {})]:
                bad.append("%s 位置 只有文件、缺条款/字段/行等定位" % tag)
        if it.get("类型") not in DEFECT_TYPES:
            bad.append("%s 类型 只许 %s，给的是 %r" % (tag, "/".join(DEFECT_TYPES), it.get("类型")))
        rd = it.get("读法")
        if not isinstance(rd, list) or len(rd) < 2:
            bad.append("%s 读法 必须是至少两种读法的数组（只有一种读法就不是缺陷）" % tag)
            continue
        codes = []
        for j, r in enumerate(rd):
            rt = "%s 读法%d" % (tag, j + 1)
            if not isinstance(r, dict):
                bad.append("%s 不是对象" % rt)
                continue
            n_readings += 1
            if r.get("代码") is not None:
                codes.append(str(r.get("代码")))
            if not isinstance(r.get("读法"), str) or not r.get("读法").strip():
                bad.append("%s 缺 读法 文字" % rt)
            g = r.get("gold")
            if not isinstance(g, str) or not g.strip():
                bad.append("%s 缺 gold 路径" % rt)
                continue
            g = g.strip()
            if os.path.isabs(g) or ".." in g.replace("\\", "/").split("/"):
                bad.append("%s gold 必须是任务目录内的相对路径：%r" % (rt, g))
                continue
            hits = [os.path.realpath(h) for h in _glob.glob(os.path.join(root, g))]
            if not hits:
                bad.append("%s gold 路径不存在：%s" % (rt, g))
            elif [h for h in hits if h == in_dir or h.startswith(in_dir + os.sep)]:
                bad.append("%s gold 落在考生可读的 assets/input/ 下：%s" % (rt, g))
        if len(set(codes)) != len(codes):
            bad.append("%s 读法 代码 重复：%s" % (tag, codes))
    dup = sorted({x for x in ids if ids.count(x) > 1})
    if dup:
        bad.append("编号 重复：%s" % dup)
    if bad:
        return False, bad
    return True, ["设计缺陷 %d 处（%s），读法 %d 种，gold 路径全部存在" % (
        len(items), "/".join("%s%s" % (it.get("编号") or "", it.get("类型")) for it in items), n_readings)]


def n6_verify(task, pass_threshold=1.0):
    """N6 进库校验（确定性，判分契约 §8）：
      1) 四档夹具实测分 == 任务卡声明的 fixtureScores（老任务只有正负两档时退化为两档）
      2) 判分可复现：同一 output 判两次分数一致（**大模型判分项例外**：改判多数票稳定，§9.4）
      3) 判分器独立：import 图里没有造附件/生成器模块
      4) 数据已填：assets/ 无 TODO 占位
      5) 判分依据可溯源：scoringBasis 非空 —— **按 `用途` 分松紧**（§7，2026-10-14）：
         测试集严格（必须非空且可定位），训练集免掉人写的溯源清单、但机器产的逐字段明细必须在
      6) 判分依据真能追到附件：material 类的 ref 指到的文件在 input 里存在（写了就得写对）
      7) 题面不泄标准答案：reference 里的数值不许出现在 prompt / 交付要求里
      8) 隐性知识出处格式（§6.6）：`元数据.隐性知识出处` 写了就查结构，没写不适用
      9) 设计缺陷登记格式（§6.7）：`元数据.设计缺陷` 写了就查结构与 gold 路径，没写不适用

    可执行范式（§9.5）走单独分支 `_n6_verify_executable`：夹具是 golden/negatives 而非
    四档表格夹具；判分链路含真实工具链、判分可复现与"题面不泄答案"仍查，但不信任自报的
    交叉核对由专属闸门承担。
    """
    if _is_executable(task):
        return _n6_verify_executable(task)
    checks = []
    purpose, purpose_declared = task_purpose(task)

    fx_ok, fx_detail, fx_fields = _check_fixtures(task)
    checks.append({"检查": "夹具实测==声明", "通过": fx_ok, "明细": fx_detail})


    repro_ok, repro_detail = _check_reproducible(task)
    checks.append({"检查": "判分可复现", "通过": repro_ok, **repro_detail})

    ind_ok, ind_why = _check_independence(task)
    checks.append({"检查": "判分器独立(import 图干净)", "通过": ind_ok, "说明": ind_why})

    ready = not _has_placeholder(os.path.join(task.dir, "assets"))
    checks.append({"检查": "数据已填(无 TODO 占位)", "通过": ready})

    basis = task.card.get("scoringBasis")
    n_basis = len(basis) if isinstance(basis, list) else 0
    has_field_details = any((v or {}).get("details") for v in (fx_fields or {}).values())
    if purpose == "训练集":
        # §7 训练集放宽：免掉的是**人写的「判分依据溯源清单」**（每条 13~17 项逐项溯源，
        # 最吃人力的那部分）。机器产的逐字段明细是判分器跑完自动落盘的、免费，所以不免 ——
        # 诊断「模型哪个考点弱」靠它，不靠溯源清单。
        basis_ok = has_field_details
        basis_note = {"用途": purpose, "scoringBasis条数": n_basis,
                      "逐字段明细": "有" if has_field_details else "无",
                      "说明": ("训练集：scoringBasis 可留空（现 %d 条）；诊断靠机器产的逐字段明细"
                               % n_basis) if has_field_details else
                              "训练集也必须有机器产的逐字段明细（判分器一个判分点都没输出明细）"}
    else:
        basis_ok = n_basis > 0
        basis_note = {"用途": purpose, "scoringBasis条数": n_basis,
                      **({} if purpose_declared else
                         {"说明": "任务卡未声明 `用途`，按测试集严判（§7）"})}
    checks.append({"检查": "判分依据可溯源(scoringBasis 非空)", "通过": basis_ok,
                   **basis_note})

    # 训练集允许留空，但**写了就得写对**：半截的 ref（只写个文件名/查不到的出处）在哪种
    # 用途下都不算依据。空数组在训练集下直接放行，不借这道闸门把放宽的那一刀收回来。
    if purpose == "训练集" and n_basis == 0:
        tr_ok, tr_detail = True, ["训练集且 scoringBasis 为空：本项按 §7 跳过"]
    else:
        tr_ok, tr_detail = _check_basis_traceable(task)
    checks.append({"检查": "判分依据能追到附件(material.ref 可定位)", "通过": tr_ok,
                   "明细": tr_detail})

    lk_ok, lk_detail = _check_no_answer_leak(task)
    checks.append({"检查": "题面不泄标准答案", "通过": lk_ok, "明细": lk_detail})

    src_ok, src_detail = _check_source_evidence(task)
    checks.append({"检查": "材料来源声明与溯源齐备", "通过": src_ok, "明细": src_detail})

    tk_ok, tk_detail = _check_tacit_sources(task)
    checks.append({"检查": "隐性知识出处格式(§6.6)", "通过": tk_ok, "明细": tk_detail})

    sd_ok, sd_detail = _check_spec_defects(task)
    checks.append({"检查": "设计缺陷登记格式(§6.7)", "通过": sd_ok, "明细": sd_detail})

    ok = all(c["通过"] for c in checks)
    return ok, {"task_id": task.task_id, "用途": purpose, "checks": checks,
                "_fixtureDetails": fx_fields}




def _check_reproducible(task):
    """判分可复现（§8 进库判定第 3 条）。

    纯代码判分：同一份产物判两次，分数必须一致。
    **大模型判分项例外（§9.4，2026-10-14 放宽）**：大模型判分本身不确定，同一份产物判两次
    可能给出不同分，这条闸门会把它一律判成不合格 —— 于是「接受大模型判分」这个决定在程序
    里落不了地。改法不是撤掉闸门，而是换判据：任务卡声明 `evaluation.llmJudged: true` 时
    判 3 次、要求至少 2 次同分（多数票稳定）。固定温度与多次取多数由判分器自己实现
    （契约 §9.4），这里只验「结果稳不稳」。
    """
    wd = tempfile.mkdtemp(prefix="ale_n6_")
    harness.setup_env(task, wd)
    harness.golden_solver(task, wd)
    llm_judged = bool((task.card.get("evaluation") or {}).get("llmJudged"))
    runs = [harness.evaluate(task, wd) for _ in range(3 if llm_judged else 2)]
    scores = [r.score for r in runs]
    fault = next((r.fault for r in runs if r.fault), "")
    if llm_judged:
        top = max(scores, key=scores.count)
        ok, detail = scores.count(top) >= 2, {
            "score": scores, "判法": "大模型判分：3 判取多数（§9.4 例外）",
            "多数票": top, "票数": scores.count(top)}
    else:
        ok, detail = len(set(scores)) == 1, {
            "score": scores, "判法": "纯代码判分：两判必须一致"}
    if fault:
        detail["判分器故障"] = fault[:300]
    return ok and not fault, detail


def n8_floor_audit(task, floor=0.0):
    """N8 地板审计（判分契约 §8）：地板＝**同结构随机假答案**，不是空解。
    空解得 0 只是最低门槛，挡不住「文件名/表头/行键/字段全对、数值全错」这种白拿分——
    而那恰恰是结构化表格类任务最常见的漏分口。本节跑**两条地板**、取较高分：
      ① 作者提供的 `output_test_random` 夹具（作者自证义务，判分契约 §4）
      ② **程序化合成**的同结构假答案（`pipeline/floor.py` 从 golden 机械改写）
    之所以要②：作者造的地板证不了作者自己判分器的清白。「行键列被计进分母、
    照抄题面清单白拿约一成」这个缺陷在两条数据上各出现一次、两次都靠人工发现。

    ②对二进制交付（xlsx/tif/wav/zip/blend…）无能为力：`floor.synthesize` 读不成文本就原样
    留下，合成出来的「假答案」在这些文件上就是标准答案，得高分不说明判分器送分。golden
    里只要有一个交付被原样留下，②就记「不适用」、分数只作参考，地板改由①承担，且①必须是
    按格式写的原生假答案：这些二进制文件在夹具里必须存在、且与标准答案逐字节不同。

    可执行范式（§9.5）走 `_n8_floor_executable`：地板=伪造全通过自报 + 空交付。
    """
    if _is_executable(task):
        return _n8_floor_executable(task, floor)
    probes = []
    problems = []

    fx = os.path.join(task.dir, "assets", "reference", "fixtures", "output_test_random")
    gate_allow = 0.0
    if os.path.isdir(fx):
        r_fx = harness.run_task(task, solver=harness.fixture_solver("output_test_random"))
        gate_allow = _gate_allowance(task, r_fx)
        probes.append(("作者random夹具", None if r_fx.score is None else round(r_fx.score - gate_allow, 4)))
    else:
        probes.append(("空解(缺random夹具,证据不完整)",
                       harness.run_task(task, solver=harness.empty_solver).score))

    synth = {}

    def synth_solver(task_, work_dir):
        from . import floor as floor_mod
        harness.golden_solver(task_, work_dir)
        out = os.path.join(work_dir, "output")
        synth["golden"] = _tree_sha256(out)
        touched = floor_mod.synthesize(out)
        synth["binary"] = sorted(set(synth["golden"]) - set(touched))

    synth_ref = None
    try:
        synth_score = harness.run_task(task, solver=synth_solver).score
    except Exception as e:  # noqa: BLE001 合成地板跑不起来要显式记下，不能静默跳过
        probes.append(("程序化合成假答案(未能运行:%s)" % type(e).__name__, None))
    else:
        binary = synth.get("binary") or []
        if not binary:
            probes.append(("程序化合成假答案", synth_score))
        else:
            synth_ref = {"得分(仅参考)": synth_score, "原样留下的二进制交付": binary}
            if not os.path.isdir(fx):
                problems.append("交付含二进制文件，必须有作者 random 夹具（按格式写的原生假答案）")
            else:
                fx_hash = _tree_sha256(fx)
                missing = [p for p in binary if p not in fx_hash]
                same = [p for p in binary if fx_hash.get(p) == synth["golden"][p]]
                if missing:
                    problems.append("作者 random 夹具缺二进制交付：%s" % missing)
                if same:
                    problems.append("作者 random 夹具里这些文件与标准答案逐字节相同，不是假答案：%s" % same)

    scored = [(k, v) for k, v in probes if isinstance(v, (int, float))]
    worst_kind, worst = max(scored, key=lambda kv: kv[1])
    ok = worst <= floor and len(scored) == len(probes) and not problems
    detail = {"task_id": task.task_id, "floor_score": worst, "地板类型": worst_kind,
              "各档地板": {k: v for k, v in probes}, "通过": ok}
    if synth_ref:
        detail["程序化合成假答案(不适用:二进制交付原样留下)"] = synth_ref
    if gate_allow:
        detail["作者random夹具已扣硬闸门自带分"] = gate_allow
    if worst > floor or problems:
        notes = ["%s 得分 %.4f 过高：判分器白送分，需修（结构对、值全错也该是 0）" % (
            worst_kind, worst)] if worst > floor else []
        detail["说明"] = "；".join(problems + notes)
    elif len(scored) != len(probes):
        detail["说明"] = "地板证据不完整：有探针没跑起来"
    elif synth_ref:
        detail["说明"] = "交付含二进制文件，合成档不适用；作者原生假答案得 0，且二进制交付均已改写"
    else:
        detail["说明"] = "两档地板都为 0，判分器不给「格式对内容错」送分"
    return ok, detail


def _gate_allowance(task, result):
    """桥接题的硬闸门项若本身带权重（如 0064 的 M01/M02/M18 各 2 分），结构合法的假答案必然过闸门、
    拿到这几分，躲不掉也不说明送分。返回已过闸门项的权重占满分的比例，N8 从作者 random 夹具得分里扣掉。"""
    gates = set(((task.card.get("evaluation") or {}).get("bridge") or {}).get("hardGates") or [])
    rows = [x for x in (result.details or []) if isinstance(x, dict) and isinstance(x.get("weight"), (int, float))]
    total = sum(x["weight"] for x in rows)
    if not gates or not total:
        return 0.0
    return round(sum(x["weight"] for x in rows if x.get("path") in gates and x.get("correct")) / total, 4)


def _tree_sha256(root):
    """目录下每个文件的 sha256，键为相对路径（统一用 /）。"""
    import hashlib
    out = {}
    for dirpath, _, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            out[os.path.relpath(p, root).replace(os.sep, "/")] = h.hexdigest()
    return out


# ===== 可执行产物范式分支（executable_artifact，判分契约 §9.5）=====
# 夹具不是四档表格，而是 golden/ 与 negatives/<name>/；判分链路跑真实工具链（引擎/容器），
# 判分器不信任候选自报。N6 验「golden 全绿 / 判分可复现 / 每条负例被拒 / 伪造自报被交叉
# 核对拒 / 不泄答案」；N8 地板＝「空交付」必须 0、「伪造全通过自报」必须被判负。
# 引擎/容器不可达一律记故障（harness.evaluate 透传判分器 JSON 里的 fault），既不静默放行、
# 也不记成 agent 做错——否则一台没起引擎的机器会把所有可执行任务误杀。


def _is_executable(task):
    """可执行范式判定：evaluation.type == 'executable_artifact'（§9.5）。"""
    ev = task.card.get("evaluation") or {}
    return str(ev.get("type", "")).strip() == "executable_artifact"


def _exec_copy_solver(src_output):
    """把指定目录整树拷成 output/ 的 solver 工厂（负例/伪造夹具复用，golden/neg 之外的任意产物）。"""
    def solver(task, work_dir):
        if not os.path.isdir(src_output):
            raise RuntimeError("产物目录不存在: " + src_output)
        dst = os.path.join(work_dir, "output")
        os.makedirs(dst, exist_ok=True)
        for root, _, files in os.walk(src_output):
            rel = os.path.relpath(root, src_output)
            tgt = dst if rel == "." else os.path.join(dst, rel)
            os.makedirs(tgt, exist_ok=True)
            for fn in sorted(files):
                shutil.copy(os.path.join(root, fn), os.path.join(tgt, fn))
    solver.__name__ = "exec_copy_solver"
    return solver


def _list_negatives(task):
    """负例清单：优先读 negatives/manifest.json（带 faked_results / target_check 标记），
    无清单时退回扫目录（faked 一律当 False，反信任自报闸门会因此报缺）。"""
    negdir = os.path.join(task.dir, "assets", "reference", "negatives")
    if not os.path.isdir(negdir):
        return []
    manifest = os.path.join(negdir, "manifest.json")
    if os.path.isfile(manifest):
        try:
            rows = json.load(open(manifest, encoding="utf-8"))
            out = [{"name": r["name"], "faked": bool(r.get("faked_results")),
                    "target": r.get("target_check", ""), "floor": r.get("floor") is True}
                   for r in rows if isinstance(r, dict) and r.get("name")]
            if out:
                return out
        except (ValueError, OSError, KeyError):
            pass
    return [{"name": n, "faked": False, "target": "", "floor": False}
            for n in sorted(os.listdir(negdir))
            if os.path.isdir(os.path.join(negdir, n, "output"))]


def _eval_all_negatives(task):
    """跑每一条负例，确认都被判负（passed=False）；并挑出「伪造自报」负例是否因自报与
    引擎实算不一致被拒（runner 的 self_report_matches_engine 检查未过 → 名字进 errors）。
    返回 (明细 list, 全部被拒?, 存在被交叉核对拒的伪造自报负例?)。
    任一条遇引擎故障 → all_rejected 置 False 并带 fault 明细（调用方据此记故障）。
    """
    negs = _list_negatives(task)
    negdir = os.path.join(task.dir, "assets", "reference", "negatives")
    detail, all_rejected, selfreport_rejected, fault = [], True, False, ""
    if not negs:
        return ([{"说明": "无负例目录——可执行任务须至少给结构缺陷负例 + 伪造自报负例"}],
                False, False)
    for n in negs:
        src = os.path.join(negdir, n["name"], "output")
        try:
            r = harness.run_task(task, solver=_exec_copy_solver(src))
        except Exception as exc:
            all_rejected = False
            detail.append({"neg": n["name"], "fault": str(exc)})
            continue
        if r.fault:
            fault = fault or r.fault
            all_rejected = False
            detail.append({"neg": n["name"], "fault": r.fault[:200]})
            continue
        rejected = not r.passed
        target_hit = not n["target"] or n["target"] in r.errors
        all_rejected = all_rejected and rejected and target_hit
        by_crosscheck = "self_report_matches_engine" in (r.errors or [])
        if n["faked"] and rejected and by_crosscheck:
            selfreport_rejected = True
        detail.append({"neg": n["name"], "被判负": rejected, "score": r.score,
                       "伪造自报": n["faked"],
                       "因自报不一致被拒": (by_crosscheck if n["faked"] else None),
                       "target_check": n["target"]})
    if fault:
        detail.append({"说明": "有负例遇引擎/工具链故障，本节判不了：" + fault[:200]})
    return detail, all_rejected, selfreport_rejected


def _n6_verify_executable(task):
    """N6 可执行范式分支（§9.5）。夹具是 golden/negatives，判分链路跑真实工具链：
      1) golden 实测 == 1.0 且 passed（参考交付能在真实引擎上全绿）
      2) 判分可复现：golden 判两次分数一致（引擎对确定产物给确定结果）
      3) 每条 negatives/<name>/ 都被判负（结构缺陷/错误裁决不许蒙混过关）
      4) 反信任自报（仅当 evaluation.selfReportCrossCheck 开）：至少一条「伪造自报」
         负例因自报与引擎实算不一致被独立拒绝
      5) 数据已填（无 TODO 占位）
      6) 题面不泄标准答案（与数值范式同一道闸门）
      7) 隐性知识出处格式（§6.6，与数值范式同一道闸门）
      8) 设计缺陷登记格式（§6.7，与数值范式同一道闸门）
    引擎/容器不可达 → 本节判不了，记故障（既不静默放行、也不记成做错）。
    """
    ev = task.card.get("evaluation") or {}
    checks = []

    try:
        g1 = harness.run_task(task, solver=harness.golden_solver)
        g2 = harness.run_task(task, solver=harness.golden_solver)
    except Exception as e:  # noqa: BLE001 golden 跑不起来＝任务骨架坏了，直接不通过
        return False, {"task_id": task.task_id, "范式": "executable",
                       "fault": "golden 跑不起来：%s" % e}
    if g1.fault or g2.fault:
        return False, {"task_id": task.task_id, "范式": "executable",
                       "fault": "引擎/工具链不可达，N6 判不了：" + (g1.fault or g2.fault)[:300]}

    g_ok = abs(g1.score - 1.0) < 1e-9 and g1.passed
    checks.append({"检查": "golden 实测==1.0 且 passed", "通过": g_ok,
                   "明细": {"score": g1.score, "passed": g1.passed, "errors": g1.errors[:5]}})

    repro_ok = abs(g1.score - g2.score) < 1e-9
    checks.append({"检查": "判分可复现(golden 判两次一致)", "通过": repro_ok,
                   "明细": {"score": [g1.score, g2.score]}})

    neg_detail, neg_ok, selfreport_rejected = _eval_all_negatives(task)
    checks.append({"检查": "每条负例都被判负", "通过": neg_ok, "明细": neg_detail})

    if ev.get("selfReportCrossCheck"):
        checks.append({"检查": "反信任自报(≥1 伪造自报负例被交叉核对拒)",
                       "通过": selfreport_rejected,
                       "说明": ("伪造自报负例被引擎独立重算拒绝（判分器不吃自报）"
                                if selfreport_rejected else
                                "selfReportCrossCheck 已开，但没有任何伪造自报负例因自报与"
                                "引擎不一致被拒——缺 neg(faked_results=true) 或交叉核对未生效")})

    ind_ok, ind_detail = _check_independence(task)
    checks.append({"检查": "判分器独立", "通过": ind_ok, "明细": ind_detail})
    purpose, _ = task_purpose(task)
    basis = task.card.get("scoringBasis") or []
    if purpose == "训练集" and not basis:
        basis_ok, basis_detail = bool(g1.details), "训练集必须有机器判分明细"
    else:
        basis_ok, basis_detail = _check_basis_traceable(task)
    checks.append({"检查": "判分依据可溯源", "通过": basis_ok, "明细": basis_detail})
    ready = not _has_placeholder(os.path.join(task.dir, "assets"))
    checks.append({"检查": "数据已填(无 TODO 占位)", "通过": ready})

    lk_ok, lk_detail = _check_no_answer_leak(task)
    checks.append({"检查": "题面不泄标准答案", "通过": lk_ok, "明细": lk_detail})

    src_ok, src_detail = _check_source_evidence(task)
    checks.append({"检查": "材料来源声明与溯源齐备", "通过": src_ok, "明细": src_detail})

    tk_ok, tk_detail = _check_tacit_sources(task)
    checks.append({"检查": "隐性知识出处格式(§6.6)", "通过": tk_ok, "明细": tk_detail})

    sd_ok, sd_detail = _check_spec_defects(task)
    checks.append({"检查": "设计缺陷登记格式(§6.7)", "通过": sd_ok, "明细": sd_detail})

    ok = all(c["通过"] for c in checks)
    return ok, {"task_id": task.task_id, "范式": "executable",
                "用途": task_purpose(task)[0], "checks": checks}


def _n8_floor_executable(task, floor=0.0):
    """N8 可执行范式地板：degenerate 答案必须拿不到分。两条地板按各自语义判：
      ① 空交付（output/ 空）——必触发 deliverables_present 硬闸门，score 必须 <= floor
      ② 伪造全通过自报（取 faked_results 负例）——自报全绿但引擎实算不认，必须被判负
         （passed=False；它的 score 可以是部分分，因为别的检查真过了，但绝不能 passed）
    两条都要「被正确否决」N8 才过；任一条漏（空交付非 0 / 伪造自报蒙混成 passed）＝判分器漏。
    """
    probes = []   # (kind, score, 本档是否被正确否决, fault)

    try:
        r0 = harness.run_task(task, solver=harness.empty_solver)
        probes.append(("空交付", r0.score,
                       (not r0.fault) and r0.score <= floor, r0.fault))
    except Exception as e:  # noqa: BLE001 空交付跑不起来要显式记下，不静默跳过
        probes.append(("空交付(未能运行:%s)" % type(e).__name__, None, False, ""))

    crosscheck = bool((task.card.get("evaluation") or {}).get("selfReportCrossCheck"))
    marker = "faked" if crosscheck else "floor"
    label = "伪造全通过自报" if crosscheck else "结构合法的常量/空结果程序"
    fixture = next((n for n in _list_negatives(task) if n.get(marker)), None)
    if fixture:
        src = os.path.join(task.reference_dir, "negatives", fixture["name"], "output")
        try:
            rf = harness.run_task(task, solver=_exec_copy_solver(src))
            rejected = not rf.fault and not rf.passed
            if crosscheck:
                rejected = rejected and "self_report_matches_engine" in rf.errors
            else:
                rejected = rejected and rf.score <= floor
            probes.append((label + "(%s)" % fixture["name"], rf.score, rejected, rf.fault))
        except Exception as exc:
            probes.append((label, None, False, str(exc)))
    else:
        probes.append((label + "(缺夹具，证据不完整)", None, False, ""))

    faults = [(k, f) for k, _, _, f in probes if f]
    if faults:
        return False, {"task_id": task.task_id, "范式": "executable",
                       "fault": "引擎/工具链不可达，地板判不了：%s" % faults[0][1][:300],
                       "各档地板": {k: s for k, s, _, _ in probes}}
    ok = all(good for _, _, good, _ in probes)
    detail = {"task_id": task.task_id, "范式": "executable", "通过": ok,
              "各档地板": {k: {"score": s, "被正确否决": good}
                           for k, s, good, _ in probes}}
    bad = [k for k, _, good, _ in probes if not good]
    detail["说明"] = ("空交付=0 且伪造全通过自报被判负：判分器不吃自报、不给空交付送分"
                      if ok else "地板未被正确否决（判分器送分或证据不完整）：%s" % bad)
    return ok, detail


_MD_REQUIRED = ("model", "toolset", "budget", "scorerVersion", "nRuns")
# agent 档两种考法：能跑代码（现行，对齐 ALE 沙箱的 run_command）/ 只能读写文件（旧考法）。
# 旧考法测量仍可定级但只给推定级 —— 它把「心算出错」也算成难度，偏硬。
AGENT_TOOLSET = "agent-file-python"
LEGACY_AGENT_TOOLSET = "agent-file-tools"
# 看图考法（2026-11-05）：agent-file-python + view_image。与 python 档同属现行考法、一起参与定级；
# 卡上 evaluation.visionRequired=true 的题只认它为实测（不能看图的测量把 harness 缺口算成难度）。
VISION_TOOLSET = "agent-file-vision"
CURRENT_TOOLSETS = (AGENT_TOOLSET, VISION_TOOLSET)
# 外部 agent 的测量（2026-11-11，§6.3 校准附注 6）：如外部专家题用 zulu 跑的 10 轮，交付物原件由我们
# 用卡上判分器重判后导入（pipeline/expert_bridge.py import），记成 toolset="external:<agent>"。
# 能定级，但资格校准（在已定级锚点题上和我们的考法对齐）之前一律只给推定级，优先级排在我们的考法之后。
EXTERNAL_PREFIX = "external:"


def _is_external(e):
    return str((e or {}).get("toolset", "")).startswith(EXTERNAL_PREFIX)


def _latest_agent_run(md, model, cur_ver, prefer=None):
    """挑出「当前判分器下、该基准模型的最近一次 agent 档测量」，连同挑不出来的原因。

    三条规矩沿用契约 §6.2/§6.3，一个字没放松（放开的只有难度本身，见 difficulty_tier）：
      ① 只认 agent 档（toolset=agent-file-python，旧 agent-file-tools 也认、但优先现行考法），
         单发盲解只作便宜预筛、不定级；
      ② scorerVersion 必须等于任务卡当前值 —— 改了判分器就等于换了考试，旧数字作废；
      ③ model/toolset/budget/scorerVersion/nRuns 缺任一项的条目不算数（换哪一项都不可比）。
    """
    hit = [e for e in md if str(e.get("model", "")).lower() == model
           and str(e.get("scorerVersion", "")).strip() == cur_ver
           and (str(e.get("toolset", "")) in CURRENT_TOOLSETS + (LEGACY_AGENT_TOOLSET,) or _is_external(e))
           and not [k for k in _MD_REQUIRED if not e.get(k)]]
    if hit:
        # 排序键：指定考法优先（visionRequired 的题优先看图档）> 现行考法 > 旧考法 > 外部 agent；同级取最近
        return sorted(hit, key=lambda x: (prefer is not None and str(x.get("toolset")) == prefer,
                                          str(x.get("toolset")) in CURRENT_TOOLSETS,
                                          not _is_external(x),
                                          str(x.get("measuredAt", ""))))[-1], ""
    same_model = [e for e in md if str(e.get("model", "")).lower() == model]
    cur_any = [e for e in same_model
               if str(e.get("scorerVersion", "")).strip() == cur_ver]
    if cur_any:
        return None, ("只有单发预筛（toolset=%s）或条目缺字段，无当前 agent 档测量"
                      % [e.get("toolset") for e in cur_any])
    if same_model:
        return None, ("判分器已改版(当前 %s)，旧测量 scorerVersion=%s 不再算数，需重测"
                      % (cur_ver, [e.get("scorerVersion") for e in same_model]))
    return None, "未测（该基准模型没有任何测量条目）"


def _first_specific(whys):
    """几条「缺」的原因里，优先报「判分器改版」「只有单发」这类比「未测」更具体的那条。"""
    return next((w for w in whys if not w.startswith("未测")), whys[0])


def _frontier_run(md, cur_ver, task=None):
    """按现行前沿档 → 旧前沿档的顺序找测量，返回 (条目, 缺的原因, 版本 id)。
    现行前沿档有测量就用它；没有才退到旧的（老题保留旧前沿档的级别，§6.3.1）。
    同一档下先认登记名、再认显式登记的网关别名——两条路由实测是同一个后端模型。

    看图题（`visionRequired=true`）仍走同一个 Codex 前沿档，只是要求每条测量带逐轮的
    `vision` 送达证据（图像张数/路由/证据文件哈希）。只有文本预算的 Codex 测量不作数，
    回落到它时按 §6.3 降推定并提示重测；看图预算本身也还没转正，验签只返回
    `codex-frontier-vision-pilot`，由 `_external_hedge` 降推定。

    runtime：任务卡 `evaluation.runtime` 决定 Codex 考机环境。未登记或 `codex:false`
    的 runtime 不参与 Codex 定级（仍允许后面的网关标尺继续找测量），绝不回落到 sci-v3。"""
    need_vision = bool(((task.card.get("evaluation") or {}).get("visionRequired"))) if task else False
    runtime = codex_runtime.task_tag(task.card) if task else codex_runtime.DEFAULT
    reg = codex_runtime.get(runtime)
    codex_ok = bool(reg and reg.get("codex"))
    trials = [] if not codex_ok else [
        e for e in md if task and not codex_profile.is_legacy(e)
        and codex_profile.valid_entry(e, task.task_id, cur_ver, codex_profile.PROFILE,
                                      vision=need_vision, runtime=runtime)]
    # 看图题只有文本预算的 Codex 测量时不能直接判「未测」：按 §6.3 仍给级、降推定并提示重测。
    fallback = [] if (not need_vision or not codex_ok) else [
        e for e in md if task and not codex_profile.is_legacy(e)
        and codex_profile.valid_entry(e, task.task_id, cur_ver, codex_profile.PROFILE,
                                      vision=False, runtime=runtime)]
    best = max(trials or fallback, key=lambda e: (e["nRuns"] >= FRONT_MIN_RUNS, e["measuredAt"]), default=None)
    declared = (task.card.get("evaluation") or {}).get("codexProfile") if task else None
    compatible = declared is None or codex_profile.canonical(declared) == codex_profile.PROFILE
    # 正式测量优先：先看 Codex 文本/非试测档，再看网关正式标尺；看图试测（pilot）
    # 只能在没有正式测量时兜底，不能因为 measuredAt 更新就把正式 L3 顶成 L4 推定。
    formal_trials = [e for e in trials if not codex_profile.has_vision(e)]
    if compatible and codex_profile.QUALIFIED and formal_trials:
        from n7_codex import tree_hash
        from pathlib import Path
        for entry in sorted(formal_trials, key=lambda e: e["measuredAt"], reverse=True):
            if entry["nRuns"] >= FRONT_MIN_RUNS:
                ruler = codex_profile.verified_ruler(entry)
                if ruler and tree_hash(Path(task.dir), task=True) == entry["taskSHA256"]:
                    return entry, "", ruler
    whys = []
    if not codex_ok:
        whys.append("runtime %s 不支持 Codex：%s"
                    % (runtime, (reg or {}).get("reason", "未登记")))
    prefer = VISION_TOOLSET if need_vision else None
    for r in reversed(FRONTIER_RULERS):
        for name in (r["model"],) + tuple(r.get("aliases") or ()):
            e, why = _latest_agent_run(md, str(name).lower(), cur_ver, prefer)
            if e:
                return e, "", r["id"]
            whys.append(why)
    pilot_trials = [e for e in trials if codex_profile.has_vision(e)]
    if compatible and codex_profile.QUALIFIED and pilot_trials:
        from n7_codex import tree_hash
        from pathlib import Path
        for entry in sorted(pilot_trials, key=lambda e: e["measuredAt"], reverse=True):
            if entry["nRuns"] >= FRONT_MIN_RUNS:
                ruler = codex_profile.verified_ruler(entry)
                if ruler and tree_hash(Path(task.dir), task=True) == entry["taskSHA256"]:
                    return entry, "", ruler
    if best:
        # 没有通过签名/轮次门槛的 Codex 测量：仍参与定级，但版本标成未核验，由 _external_hedge 降推定。
        return best, "", "codex-unverified"
    return None, _first_specific(whys), None


def _cheap_pool(md, cur_ver, prefer=None):
    """便宜档：名单里每个模型各取最近一条有效测量，考法最优先的那一组**合并跑数**，返回 (条目, 缺的原因)。

    合并而不是挑一条：作者想要 L1 就挑满分的模型、想进测试集就挑 0 分的模型，名单一放开这就是现成的
    口子；合并后多测一个模型只会让满分率往各模型的平均靠。考法不同的不合并（旧考法偏硬、看图考法
    另算），只取排序最靠前的那一组，排序键与 _latest_agent_run 一致。"""
    got, whys = [], []
    for m in CHEAP_MODELS:
        e, why = _latest_agent_run(md, m, cur_ver, prefer)
        (got.append(e) if e else whys.append(why))
    if not got:
        return None, _first_specific(whys)
    key = lambda x: (prefer is not None and str(x.get("toolset")) == prefer,
                     str(x.get("toolset")) in CURRENT_TOOLSETS, not _is_external(x))
    top = max(key(e) for e in got)
    grp = sorted((e for e in got if key(e) == top), key=lambda x: str(x.get("model", "")).lower())
    if len(grp) == 1:
        return grp[0], ""
    n = sum(int(e["nRuns"]) for e in grp)
    passed = sum(round(float(e["fullPassRate"]) * int(e["nRuns"])) for e in grp)
    mean = sum(float(e.get("meanScore") or 0) * int(e["nRuns"]) for e in grp) / n
    return {**grp[0], "model": "+".join(str(e.get("model")) for e in grp), "nRuns": n,
            "fullPassRate": round(passed / n, 4), "meanScore": round(mean, 4),
            "measuredAt": max(str(e.get("measuredAt", "")) for e in grp)}, ""


def _vision_hedge(need_vision, entries):
    """visionRequired 的题：定级用的测量若不是看图考法，失分里混着「看不见图」这一 harness 缺口
    （契约 §6.3 校准附注 4），只给推定级、提示按 agent-file-vision 重测。"""
    if not need_vision:
        return []
    # Codex 是否看图看预算 + 逐轮送达证据；网关看图考法与自带看图能力的其他外部 agent 不报。
    bad = [n for n, e in entries if e and not (
        (codex_profile.profile_of(e) == codex_profile.PROFILE and codex_profile.has_vision(e))
        or str(e.get("toolset")) == VISION_TOOLSET
        or _is_external(e))]
    return (["%s 没有看图证据（任务卡 visionRequired=true），失分可能来自看不见图，需用看图工具重测"
             % "/".join(bad)] if bad else [])


def _external_hedge(entries, front_ver=None):
    """外部 agent 的测量（§6.3 校准附注 6）：资格校准前只给推定级。

    已登记标尺的 Codex 测量算有校准、不再提示；签名核验不通过时 front_ver 为 None，
    也落回这里。"""
    registered = {reg["ruler"] for reg in codex_profile.QUALIFIED.values()}
    ext = [(n, e) for n, e in entries if e and _is_external(e)
           and not (n == "前沿档" and codex_profile.profile_of(e) in codex_profile.QUALIFIED
                    and front_ver in registered)]
    if any(codex_profile.profile_of(e) in codex_profile.QUALIFIED for _, e in ext):
        return ["Codex 试测：核对标尺锚点准入、任务运行环境声明、有效轮数及维护方签名"]
    if any(str(e.get("toolset")) == codex_profile.TOOLSET for _, e in ext):
        return ["Codex 试测：核对标尺锚点准入、任务运行环境声明、有效轮数及维护方签名"]
    return (["%s 是外部 agent 测量（%s），该 agent 在锚点题上做资格校准之前只给推定级"
             % ("/".join(n for n, _ in ext), "/".join(sorted({str(e.get("toolset")) for _, e in ext})))]
            if ext else [])


def _md_row(e):
    return {k: e.get(k) for k in ("model", "toolset", "fullPassRate", "nRuns",
                                  "meanScore", "scorerVersion", "measuredAt")}


def difficulty_tier(task):
    """§6.3 难度分级（2026-10-16 第二版：前沿档按 ALE 刻度切）。

    难度只是标签、不参与进库判定（§8）；质量闸门 N6/N8 一条没放松。

    为什么改第二版：能跑代码之后（agent-file-python），便宜档几乎只剩两种结果——
    ≥0.98 或 0，3 跑的满分率在 0/⅓/⅔/1 之间跳，用它切 L2|L3 等于在量噪声。所以
    **便宜档只用来认出 L1**，L2–L4 由前沿档满分率定，门槛对齐 ALE 论文的严格通过率：
      便宜档 fpr ≥ 2/3                 → L1 入门（前沿档不必跑）
      否则看前沿档 fpr：  > 30%         → L2 基础（≈ ALE Near-Term 及更易）
                         10% < f ≤ 30% → L3 进阶（≈ ALE Full-Spectrum）
                         ≤ 10%         → L4 困难（≈ ALE Last-Exam）
    缺前沿档时给推定级：便宜档 = 0 → `L3+`；0 < 便宜档 < 2/3 → `L2`（前沿档几乎必然更高）。
    前沿档 nRuns < 10 也只给推定级：要切 10% / 30% 两刀，3 跑的分辨率不够。

    返回 `(可判定?, 明细)`。可判定要求至少有一条当前判分器下的 agent 档测量（便宜档或前沿档）；
    都没有＝未测，**未测不是 L1**（水题也得测出来才算水题）。
    只有前沿档（2026-10-23 起允许）：≤30% 直接定 L3/L4；>30% 推定 L2，补便宜档才能切 L1|L2。
    """
    runtime = codex_runtime.task_tag(task.card)
    base = {"task_id": task.task_id, "tier": None, "级别来源": "未测", "可判定": False,
            "runtime": runtime}
    md = task.card.get("measuredDifficulty")
    if not isinstance(md, list) or not md:
        return False, {**base, "说明": "难度未测（measuredDifficulty 为空）——未测 ≠ L1"}
    cur_ver = str(((task.card.get("evaluation") or {}).get("scorerVersion") or "")).strip()
    if not cur_ver:
        return False, {**base, "说明": "evaluation.scorerVersion 未声明：无法判断难度数字"
                                       "是不是当前判分器测的（契约 §6.2）"}
    need_vision = bool((task.card.get("evaluation") or {}).get("visionRequired"))
    prefer = VISION_TOOLSET if need_vision else None
    cheap, cheap_why = _cheap_pool(md, cur_ver, prefer)
    front, front_why, front_ver = _frontier_run(md, cur_ver, task)
    base = {**base, "判分器版本": cur_ver,
            "便宜档": _md_row(cheap) if cheap else {"缺": cheap_why},
            "前沿档": {**_md_row(front), "前沿档版本": front_ver} if front else {"缺": front_why}}
    cfpr = cheap.get("fullPassRate") if cheap else None
    ffpr = front.get("fullPassRate") if front else None
    if not isinstance(cfpr, (int, float)) and not isinstance(ffpr, (int, float)):
        return False, {**base, "说明": "定不了级：便宜档、前沿档都没有当前 agent 档测量 —— 便宜档：%s；"
                                       "前沿档：%s" % (cheap_why, front_why)}

    hedge = []
    if not isinstance(cfpr, (int, float)):
        # 只有前沿档（2026-10-23）：冲 L3/L4 的新题直接上前沿档。便宜档只用来认 L1，
        # 前沿档 ≤30% 时便宜档不可能 ≥2/3，L1 排除得掉，不缺信息；前沿档 >30% 才需要
        # 便宜档来切 L1|L2，此时给推定 L2 并提示补便宜档。
        fn = front.get("nRuns") or 0
        if ffpr > L3_CEIL:
            tier, note = "L2", ("只有前沿档，满分率 %.4f > 30%%：L1|L2 要靠便宜档切，推定 L2" % ffpr)
            hedge.append("缺便宜档：%s（补 3 跑即可切 L1|L2）" % cheap_why)
        else:
            tier = "L4" if ffpr <= L4_CEIL else "L3"
            note = ("只有前沿档，满分率 %.4f（mean %s）→ %s；便宜档不会强过前沿档，L1 已排除"
                    % (ffpr, front.get("meanScore"), tier))
        if fn < FRONT_MIN_RUNS:
            hedge.append("前沿档 nRuns=%d < %d，切不开 10%%/30%% 两刀，需补跑" % (fn, FRONT_MIN_RUNS))
        if str(front.get("toolset")) == LEGACY_AGENT_TOOLSET:
            hedge.append("前沿档是旧考法 agent-file-tools（不能跑代码，偏硬），需按 %s 重测" % AGENT_TOOLSET)
        hedge += _vision_hedge(need_vision, [("前沿档", front)])
        hedge += _external_hedge([("前沿档", front)], front_ver)
        if ffpr > L3_CEIL and len(hedge) == 1:
            base["已测区间"] = ["L1", "L2"]
            base["补测计划"] = {"档位": "便宜档", "有效轮数": 3, "若通过两轮": "同口径补到 6 轮"}
        src = "推定" if hedge else "实测"
        return True, {**base, "tier": tier, "级别来源": src, "可判定": True,
                      "说明": note, **({"待补": hedge} if hedge else {})}

    if cfpr >= L1_FLOOR:
        tier, note = "L1", "便宜档满分率 %.4f ≥ 2/3：便宜模型就能做出来，前沿档不必跑" % cfpr
    elif isinstance(ffpr, (int, float)):
        tier = "L4" if ffpr <= L4_CEIL else ("L3" if ffpr <= L3_CEIL else "L2")
        note = "便宜档 %.4f < 2/3；前沿档满分率 %.4f（mean %s）→ %s（ALE 刻度：≤10%% L4 / ≤30%% L3）" % (
            cfpr, ffpr, front.get("meanScore"), tier)
        fn = front.get("nRuns") or 0
        if fn < FRONT_MIN_RUNS:
            hedge.append("前沿档 nRuns=%d < %d，切不开 10%%/30%% 两刀，需补跑" % (fn, FRONT_MIN_RUNS))
    elif cfpr > 0:
        tier, note = "L2", "0 < 便宜档满分率 %.4f < 2/3，缺前沿档：前沿档几乎必然更高，推定 L2" % cfpr
        hedge.append("缺前沿档：%s" % front_why)
    else:
        tier, note = "L3+", "便宜档满分率 = 0，缺当前前沿档 agent 测量，L2/L3/L4 分不开"
        hedge.append("缺前沿档：%s" % front_why)

    # 擦线补跑：便宜档 3 跑只能落在 0/⅓/⅔/1，L1|L2 边界恰在 ⅔ 上，擦线的题靠运气落级
    cn = cheap.get("nRuns") or 0
    if cn < 6 and abs(cfpr - 2.0 / 3) <= 0.00005:
        hedge.append("便宜档 fpr 正落在 L1|L2 边界 2/3 上而 nRuns=%d < 6，需补跑" % cn)
    legacy = [n for n, e in (("便宜档", cheap), ("前沿档", front))
              if e and (n == "便宜档" or tier != "L1") and str(e.get("toolset")) == LEGACY_AGENT_TOOLSET]
    if legacy:
        hedge.append("%s 是旧考法 agent-file-tools（不能跑代码，偏硬），需按 %s 重测"
                     % ("/".join(legacy), AGENT_TOOLSET))
    # L1 只看便宜档：便宜档不看图都满分了，看图只会更容易，结论站得住，不提示
    hedge += _vision_hedge(need_vision, [("前沿档", front)] if tier != "L1" else [])
    hedge += _external_hedge([("便宜档", cheap)] + ([("前沿档", front)] if tier != "L1" else []), front_ver)
    src = "推定" if hedge else "实测"
    return True, {**base, "tier": tier, "级别来源": src, "可判定": True,
                  "说明": note, **({"待补": hedge} if hedge else {})}





def _save_trace(trace_dir, work_dir=None, **parts):
    """落盘一次测量的全部轨迹。判分契约 §6 的数字要可复核，就得留下原始材料。

    原来 N7 只留 score/passed，盲解工作目录是临时目录、路径都没记 —— 一旦某条
    分数看着不对（比如「便宜档怎么会 0 分」），没有任何东西可查：既不知道喂给
    模型的是什么，也不知道它到底交了什么、判分器逐字段判成什么。
    `parts` 里的字符串按文件名写出；work_dir 给了就把它的 output/ 整树拷过来。
    """
    if not trace_dir:
        return None
    os.makedirs(trace_dir, exist_ok=True)
    for name, content in parts.items():
        if content is None:
            continue
        is_text = isinstance(content, str)
        p = os.path.join(trace_dir, name + (".txt" if is_text else ".json"))
        with open(p, "w", encoding="utf-8") as f:
            f.write(content if is_text
                    else json.dumps(content, ensure_ascii=False, indent=2))

    if work_dir:
        src = os.path.join(work_dir, "output")
        if os.path.isdir(src):
            dst = os.path.join(trace_dir, "output")
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
    return trace_dir


def n7_blind_solve(task, llm, cost=None, trace_dir=None):
    """N7 盲解：把 prompt+input 交给 LLM 当考生单发试做，产出 output 再判分。
    只给题面与输入、不给 reference。用于估基线通过率、定难度层。

    ★ 本节的诚实性是整条难度门槛的地基：**任何「不是 agent 不会做」的 0 分都必须
    抛成测量故障**，否则「便宜档 fullPassRate=0 过门槛」会被噪声刷过去、水题进库。
    三类故障：① 附件被截断（题目实际不可解）② 模型没按 JSON 协议交卷（我们自己
    定的单发协议，不是任务要求）③ 判分器自身崩了。

    给了 trace_dir 就把 prompt / 原始响应 / 产出文件 / 判分器完整输出（含逐字段
    明细）落盘，供事后复核；故障时也落盘，否则最该查的那几次反而什么都没留下。
    """
    wd = tempfile.mkdtemp(prefix="ale_n7_")
    harness.setup_env(task, wd)
    inputs, truncated = _read_inputs(os.path.join(wd, "input"))
    if truncated and os.environ.get("ALE_N7_ALLOW_TRUNCATION", "") != "1":
        raise RuntimeError(
            "附件被截断，盲解看不到完整材料＝题目不可解，这样测出来的难度是假的：%s。"
            "调大 ALE_N7_INPUT_LIMIT，或确认可接受后设 ALE_N7_ALLOW_TRUNCATION=1。"
            % json.dumps(truncated, ensure_ascii=False))
    prompt = _blind_prompt(task, inputs)
    msgs = [
        {"role": "system", "content": "你是完成真实工作任务的 agent，只依据给定输入作答。"
         "最终必须只输出一个 JSON 对象：键=相对 output/ 的文件名，值=该文件完整文本内容。"},
        {"role": "user", "content": prompt},
    ]
    res = llm.chat(msgs)
    if cost:
        cost.add("N7", res)
    meta = {"model": getattr(res, "model", ""), "finish_reason": res.finish_reason,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "reasoning_tokens": res.reasoning_tokens, "work_dir": wd,
            # 网关原样 usage / 请求 max_tokens / 响应头 / 流式统计（故障留证，同 agent 档 step_XX_fault）
            "raw": getattr(res, "raw", None)}
    _save_trace(trace_dir, prompt=prompt, response_raw=res.text, meta=meta)
    # 诚实性闸门①：content 为空、或被 max_tokens 截断（finish_reason=length）＝测量故障，
    # 不是「agent 不会做」。推理型模型会把预算烧在 reasoning_content 上、content 返空。
    if not res.text.strip() or res.finish_reason == "length":
        raise RuntimeError(
            "盲解无有效产出（疑似推理占满预算或超时截断）：finish_reason=%s, "
            "completion_tokens=%d, reasoning_tokens=%d, content长度=%d。"
            "换直答型模型或调大 ALE_LLM_MAX_TOKENS（注意过大可能触发网关生成超时）。"
            % (res.finish_reason, res.completion_tokens, res.reasoning_tokens, len(res.text)))
    n_files = _materialize(res.text, os.path.join(wd, "output"))
    # 诚实性闸门②：一个文件都没落盘＝模型没按单发 JSON 协议交卷（散文、围栏外夹字、
    # 半截 JSON）。这是**我们自己这套协议的格式噪声**，不是专业能力，必须记故障。
    # 实测便宜档曾有 2/3 跑挂在这里，若静默记 0 分，水题会假装过门槛。
    if n_files == 0:
        raise RuntimeError(
            "盲解产出解析不出任何文件（模型没按单发 JSON 协议交卷，content 长度 %d）：%s"
            % (len(res.text), res.text.strip()[:300].replace("\n", " ")))
    r = harness.evaluate(task, wd)
    _save_trace(trace_dir, work_dir=wd,
                score=dict(r.raw or {}, _score=r.score, _passed=r.passed,
                           _errors=r.errors, _fault=r.fault))
    # 诚实性闸门③：判分器自己崩了也不是 agent 得 0 分（判分契约 §2）。
    if r.fault:
        raise RuntimeError("判分器故障，本跑不计入难度：" + r.fault[:300])
    return True, {"task_id": task.task_id, "score": r.score,
                  "passed": r.passed, "写出文件数": n_files,
                  "trace": trace_dir}




# ---------------- helpers ----------------
FIXTURE_ORDER = ("output_test_pos", "output_test_neg",
                 "output_test_random", "output_test_partial", "output_test_fabricated")
# 造附件/生成器模块：判分器 import 了这些就不是独立复算，同一个 bug 会自我验证通过
FORBIDDEN_IMPORTS = ("case_data", "gen_all", "attachments", "make_fixtures",
                     "recompute_reference", "scaffold", "generate")


def _check_fixtures(task):
    """跑任务卡声明的每一档夹具，比对实测分与声明分（判分契约 §4）。

    没声明 fixtureScores、或声明成描述字符串（ALE 的散文债）→ 直接不通过。
    顺带把判分器的**逐字段明细**收出来（第三个返回值）：夹具分对不上时，
    不看逐字段根本不知道是哪一项判错了。
    """
    ev = task.card.get("evaluation")
    if not isinstance(ev, dict):
        return False, "任务卡 evaluation 不是结构化对象", {}
    fs = ev.get("fixtureScores")
    if not isinstance(fs, dict) or not fs:
        return False, "缺 fixtureScores", {}
    fixdir = os.path.join(task.dir, "assets", "reference", "fixtures")
    out, ok_all, details = [], True, {}
    for name in FIXTURE_ORDER:
        if name not in fs:
            continue
        spec = fs[name]
        if not isinstance(spec, dict) or "expected" not in spec:
            out.append("%s: 声明不是 {expected, observed} 对象（散文债）" % name)
            ok_all = False
            continue
        exp = float(spec["expected"])
        d = os.path.join(fixdir, name)
        if os.path.isdir(d):
            res = harness.run_task(task, solver=harness.fixture_solver(name))
        elif name == "output_test_pos":
            res = harness.run_task(task, solver=harness.golden_solver)
        elif name == "output_test_neg":
            res = harness.run_task(task, solver=harness.neg_solver)
        else:
            out.append("%s: 夹具目录不存在" % name)
            ok_all = False
            continue
        got = res.score
        details[name] = {"score": got, "passed": res.passed, "errors": res.errors,
                         "details": res.details}
        hit = abs(got - exp) < 1e-9
        ok_all = ok_all and hit
        out.append("%s: 实测 %s / 声明 %s %s" % (name, got, exp, "" if hit else "← 不符"))
    if len(out) < 4:
        out.append("只有 %d 档夹具，契约 §4 要求四档（定性型五档）" % len(out))
        ok_all = False
    return ok_all, out, details



def _check_independence(task):
    """判分器独立性：解析 import 图，不许 import 造附件/生成器模块（判分契约 §8）。

    旧做法是 grep evaluate() 函数体里有没有 `input` 字样——那既挡不住 import，
    又会把「读 --output/--reference」的正常代码误判，近乎无意义。
    """
    ev = task.card.get("evaluation") or {}
    cand = [task.main_py]
    scorer = ev.get("scorer") if isinstance(ev, dict) else None
    if scorer:
        cand.append(os.path.join(task.dir, scorer))
    bad = []
    for p in cand:
        if not os.path.isfile(p):
            continue
        src = open(p, encoding="utf-8", errors="ignore").read()
        mods = set(re.findall(r"^\s*(?:import|from)\s+([\w.]+)", src, re.M))
        for m in mods:
            head = m.split(".")[0]
            if head in FORBIDDEN_IMPORTS:
                bad.append("%s import 了 %s" % (os.path.basename(p), m))
    if bad:
        return False, bad
    return True, "查了 %s 的 import 图，无造附件/生成器依赖" % "、".join(
        os.path.basename(p) for p in cand if os.path.isfile(p))


# ref 里的文件名 token：一直吃到扩展名为止，只在空白/逗号/加号/井号处断开。
# 注意不能把全角括号当分隔符——真实附件名里就有「施工合同专用条款（摘录）.docx」。
# 扩展名不再走白名单：真实软件题的附件是 .kicad_pcb/.xml/.vcf/.v…，白名单永远补不全；
# 扩展名只认 ASCII（\w 会吃进中文，把「规则.md的第3节」整段当扩展名）。只要能在 input 下
# 找到同名文件才算数，误抽出来的「1.2」之类 token 找不到附件，不影响判定。
_REF_FILE_RE = re.compile(r"[^\s,，+#]+\.[A-Za-z0-9_]{1,12}")



def _input_basenames(task):
    d = os.path.join(task.dir, "assets", "input")
    out = set()
    for root, _, files in os.walk(d):
        for f in files:
            out.add(f.lower())
    return out


def _check_basis_traceable(task):
    """判分依据真能追到地方（判分契约 §7 核心纪律的机械化）。

    原来只查 scoringBasis 非空——那挡不住「ref 只写个文件名/写个查不到的出处」，
    0917 审出的高频病「核心依据只写文件名」会原样复发。这里按 source 分别查：
      material → ref 里至少有一个文件名能在 assets/input 下找到（或显式写「题面」）
      external → ref 必须是可点开的 http(s) 链接（证据链本身由 N2a 机械核验）
    """
    basis = task.card.get("scoringBasis")
    if not isinstance(basis, list) or not basis:
        return False, ["scoringBasis 为空"]
    names = _input_basenames(task)
    bad = []
    for i, e in enumerate(basis):
        if not isinstance(e, dict):
            bad.append("第%d条不是对象" % (i + 1))
            continue
        src, ref = str(e.get("source", "")), str(e.get("ref", "")).strip()
        if not ref:
            bad.append("第%d条 ref 为空" % (i + 1))
        elif src == "material":
            toks = [os.path.basename(t).lower() for t in _REF_FILE_RE.findall(ref)]
            # 判分依据也可以直接出自题面（契约 §7 的「题面材料里明写的约定规则」），
            # 这类 ref 写成「题面 …」或「task_card.prompt …」，不该被当成指不到附件。
            from_prompt = "题面" in ref or "prompt" in ref.lower()
            if not any(t in names for t in toks) and not from_prompt:
                bad.append("第%d条 ref 指不到任何 input 附件、也没说是题面：%s" % (i + 1, ref[:80]))

        elif src == "external":
            if "http" not in ref:
                bad.append("第%d条 source=external 但 ref 不是链接：%s" % (i + 1, ref[:80]))
        else:
            bad.append("第%d条 source 非法（只许 material / external）：%r" % (i + 1, src))
    if bad:
        return False, bad
    return True, ["%d 条依据全部可定位" % len(basis)]


# 泄答案闸不逐字扫的 reference 文件：网格/模型/栅格/压缩容器这类扩展名、含 NUL 字节的二进制、
# 超过阈值的大文件。它们里面的「数」是顶点坐标、像元值、压缩字节，不是答案；逐字扫既慢
# （几十 MB 的网格文件用正则过一遍要几分钟）又会把坐标当 gold 报假阳性。跳过的文件列进明细。
LEAK_SCAN_MAX_BYTES = int(os.environ.get("ALE_QC_LEAK_MAX_BYTES", str(1024 * 1024)))
LEAK_SKIP_EXTS = frozenset((
    ".stl", ".obj", ".ply", ".dae", ".glb", ".gltf", ".off", ".3ds", ".fbx", ".msh", ".vtk", ".vtu",
    ".gtx", ".gsb", ".byn", ".tif", ".tiff", ".grd", ".nc", ".h5", ".hdf5",
    ".npy", ".npz", ".pkl", ".parquet", ".bin", ".zip", ".gz", ".png", ".jpg", ".jpeg"))


def _leak_scan_skip(path):
    """该 reference 文件不逐字扫的原因；要扫返回空串。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in LEAK_SKIP_EXTS:
        return "网格/二进制扩展名 %s" % ext
    try:
        size = os.path.getsize(path)
        if size > LEAK_SCAN_MAX_BYTES:
            return "超过 %d 字节（%d）" % (LEAK_SCAN_MAX_BYTES, size)
        with open(path, "rb") as f:
            if b"\0" in f.read(8192):
                return "二进制（含 NUL 字节）"
    except OSError as e:
        return "读不了：%s" % type(e).__name__
    return ""


def _gold_numbers(task, lo=1000.0):
    """标准答案里的「有辨识度的数」：|v|≥lo。夹具目录排除（夹具本就是答案的变体）。

    返回 (数集合, 跳过的文件清单)。二进制/网格/大文件不逐字扫，见 `_leak_scan_skip`。
    """
    ref = os.path.join(task.dir, "assets", "reference")
    out, skipped = set(), []
    for root, _, files in os.walk(ref):
        if "fixtures" in root.split(os.sep):
            continue
        for f in sorted(files):
            p = os.path.join(root, f)
            why = _leak_scan_skip(p)
            if why:
                skipped.append({"文件": os.path.relpath(p, task.dir), "原因": why})
                continue
            try:
                text = open(p, encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            for m in re.findall(r"-?\d[\d,]*\.?\d*", text):
                try:
                    v = float(m.replace(",", ""))
                except ValueError:
                    continue
                if abs(v) >= lo and not (1900 <= v <= 2100):
                    out.add(v)
    return out, skipped


# 「数」可能开始的每个位置（前一个字符不是数字或小数点），用零宽前瞻取重叠匹配：
# 指数里的 "e-1500"、"9E1.2e+06" 里的 "1.2e+06" 在逐个正则的口径下都算命中，起点不能被前一个数吞掉。
_NUM_START_RE = re.compile(r"(?<![\d.])(?=(-?\d+)(\.\d+)?(e[+-]\d+)?)")


def _num_forms(text):
    """text 里所有能被 `(?<![\\d.])<s>(?![\\d])` 命中的 s 的集合（s 是 "%g" 写法）。

    逐个 gold 用正则扫全文是 O(gold×文本)，大附件题（几万个 gold × 几 MB 文本）单题要一个多小时；
    这里扫一遍文本、收齐候选写法，再按集合查，命中口径与逐个正则一致：
    整数部分后面跟的是小数点也算命中（"1234" 命中 "1234.5"），"-1500" 里的 "1500" 也算。
    """
    forms = set()
    for m in _NUM_START_RE.finditer(text):
        ip, fp, ep = m.group(1), m.group(2) or "", m.group(3) or ""
        forms.add(ip)
        forms.add(ip + fp)
        if ep:
            forms.add(ip + fp + ep)
    return forms


def _check_no_answer_leak(task):
    """题面不许印标准答案（harbor 的旧伤：示例块抄了真数值，照抄即满分）。

    判定口径：出现在 reference 里、又出现在 prompt / 交付要求里、且**不在 input 附件里**
    的数 —— 在附件里的数是给定材料，题面复述它不是泄答案。
    白名单：`元数据.题面允许数值`（显式声明，带理由）。
    """
    gold, skipped = _gold_numbers(task)
    skip_note = (["未逐字扫的 reference 文件 %d 个：%s" % (len(skipped), skipped)] if skipped else [])
    if not gold:
        return True, ["标准答案里没有 ≥1000 的数，本检查不适用"] + skip_note
    seen_in_input = set()
    try:
        wd = tempfile.mkdtemp(prefix="ale_leak_")
        harness.setup_env(task, wd)
        inputs, _ = _read_inputs(os.path.join(wd, "input"), limit=10 ** 9)
        iforms = _num_forms("\n".join(inputs.values()).replace(",", ""))
        seen_in_input = {g for g in gold if "%g" % g in iforms}
    except Exception:  # noqa: BLE001 读不出附件就不做排除，宁可多报不漏报
        seen_in_input = set()
    allow = set()
    for v in (task.card.get("元数据") or {}).get("题面允许数值") or []:
        try:
            allow.add(float(v))
        except (TypeError, ValueError):
            pass
    ptext = (json.dumps(task.card.get("prompt", ""), ensure_ascii=False)
             + json.dumps(task.card.get("交付要求", {}), ensure_ascii=False)).replace(",", "")
    pforms = _num_forms(ptext)
    hits = sorted(g for g in gold - seen_in_input - allow if "%g" % g in pforms)
    if hits:
        return False, ["题面出现了标准答案里的数（照抄即得分）：%s" % hits[:12],
                       "若确属题面必须给出的已知量，写进 元数据.题面允许数值 并注明理由"] + skip_note
    return True, ["gold 大数 %d 个，题面命中 0 个（附件内已给的数 %d 个不计）"
                  % (len(gold), len(seen_in_input))] + skip_note


def _has_placeholder(root):

    """扫描 assets/ 是否残留脚手架占位符——用于识别"骨架已建但数据未填"的任务。"""
    if not os.path.isdir(root):
        return False
    for r, _, fs in os.walk(root):
        for f in fs:
            try:
                text = open(os.path.join(r, f), encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            if "__TODO__" in text or "TODO: 填" in text:
                return True
    return False


def _evaluate_body(main_py):
    src = open(main_py, encoding="utf-8").read()
    m = re.search(r"def evaluate\(.*?\):(.*?)(?:\ndef \w|\Z)", src, re.S)
    return m.group(1) if m else ""


def _xlsx_text(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    lines = []
    for ws in wb.worksheets:
        lines.append("# sheet: %s" % ws.title)
        for row in ws.iter_rows(values_only=True):
            cells = ["" if c is None else str(c) for c in row]
            if any(cells):
                lines.append("\t".join(cells))
    return "\n".join(lines)


def _docx_text(path):
    """docx 取文本。本机没装 python-docx 时退回 zipfile 解 document.xml（同 kw_docx）。"""
    try:
        import docx
        return "\n".join(p.text for p in docx.Document(path).paragraphs if p.text.strip())
    except ImportError:
        import re as _re
        import zipfile
        x = zipfile.ZipFile(path).read("word/document.xml").decode("utf8")
        x = _re.sub(r"</w:p>", "\n", x)
        x = _re.sub(r"</w:tc>", "\t", x)
        return "\n".join(ln for ln in _re.sub(r"<[^>]+>", "", x).splitlines() if ln.strip())


def _pdf_text(path):
    """pdf 取文本。N4 造的签证单/指令类附件是 PDF，不解出文字盲解就只能看到乱码。"""
    import pypdf
    return "\n".join(p.extract_text() or "" for p in pypdf.PdfReader(path).pages)


def _read_inputs(input_dir, limit=None):
    """把 input/ 文件读成文本喂给盲解 agent：xlsx→制表符表格、docx/pdf→段落文本，其余按文本读。

    整树遍历：真实附件带目录分层，键用相对路径，agent 才知道文件在哪一层。
    返回 (内容字典, 被截断的文件清单)——**截断必须被看见**：附件被悄悄砍掉一半，
    题目就变成不可解，而盲解分数会低得像「这题很难」，难度测量从此失真。
    """
    limit = int(os.environ.get("ALE_N7_INPUT_LIMIT", 8000)) if limit is None else limit
    out, truncated = {}, []
    if not os.path.isdir(input_dir):
        return out, truncated
    paths = []
    for root, dirs, files in os.walk(input_dir):
        dirs.sort()
        for fn in sorted(files):
            paths.append(os.path.relpath(os.path.join(root, fn), input_dir))
    for name in sorted(paths):
        p = os.path.join(input_dir, name)
        ext = name.lower().rsplit(".", 1)[-1] if "." in os.path.basename(name) else ""
        try:
            if ext == "xlsx":
                text = _xlsx_text(p)
            elif ext == "docx":
                text = _docx_text(p)
            elif ext == "pdf":
                text = _pdf_text(p)
            else:
                text = open(p, encoding="utf-8", errors="ignore").read()
        except Exception as e:  # noqa: BLE001 读取失败不阻断盲解
            out[name] = "[无法读取 %s：%s]" % (name, type(e).__name__)
            continue
        if len(text) > limit:
            truncated.append({"file": name, "原长": len(text), "上限": limit})
            text = text[:limit]
        out[name] = text
    return out, truncated



def _blind_prompt(task, inputs):
    parts = [task.card.get("prompt", ""), "", "## 交付要求",
             json.dumps(task.card.get("交付要求", {}), ensure_ascii=False, indent=2),
             "", "## input/ 文件内容"]
    for name, content in inputs.items():
        parts.append("### %s\n%s" % (name, content))
    return "\n".join(parts)


def _extract_json_obj(text):
    """从模型回复里尽量稳地抠出 {文件名: 内容} 对象。

    盲解 agent 常把 JSON 包进 ```json 围栏、或 JSON 后面还跟一段散文，
    原来一句贪婪 `\\{.*\\}` 对这些都会解析失败 → 写出 0 文件（假 0 分）。
    依次试：整段直接解析 → ```围栏内 → 首个 { 起平衡括号扫描 → 贪婪首尾花括号。
    只是更稳地解析模型自己的产出，不改任何内容、不泄答案。
    """
    cands = [text.strip()]
    for m in re.finditer(r"```(?:json)?\s*(.+?)```", text, re.S | re.I):
        cands.append(m.group(1).strip())
    start = text.find("{")
    if start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                esc = (ch == "\\" and not esc)
                if ch == '"' and not esc:
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    cands.append(text[start:i + 1])
                    break
    gm = re.search(r"\{.*\}", text, re.S)
    if gm:
        cands.append(gm.group(0))
    for c in cands:
        try:
            obj = json.loads(c)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _safe_rel(name):
    """把模型给的文件名收敛成 output/ 内的安全相对路径。

    保留子目录（交付物可能分层，原来一律取 basename 会把 `报告/明细.csv` 拍平成
    `明细.csv`、判分器找不到就记成做错了）；同时剥掉模型爱加的 `output/` 前缀，
    并挡掉 `..`、绝对路径这类越界写。
    """
    parts = [p for p in str(name).replace("\\", "/").strip().split("/")
             if p not in ("", ".", "..")]
    if parts and parts[0] == "output":
        parts = parts[1:]
    return os.path.join(*parts) if parts else ""


def _materialize(text, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    files = _extract_json_obj(text)
    if not isinstance(files, dict):
        return 0
    n = 0
    for name, content in files.items():
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        rel = _safe_rel(name)
        if not rel:
            continue
        dst = os.path.join(output_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w", encoding="utf-8") as f:
            f.write(content)
        n += 1
    return n

