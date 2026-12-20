"""Headless checks for mdv_tui using textual's pilot harness."""

import asyncio
import os
import tempfile
import webbrowser
from pathlib import Path

import mdv_tui
from textual.widgets import Markdown
from mdv_tui import MdvTuiApp, _preprocess

PASS = []


def check(name, cond):
    PASS.append((name, bool(cond)))
    print(("ok  " if cond else "FAIL") + f"  {name}")


async def main():
    tmp = Path(tempfile.mkdtemp())
    doc = tmp / "main.md"
    sibling = tmp / "other.md"
    doc.write_text(
        "# Title\n\n" + "filler\n\n" * 60 +
        "- [x] done\n- [ ] todo\n\n"
        "```python\nprint('hi')\n```\n\n"
        "[anchor](#title) [sib](other.md) [ext](https://example.com) "
        "[broken](nope.md)\n\n## End\n")
    sibling.write_text("# Other doc\n\nhello from sibling\n")

    check("task-list preprocess",
          "☑ done" in _preprocess(doc.read_text())
          and "☐ todo" in _preprocess(doc.read_text()))

    opened = []
    webbrowser.open = lambda url, **kw: opened.append(url)

    app = MdvTuiApp(doc)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        check("title set", app.title == "main.md")
        md_text = app.viewer.document.source if hasattr(
            app.viewer.document, "source") else ""
        check("document loaded (checkbox rendered)", "☑" in md_text)

        # scrolling
        y0 = app.viewer.scroll_y
        await pilot.press("j", "j", "j", "space")
        await pilot.pause()
        check("j/space scroll down", app.viewer.scroll_y > y0)
        await pilot.press("G")
        await pilot.pause()
        y_end = app.viewer.scroll_y
        check("G goes to end", y_end > 10)
        await pilot.press("g")
        await pilot.pause()
        check("g goes home", app.viewer.scroll_y == 0)

        # ToC toggle
        toc0 = app.viewer.show_table_of_contents
        await pilot.press("t")
        check("t toggles ToC", app.viewer.show_table_of_contents != toc0)
        await pilot.press("t")

        # live reload with scroll preservation
        await pilot.press("G")
        await pilot.pause()
        y_before = app.viewer.scroll_y
        doc.write_text(doc.read_text() + "\nappended line\n")
        os.utime(doc)
        await pilot.pause(1.2)
        src = app.viewer.document.source
        check("live reload picked up edit", "appended line" in src)
        check("scroll preserved on reload",
              abs(app.viewer.scroll_y - y_before) <= 2)

        # link routing
        await app.handle_link("https://example.com")
        check("external link -> browser", opened == ["https://example.com"])

        await app.handle_link("other.md")
        await pilot.pause()
        check("relative .md opens in place", app.title == "other.md"
              and "sibling" in app.viewer.document.source)

        await pilot.press("backspace")
        await pilot.pause()
        check("backspace goes back", app.title == "main.md")

        spaced = tmp / "my dir"
        spaced.mkdir()
        (spaced / "a b.md").write_text("# Spaced\n")
        # the way a click arrives: Textual decodes the href in LinkClicked
        document = app.viewer.document
        document.post_message(
            Markdown.LinkClicked(document, "my%20dir/a%20b.md"))
        await pilot.pause()
        check("percent-encoded link opens", app.title == "a b.md")
        await pilot.press("backspace")
        await pilot.pause()

        # a literal % in a file name must survive (no second decode)
        (tmp / "50%faster.md").write_text("# Percent\n")
        document.post_message(
            Markdown.LinkClicked(document, "50%25faster.md"))
        await pilot.pause()
        check("literal % in a file name opens", app.title == "50%faster.md")
        await pilot.press("backspace")
        await pilot.pause()

        # a clicked external link must not reach MarkdownViewer's own
        # handler, which treats every href as a file and crashes
        opened.clear()
        document.post_message(
            Markdown.LinkClicked(document, "https://example.com/x"))
        await pilot.pause()
        check("clicked external link -> browser, app alive",
              opened == ["https://example.com/x"] and app.title == "main.md")

        await app.handle_link("nope.md")  # must not crash
        check("broken link survives", app.title == "main.md")

        await pilot.press("q")

    # --- image rendering ---
    from PIL import Image as PILImage
    png = tmp / "pic.png"
    PILImage.new("RGB", (8, 8), "red").save(png)
    imgdoc = tmp / "img.md"
    imgdoc.write_text(
        "# Images\n\n![a red square](pic.png)\n\n"
        '<img src="pic.png" alt="html one">\n\n'
        "![missing](gone.png)\n\n```python\ncode_still_works = 1\n```\n")

    from mdv_tui import MdvFence, _image_fallback  # noqa: F401
    app2 = MdvTuiApp(imgdoc)
    async with app2.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        fences = app2.query(MdvFence)
        image_fences = [f for f in fences if f.lexer == "mdv-image"]
        code_fences = [f for f in fences if f.lexer == "python"]
        check("image paragraphs become image blocks (md + html)",
              len(image_fences) == 3)
        check("code fence unaffected", len(code_fences) == 1)
        from textual_image.widget import Image as TerminalImage
        real = [f for f in image_fences if f.query(TerminalImage)]
        from textual.widgets import Label
        fallback = [f for f in image_fences
                    if f.query(Label) and not f.query(TerminalImage)]
        check("existing images render as Image widgets", len(real) == 2)
        check("missing image falls back to alt label", len(fallback) == 1)
        await pilot.press("q")

    failed = [n for n, ok in PASS if not ok]
    print(f"\n{len(PASS) - len(failed)}/{len(PASS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
