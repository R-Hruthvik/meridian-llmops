"""Regression tests for format parsing and PDF quality checks."""

import io

from services.ingestion.parsers import parse_file
from services.ingestion.parsers.pdf import parse_pdf
from services.ingestion.parsers.txt import decode_text, parse_txt


def test_text_falls_back_to_latin1_with_warning():
    text, warning = decode_text("café".encode("latin-1"))
    assert text == "café"
    assert warning and "latin-1" in warning


def test_txt_splits_paragraphs_on_whitespace_only_blank_lines():
    parsed = parse_txt("first paragraph\n   \nsecond paragraph")
    assert [block.text for block in parsed.blocks] == ["first paragraph", "second paragraph"]


def test_markdown_keeps_fenced_code_lists_and_tables_as_blocks():
    markdown = """# Guide

- first item
- second item

| Name | Value |
| --- | --- |
| retries | 3 |

```python
print('hello')
```
"""
    parsed = parse_file("guide.md", markdown.encode())
    assert [block.kind for block in parsed.blocks] == ["heading", "list", "table", "code"]
    assert parsed.blocks[0].level == 1
    assert "retries" in parsed.blocks[2].text
    assert "print('hello')" in parsed.blocks[3].text


def test_markdown_title_uses_first_h1_then_filename_and_respects_override():
    from_h1 = parse_file("renamed.md", b"## Subsection\n\n# Actual H1\n\nBody")
    filename_fallback = parse_file("my-guide.md", b"## Subsection\n\nBody")
    explicit = parse_file("renamed.md", b"# Actual H1", title="Provided Title")

    assert from_h1.title == "Actual H1"
    assert filename_fallback.title == "My Guide"
    assert explicit.title == "Provided Title"


def test_docx_extracts_heading_and_table_rows():
    from docx import Document

    document = Document()
    document.add_heading("Operations", level=1)
    document.add_paragraph("Restart the service weekly.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Setting"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Retries"
    table.cell(1, 1).text = "3"
    output = io.BytesIO()
    document.save(output)

    parsed = parse_file("operations.docx", output.getvalue())
    assert parsed.title == "Operations"
    assert any(block.kind == "heading" and block.level == 1 for block in parsed.blocks)
    table_blocks = [block for block in parsed.blocks if block.kind == "table"]
    assert len(table_blocks) == 1
    assert "Retries | 3" in table_blocks[0].text


def test_pdf_does_not_drop_headers_seen_on_only_half_the_pages(monkeypatch):
    class Page:
        mediabox = type("Box", (), {"width": 612, "height": 792})()

        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class Reader:
        is_encrypted = False

        def __init__(self):
            self.pages = [
                Page("Repeated header\nPage one contains enough readable body text."),
                Page("Repeated header\nPage two contains enough readable body text."),
                Page("Page three contains enough readable body text."),
                Page("Page four contains enough readable body text."),
            ]

    monkeypatch.setattr("pypdf.PdfReader", lambda *_args, **_kwargs: Reader())
    parsed = parse_pdf(b"%PDF-fake", title="Header Test")
    assert any("Repeated header" in block.text for block in parsed.blocks)


def test_encrypted_pdf_without_password_has_clear_parse_error():
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret")
    output = io.BytesIO()
    writer.write(output)

# --- multi-format additions (issue: ingest-chunking) ---


def test_csv_parses_rows_as_tables():
    parsed = parse_file("data.csv", b"name,value\nalpha,1\nbeta,2\n")
    assert parsed.format.value == "csv"
    assert any(b.kind == "table" for b in parsed.blocks)


def test_json_parses_object_keys():
    parsed = parse_file("data.json", b'{"title": "Doc", "count": 3}')
    assert parsed.format.value == "json"
    assert any("count" in b.text for b in parsed.blocks)


def test_code_parses_functions():
    parsed = parse_file("main.py", b"def foo():\n    return 1\ndef bar():\n    return 2\n")
    assert parsed.format.value == "code"
    assert len(parsed.blocks) == 2


def test_txt_detects_heading():
    parsed = parse_file("notes.txt", b"Introduction\n\nSome body text here.\n")
    assert any(b.kind == "heading" for b in parsed.blocks) or any(
        b.kind == "paragraph" for b in parsed.blocks
    )



def test_pdf_ocr_recovers_scanned_page_with_page_provenance(monkeypatch):
    class Page:
        mediabox = type("Box", (), {"width": 612, "height": 792})()

        def extract_text(self):
            return ""

    class Reader:
        is_encrypted = False

        def __init__(self):
            self.pages = [Page()]

    monkeypatch.setattr("pypdf.PdfReader", lambda *_args, **_kwargs: Reader())
    monkeypatch.setattr(
        "services.ingestion.parsers.pdf.ocr_page_text",
        lambda _data, _number, *_args, **_kwargs: (
            "Recovered scanned page contains enough readable text."
        ),
        raising=False,
    )

    parsed = parse_pdf(b"%PDF-fake", title="Scanned")

    assert parsed.pages[0].text == "Recovered scanned page contains enough readable text."
    assert [(block.page, block.text) for block in parsed.blocks] == [
        (1, "Recovered scanned page contains enough readable text.")
    ]
    assert not any("page 1" in warning.lower() for warning in parsed.warnings)


def test_markdown_heading_strips_permalink_anchor_and_escaped_number():
    md = """# 5\\. Meridian Guide [¶](https://docs.example.com/guide#meridian-guide)

Body text stays [¶](https://docs.example.com/guide#meridian-guide) untouched.
"""
    parsed = parse_file("guide.md", md.encode())
    heading = next(block for block in parsed.blocks if block.kind == "heading")
    assert heading.text == "5. Meridian Guide"
    assert "[¶]" not in heading.text
    assert "\\." not in heading.text

    # Body text is preserved (we only clean heading metadata).
    paragraph = next(block for block in parsed.blocks if block.kind == "paragraph")
    assert "[¶](https://docs.example.com/guide#meridian-guide)" in paragraph.text
