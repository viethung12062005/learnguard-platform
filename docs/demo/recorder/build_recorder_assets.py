"""Build the recorder's Word guide from VIDEO-RUNBOOK.md (needs python-docx and Pillow).

Scenes, checklists and narration are copied from the runbook, so edit the runbook and rebuild.
The annotated captures are regenerated only when a directory with the raw captures is given:
    python build_recorder_assets.py [raw_captures_dir]
"""

import re
import sys
from pathlib import Path

from docx import Document
from docx.shared import Inches, Pt, RGBColor
from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent
RUNBOOK = OUT.parent / "VIDEO-RUNBOOK.md"
DOCX = OUT / "LearnGuard-huong-dan-quay.docx"
REPO = "https://github.com/viethung12062005/learnguard-platform"
RED = (220, 20, 60)
# file name -> (raw capture, highlighted box)
ANNOTATIONS = {
    "01-repo-annotated.png": ("01-repo.png", (383, 122, 489, 165)),
    "02-actions-annotated.png": ("02-actions.png", (15, 421, 290, 453)),
    "06-release-annotated.png": ("06-release.png", (15, 165, 304, 197)),
}


def annotate(raw: Path) -> None:
    for name, (source, box) in ANNOTATIONS.items():
        image = Image.open(raw / source).convert("RGB")
        draw = ImageDraw.Draw(image)
        draw.rectangle(box, outline=RED, width=4)
        # Arrow from the empty main column, so nothing covers the menu text.
        x, y = box[2] + 6, (box[1] + box[3]) // 2
        draw.line((x + 90, y, x, y), fill=RED, width=6)
        draw.polygon([(x, y), (x + 20, y - 12), (x + 20, y + 12)], fill=RED)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 22)
        draw.rectangle((x + 92, y - 18, x + 290, y + 18), fill="white", outline=RED, width=2)
        draw.text((x + 98, y - 13), "BẤM VÀO ĐÂY", font=font, fill=RED)
        image.save(OUT / name, optimize=True)


def section(lines: list[str], start: str, stop: str) -> list[str]:
    begin = next(i for i, line in enumerate(lines) if line.startswith(start))
    end = next((i for i in range(begin + 1, len(lines)) if lines[i].startswith(stop)), len(lines))
    return lines[begin:end]


def add_runs(paragraph, text: str) -> None:
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", text).replace("`", "")
    for index, part in enumerate(text.split("**")):
        if part:
            paragraph.add_run(part).bold = index % 2 == 1


def add_markdown(doc, lines: list[str]) -> None:
    blocks: list[str] = []
    for line in lines:
        # Join wrapped list items and paragraphs back into one block.
        starts = re.match(r"(#|>|\||- |\d+\. )", line.strip())
        if not line.strip():
            blocks.append("")
        elif starts or not blocks or not blocks[-1] or blocks[-1].startswith(("#", "|")):
            blocks.append(line.strip())
        else:
            blocks[-1] += " " + line.strip()
    table = None
    for block in blocks:
        if block.startswith("|"):
            cells = [cell.strip() for cell in block.strip("|").split("|")]
            if all(set(cell) <= {"-", ":", " "} for cell in cells):
                continue
            if table is None:
                table = doc.add_table(rows=0, cols=len(cells))
                table.style = "Light Grid Accent 1"
            for target, value in zip(table.add_row().cells, cells):
                add_runs(target.paragraphs[0], value)
            continue
        table = None
        if not block:
            continue
        heading = re.match(r"(#+) (.*)", block)
        if heading:
            doc.add_heading(heading.group(2), min(len(heading.group(1)) - 1, 3) or 1)
        elif block.startswith(">"):
            paragraph = doc.add_paragraph(style="Intense Quote")
            paragraph.add_run("LỜI THOẠI: " + block.lstrip("> ").strip()).font.size = Pt(12)
        elif block.startswith("- "):
            add_runs(doc.add_paragraph(style="List Bullet"), block[2:].replace("[ ] ", "☐ "))
        else:
            add_runs(doc.add_paragraph(), block)


def picture(doc, name: str, caption: str) -> None:
    doc.add_picture(str(OUT / name), width=Inches(6.3))
    run = doc.add_paragraph().add_run(caption)
    run.italic = True
    run.font.color.rgb = RGBColor(0x80, 0, 0)


def build() -> None:
    lines = RUNBOOK.read_text(encoding="utf-8").split("\n")
    doc = Document()
    doc.styles["Normal"].font.name = "Arial"
    doc.styles["Normal"].font.size = Pt(10)
    for side in ("left_margin", "right_margin"):
        setattr(doc.sections[0], side, Inches(0.8))
    doc.add_heading("LearnGuard — Hướng dẫn quay video (dành cho người quay)", 0)
    add_markdown(doc, [
        "Bạn **không cần gõ lệnh nào**. Mọi thao tác là bấm chuột trên trình duyệt: ứng dụng, "
        "GitHub và các trang giám sát.",
        "",
        "## A. Chủ repo phải chuẩn bị cho bạn (kiểm tra trước khi bắt đầu)",
        "",
        "- [ ] Bản mới đã được merge và phát hành lên máy chủ. Nếu chưa, các nút demo chưa xuất hiện.",
        "- [ ] Tài khoản GitHub của bạn đã được thêm vào repo (quyền Write).",
        "- [ ] Bạn được thêm làm người duyệt của môi trường `production`, hoặc chủ repo túc trực để duyệt.",
        "- [ ] Bạn đã nhận riêng mật khẩu ứng dụng và các trang giám sát. Không để mật khẩu lọt vào video.",
        "",
        "## B. Cách bấm một nút trên GitHub",
        "",
        f"1. Mở {REPO} và đăng nhập, rồi bấm tab **Actions**.",
    ])
    picture(doc, "01-repo-annotated.png", "Ảnh chụp thật (chưa đăng nhập): tab Actions.")
    add_markdown(doc, ["2. Ở cột trái, chọn **Data Engineering demo on OCI**."])
    picture(doc, "02-actions-annotated.png", "Ảnh chụp thật: danh sách workflow.")
    add_markdown(doc, ["3. Bấm **Run workflow**, giữ nhánh `main`, chọn `action`, bấm nút xanh **Run workflow**."])
    picture(doc, "form-demo-oci.png", "HÌNH MINH HỌA, không phải ảnh chụp thật.")
    add_markdown(doc, ["4. Mở lần chạy vừa tạo, bấm **Review deployments**, chọn `production`, bấm **Approve and deploy**."])
    picture(doc, "approval-production.png", "HÌNH MINH HỌA, không phải ảnh chụp thật.")
    add_markdown(doc, [
        "5. Chờ lần chạy có dấu tích xanh, rồi đọc phần **Summary** ở cuối trang. "
        "Nếu dấu đỏ hoặc Summary ghi FAIL: chạy `action = reset`, rồi báo chủ repo.",
        "",
        "Nút **ML incident control plane** cũng ở cột trái (chỉ xuất hiện sau khi phát hành).",
    ])
    picture(doc, "form-ml-incident.png", "HÌNH MINH HỌA, không phải ảnh chụp thật.")
    add_markdown(doc, ["Cảnh CI/CD dùng workflow **Release — Build, Scan, Deploy to OCI**."])
    picture(doc, "06-release-annotated.png", "Ảnh chụp thật: workflow phát hành.")
    doc.add_page_break()
    add_markdown(doc, [
        "## C. Ký hiệu dùng bên dưới",
        "",
        "- [VM]: đã thấy trên máy chủ thật. [CỤC BỘ]: mới đạt trên máy phát triển. "
        "[MÃ]: mới đối chiếu với mã nguồn. Chỉ nói điều bạn thấy trên màn hình.",
        "- T1, T2, …: các tab trình duyệt trong bảng chuẩn bị.",
        "",
    ])
    add_markdown(doc, section(lines, "### 1.2.", "## 2."))
    add_markdown(doc, section(lines, "## 2.", "## 3."))
    scenes = section(lines, "## 3.", "### Ngân sách")
    add_markdown(doc, scenes)
    add_markdown(doc, section(lines, "## 4.", "## 5."))
    add_markdown(doc, section(lines, "## 6.", "## 7."))
    add_markdown(doc, section(lines, "## 7.", "## 8."))
    doc.save(DOCX)

    text = "\n".join(p.text for p in Document(DOCX).paragraphs)
    for line in scenes:
        if line.startswith("> "):
            assert line[2:].strip()[-60:] in text, f"narration lost: {line[:60]}"
    print(f"{DOCX.name}: {len(re.findall(r'(?m)^Cảnh', text))} scene headings, {len(Document(DOCX).inline_shapes)} images")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        annotate(Path(sys.argv[1]))
    build()
