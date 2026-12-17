"""Pictures reach a multimodal model as pictures.

There is no OCR step and no separate vision tool: reading an image file (or a
PDF page) must hand the actual pixels to the model as an `image_url` content
part — otherwise "I can't read images" is the answer, which is what happened
on real diagrams.
"""
from __future__ import annotations

import base64
import json

import pytest


@pytest.fixture()
def img_cfg(tmp_path, db_path):
    from sync.config import Config
    root = tmp_path / "school"
    root.mkdir(parents=True, exist_ok=True)
    return Config(data_root=root, db_path=db_path)


@pytest.fixture()
def img_db(db_path):
    from sync.db import DB
    d = DB(db_path)
    yield d
    d.close()


def _png(tmp_path, name="pic.png", raw=b"\x89PNG\r\n\x1a\nfake-image-bytes"):
    root = tmp_path / "school"
    p = root / "2026F" / "CS1100A" / "work" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return f"2026F/CS1100A/work/{name}", raw


# --- reading an image file ----------------------------------------------------

def test_content_read_file_on_an_image_returns_the_picture(tmp_path, img_cfg, img_db):
    from agent.tools import content_read_file
    rel, raw = _png(tmp_path)
    r = content_read_file(img_db, img_cfg, {"path": rel})

    assert "error" not in r
    assert r["kind"] == "image"
    assert r["mime"] == "image/png"
    assert r["images"][0]["mime"] == "image/png"
    assert base64.b64decode(r["images"][0]["b64"]) == raw
    # no binary noise pretending to be text
    assert r.get("content") == ""
    assert "see it directly" in r["note"]


def test_extract_file_on_an_image_hands_over_the_picture(tmp_path, img_cfg):
    from agent.tools import extract_file
    rel, raw = _png(tmp_path)
    r = extract_file(None, img_cfg, {"path": rel})
    assert r["kind"] == "image"
    assert base64.b64decode(r["images"][0]["b64"]) == raw


# --- the harness turns that into an image part --------------------------------

def test_detach_images_lifts_the_bytes_into_an_image_part():
    from agent.chat import _detach_images
    result = {"path": "a.pdf", "pageStart": 3, "content": "",
              "images": [{"path": "a.pdf", "page": 3, "mime": "image/png",
                          "b64": "QUJD"}]}
    clean, parts = _detach_images(result)

    assert parts == [{"type": "image_url",
                      "image_url": {"url": "data:image/png;base64,QUJD"}}]
    assert clean["images"] == [{"path": "a.pdf", "page": 3, "mime": "image/png"}]
    assert "b64" not in json.dumps(clean), "raw bytes must not stay in the tool JSON"
    # the original dict is not mutated
    assert result["images"][0]["b64"] == "QUJD"


def test_a_plain_text_result_is_untouched():
    from agent.chat import _detach_images
    result = {"path": "a.md", "content": "hello"}
    clean, parts = _detach_images(result)
    assert clean == result and parts == []


class _RunCfg:
    """What run_turn's preflight reads (an endpoint + model), plus data_root."""
    llm_model = "test-model"
    llm_max_tokens = 0
    llm_request_timeout_s = 30
    llm_tool_choice = None
    llm_api_key = ""
    llm_url = "http://example.invalid/v1"
    term_dates: dict = {}
    timezone = "UTC"
    institution = "Test U"
    terminal_enabled = False

    def __init__(self, data_root):
        self.data_root = data_root

    def llm_endpoints(self):
        return [self.llm_url]


def test_run_turn_attaches_the_picture_as_a_user_message(tmp_path, img_cfg, img_db,
                                                         monkeypatch):
    """The full loop: a tool reads a picture, the next model call sees an
    image_url part after the tool message — and the tool JSON carries no
    base64."""
    from agent import chat as chat_mod
    cfg = _RunCfg(img_cfg.data_root)

    monkeypatch.setattr(chat_mod, "execute_tool",
                        lambda name, args, db, cfg: {
                            "path": "2026F/CS1100A/work/pic.png",
                            "kind": "image", "mime": "image/png",
                            "content": "",
                            "images": [{"path": "2026F/CS1100A/work/pic.png",
                                        "mime": "image/png", "b64": "QUJD"}]})
    seen: list[list[dict]] = []
    calls = {"n": 0}

    def fake_model_call(cfg, messages, model=None, **kwargs):
        seen.append([dict(m) for m in messages])
        calls["n"] += 1
        if calls["n"] == 1:
            return {"role": "assistant", "content": "let me look",
                    "tool_calls": [{"id": "call_1", "type": "function",
                                    "function": {"name": "content_read_file",
                                                 "arguments": '{"path": "pic.png"}'}}]}, None
        return {"role": "assistant", "content": "it is a diagram"}, None

    monkeypatch.setattr(chat_mod, "_model_call", fake_model_call)
    chat_mod.run_turn(cfg, img_db, "what does the diagram show?",
                      verbose=False)

    request = seen[1]
    tool_msgs = [m for m in request if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert "QUJD" not in tool_msgs[0]["content"], "no raw bytes in tool JSON"

    # a user message carrying the picture, after the tool result
    tool_idx = request.index(tool_msgs[0])
    pic = request[tool_idx + 1]
    assert pic["role"] == "user"
    assert isinstance(pic["content"], list)
    url_parts = [p for p in pic["content"] if p.get("type") == "image_url"]
    assert url_parts == [{"type": "image_url",
                          "image_url": {"url": "data:image/png;base64,QUJD"}}]
    # the user's own question is a separate message, untouched
    assert request[1]["role"] == "user"
    assert "what does the diagram show?" in request[1]["content"]


# --- PDF pages as pictures ---------------------------------------------------

def _pymupdf():
    try:
        import pymupdf
    except ImportError:                # native libs absent in a dev checkout
        pytest.skip("pymupdf shared libraries unavailable")
    return pymupdf


def _pdf(tmp_path, pages=2):
    pymupdf = _pymupdf()
    root = tmp_path / "school" / "2026F" / "SE3352A" / "uploads"
    root.mkdir(parents=True, exist_ok=True)
    p = root / "Task3.pdf"
    doc = pymupdf.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"page {i + 1}")
    doc.save(p)
    doc.close()
    return "2026F/SE3352A/uploads/Task3.pdf"


def test_a_pdf_page_read_renders_the_page_as_a_picture(tmp_path, img_cfg, img_db):
    from agent.tools import content_read_file
    rel = _pdf(tmp_path, pages=2)
    r = content_read_file(img_db, img_cfg, {"path": rel, "pages": "2"})

    assert "error" not in r, r
    assert r["pageStart"] == 2 and r["pageEnd"] == 2
    assert r["pagesInFile"] == 2
    im = r["images"][0]
    assert im["page"] == 2 and im["mime"] == "image/png"
    assert base64.b64decode(im["b64"])[:8] == b"\x89PNG\r\n\x1a\n"
    assert r["content"] == ""


def test_pdf_page_renders_are_capped_per_call(tmp_path, img_cfg, img_db):
    from agent.images import MAX_PAGES
    from agent.tools import content_read_file
    rel = _pdf(tmp_path, pages=7)
    r = content_read_file(img_db, img_cfg, {"path": rel, "pages": "1-7"})

    assert len(r["images"]) == MAX_PAGES
    assert [im["page"] for im in r["images"]] == [1, 2, 3, 4]
    assert f'pages: "{MAX_PAGES + 1}-7"' in r["note"]


def test_a_pdf_out_of_range_page_is_an_error(tmp_path, img_cfg, img_db):
    from agent.tools import content_read_file
    rel = _pdf(tmp_path, pages=2)
    r = content_read_file(img_db, img_cfg, {"path": rel, "pages": "9"})
    assert "does not exist" in r["error"]


def test_a_deck_md_renders_a_page_from_its_pdf_twin(tmp_path, img_cfg, img_db):
    from agent.tools import content_read_file
    rel = _pdf(tmp_path, pages=2)
    (tmp_path / "school" / rel).with_suffix(".md").write_text(
        "<!-- page 1 -->\n# one\n<!-- page 2 -->\n# two\n")
    md_rel = rel[:-4] + ".md"

    text = content_read_file(img_db, img_cfg, {"path": md_rel, "pages": "2"})
    assert "# two" in text["content"], "the default read stays text"

    pic = content_read_file(img_db, img_cfg,
                            {"path": md_rel, "pages": "2", "as_image": True})
    assert pic["images"][0]["page"] == 2
    assert base64.b64decode(pic["images"][0]["b64"])[:4] == b"\x89PNG"


def test_as_image_without_a_pdf_is_a_clear_error(tmp_path, img_cfg, img_db):
    from agent.tools import content_read_file
    root = tmp_path / "school" / "2026F" / "SE3316A" / "content"
    root.mkdir(parents=True)
    (root / "deck.md").write_text("<!-- page 1 -->\n# one\n")
    r = content_read_file(img_db, img_cfg,
                          {"path": "2026F/SE3316A/content/deck.md",
                           "pages": "1", "as_image": True})
    assert "no PDF" in r["error"]


# --- budget accounting --------------------------------------------------------

def test_an_image_part_costs_tokens_not_base64_length():
    from agent.history import IMAGE_PART_CHARS, _size
    huge = {"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64," + "A" * 2_000_000}},
    ]}
    assert _size(huge) < IMAGE_PART_CHARS + 100


def test_each_rendered_page_is_its_own_citation(tmp_path, img_cfg, img_db):
    """A multi-page picture read cites the page a statement came from, not the
    page the range started on — the same rule the text reader follows."""
    from agent.citations import CitationRegistry
    from agent.tools import content_read_file

    rel = _pdf(tmp_path, pages=3)
    result = content_read_file(img_db, img_cfg, {"path": rel, "pages": "1-3"})
    reg = CitationRegistry(img_db, img_cfg)
    cites = reg.register_from_tool("content_read_file", result, {"path": rel})
    assert {c["page"] for c in cites} == {1, 2, 3}
    assert len({c["id"] for c in cites}) == 3
