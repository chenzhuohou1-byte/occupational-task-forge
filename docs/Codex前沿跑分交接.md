# 把新题交给 Codex 跑前沿档

出题协作者在**私有数据仓**提交任务 PR，把 PR 链接和一句跑分请求发给负责跑分的维护方即可。维护方在已配置的考机上运行 Codex、重判原卷并签名回填。提 PR 和拉取代码本身都不会启动模型调用。

## 协作者怎么交题

1. **更新框架。** 在 `occupational-task-forge` 的干净 `main` 检出中执行下面两行。已有开发分支上的任务照常提交到数据仓。正式跑分所需的 Codex 登录、科学库和签名私钥由维护方管理。

   ```sh
   git pull --ff-only origin main
   git merge-base --is-ancestor 0be0927537bee4d8d8bb7c7bf324d52971851b9c HEAD
   ```

   第二行退出码为 0，表示当前框架已包含 Codex 前沿档支持。

2. **在框架仓检查这道题。** 把下面的路径换成数据仓中含 `task_card.json` 和 `main.py` 的任务目录。确认 `N6通过`、`N8通过` 都为 `true`。新题尚无难度测量时，`进库` 可以暂为 `false`，仍可提交跑分请求。

   ```sh
   python3 -m pipeline.cli qc "/绝对路径/数据仓/领域/任务目录"
   ```

3. **开数据 PR，发起交接。** 在已有的任务 PR 上也可以追加下面这段。将 PR 链接交给维护方，或贴到能访问该私仓和维护考机的 Codex 对话。一个 PR 有多道题时，逐题列出 ID 和目录。

   ```text
   请给这道题跑 Codex 前沿档，完成后把签名成绩回填到这个数据 PR，并回报 QC 定级。
   私有数据仓 PR 链接及待测提交 SHA：
   task_id / 任务目录：
   evaluation.scorerVersion：
   必需软件、版本及是否需要模型看图：
   N6 / N8 结果：
   ```

   在数据分支执行 `git rev-parse HEAD` 可取得待测提交。任务卡里的题面、交付要求、软件需求和判分器版本要和这个提交一致。跑分期间若修改题面、输入或判分器，把新 SHA 告知维护方；判分器有改动时同步更新 `scorerVersion`。

## 会收到什么结果

维护方回报有效轮数、通过轮数、满分率、平均分，以及 QC 给出的难度和级别来源。可在同一数据 PR 的任务卡 `measuredDifficulty` 查看签名条目，用更新后的框架重跑单题 QC，在 `难度 → 前沿档 → 前沿档版本` 查看 `frontier-v3`。

- 当前考法使用官方 Codex CLI、`gpt-6.2-sol`、`high`，每轮最多 25 分钟。**每道新题需要 10 个有效独立轮次**。三道锚点用于标尺准入，无须随每道新题重跑。
- 如果只有前沿成绩且满分率超过 30%，QC 会给出 L1–L2 区间，需补便宜档才能确定单级。请把已有便宜档测量留在任务卡上。
- 此考法适用于维护考机能够提供所需软件的任务。`evaluation.visionRequired=true` 的题在交接时注明，由维护方安排合格的视觉考法。遇到 CLI、环境或判分器故障，维护方保留故障记录并补足有效轮次。

## 维护方如何执行

在维护考机检出 PR 指定的提交，核对任务及判分运行环境。在**框架仓根目录**设置以下路径；`DATA_ROOT` 应指向这次实际检出的数据仓，确保回填写到同一份题。批次使用私有跑分目录中的一个新目录，独立于任务目录。考机使用已登录的 `codex-cli 0.174.0-alpha.17` 和已校准的 macOS arm64 Python 3.12 科学计算环境。

```sh
DATA_ROOT="/绝对路径/本次数据PR检出"
TASK_DIR="$DATA_ROOT/领域/任务目录"
CAMPAIGN="/绝对路径/私有跑分目录/本次新批次"
SIGN_KEY="/绝对路径/维护方已登记公钥对应的私钥"

python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --runs 10
```

若未跑满，排除故障后执行 `python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --resume`。凑足 10 轮后，按顺序重判签名、回填、复核，再把任务卡变更提交到对应的数据 PR。

```sh
python3 n7_codex.py "$TASK_DIR" "$CAMPAIGN" --replay --sign-key "$SIGN_KEY" &&
  ALE_TASKS_DIR="$DATA_ROOT" python3 n7_run.py --write-card --from "$CAMPAIGN/report.json" &&
  python3 -m pipeline.cli qc "$TASK_DIR"
```

逐轮答卷和事件日志留在私有跑分目录。协作者接收数据 PR 中的签名测量和 QC 结论。
