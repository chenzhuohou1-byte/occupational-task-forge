# PDF 考生镜像（PyMuPDF：把 input/ 里的 PDF 逐页渲染成 PNG）。= sci-v1 镜像 + 8 个 PDF 依赖。
# 考生沙箱里没有 LibreOffice：只能渲染 PDF/图片，不能把 DOCX/XLSX 转成页面图。
#
# 构建（在仓根，先建好基础镜像 v1）：
#   docker build -t ale-examinee:py3.12-sci-v1 runtime/examinee
#   docker build -t ale-examinee:py3.12-pdf-v1 runtime/examinee-pdf
# 只在 v1 之上**加**包，v1 里已有的分发一个版本都不动（pip check 兜底）。
# tag 就是测量口径：agentsolve 把它记成 measuredDifficulty.budget.runtime = docker-py3.12-pdf-v1。
# 改这个文件、requirements-pdf.txt 或所叠的 v1 就必须换 tag，旧测量不回灌。
FROM ale-examinee:py3.12-sci-v1

COPY requirements-pdf.txt /opt/ale/requirements-pdf.txt
RUN pip install --no-cache-dir --no-deps --only-binary=:all: \
        -i https://mirrors.aliyun.com/pypi/simple/ \
        -r /opt/ale/requirements-pdf.txt \
 && pip check

# 冒烟：PyMuPDF 真渲染一页 PDF（装上不等于能用）；v1 的模块与 sumo 检查已在基础镜像构建时做过。
COPY smoke.py /opt/ale/smoke_pdf.py
RUN python /opt/ale/smoke_pdf.py

RUN chmod -R a+rX /usr/local/lib/python3.12/site-packages /usr/local/bin
WORKDIR /work
