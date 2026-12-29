"""pdf-v1 镜像构建期冒烟：PyMuPDF 真渲染一页 PDF 成 PNG，并核对像素尺寸。
在 Dockerfile 里以 root、有网的构建环境执行；失败就让 docker build 失败。
sci-v1 的模块导入与 sumo/netconvert 检查已在基础镜像 ale-examinee:py3.12-sci-v1 构建时做过。"""
import importlib
import sys
import tempfile
from pathlib import Path

bad = []
for m in ("pymupdf", "PIL.Image", "onnxruntime"):
    try:
        importlib.import_module(m)
    except Exception as e:  # noqa: BLE001
        bad.append("%s: %s: %s" % (m, type(e).__name__, e))

try:
    import pymupdf
    from PIL import Image
    with tempfile.TemporaryDirectory() as tmp:
        pdf, out = Path(tmp) / "probe.pdf", Path(tmp) / "page.png"
        doc = pymupdf.open()
        page = doc.new_page(width=200, height=100)
        page.insert_text((10, 50), "probe")
        doc.save(str(pdf))
        with pymupdf.open(str(pdf)) as doc:
            doc[0].get_pixmap(dpi=72).save(str(out))
        if Image.open(out).size != (200, 100):
            bad.append("渲染尺寸不符：%s" % (Image.open(out).size,))
except Exception as e:  # noqa: BLE001
    bad.append("PDF 渲染：%s: %s" % (type(e).__name__, e))

if bad:
    print("冒烟失败：\n  " + "\n  ".join(bad))
    sys.exit(1)
print("冒烟通过：pymupdf 渲染 200x100 页 → 200x100 PNG")
