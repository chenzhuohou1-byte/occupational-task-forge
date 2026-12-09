# OR-Tools CP-SAT

先按 `runtime/examinee/Dockerfile` 构建基础镜像 `ale-examinee:py3.12-sci-v1`。在框架仓根目录执行：

```sh
docker build -t ale-examinee:py3.12-or-draft-v1 runtime/examinee-ortools
docker run --rm --network none --read-only --user 65534:65534 \
  --entrypoint python ale-examinee:py3.12-or-draft-v1 /opt/ale/ortools-smoke.py
```

登记保留历史测量的标签。旧 arm64 镜像 ID 为
`sha256:be96ecb33bf841ce7add734246442e61c8e40c9a5bf077530be4a91818689123`。
旧镜像与仓库科学镜像的基础文件层一致，追加的三个分发及其版本见
`requirements-ortools.txt`。构建时运行依赖检查和 CP-SAT 冒烟。
