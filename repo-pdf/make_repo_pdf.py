import subprocess, datetime, pathlib, math
from fpdf import FPDF

ROOT = pathlib.Path("/home/user/Arena-Desktop")
OUT = ROOT / "repo-pdf"
OUT.mkdir(exist_ok=True)
MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
SANS = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
SANS_B = "/usr/share/fonts/truetype/deavju/DejaVuSans-Bold.ttf"
import os
if not os.path.exists(SANS_B):
    SANS_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

PAGE_LINES = 88          # body lines per A4 page at 3.0 mm
PAGE_BUDGET = 260        # pages per volume, viewer-friendly
WRAP = 92                # chars per line, generous right margin

files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                       text=True).stdout.splitlines()
branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT,
                        capture_output=True, text=True).stdout.strip()
head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                      capture_output=True, text=True).stdout.strip()

items = []
for rel in files:
    if rel.endswith(".pdf"):
        continue
    p = ROOT / rel
    try:
        text = p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        continue
    wrapped = []
    for line in text.split("\n"):
        line = line.replace("\t", "    ").rstrip()
        while len(line) > WRAP:
            wrapped.append(line[:WRAP])
            line = line[WRAP:]
        wrapped.append(line)
    pages = max(1, math.ceil(len(wrapped) / PAGE_LINES)) + 1
    items.append({"rel": rel, "wrapped": wrapped, "pages": pages,
                  "lines": text.count("\n") + 1})

# chunk into volumes
volumes, cur, cur_pages = [], [], 0
for it in items:
    if cur and cur_pages + it["pages"] > PAGE_BUDGET:
        volumes.append(cur)
        cur, cur_pages = [], 0
    cur.append(it)
    cur_pages += it["pages"]
if cur:
    volumes.append(cur)

class RepoPDF(FPDF):
    def __init__(self, label):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.current = label
    def header(self):
        if self.page_no() == 1:
            return
        self.set_font("Mono", "", 6.5)
        self.set_text_color(120, 120, 120)
        self.cell(0, 4, self.current, align="L")
        self.cell(0, 4, f"p. {self.page_no()}", align="R",
                  new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(0, 0, 0)
        self.ln(1)
    def footer(self):
        self.set_y(-10)
        self.set_font("Mono", "", 6.5)
        self.set_text_color(140, 140, 140)
        self.cell(0, 4, f"Arena-Desktop @ {branch} ({head}) - {self.current}",
                  align="C")

manifest = []
for n, vol in enumerate(volumes, 1):
    label = f"part {n}/{len(volumes)}"
    pdf = RepoPDF(label)
    pdf.add_font("Mono", "", MONO)
    pdf.add_font("Sans", "", SANS)
    pdf.add_font("Sans", "B", SANS_B)
    pdf.set_auto_page_break(True, margin=12)
    pdf.add_page()
    pdf.set_font("Sans", "B", 18)
    pdf.cell(0, 11, f"Arena-Desktop - repository snapshot", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Sans", "", 10)
    pdf.cell(0, 7, f"Volume {n} of {len(volumes)}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_font("Mono", "", 8.5)
    for line in [f"branch : {branch}", f"commit : {head}",
                 f"date   : {datetime.date.today().isoformat()}",
                 f"files in this volume : {len(vol)}"]:
        pdf.cell(0, 5.5, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_font("Mono", "", 7.5)
    for it in vol:
        pdf.cell(0, 4.2, f"{it['rel']}  ({it['lines']:,} lines)",
                 new_x="LMARGIN", new_y="NEXT")
    for it in vol:
        pdf.add_page()
        pdf.current = it["rel"]
        pdf.start_section(it["rel"], level=0)
        pdf.set_font("Sans", "B", 10)
        pdf.multi_cell(0, 5.5, it["rel"], new_x="LMARGIN", new_y="NEXT")
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Mono", "", 6.8)
        pdf.multi_cell(0, 3.0, "\n".join(it["wrapped"]))
    name = f"part-{n:02d}-of-{len(volumes):02d}.pdf"
    pdf.output(str(OUT / name))
    manifest.append((name, [it["rel"] for it in vol], pdf.page_no()))
    print(name, pdf.page_no(), "pages,", (OUT / name).stat().st_size // 1024, "KB")

readme = ["# Repository snapshot - PDF volumes", "",
          f"Branch `{branch}`, commit `{head}`, generated "
          f"{datetime.date.today().isoformat()}.",
          "Each volume is a self-contained PDF: cover with its file list, then",
          "every listed file verbatim, one bookmark per file. Volumes are sized",
          "to open comfortably in viewers (<= ~260 pages each).",
          "Regenerate with `make_repo_pdf.py` in this folder.", ""]
for name, rels, pages in manifest:
    readme.append(f"- **{name}** - {pages} pages: " + ", ".join(f"`{r}`" for r in rels))
(OUT / "README.md").write_text("\n".join(readme) + "\n", encoding="utf-8")
print("volumes:", len(volumes))
