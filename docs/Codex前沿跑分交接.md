# 协作者怎样独立跑完并交付一条数据

**谁出题，谁负责跑分、回填和验收。** 你在自己的数据分支造题，在自己的考机上跑模型，把通过 QC 的任务提交到私有数据仓。评审人员检查任务、成绩和证据。

| 你选的前沿档 | 首次准备 |
|---|---|
| Codex CLI（frontier-v3） | 安装并登录指定版本的 Codex，准备匹配的 Apple Silicon 考机，登记自己的跑分公钥。 |
| 已登记的网关模型（frontier-v2） | 配置自己的 iDev 网关凭据和任务运行环境。此路线无需安装 Codex。 |

## 首次使用 Codex

1. 在框架仓干净的 `main` 上执行 `git pull --ff-only origin main`。私有数据仓单独检出，在自己的任务分支上改数据。把 `ALE_TASKS_DIR` 指向该数据仓。
2. 在 Apple Silicon Mac 上安装并登录有权使用 `gpt-6.2-sol` 的 Codex CLI。`codex --version` 应显示 `codex-cli 0.174.0-alpha.17`。考机需要项目的 `py3.12-sci-v3` 科学计算环境；runner 使用 `~/.local/share/uv/python/cpython-3.12.14-macos-aarch64-none` 下的解释器和 `~/ale-runtime/py312` 下的包。若你的机器或 CLI 版本不匹配，可在符合条件的考机上用自己的账号操作，或自行选用已登记的网关考法。需要模型直接看图的题走合格视觉考法。
   新考机已有 uv 时，可以用以下命令准备 Python 环境。请在框架仓根目录执行。已有该环境的考机直接做第 4 步的自检。

   ```sh
   uv python install 3.12.14
   uv venv --python "$HOME/.local/share/uv/python/cpython-3.12.14-macos-aarch64-none/bin/python3.12" "$HOME/ale-runtime/py312"
   uv pip install --python "$HOME/ale-runtime/py312/bin/python" -r runtime/examinee/requirements.txt 'embreex==4.4.0.post1'
   ```

3. 首次跑分时，生成一把个人专用 Ed25519 密钥。已有这把密钥可直接复用。

   ```sh
   mkdir -p ~/.ssh
   ssh-keygen -t ed25519 -f ~/.ssh/ale-n7-codex -C "你的GitHub用户名"
   ```

4. 用框架 PR 将 `~/.ssh/ale-n7-codex.pub` 的一行公钥登记到 `pipeline/codex_profile.py` 中该考法的 `publicKeys`，以自己的 GitHub 用户名作为键。私钥留在个人考机。登记 PR 合入后更新框架，在框架仓根目录执行下面的离线自检。此后每道题都可以自己签名。公钥登记只授权该签署人使用既有标尺，框架仍会验证轮次、任务内容和判分器版本。

   ```sh
   python3 n7_codex.py --check-setup ~/.ssh/ale-n7-codex.pub
   ```

   自检检查公钥登记、CLI 版本、解释器和科学库。任务另需的专用软件及判分镜像也要在考机上备好；模型访问权限由个人登录账号提供。

## 每道题怎么跑

以下命令都在框架仓根目录执行。设置本次任务和批次的路径，批次目录放在任务目录之外，首跑使用一个新目录。

```sh
export ALE_TASKS_DIR="/绝对路径/你的私有数据仓"
TASK_DIR="$ALE_TASKS_DIR/领域/任务目录"
CAMPAIGN="/绝对路径/你的私有跑分目录/任务ID-批次"
SIGN_KEY="$HOME/.ssh/ale-n7-codex"
```

1. **验题。** 先运行 `python3 -m pipeline.cli qc "$TASK_DIR"`，确认 `N6通过` 和 `N8通过`。初次验题时，难度未测可以使 `进库` 暂为 `false`。按[新增数据 playbook 第 7 节](新增一条数据-playbook.md)测所需便宜档并回填。若 QC 已据便宜档判为实测 L1，即可按训练集流程验收。
2. **测前沿档。** 在自己的机器上执行下面的命令。runner 用 GPT-6.2-Sol、high 推理强度独立作答 10 轮，每轮上限 25 分钟。三道标尺校准锚点已由项目统一跑过。

   ```sh
   python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --runs 10
   ```

   中断或环境故障后，修好环境再执行 `python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --resume`。更改题面、输入或判分器后应建立新批次；改判分器还要更新 `evaluation.scorerVersion`。
3. **自己重判、签名、回填和验收。** 凑足 10 个有效轮次后执行：

   ```sh
   python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --replay --sign-key "$SIGN_KEY" &&
     python3 n7_run.py --write-card --from "$CAMPAIGN/report.json" &&
     python3 -m pipeline.cli qc "$TASK_DIR"
   ```

   查看 QC 的 `难度 → 前沿档 → 前沿档版本` 是否为 `frontier-v3`，并核对 `级别来源` 和 `进库`。若只有前沿成绩且满分率超过 30%，按 QC 的待补项补便宜档，区分 L1 和 L2。便宜档三轮中两次通过时，按同口径补至六轮。

## 提交数据 PR

将任务文件和回填后的 `task_card.json` 提交到**私有数据仓**。在 PR 里写明 `task_id`、`scorerVersion`、考法、通过轮数 / 有效轮数、最终级别及 N6/N8 结果。保留私有批次目录里的原卷和事件日志，便于评审时复核。完整提交以 QC 的 `进库=true` 为准，测试集要求实测 L2 及以上。
