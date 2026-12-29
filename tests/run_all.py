#!/usr/bin/env python3
"""全仓自测总入口：`python3 tests/run_all.py`（CI 跑的就是这一条）。

为什么要有：框架是公开仓、main 已设强制 PR + 1 评审，但评审全靠人眼读 ——
1008 那三个「前半链路从没跑过」的潜伏 bug 就是这么积累起来的。这里把所有
不花钱、不触网的自测串成一条命令，任何改动都得先过它。

覆盖：
  1) N4 造附件自测（声明式规格 → 真实 xlsx/pdf/docx/csv，含降级与接线）
  2) 程序化地板合成自测（键名/表头/行键保留、值全变）
  3) agent 档动作循环自测（含「协议噪声 → 测量故障」这条诚实性路径、无效步留证 step_XX_fault.json、
     工具标记只计数不改解析）
  4) N7 runner 控制流自测（mock provider，不触网；含「凑够 N 个有效跑」、半截不回填、tier 回填）
  5) 难度分级 / 用途闸门 / 大模型判分多数票 / 设计缺陷登记 / 泄答案闸跳过二进制与大文件 单元自测
  5b) 规模 / 软件两条提示（§8.2，只提示不拦进库）单元自测
  6) 考生 run_python 的 docker 后端（ALE_RUN_SANDBOX=docker）：参数级隔离断言 + 有 docker 时真容器实测
  7) 对自带 `tasks/_demo` 跑 qc：N6/N8 必须全过；难度必须**定不出级**
     （demo 故意是水题且 measuredDifficulty 为空 → 未测 ≠ L1 → 不该进库）
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable


def _run(label, args, env=None):
    e = dict(os.environ)
    e.update(env or {})
    r = subprocess.run([PY] + args, cwd=ROOT, capture_output=True, text=True, env=e)
    if r.returncode != 0:
        print("✗ %s\n--- stdout ---\n%s\n--- stderr ---\n%s"
              % (label, r.stdout[-3000:], r.stderr[-3000:]))
        return False, r
    print("✓ %s" % label)
    return True, r


def check_demo_qc():
    """对 _demo 跑 qc，逐项核对闸门行为（而不是只看一个总布尔）。"""
    env = {"ALE_TASKS_DIR": os.path.join(ROOT, "tasks", "_demo"),
           "ALE_RUNS_DIR": os.path.join(ROOT, ".ci-runs")}
    ok, r = _run("qc 跑通 tasks/_demo", ["-m", "pipeline.cli", "qc", "--all"], env)
    if not ok:
        return False
    data = json.loads(r.stdout)
    rows = [x for x in data["结果"] if x.get("task_id") == "demo-procurement-tally-001"]
    if not rows:
        print("✗ qc 没发现 _demo 任务（tasks/_demo 丢了？）")
        return False
    row = rows[0]
    bad = []
    if not row.get("N6通过"):
        bad.append("N6 应全过，实际失败项：%s"
                   % [c["检查"] for c in row["N6"]["checks"] if not c["通过"]])
    if not row.get("N8通过"):
        bad.append("N8 地板应为 0，实际：%s" % row["N8"].get("各档地板"))
    if row.get("难度可判定"):
        bad.append("难度本该定不出级（demo 是水题、measuredDifficulty 为空）却给出了 "
                   "tier=%s —— 未测 ≠ L1" % row.get("tier"))
    if row.get("进库"):
        bad.append("demo 不该可进库")
    # §6.6 接线：N6 里要有隐性知识出处这一项，且 demo 没写该字段时按「不适用」通过（旧卡不受影响）
    tk = [c for c in row["N6"]["checks"] if c["检查"].startswith("隐性知识出处")]
    if not tk or not tk[0]["通过"]:
        bad.append("N6 缺「隐性知识出处」检查，或 demo 未声明该字段却没通过：%s" % tk)
    # §8.2 提示接线：demo 是 1 个小 csv → 规模不达标；没写 software → 软件不报；且不影响上面的进库判定
    tip = row.get("提示") or {}
    if (tip.get("规模") or {}).get("达标") is not False or (tip.get("软件") or {}).get("达标") is not True:
        bad.append("§8.2 提示不符预期（demo 应规模不达标、软件不报）：%s" % tip)
    if bad:
        print("✗ _demo qc 行为不符预期：\n  - " + "\n  - ".join(bad))
        return False
    print("✓ _demo qc 闸门行为正确（N6/N8 过、难度未测 → 定不出级 → 不进库）")
    return True


def main():
    results = [
        _run("N4 造附件自测", ["-m", "pipeline.attachments_selftest"])[0],
        _run("程序化地板自测", ["-m", "pipeline.floor"])[0],
        _run("agent 档动作循环自测", ["-m", "pipeline.agentsolve"])[0],
        _run("双实现交叉复算自测", ["-m", "pipeline.crosscheck", "--selftest"])[0],
        # casegen 现在把模型代码放进 sandbox-exec worker 跑；CI(Linux) 无 sandbox-exec，
        # 对这两条**可信**自测（跑 crosscheck_cases/good、非不可信模型产物）放行裸跑。
        # mac 上 sandbox-exec 在场 → 该标志被忽略、仍走真沙箱，等于顺带测了沙箱路径。
        _run("casegen 物化半段自测", ["-m", "pipeline.casegen", "--selftest"],
             {"ALE_CASEGEN_UNSANDBOXED": "1"})[0],
        _run("casegen 生成半段自测", ["-m", "pipeline.casegen_build", "--selftest"],
             {"ALE_CASEGEN_UNSANDBOXED": "1"})[0],
        _run("N7 runner 控制流自测", ["n7_run.py", "--selftest"],
             {"ALE_TASKS_DIR": os.path.join(ROOT, "tasks"),
              "ALE_RUNS_DIR": os.path.join(ROOT, ".ci-runs"),
              "N7_TASK": "demo-procurement-tally-001"})[0],
        _run("难度分级/用途闸门自测", ["tests/test_gates.py"])[0],
        _run("前沿选择器 / 筛退 / 身份校验", ["tests/test_frontier.py"])[0],
        _run("Codex Linux 隔离工具与证据", ["tests/test_codex_linux.py"])[0],
        _run("Codex 原件回放与定级", ["tests/test_codex_n7.py"])[0],
        _run("Codex 看图试测与选择器", ["tests/test_frontier_vision.py"])[0],
        _run("网关 token 参数兼容自测", ["tests/test_llm_gateway.py"])[0],
        _run("网关试测流时限和用量上限", ["tests/test_stream_limits.py"])[0],
        _run("试测逐次用量记录", ["tests/test_receipt.py"])[0],
        _run("试测断点恢复与用量核查", ["tests/test_receipt_flow.py"])[0],
        _run("规模/软件提示自测", ["tests/test_realism.py"])[0],
        _run("判分侧看图探针自测", ["-m", "pipeline.visual_judge"])[0],
        # 考生 run_python 的 docker 后端：纯函数部分处处跑；真容器部分本机有 docker 且考生镜像
        # 已构建才跑（CI 无 docker → 自动跳过），镜像不在本地绝不拉取。
        _run("考生沙箱 docker 后端自测", ["tests/test_docker_sandbox.py"])[0],
        _run("外部专家题桥接自测", ["tests/test_expert_bridge.py"])[0],
        _run("可执行范式自测", ["tests/test_executable.py"],
             {"ALE_TASKS_DIR": os.path.join(ROOT, "tasks")})[0],
        check_demo_qc(),
    ]
    n_ok = sum(1 for x in results if x)
    print("\n%d/%d 通过" % (n_ok, len(results)))
    return 0 if n_ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
