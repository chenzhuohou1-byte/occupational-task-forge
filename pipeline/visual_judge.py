"""判分侧看图探针（判分契约 §9.4）：交付物 → 页面图 → 看图模型逐题答 YES/NO → 多次取多数。

为什么要有：版式类考点（元素重叠、文字被截断、图表有没有渲染出来）代码查不了，契约 §9.4 允许
大模型判分，但只许「一个具体可辨识对象的二元 YES/NO」「判分器自己多次取多数」「汇总在代码里」。
这里把这三件事做成公共实现，任务的判分器按需引用：

    from pipeline import llm, visual_judge as vj
    pages = vj.render("output/报告.docx", "_scratch/judge")           # DOCX/XLSX/PPTX/PDF/图片 → PNG 列表
    answers, usage = vj.ask(llm.get_client(cfg), pages, ["第 1 页有标题", "表格没有被页边截断"])
    score = sum(a["yes"] for a in answers) / len(answers)              # 加权、gating、汇总永远在判分器里

三条口径：
  · 渲染只在产线机器上做（考生沙盒没有 LibreOffice/PyMuPDF）：Office 文件先由 soffice 转 PDF，再由
    PyMuPDF 出图；缺工具时 render 抛 ValueError —— 判分器应把它写成 `fault`（测量故障），不是考生 0 分。
  · 模型只许答 YES / NO（取首个非空行，大小写不敏感），其余算无效票；有效票凑不够多数时 ask 抛
    ValueError，同样按故障处理，不猜。任务卡须声明 `evaluation.llmJudged: true`（N6 改判多数票稳定）。
  · 每问独立问 votes 次、温度 0；页面图长边压到 max_side（默认 1600）控制 token，不裁剪。
"""
import base64
import io
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import vision

OFFICE_EXTS = (".docx", ".xlsx", ".pptx")
MAC_SOFFICE = "/Applications/LibreOffice.app/Contents/MacOS/soffice"


def _soffice():
    path = os.environ.get("ALE_SOFFICE") or shutil.which("soffice") or (MAC_SOFFICE if os.path.exists(MAC_SOFFICE) else None)
    if not path:
        raise ValueError("找不到 LibreOffice（soffice）：Office 交付物无法渲染成页面图")
    return path


def _pdf_pages(pdf, out_dir, dpi, max_pages):
    try:
        import pymupdf
    except ImportError:
        raise ValueError("产线解释器没有 PyMuPDF，无法把 PDF 渲染成页面图")
    pages = []
    with pymupdf.open(str(pdf)) as doc:
        for i, page in enumerate(doc):
            if max_pages is not None and i >= max_pages:
                break
            target = out_dir / ("page-%03d.png" % (i + 1))
            page.get_pixmap(dpi=dpi).save(str(target))
            pages.append(target)
    if not pages:
        raise ValueError("PDF 没有页面：%s" % pdf)
    return pages


def render(path, out_dir, dpi=110, max_pages=None, one_page_per_sheet=False):
    """交付物 → 页面 PNG 列表（写在 out_dir）。图片原样转成一张页；PDF 直接出图；
    Office 文件先 soffice 转 PDF。dpi 110 时 A4 约 900×1270 像素，够看版式、不至于太大。
    one_page_per_sheet=True（电子表格用）：每张工作表输出为一页，整本只有几页，不按纸张分页拆开表格。"""
    from PIL import Image
    path, out_dir = Path(path), Path(out_dir)
    if not path.is_file():
        raise ValueError("交付物不存在：%s" % path)
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = path.suffix.lower()
    if ext == ".pdf":
        return _pdf_pages(path, out_dir, dpi, max_pages)
    if ext in vision.IMAGE_EXTS:
        target = out_dir / ("page-001.png")
        with Image.open(path) as im:
            im.convert("RGB").save(str(target))
        return [target]
    if ext in OFFICE_EXTS:
        # 独立的 LibreOffice 配置目录：不依赖本机用户的 profile，也不让 soffice 写 ~/Library
        profile_dir = (out_dir / "lo-profile").resolve()
        _install_cjk_font(profile_dir)
        profile = "-env:UserInstallation=" + profile_dir.as_uri()
        target = "pdf"
        if one_page_per_sheet and ext in (".xlsx", ".ods", ".xls"):
            target = ('pdf:calc_pdf_Export:{"SinglePageSheets":{"type":"boolean","value":"true"}}')
        # soffice 有时退出 0 却没有生成文件。用独立目录，避免复用上一份交付的 PDF。
        with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            pdf = Path(tmp) / (path.stem + ".pdf")
            r = subprocess.run([_soffice(), profile, "--headless", "--convert-to", target,
                                "--outdir", tmp, str(path.resolve())],
                               capture_output=True, text=True, timeout=180)
            if r.returncode or not pdf.is_file():
                raise ValueError("soffice 转换失败（exit %d）：%s" % (r.returncode, (r.stderr or r.stdout)[-300:]))
            return _pdf_pages(pdf, out_dir, dpi, max_pages)
    raise ValueError("不支持的交付物类型 %s（只收图片、PDF、DOCX/XLSX/PPTX）" % ext)


# 无界面 LibreOffice 只认自带字体时，中文会渲染成空白（文字层有、页面上没有），看图模型就判断不了
# 文字是否截断。往它的配置目录放一份覆盖中日韩的字体，启动时会自动加载。
CJK_FONTS = ("/Library/Fonts/Arial Unicode.ttf", "/System/Library/Fonts/STHeiti Light.ttc",
             "/System/Library/Fonts/Hiragino Sans GB.ttc", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
             "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")


def _install_cjk_font(profile_dir):
    fonts = profile_dir / "user" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    if any(fonts.iterdir()):
        return
    for src in CJK_FONTS:
        if os.path.exists(src):
            shutil.copy(src, fonts / os.path.basename(src))
            return


def _encode(path, max_side):
    """页面图 → (字节, mime)：长边压到 max_side，其余与 vision.load 一致。"""
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        scale = min(1.0, float(max_side) / max(im.size))
        if scale < 1.0:
            im = im.resize((max(1, int(im.size[0] * scale)), max(1, int(im.size[1] * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
        data, mime = buf.getvalue(), "image/png"
        if len(data) > 1_500_000:
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            data, mime = buf.getvalue(), "image/jpeg"
    return data, mime


def _blocks(pages, max_side, question):
    blocks = [{"type": "text", "text": "下面是同一份交付物的 %d 张页面图（按页序）。只依据这些图回答，"
                                        "问题只针对一个具体对象，回答只能是 YES 或 NO。\n问题：%s"
                % (len(pages), question)}]
    for page in pages:
        data, mime = _encode(page, max_side)
        blocks.append({"type": "image_url", "image_url": {
            "url": "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))}})
    return blocks


def parse(text):
    """模型回答 → True / False / None（无效票）。"""
    for line in str(text or "").splitlines():
        line = line.strip().upper().strip(".。!！")
        if line:
            if line == "YES":
                return True
            if line == "NO":
                return False
            return None
    return None


def ask(client, pages, questions, votes=3, max_side=1600):
    """每问独立问 votes 次、温度 0，YES 过半才算 yes。返回 (answers, usage)。

    answers: [{"question", "yes", "votes": [true/false/None …], "invalid": 无效票数}]
    usage:   {"promptTokens", "completionTokens"} 供成本留证。
    YES、NO 都未获全部票数的严格多数（平票或无效票过多）时抛 ValueError，由判分器写成 fault。"""
    if not pages or not questions or votes < 1:
        raise ValueError("ask 需要 pages、questions 和 votes ≥ 1")
    answers, usage = [], {"promptTokens": 0, "completionTokens": 0}
    for question in questions:
        ballots = []
        for _ in range(votes):
            result = client.chat([{"role": "user", "content": _blocks(pages, max_side, question)}], temperature=0.0)
            ballots.append(parse(result.text))
            usage["promptTokens"] += result.prompt_tokens
            usage["completionTokens"] += result.completion_tokens
        valid = [b for b in ballots if b is not None]
        if len(valid) * 2 <= votes:
            raise ValueError("看图探针有效票不足多数（问题：%s；票：%s）" % (question, ballots))
        yes = sum(valid)
        if max(yes, len(valid) - yes) * 2 <= votes:
            raise ValueError("看图探针未形成多数（问题：%s；票：%s）" % (question, ballots))
        answers.append({"question": question, "yes": yes * 2 > votes,
                        "votes": ballots, "invalid": len(ballots) - len(valid)})
    return answers, usage


class _Scripted:
    """离线桩：按调用顺序回预设回答。"""
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def chat(self, messages, **kw):
        self.calls.append((messages, kw))
        from .llm import LLMResult
        return LLMResult(text=self.replies.pop(0), prompt_tokens=10, completion_tokens=1)


def selftest():
    if not vision.available():
        print("visual_judge 自测跳过：产线解释器没有 Pillow")
        return
    from PIL import Image
    assert (parse("YES"), parse(" no.\n"), parse("maybe"), parse("")) == (True, False, None, None)
    with tempfile.TemporaryDirectory(prefix="ale_vj_") as tmp:
        tmp = Path(tmp)
        src = tmp / "a.png"
        Image.new("RGB", (40, 30), "white").save(src)
        pages = render(src, tmp / "judge")
        assert len(pages) == 1 and pages[0].name == "page-001.png", pages
        (tmp / "a.csv").write_text("x\n")
        try:
            render(tmp / "a.csv", tmp / "judge")
            raise AssertionError("不支持的类型应报错")
        except ValueError as e:
            assert "不支持" in str(e)

        # 多数票：q1 三票两 YES → yes；q2 一票无效但两 NO 仍过半 → no
        client = _Scripted(["YES", "NO", "YES", "MAYBE", "no", "NO"])
        answers, usage = ask(client, pages, ["第 1 页有标题", "表格被截断"])
        assert [(a["yes"], a["invalid"]) for a in answers] == [(True, 0), (False, 1)], answers
        assert usage == {"promptTokens": 60, "completionTokens": 6}, usage
        blocks = client.calls[0][0][0]["content"]
        assert blocks[0]["type"] == "text" and "第 1 页有标题" in blocks[0]["text"]
        assert blocks[1]["type"] == "image_url" and blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")
        assert client.calls[0][1] == {"temperature": 0.0}

        for replies in (["YES", "NO"], ["YES", "NO", ""], ["YES", "YES", "NO", "", ""]):
            try:
                ask(_Scripted(replies), pages, ["q"], votes=len(replies))
            except ValueError as e:
                assert "未形成多数" in str(e)
            else:
                raise AssertionError("平票或无多数不得记为考生失分")
        # 有效票不过半 → 故障，不猜
        try:
            ask(_Scripted(["MAYBE", "", "YES"]), pages, ["q"])
            raise AssertionError("有效票不足应报错")
        except ValueError as e:
            assert "有效票不足" in str(e)
    print("visual_judge 自测 OK（YES/NO 解析、图片渲染、多数票、无效票按故障）")


if __name__ == "__main__":
    selftest()
