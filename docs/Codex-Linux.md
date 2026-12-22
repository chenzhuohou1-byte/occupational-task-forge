# Codex 的 Linux 应用考场

## 已登记的运行环境

本档 `codex-linux-amd64-v1` 将 CLI 与专业软件分开运行。Godot 和 Web 的 CLI 位于 Apple Silicon Mac，Docker 服务端为 Linux ARM64，应用在仿真的 Linux AMD64 容器内运行。GIS 使用原生 Linux x86_64 主机、CLI 和 Docker 服务端。结果使用独立的公钥名单和标尺，原 macOS 文本档 `frontier-v3` 的环境、预算与签名保持不变。看图仍按试测处理。

| 题卡 evaluation.runtime | 容器内工具 | 每个容器的资源 |
|---|---|---|
| `linux-amd64-godot472-v1` | Godot 4.7.2、Xvfb | 2 核、3,072 MiB |
| `linux-amd64-web-v1` | Python、Node、npm、Chromium | 2 核、3,072 MiB |
| `linux-amd64-gis-v1` | QGIS 3.44.14、GDAL 3.13.3、PROJ 9、PDAL、pdal_wrench | 4 核、15,259 MiB（约 16 GB） |

题卡还须写入 `evaluation.codexProfile` 为 `codex-linux-amd64-v1`。考场配置只取自 [框架注册表](../runtime/codex_runtimes.json)，包括 CLI 平台、Docker 平台、镜像完整 ID、CLI 二进制摘要和资源上限。应用探针和命令队列由框架控制。资格登记在 [codex_profile.py](../pipeline/codex_profile.py)，每个标签须与已核准的配置摘要一致。镜像在本机事先准备好，执行时不会下载镜像。

## 原生 Linux 主机

使用固定摘要的 Linux x86_64 CLI。Bubblewrap 需要在沙箱内重新执行该程序，框架将这一份二进制文件单独设为只读，不开放其上层目录。将 `TMPDIR` 指向本账号专用、权限为 0700 的独立工作目录，放在系统 /tmp 以外。这样可以保持系统临时目录禁读。工作目录、登录缓存、题包与签名私钥分开保存。

需要通过经授权的 HTTPS 代理访问模型时，可在本次启动前显式设置 `N7_CODEX_HTTPS_PROXY`。该设置只传给宿主 CLI。考生命令不继承宿主环境，应用容器继续禁用外部网络。勿向仓库或日志写入代理地址或登录信息。替换镜像、CLI、资源或宿主平台都需要重新验证。当前 GIS 镜像未自动加载可选的 HDF 和 IceBridge 读取插件。依赖这两个插件的任务需另行验证。

## 开始前

在框架根目录，先指定锁定版本 CLI 的绝对路径 `N7_CODEX_BIN`，另用环境变量 `PUBLIC_KEY` 指向签署人的 **公钥**。下列两步不调用模型。

```sh
TAG=linux-amd64-godot472-v1
python3 n7_codex.py --check-login "$TAG"
python3 n7_codex.py --check-setup "$PUBLIC_KEY" --setup-runtime "$TAG"
```

第一步核对 CLI 版本、摘要和本地登录状态，不验证实际模型服务可用性。第二步核对公钥、Docker 资源、镜像身份、CLI 沙箱隔离、容器网络、工具入口和合成文件回读。测试中，考生侧无法读到工作区上层的模拟考官文件，无法写入 input 和 software。容器只能使用内部回环通信，宿主机没有开放 Docker 套接字给考生。

若已经获得一次合成调用的授权，可在新的 `PROBE_OUT` 目录执行下一条命令。它会调用模型，要求在容器中转换随机短串，核对实际输出、工具调用和用量后保存记录，不读取任何真实任务，不签名、不计分。

```sh
python3 n7_codex.py --probe-linux "$TAG" --probe-out "$PROBE_OUT"
```

## 正式运行与复判

`TASK_DIR` 为题包目录，`CAMPAIGN` 为题包以外的新目录，按题按版本分开。先核定考生材料、完整判分流程和资格，再启动。每个操作账号同一时间只运行一个 Linux 批次。以下三步分别是启动、离线复判和授权签署，签署人的私钥始终留在本机。

```sh
python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --runs 10 --policy reject4
python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --replay
python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --replay --sign-key "$SIGN_KEY"
```

- `reject4` 在第 4 次满分且还未满十轮时提前筛退。提前结束的记录不能签作十轮定级结果。单轮上限 1,500 秒，每次 Linux 命令上限 300 秒。
- 考生依次执行 `software/check-runtime`、`software/linux < 脚本`。每次 Linux 命令启动新容器。需要同时运行服务和浏览器时，放在同一脚本。目录为 `/work`，只读 `input/` 和 `software/`，跨命令保留 `_scratch/` 和 `output/`。容器内 `/tmp` 在命令结束时清空。Web 工具允许在本容器的 tmpfs 运行安装后的命令，其他专业环境默认禁用该挂载的执行权限。
- 队列只传给固定镜像内的 shell 标准输入，最多 1 MiB。命令输出最多回传 256 KiB。宿主按独立文件描述符处理普通单链接请求，不接受考生指定的镜像、挂载路径、宿主环境变量或主机参数。专业工具需要的可执行文件和依赖必须在经审查的镜像内。
- 脚本内的 `timeout` 也会返回 124。框架记录本次实际下发的秒数（受整轮剩余时间约束）和从启动前到回收后的耗时。仅当普通命令提前超过 1 秒返回 124 时，将该退出码和输出交还考生。探针失败、接近或达到外层限时、缺少限时记录时仍按故障处理。离线复判沿用同一规则，旧故障记录不能据此补造回执。
- 环境故障、工具超时、用量缺失或矛盾时停止，保留原卷和故障记录，不计为零分。工具记录包含命令和返回内容的摘要，CLI 事件保留在批次目录。每轮 `submission.json` 在判分前固定原卷、线程和用量，可发现归档后单个文件的改动。正式防篡改凭据为核验通过的最终批次签名。
- 若报告含 `_pendingJudge`，先恢复判分条件，再用 `--replay` 复判原卷。核对无故障后，在原启动命令加 `--resume` 继续。仍有无法核实的用量、工具记录或原卷变更时，不自动补发。更改任务内容或运行环境后应重新核定版本和批次。

## 在原生 Linux 或新镜像上做离线检查

仅需 Python、Docker 与对应的本地固定镜像。用 Docker 在本机识别的完整镜像 ID 填写 `IMAGE_ID`。套件可选 `python`、`godot`、`web`、`gis`。服务端为 Linux ARM64 时，将 `--docker-platform` 改为 `linux/arm64`。用于申请登记时还需加 `--codex-sandbox`，以锁定版 CLI 做真实宿主沙箱核验。该检查不调用模型。

```sh
python3 -m pipeline.codex_linux --image "$IMAGE_ID" --suite godot \
  --docker-platform linux/amd64 --cpus 2 --memory-mib 3072 --spec "$NEW_SPEC"
```

检查结果只说明所选组合的实测情况。合成通过不自动登记资格，临时规格文件不由跑分器加载。新镜像仍需核对来源、依赖、无题目和机密、专业软件完整流程与资源峰值，并用新标签单独登记。
