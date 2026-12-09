# 历史科学计算考生镜像

此目录保留两条历史测量标签所用的构建定义。在框架仓根目录执行：

```sh
docker build -t ale-examinee:py3.12-sci-v2-x2-draft \
  -t ale-examinee:py3.12-sci-v4-x2-candidate runtime/examinee-x2-draft
```

两个原 arm64 镜像的配置、容器内 Python 和 Debian 软件包版本，以及
`requirements.txt` 与 `smoke.py` 的 SHA-256 均已核对一致。原镜像的文件层和 ID 分别记录如下。

| 标签 | 原镜像 ID |
| --- | --- |
| `py3.12-sci-v2-x2-draft` | `sha256:68d20d8085f5b4844bb57f097cf3ab57f1c0a579ebec7822babf6558ff1743f6` |
| `py3.12-sci-v4-x2-candidate` | `sha256:3079cfb88fdf92da61832e35ce4eb6b96a553e85470520cf54d83c556cccf315` |

Dockerfile 锁定基础镜像和 Python 依赖。Debian 软件包从配置的签名仓库安装，
重建时以软件验证为准，镜像层 ID 可能不同。
