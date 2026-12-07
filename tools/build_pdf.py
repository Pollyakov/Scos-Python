"""Make a PDF from one of the Markdown documents in docs/.

    venv\\Scripts\\python.exe tools\\build_pdf.py User_Guide
    venv\\Scripts\\python.exe tools\\build_pdf.py What_the_App_Adds_to_MATLAB

How it works, in three steps:
1. The Markdown text is turned into a web page (HTML) by the markdown-it-py library
   (it is in requirements-dev.txt). Raw HTML inside the Markdown is switched off.
2. The page gets a style sheet: A4 paper, Segoe UI, code in Consolas, some space
   between list items. Pictures are found because the page's <base> is docs/.
3. Microsoft Edge, which every Windows PC has, opens the page without a window
   ("headless") and prints it to PDF. The PDF is written next to the .md file.

Edge sometimes finishes writing the PDF a moment after it exits, so the script waits
for the file. Check the result by eye before committing it.
"""

from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

from markdown_it import MarkdownIt

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"

EDGE_CANDIDATES = [
    pathlib.Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    pathlib.Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]

CSS = """
@page { size: A4; margin: 16mm 15mm 16mm 15mm; }
body { font-family: 'Segoe UI', sans-serif; font-size: 10.5pt; line-height: 1.45; color: #1a1a1a; }
h1 { font-size: 20pt; border-bottom: 2px solid #2a6f97; padding-bottom: 4px; }
h2 { font-size: 15pt; color: #2a6f97; margin-top: 1.4em; break-after: avoid; }
h3 { font-size: 12pt; margin-top: 1.1em; break-after: avoid; }
li { margin-bottom: 0.45em; }
li > ul, li > ol { margin-top: 0.45em; }
code { font-family: Consolas, monospace; font-size: 9.5pt; background: #f2f2f2; padding: 0 3px; border-radius: 3px; }
pre { background: #f2f2f2; padding: 6px 10px; border-radius: 4px; break-inside: avoid; }
pre code { padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 0.6em 0; font-size: 9.5pt; }
th, td { border: 1px solid #bbb; padding: 4px 6px; vertical-align: top; text-align: left; }
th { background: #e8eef2; }
th:first-child:nth-last-child(2) { width: 32%; }
p:has(+ table) { break-after: avoid; }
tr { break-inside: avoid; }
img { max-width: 100%; display: block; margin: 0.5em auto; break-inside: avoid; }
blockquote { border-left: 4px solid #c0392b; margin: 0.6em 0; padding: 2px 12px; background: #fdf2f0; }
hr { border: none; border-top: 1px solid #ccc; margin: 1.2em 0; }
a { color: #2a6f97; text-decoration: none; }
"""


def find_edge() -> pathlib.Path:
    for path in EDGE_CANDIDATES:
        if path.exists():
            return path
    sys.exit("Microsoft Edge was not found - it is needed to print the PDF.")


def markdown_to_html(md_text: str, title: str) -> str:
    """The whole web page: the converted Markdown plus the style sheet."""
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    body = md.render(md_text)
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8">'
            f'<base href="{DOCS.as_uri()}/"><title>{title}</title>'
            f"<style>{CSS}</style></head><body>{body}</body></html>")


def build(name: str) -> pathlib.Path:
    src = DOCS / f"{name}.md"
    out = DOCS / f"{name}.pdf"
    if not src.exists():
        sys.exit(f"{src} does not exist")
    text = src.read_text(encoding="utf-8")
    title = text.splitlines()[0].lstrip("# ").strip()

    work = pathlib.Path(tempfile.mkdtemp(prefix="scos_pdf_"))
    try:
        page = work / f"{name}.html"
        page.write_text(markdown_to_html(text, title), encoding="utf-8")
        pdf = work / f"{name}.pdf"
        subprocess.run([str(find_edge()), "--headless=new", "--disable-gpu",
                        f"--user-data-dir={work / 'edge'}", "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf}", page.as_uri()],
                       check=False, timeout=120)
        for _ in range(30):  # wait for Edge to finish writing
            if pdf.exists() and pdf.stat().st_size > 0:
                time.sleep(1)
                break
            time.sleep(1)
        if not pdf.exists() or pdf.stat().st_size == 0:
            sys.exit("Edge did not write the PDF")
        shutil.copyfile(pdf, out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("name", help="document name in docs/, without .md")
    out = build(parser.parse_args().name)
    print(f"Wrote {out} ({out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
