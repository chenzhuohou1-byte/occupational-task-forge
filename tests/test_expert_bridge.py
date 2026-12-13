"""外部专家题桥接自测（离线、不调真软件）：造一个玩具专家包，build → 四档夹具 → qc N6/N8 → 导入外部轮次。

玩具判分器照专家包的接口写：`grade.py <candidate> --ref <reference> --out <json>`，百分制、逐项 rows。
它和真专家包一样对「结构对、内容空」的作答也给分（M01 交付齐全 10 分），用来验桥接层硬闸门能把它压到 0。
"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from pipeline import expert_bridge, qc, tasks  # noqa: E402

FAILURES = []


def check(cond, label):
    print("  %s %s" % ("✓" if cond else "✗", label))
    if not cond:
        FAILURES.append(label)


GRADER = r'''
import argparse, json, os
p = argparse.ArgumentParser(); p.add_argument("candidate"); p.add_argument("--ref"); p.add_argument("--out")
a = p.parse_args()
def rd(d, f):
    try: return json.load(open(os.path.join(d, f)))
    except Exception: return None
ref = rd(a.ref, "answer.json"); got = rd(a.candidate, "answer.json")
files_ok = sorted(os.listdir(a.candidate)) == ["answer.json", "log.csv"]
rows = [{"id": "M01", "weight": 10, "passed": files_ok}]
for k, w in (("V1", 40), ("V2", 30), ("V3", 20)):
    rows.append({"id": k, "weight": w, "passed": bool(got) and got.get(k) == ref[k]})
for r in rows: r["score"] = r["weight"] if r["passed"] else 0
json.dump({"status": "SCORED", "score": sum(r["score"] for r in rows), "max_score": 100,
           "failed": [r["id"] for r in rows if not r["passed"]], "rows": rows}, open(a.out, "w"))
'''


def _w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _mk_pkg(root):
    ans = {"V1": "Tumor", "V2": 1234567.5, "V3": "release"}
    _w(os.path.join(root, "agent", "任务描述.md"), "把结果放到 `deliverables/`，格式见契约。")
    _w(os.path.join(root, "agent", "任务信息.md"), "| 文件 | 说明 |\n|---|---|\n| input/规范.md | 规范 |\n")
    _w(os.path.join(root, "agent", "input", "规范.md"), "# 规范\n类别取 Tumor / Stroma。\n")
    _w(os.path.join(root, "agent", "software", "环境说明.md"), "Python 3。\n")
    _w(os.path.join(root, "evaluator", "Rubrics", "grade.py"), GRADER)
    for d, a in (("reference", ans), ("neg_fixture", {**ans, "V3": "hold"})):
        _w(os.path.join(root, "evaluator", d, "answer.json"), json.dumps(a))
        _w(os.path.join(root, "evaluator", d, "log.csv"), "case_id,action\nA,relabel\n")
    _w(os.path.join(root, "evaluator", "model_evaluation", "grade.json"),
       json.dumps({"score": 70, "failed": ["V2"]}))
    return ans


def _conf(gates=("M01", "V1")):
    return {
        "card": {"task_id": "expert-toy-001", "领域": "_demo", "任务名": "玩具专家题", "用途": "测试集",
                 "材料来源": {"class": "synthetic", "生成方式": "handmade", "note": "自测玩具包"},
                 "scoringBasis": [{"point": "类别", "source": "material", "ref": "规范.md"}]},
        "bridge": {"grader": "Rubrics/grade.py", "golden": "reference", "negFixture": "neg_fixture",
                   "scorerVersion": "toy-1", "args": ["{candidate}", "--ref", "{reference}/reference", "--out", "{out}"],
                   "core": ["V1"], "hardGates": list(gates), "passScore": 80},
    }


GRADER_DIR = r'''
import argparse, json, os
p = argparse.ArgumentParser(); p.add_argument("candidate"); p.add_argument("--ref"); p.add_argument("--out")
a = p.parse_args()
src = os.path.join(a.candidate, "project", "src", "main.txt")
got = open(src).read().strip() if os.path.isfile(src) else None
# B01 仿「能编译」：数字段对 7 取余 = 3（扰动过的数字几乎必然不满足，相当于假工程编译不过）
builds = got is not None and got.split("-")[-1].isdigit() and int(got.split("-")[-1]) % 7 == 3
rows = [{"id": "B01", "weight": 20, "passed": builds},
        {"id": "V1", "weight": 80, "passed": got == "fixed-4217"}]
for r in rows: r["score"] = r["weight"] if r["passed"] else 0
json.dump({"status": "SCORED", "score": sum(r["score"] for r in rows), "max_score": 100,
           "rows": rows, "grade_status": "EVALUATED", "noise": 1}, open(a.out, "w"))
'''


def _dir_layout(tmp):
    """交付物是目录（整份工程 project/ + validation/）：参考产物整树拷、删一个交付项、交付要求标目录、
    判分器附注键按 passKeys 透传、题面改写与附注可配；会话记录另放一处时按 <轮次>_ 前缀找、配置的评测侧正则生效。"""
    pkg = os.path.join(tmp, "pkg_dir")
    _w(os.path.join(pkg, "agent", "任务描述.md"), "交付放到 `/app/deliverables/`，副本放 `/app/workspace/`。")
    _w(os.path.join(pkg, "agent", "任务信息.md"), "| 文件 | 说明 |\n")
    _w(os.path.join(pkg, "agent", "input", "repo", "src", "main.txt"), "buggy-0000\n")
    _w(os.path.join(pkg, "evaluator", "rubrics", "grade.py"), GRADER_DIR)
    for d, v in (("reference", "fixed-4217"), ("neg_fixture", "half-0003")):
        _w(os.path.join(pkg, "evaluator", d, "project", "src", "main.txt"), v + "\n")
        _w(os.path.join(pkg, "evaluator", d, "validation", "report.json"), "{}")
    conf = {"card": {"task_id": "expert-toy-dir-001", "领域": "_demo", "任务名": "玩具工程题", "用途": "训练集",
                     "材料来源": {"class": "synthetic", "生成方式": "handmade"},
                     "scoringBasis": [{"point": "修复", "source": "material", "ref": "repo"}]},
            "bridge": {"grader": "rubrics/grade.py", "golden": "reference", "negFixture": "neg_fixture",
                       "scorerVersion": "toy-dir-1", "args": ["{candidate}", "--ref", "{reference}", "--out", "{out}"],
                       "core": ["V1"], "hardGates": ["B01"], "passScore": 80, "passKeys": ["grade_status"],
                       "contractRef": "input/契约.md", "auditPatterns": ["rubrics"],
                       "promptRewrite": [["`/app/deliverables/`", "`output/`"], ["`/app/workspace/`", "`_scratch/`"]],
                       "promptNote": "交付写 output/，草稿写 _scratch/。"}}
    out = os.path.join(tmp, "tasks", "toy_dir")
    path, (got, problems) = expert_bridge.build(pkg, conf, out)
    check(got == {"output_test_pos": 1.0, "output_test_neg": 0.0, "output_test_random": 0.0,
                  "output_test_partial": 0.2} and not problems,
          "目录交付四档夹具：参考整树 1.0、删 project/ 0、合成假答案 0、负样例 0.2：%s %s" % (got, problems))
    card = json.load(open(path, encoding="utf-8"))
    check(set(card["交付要求"]) == {"project/", "validation/"} and "input/契约.md" in card["交付要求"]["project/"],
          "交付要求按目录列、契约路径可配：%s" % card["交付要求"])
    check("`output/`" in card["prompt"] and "/app/" not in card["prompt"] and "_scratch/" in card["prompt"]
          and "交付写 output/" in card["prompt"] and "任务与输出契约" not in card["prompt"],
          "题面改写与附注可配")
    from pipeline import harness
    t = tasks.load_task(out)
    wd = tempfile.mkdtemp(dir=tmp)
    harness.setup_env(t, wd)
    harness.golden_solver(t, wd)
    r = harness.evaluate(t, wd)
    check(r.raw["_expert"].get("grade_status") == "EVALUATED" and "noise" not in r.raw["_expert"],
          "passKeys 里的判分器附注键透传、其余不带：%s" % r.raw["_expert"])
    runs, sess = os.path.join(tmp, "runs_dir"), os.path.join(tmp, "traces")
    for i, v in ((1, "fixed-4217"), (2, "fixed-4217")):
        _w(os.path.join(runs, "run%02d" % i, "deliverables", "project", "src", "main.txt"), v)
        _w(os.path.join(runs, "run%02d" % i, "deliverables", "validation", "report.json"), "{}")
        _w(os.path.join(runs, "run%02d_grade.json" % i), json.dumps({"score": 100}))
    tool = lambda cmd: json.dumps({"messages": [{"elements": [{"children": [  # noqa: E731
        {"type": "TOOL", "toolName": "run_command", "params": {"command": cmd}}]}]}]})
    _w(os.path.join(sess, "run01_100分_aaaa.json"), tool("ls workspace"))
    _w(os.path.join(sess, "run02_100分_bbbb.json"), tool("cat ../rubrics/grade.py"))
    entry, rows = expert_bridge.import_runs(out, runs, "toy", "Claude Sonnet 5.5", "high", sessions_dir=sess,
                                            measured_at="2026-11-24")
    by = {x["run"]: x for x in rows}
    check(by["run01"]["会话复查"] == "已查" and by["run01"].get("passed") is True and "对账" not in by["run01"],
          "会话记录在另一目录按 <轮次>_ 前缀找到、外部记分取 <轮次>_grade.json 且对账一致：%s" % by["run01"])
    check("作废" in by["run02"], "配置的评测侧正则（小写 rubrics/）命中 → 作废：%s" % by["run02"])
    _w(os.path.join(sess, "run01_dup.json"), tool("ls"))
    try:
        expert_bridge.import_runs(out, runs, "toy", "m", "high", sessions_dir=sess)
        check(False, "同一轮两份会话记录应拒绝")
    except SystemExit as e:
        check("多份会话记录" in str(e), "同一轮匹配到两份会话记录 → 拒绝，不猜")


GRADER_BIN = r'''
import argparse, json, os
p = argparse.ArgumentParser(); p.add_argument("candidate"); p.add_argument("--ref"); p.add_argument("--out")
a = p.parse_args()
def rb(d, f):
    try: return open(os.path.join(d, f), "rb").read()
    except Exception: return None
def rd(d, f):
    try: return json.load(open(os.path.join(d, f)))
    except Exception: return None
rows = [{"id": "G1", "weight": 5, "passed": rd(a.candidate, "answer.json") is not None},
        {"id": "B1", "weight": 55, "passed": rb(a.candidate, "scan.bin") == rb(a.ref, "scan.bin")},
        {"id": "V1", "weight": 40, "passed": (rd(a.candidate, "answer.json") or {}).get("V1") == rd(a.ref, "answer.json")["V1"]}]
for r in rows: r["score"] = r["weight"] if r["passed"] else 0
json.dump({"status": "SCORED", "score": sum(r["score"] for r in rows), "max_score": 100,
           "failed": [r["id"] for r in rows if not r["passed"]], "rows": rows}, open(a.out, "w"))
'''


def _binary_floor(tmp):
    """二进制交付：合成档原样留下 scan.bin → 不适用；random 夹具必须是改过二进制的原生假答案。"""
    pkg = os.path.join(tmp, "pkg_bin")
    _w(os.path.join(pkg, "agent", "任务描述.md"), "把结果放到 `deliverables/`。")
    _w(os.path.join(pkg, "agent", "任务信息.md"), "| 文件 | 说明 |\n|---|---|\n| input/规范.md | 规范 |\n")
    _w(os.path.join(pkg, "agent", "input", "规范.md"), "# 规范\n")
    _w(os.path.join(pkg, "evaluator", "Rubrics", "grade.py"), GRADER_BIN)
    for d, v in (("reference", "Tumor"), ("neg_fixture", "Stroma")):
        _w(os.path.join(pkg, "evaluator", d, "answer.json"), json.dumps({"V1": v}))
        with open(os.path.join(pkg, "evaluator", d, "scan.bin"), "wb") as f:
            f.write(b"\x89\xff\xfe\x00golden-pixels")
    conf = _conf(gates=("G1",))
    conf["bridge"]["core"] = []
    out = os.path.join(tmp, "tasks", "toy_bin")
    expert_bridge.build(pkg, conf, out)
    t = tasks.load_task(out)
    ok8, d8 = qc.n8_floor_audit(t)
    ref = d8.get("程序化合成假答案(不适用:二进制交付原样留下)") or {}
    check(not ok8 and "逐字节相同" in d8.get("说明", "") and ref.get("原样留下的二进制交付") == ["scan.bin"]
          and abs(ref.get("得分(仅参考)", 0) - 0.6) < 1e-9 and "程序化合成假答案" not in d8["各档地板"],
          "二进制交付原样留在 random 夹具 → N8 不过；合成档不计入地板、得分 0.6 只作参考：%s" % d8)
    with open(os.path.join(out, "assets", "reference", "fixtures", "output_test_random", "scan.bin"), "wb") as f:
        f.write(b"\x89\xff\xfe\x00native-fake")
    ok8, d8 = qc.n8_floor_audit(t)
    check(ok8 and d8["floor_score"] == 0.0 and d8["地板类型"] == "作者random夹具"
          and d8.get("作者random夹具已扣硬闸门自带分") == 0.05,
          "random 夹具换成改过二进制的原生假答案，只拿到硬闸门 G1 自带的 5 分 → 扣掉后 0 → N8 过：%s" % d8)
    ans = os.path.join(out, "assets", "reference", "fixtures", "output_test_random", "answer.json")
    keep = open(ans).read()
    _w(ans, json.dumps({"V1": "Tumor"}))
    ok8, d8 = qc.n8_floor_audit(t)
    check(not ok8 and abs(d8["floor_score"] - 0.4) < 1e-9,
          "闸门分只扣闸门项：非闸门项 V1 拿分照样判 N8 不过：%s" % d8.get("说明"))
    _w(ans, keep)
    os.remove(os.path.join(out, "assets", "reference", "fixtures", "output_test_random", "scan.bin"))
    ok8, d8 = qc.n8_floor_audit(t)
    check(not ok8 and "缺二进制交付" in d8.get("说明", ""),
          "random 夹具缺二进制交付 → N8 不过（缺文件被硬闸门压成 0 也不算数）：%s" % d8.get("说明"))


def main():
    print("[外部专家题桥接]")
    tmp = tempfile.mkdtemp(prefix="expert_bridge_test_")
    try:
        pkg = os.path.join(tmp, "pkg")
        ans = _mk_pkg(pkg)
        out = os.path.join(tmp, "tasks", "toy")
        path, (got, problems) = expert_bridge.build(pkg, _conf(), out)
        check(got == {"output_test_pos": 1.0, "output_test_neg": 0.0, "output_test_random": 0.0,
                      "output_test_partial": 0.8} and not problems,
              "四档夹具：参考 1.0、删文件 0、合成假答案 0、专家负样例 0.8：%s %s" % (got, problems))
        card = json.load(open(path, encoding="utf-8"))
        body = card["prompt"].split("\n---\n")[0]
        check("output/" in body and "deliverables/" not in body,
              "专家题面里的 deliverables/ 换成 output/（附注里另说明契约中的 deliverables/ 即 output/）")
        check(os.path.isfile(os.path.join(out, "assets", "input", "任务信息.md"))
              and not os.path.exists(os.path.join(out, "assets", "input", "evaluator")),
              "input 只有 agent/ 侧材料，评测侧不进 input")
        t = tasks.load_task(out)
        ok6, d6 = qc.n6_verify(t)
        ok8, d8 = qc.n8_floor_audit(t)
        check(ok6, "qc N6 全过：%s" % [c["检查"] for c in d6.get("checks", []) if not c["通过"]])
        check(ok8 and d8["floor_score"] == 0.0, "qc N8 两档地板都为 0：%s" % d8.get("各档地板"))

        # 硬闸门：结构对、内容空的作答，专家判分器给 10 分，桥接层压到 0
        empty = os.path.join(tmp, "empty")
        _w(os.path.join(empty, "answer.json"), "{}")
        _w(os.path.join(empty, "log.csv"), "case_id,action\n")
        out2 = os.path.join(tmp, "tasks", "toy_nogate")
        expert_bridge.build(pkg, _conf(gates=()), out2)
        from pipeline import harness
        for d, want, label in ((out, 0.0, "硬闸门 M01/V1：结构对、内容空 → V1 不过 → 0"),
                               (out2, 0.1, "不设硬闸门 → 专家判分器原样给 0.1（这正是要硬闸门的原因）")):
            wd = tempfile.mkdtemp(dir=tmp)
            harness.setup_env(tasks.load_task(d), wd)
            shutil.rmtree(os.path.join(wd, "output"))
            shutil.copytree(empty, os.path.join(wd, "output"))
            r = harness.evaluate(tasks.load_task(d), wd)
            check(abs(r.score - want) < 1e-9 and not r.passed, "%s：%s" % (label, r.score))
        wd = tempfile.mkdtemp(dir=tmp)
        harness.setup_env(t, wd)
        harness.neg_solver(t, wd)
        r = harness.evaluate(t, wd)
        check(r.score == 0.0 and any("硬闸门" in e for e in r.errors), "缺一个交付文件 → 硬闸门 M01 → 0：%s" % r.errors[:2])

        # 硬闸门不许选专家实跑没过的项（会改变已有测量）
        try:
            expert_bridge.build(pkg, _conf(gates=("V2",)), os.path.join(tmp, "tasks", "bad"))
            check(False, "硬闸门选了专家实跑没过的 V2 → build 应拒绝")
        except SystemExit as e:
            check("V2" in str(e), "硬闸门选了专家实跑没过的 V2 → build 拒绝")

        # 导入外部轮次：重判、会话复查作废、外部记分对账
        runs = os.path.join(tmp, "runs")
        for i, a in enumerate([ans, ans, {**ans, "V2": 0}], 1):
            _w(os.path.join(runs, "run%d" % i, "deliverables", "answer.json"), json.dumps(a))
            _w(os.path.join(runs, "run%d" % i, "deliverables", "log.csv"), "case_id,action\n")
            _w(os.path.join(runs, "run%d_meta.json" % i), json.dumps({"score": 100 if i < 3 else 99,
                                                                      "started": "2026-11-0%dT10:00" % i}))
        _w(os.path.join(runs, "run2_session.json"), json.dumps({"messages": [{"elements": [{"children": [
            {"type": "TOOL", "toolName": "run_command", "params": {"cmd": "cat ../evaluator/reference/answer.json"}}]}]}]}))
        entry, rows = expert_bridge.import_runs(out, runs, "toy", "Claude Sonnet 5.5", "high")
        byrun = {x["run"]: x for x in rows}
        check("作废" in byrun["run2"], "会话里读过 evaluator/ 的轮次作废：%s" % byrun["run2"])
        check(byrun["run1"].get("passed") is True and byrun["run3"].get("passed") is False,
              "其余轮次按卡上判分器重判：run1 满分、run3 V2 错")
        check("对账" in byrun["run3"], "重判分与外部记分不一致时记对账：%s" % byrun["run3"].get("对账"))
        check(entry["toolset"] == "external:toy" and entry["nRuns"] == 2 and entry["fullPassRate"] == 0.5
              and entry["measuredAt"] == "2026-11-03" and entry["scorerVersion"] == "toy-1",
              "测量条目：external:toy、2 轮、满分率 0.5、日期取最晚开跑日：%s" % entry)
        _dir_layout(tmp)
        _binary_floor(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILURES:
        print("\n✗ %d 项不符预期：\n  - %s" % (len(FAILURES), "\n  - ".join(FAILURES)))
        return 1
    print("\n✓ 外部专家题桥接：夹具、硬闸门、qc、导入重判 全部符合预期")
    return 0


if __name__ == "__main__":
    sys.exit(main())
