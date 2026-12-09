# ROOT 考生与判分镜像

X39–X44 共用 `ale-examinee:py3.12-root-v1`。基于 `ale-examinee:py3.12-sci-v1`，沿用基础镜像的 NumPy 2.5.4 和 packaging 26.3，并固定 ROOT 读取所需的 Python 分发。

在框架仓根目录执行构建。

```sh
docker build -t ale-examinee:py3.12-sci-v1 runtime/examinee
docker build -t ale-examinee:py3.12-root-v1 runtime/examinee-root
docker run --rm --network none ale-examinee:py3.12-root-v1 python /opt/ale/root-smoke.py
```

构建时检查依赖一致性，并用生成的 ROOT TTree 验证标量与不等长列的读写。镜像构建上下文只包含运行环境文件。
