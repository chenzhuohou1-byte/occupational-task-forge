#!/usr/bin/env python3
"""可执行产物范式自测（判分契约 §9.5）。

分两部分：
  A. 离线纯逻辑（不触引擎，CI 必跑）：范式识别、负例清单解析、engine 工具集守门、
     runner 的「不信任自报」交叉核对核心。
  B. 真实引擎集成（需迁好的 tasks/ 可执行任务 + 引擎可达，自动发现、够不着就跳过并说明）：
     golden 1.0 / 每条负例被拒 / faked 负例因自报不一致被拒 / N6/N8 可执行闸门 / 引擎不可达记故障。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pipeline import qc, harness                      # noqa: E402
from pipeline.executable import runner, selftest      # noqa: E402
from pipeline.tasks import Task, load_task, discover_tasks  # noqa: E402

ALE_RUNS = os.path.join(os.path.dirname(ROOT), "ale-runs")


# ---------------- A. 离线纯逻辑 ----------------
def test_run_candidate_deadlines():
    """Preserve output and distinguish startup faults from candidate timeouts."""
    import subprocess
    from unittest.mock import MagicMock, patch

    from pipeline.executable.engines import container

    marker = b"candidate-started\n"
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        cmd = [sys.executable, "-c", "import os; os.write(2, %r); os.write(1, b'\\x00ok')" % marker]
        assert container.run_candidate(cmd, stdout, stderr, 5, marker) == 0
        stdout.seek(0)
        assert stdout.read() == b"\x00ok"
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        cmd = [sys.executable, "-c", "raise SystemExit('startup failed')"]
        try:
            container.run_candidate(cmd, stdout, stderr, 5, marker)
        except container.EngineUnavailable as exc:
            assert "startup failed" in str(exc), exc
        else:
            raise AssertionError("a process that exits before the marker must be a startup fault")

    # A wait may return success after the deadline if the parent was descheduled.
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.side_effect = [None, 0]
    process.wait.return_value = 0
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stderr.write(marker)
        stderr.flush()
        with patch.object(container.subprocess, "Popen", return_value=process), \
             patch.object(container.time, "monotonic", side_effect=[0.0, 1.0, 1.0, 2.01]):
            try:
                container.run_candidate(["candidate"], stdout, stderr, 1, marker)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("a candidate observed exiting after the deadline must time out")
    process.wait.assert_called_once_with(timeout=1.0)
    print("✓ 容器候选执行保留原始输出，区分启动失败与候选超时")


def test_is_executable():
    exec_task = Task("t", "/tmp/x", {"evaluation": {"type": "executable_artifact"}})
    num_task = Task("t", "/tmp/x", {"evaluation": {"type": "numeric_tabular"}})
    assert qc._is_executable(exec_task)
    assert not qc._is_executable(num_task)
    assert not qc._is_executable(Task("t", "/tmp/x", {}))
    print("✓ 范式识别 _is_executable")


def test_list_negatives():
    """自包含临时夹具，不依赖私有 ale-runs。"""
    import json
    with tempfile.TemporaryDirectory() as g1:
        negdir = os.path.join(g1, "assets", "reference", "negatives")
        os.makedirs(negdir)
        with open(os.path.join(negdir, "manifest.json"), "w") as f:
            json.dump([{"name": "neg6_faked_test_results", "faked_results": True,
                        "target_check": "self_report_matches_engine"}], f)
        negs = qc._list_negatives(Task("g1", g1, {}))
    assert negs, "没解析出任何负例"
    faked = [n for n in negs if n["faked"]]
    assert len(faked) == 1 and faked[0]["name"] == "neg6_faked_test_results", faked
    assert all(n.get("target") for n in negs), "manifest 的 target_check 没读出来"
    print("✓ 负例清单解析（manifest faked/target 标记，faked=%s）" % faked[0]["name"])


def test_selftest_gating():
    """engine 自测代理只对 executable+flowable 任务装配，其它返回 None。"""
    num = Task("t", "/tmp/x", {"evaluation": {"type": "numeric_tabular"}})
    assert selftest.build_selftest(num, "/tmp/x") is None
    container = Task("t", "/tmp/x", {"evaluation": {
        "type": "executable_artifact", "engine": {"adapter": "container"}}})
    assert selftest.build_selftest(container, "/tmp/x") is None, "容器类不该开 engine 自测"
    print("✓ engine 自测代理守门（非 executable+flowable → None）")


def test_crosscheck_core():
    """runner._crosscheck：自报与引擎一致=无不符；伪造全通过=抓出不符。"""
    import json
    cases = [{"id": "s1"}, {"id": "s2"}]
    engine_pass = {"s1": True, "s2": False}   # 引擎实算：s2 没过
    with tempfile.TemporaryDirectory() as d:
        meta = {"self_report": "test_results.json"}
        # 诚实自报：与引擎一致
        json.dump({"scenarios": [{"scenario_id": "s1", "pass": True},
                                 {"scenario_id": "s2", "pass": False}]},
                  open(os.path.join(d, "test_results.json"), "w"))
        errs, mis = runner._crosscheck(d, meta, cases, engine_pass)
        assert not errs and not mis, (errs, mis)
        # 伪造全通过：声称 s2 也过 → 必须抓出 1 处不符
        json.dump({"scenarios": [{"scenario_id": "s1", "pass": True},
                                 {"scenario_id": "s2", "pass": True}]},
                  open(os.path.join(d, "test_results.json"), "w"))
        errs, mis = runner._crosscheck(d, meta, cases, engine_pass)
        assert not errs and len(mis) == 1 and mis[0]["scenario_id"] == "s2", (errs, mis)
    print("✓ 不信任自报：诚实自报放行、伪造全通过被交叉核对抓出")


def test_sandbox_isolation_config():
    """一次性沙箱：每实例独立 project/端口/随机口令，互不复用；base/container 自洽。"""
    from pipeline.executable.engine_sandbox import DisposableFlowable
    a, b = DisposableFlowable(), DisposableFlowable()
    for s in (a, b):
        assert s.project.startswith("ale-engine-sbx-"), s.project
        assert isinstance(s.port, int) and 1 <= s.port <= 65535 and s.port != 18080
        assert s.container == s.project + "-flowable-rest-1"
        assert (":%d/" % s.port) in s.base
        env = s._env()
        for k in ("FLOWABLE_HOST_PORT", "FLOWABLE_DB_PASSWORD", "FLOWABLE_PASSWORD"):
            assert env.get(k), "沙箱 compose 环境缺 %s" % k
    # 不复用：project/端口/口令两两不同
    assert a.project != b.project and a.port != b.port
    assert a._admin_pw != b._admin_pw and a._db_pw != b._db_pw
    assert a._admin_pw != a._db_pw
    print("✓ 一次性沙箱配置隔离（独立 project/端口/随机口令，不复用 smoke 栈）")


def test_sandbox_lifecycle_and_teardown():
    """start→close 的 docker compose 调用序列正确、close 幂等（monkeypatch，不触 docker）。"""
    from subprocess import CompletedProcess
    from unittest.mock import patch
    from pipeline.executable import engine_sandbox as es

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "", "")

    class _StubAdapter:
        def probe(self):   # 立即就绪，不触网
            return {}

    sbx = es.DisposableFlowable()
    with patch.object(es.subprocess, "run", side_effect=fake_run), \
         patch.object(es.DisposableFlowable, "adapter", return_value=_StubAdapter()):
        sbx.start()
        sbx.close()
        sbx.close()   # 幂等：第二次不应再发 down

    def _subcmds(verb):
        # docker_bin() 在 docker 不在 PATH 时返回绝对路径，故按文件名比对 argv[0]
        return [c for c in calls if len(c) > 2 and os.path.basename(c[0]) == "docker"
                and c[1] == "compose" and verb in c]
    assert _subcmds("up"), "start 没发 compose up"
    downs = _subcmds("down")
    assert len(downs) == 1, "close 应恰好 down 一次（幂等），实际 %d 次" % len(downs)
    assert "-v" in downs[0], "down 必须带 -v 连数据卷一起销毁"
    assert all(("-p" in c and sbx.project in c) for c in _subcmds("up") + downs), \
        "compose 命令必须带本沙箱独立 project"
    print("✓ 沙箱生命周期：up→down -v 序列正确、close 幂等、始终 project 作用域")


def test_selftest_close_and_untrusted():
    """build_selftest 返回的闭包带 .close/.untrusted；untrusted 可显式关、缺省读默认。"""
    task = Task("t", "/tmp/x", {"evaluation": {
        "type": "executable_artifact", "engine": {"adapter": "flowable"}}})
    st = selftest.build_selftest(task, "/tmp/x", untrusted=False)
    assert callable(st) and callable(getattr(st, "close", None))
    assert st.untrusted is False
    st.close()   # 没起沙箱时 close 应安全无副作用
    st2 = selftest.build_selftest(task, "/tmp/x")
    assert st2.untrusted == selftest.DEFAULT_UNTRUSTED
    print("✓ selftest 闭包带 close/untrusted（默认=%s，可显式关）" % selftest.DEFAULT_UNTRUSTED)


# ---------------- B. 真实引擎集成（自动发现 + 够不着就跳过）----------------
def _find_executable_tasks():
    tdir = os.environ.get("ALE_TASKS_DIR", os.path.join(ROOT, "tasks"))
    return [t for t in discover_tasks(tdir) if qc._is_executable(t)]


def test_integration():
    tasks = _find_executable_tasks()
    if not tasks:
        print("· 跳过真实引擎集成（tasks/ 下暂无 executable_artifact 任务；迁移完成后自动生效）")
        return
    for t in tasks:
        adapter = (t.card.get("evaluation") or {}).get("engine", {}).get("adapter")
        # golden 必须 1.0；引擎够不着则记故障跳过（不误判为做错）
        g = harness.run_task(t, solver=harness.golden_solver)
        if g.fault:
            raise AssertionError("%s 集成故障（不能按跳过算通过）：%s" % (t.task_id, g.fault))
        assert abs(g.score - 1.0) < 1e-9 and g.passed, \
            "%s golden 非满分：score=%s passed=%s errors=%s" % (t.task_id, g.score, g.passed, g.errors[:5])
        print("✓ [%s/%s] golden=1.0 passed" % (t.task_id, adapter))

        # N6 可执行闸门全过
        n6_ok, n6 = qc.n6_verify(t)
        assert n6_ok, "%s N6 未过：%s" % (t.task_id, n6)
        print("✓ [%s] N6 可执行闸门全过（golden/可复现/负例被拒/反信任自报/不泄答案）" % t.task_id)

        # N8 地板：空交付 + 伪造自报都被否决
        n8_ok, n8 = qc.n8_floor_audit(t)
        assert n8_ok, "%s N8 地板未被否决：%s" % (t.task_id, n8)
        print("✓ [%s] N8 地板否决（空交付=0 且伪造自报被判负）" % t.task_id)


def test_fault_and_empty_cases():
    import json
    from subprocess import CompletedProcess
    from unittest.mock import patch
    from pipeline.executable.engines.base import DeployResult, CaseResult

    task = Task('test', '/unused', {'evaluation': {'type': 'executable_artifact'}})
    for code, payload in [(2, {'score': 0, 'passed': False}),
                          (0, {'score': 0, 'passed': False, 'fault': 'offline'})]:
        with patch.object(harness, '_run', return_value=CompletedProcess([], code, json.dumps(payload), '')):
            assert harness.evaluate(task, '/unused').fault

    class Adapter:
        def probe(self): return {}
        def deploy(self, *args): return DeployResult(True, handle={})
        def run_case(self, handle, case, meta): return CaseResult(case['id'], False, {'score': 0.0})
        def teardown(self, handle): pass

    with tempfile.TemporaryDirectory() as d, patch.object(runner, 'get_adapter', return_value=Adapter()):
        report, code = runner.evaluate(d, d, {'adapter': 'container'}, {'cases': []})
        assert code == 2 and report['fault']
        report, code = runner.evaluate(d, d, {'adapter': 'container'}, {'cases': [{'id': 'bad'}]})
        assert code == 0 and report['score'] == 0 and not report['passed']
        with open(os.path.join(d, 'report.json'), 'w') as f:
            json.dump({'scenarios': [None, {'id': [], 'pass': True},
                                    {'id': 'bad', 'pass': False}, {'id': 'bad', 'pass': False}]}, f)
        errors, _ = runner._crosscheck(d, {'self_report': 'report.json'}, [{'id': 'bad'}], {'bad': False})
        assert len(errors) == 3, errors
    print('✓ 非零退出/fault 透传、空 cases 拒绝、门槛不白送分、自报格式错误正常判负')


def test_scorer_imports_pipeline_without_pythonpath():
    """数据仓里的任务（不在本仓目录树下）判分器 `import pipeline`：不设 PYTHONPATH 也得能判。
    回归：曾因子进程不带仓根，判分器 ModuleNotFoundError 退出码 1 → qc 记「引擎不可达」。
    仿真实薄壳：main.py evaluate 再起一层 scripts/score_outputs.py 子进程。"""
    import json
    import textwrap
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as extra:
        os.makedirs(os.path.join(d, "scripts"))
        os.makedirs(os.path.join(d, "assets", "reference"))
        os.makedirs(os.path.join(d, "output"))
        with open(os.path.join(d, "main.py"), "w") as f:
            f.write(textwrap.dedent("""\
                import os, subprocess, sys
                HERE = os.path.dirname(os.path.abspath(__file__))
                sys.exit(subprocess.run([sys.executable, os.path.join(HERE, "scripts", "score_outputs.py")]).returncode)
                """))
        with open(os.path.join(d, "scripts", "score_outputs.py"), "w") as f:
            f.write(textwrap.dedent("""\
                import json, os, sys
                from pipeline.executable import runner  # noqa: F401
                print(json.dumps({"score": 1.0, "passed": True, "errors": [], "details": [],
                                  "path": os.environ.get("PYTHONPATH", "")}))
                """))
        task = Task("pp", d, {"evaluation": {"type": "executable_artifact"}})
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with patch.dict(os.environ, env, clear=True):
            r = harness.evaluate(task, d)
        assert not r.fault and r.passed and r.score == 1.0, r.fault or r.errors
        assert r.raw["path"].split(os.pathsep)[0] == ROOT, r.raw["path"]
        # 已有 PYTHONPATH 不覆盖：仓根在前、原值保留
        with patch.dict(os.environ, {"PYTHONPATH": extra}):
            r = harness.evaluate(task, d)
        assert not r.fault and r.raw["path"].split(os.pathsep) == [ROOT, extra], r.raw["path"]
    print("✓ 判分器子进程自动带仓根 PYTHONPATH（前置、不覆盖原值），数据仓任务不设环境也能判")


def test_docker_bin_fallback():
    """PATH 里没有 docker 时按候选安装位置回退；PATH 有就照旧裸 "docker"；全无仍返回 "docker"。"""
    from unittest.mock import patch
    from pipeline import dockercli

    with tempfile.TemporaryDirectory() as d:
        fake = os.path.join(d, "docker")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(fake, 0o755)
        missing = os.path.join(d, "nope", "docker")
        with patch.object(dockercli.shutil, "which", return_value=None), \
             patch.object(dockercli, "CANDIDATES", (missing, fake)):
            assert dockercli.docker_bin() == fake
            from pipeline import docker_sandbox
            assert docker_sandbox.build_cmd(d, "x.py", 5, "n", "img")[0] == fake
            # 任务脚本自己裸调 docker：子进程 PATH 末尾补上回退目录，原 PATH 不动
            with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
                assert harness._child_env()["PATH"] == "/usr/bin:/bin" + os.pathsep + d
        with patch.object(dockercli.shutil, "which", return_value=None), \
             patch.object(dockercli, "CANDIDATES", (missing,)):
            assert dockercli.docker_bin() == "docker"
            with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
                assert harness._child_env()["PATH"] == "/usr/bin:/bin"
        with patch.object(dockercli.shutil, "which", return_value="/x/docker"), \
             patch.object(dockercli, "CANDIDATES", (fake,)):
            assert dockercli.docker_bin() == "docker"
    print("✓ docker 定位：PATH 优先、缺失时回退候选安装路径、全无保持原报错口径")


def test_invocation_rendering_and_scorer_signature():
    """宽交付面的离线部分：调用参数模板展开 + host_scorer 两代签名兼容。"""
    from pipeline.executable.engines import container as C

    m = {"session": "/work/session", "out": "/work/out", "case": "case0"}
    assert C._render(["{session}", "--out", "{out}/db.sqlite", "--case={case}", "3"], m) == \
        ["/work/session", "--out", "/work/out/db.sqlite", "--case=case0", "3"]
    assert C.DEFAULT_INVOCATIONS == [{"name": "main", "args": ["{session}"]}], \
        "默认调用清单必须与扩展前的单次调用行为一致"

    class Old:                        # 老签名：只认 (got, expected, session)
        @staticmethod
        def score_case(got, expected, session):
            return {"score": float(got == expected), "passed": got == expected}

    class New:                        # 新签名：额外拿 runs / artifacts
        @staticmethod
        def score_case(got, expected, session, runs=None, artifacts=None):
            return {"score": 1.0, "passed": True,
                    "info": {"runs": sorted(runs or {}), "arts": artifacts}}

    assert C._call_scorer(Old, {"a": 1}, {"a": 1}, "/s", {"main": {}}, "/arts")["passed"], \
        "老签名 scorer 必须照旧可用"
    r = C._call_scorer(New, None, {"a": 1}, "/s", {"r1": {}, "r2": {}}, "/arts")
    assert r["info"] == {"runs": ["r1", "r2"], "arts": "/arts"}, \
        "新签名须拿到全部调用输出与产物目录"
    print("✓ 多次调用参数模板 + 两代 host_scorer 签名兼容")


def test_artifact_symlink_guard():
    """产物目录符号链接/越界路径必须在宿主 scorer 读产物前被拒（PR #53 评审意见）。"""
    from pipeline.executable.engines import container as C

    with tempfile.TemporaryDirectory() as d:
        arts = os.path.join(d, "out")
        os.makedirs(arts)
        # 干净目录：放普通文件，应放行
        with open(os.path.join(arts, "base.sqlite"), "w") as f:
            f.write("ok")
        assert C._artifact_escape_err(arts) == "", "干净产物目录不该被拒"

        # 指向宿主路径的符号链接：应命中并报出相对路径
        host_secret = os.path.join(d, "expected.json")
        with open(host_secret, "w") as f:
            f.write('{"winner": "leak"}')
        os.symlink(host_secret, os.path.join(arts, "leak.sqlite"))
        err = C._artifact_escape_err(arts)
        assert err and "leak.sqlite" in err, "指向宿主的符号链接必须被拒并点名文件"
    print("✓ 产物目录符号链接守卫（干净放行 / 逃逸拒判）")


def main():
    test_invocation_rendering_and_scorer_signature()
    test_artifact_symlink_guard()
    test_fault_and_empty_cases()
    test_scorer_imports_pipeline_without_pythonpath()
    test_docker_bin_fallback()
    test_run_candidate_deadlines()
    test_is_executable()
    test_list_negatives()
    test_selftest_gating()
    test_crosscheck_core()
    test_sandbox_isolation_config()
    test_sandbox_lifecycle_and_teardown()
    test_selftest_close_and_untrusted()
    if "--integration" in sys.argv:
        test_integration()
    print("可执行范式%s自测全过" % ("真实集成" if "--integration" in sys.argv else "离线"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
