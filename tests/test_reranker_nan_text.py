"""Corpus rows stringified from empty dataframe cells carry literal "nan"
paragraphs (seen on Nahj al-Balagha). They must not leave the reranker."""
from __future__ import annotations

from types import SimpleNamespace

from core import utils
from modules.reranking.reranker import _strip_nan_paragraphs, rerank_documents


def test_strip_nan_paragraphs_drops_placeholder_lines() -> None:
    text = "nan\n\nAmir al-mu'minin said: Patience is of two kinds.\nnan"
    assert _strip_nan_paragraphs(text) == "Amir al-mu'minin said: Patience is of two kinds."


def test_strip_nan_paragraphs_all_placeholders_becomes_empty() -> None:
    assert _strip_nan_paragraphs("nan\n\nnan\n\nNaN") == ""


def test_strip_nan_paragraphs_keeps_words_containing_nan() -> None:
    text = "Financial nuance and finance\nnanny"
    assert _strip_nan_paragraphs(text) == text


def test_strip_nan_paragraphs_passthrough_empty() -> None:
    assert _strip_nan_paragraphs("") == ""


def test_rerank_documents_cleans_nan_in_en_and_ar() -> None:
    dense_doc = SimpleNamespace(
        page_content=utils.compress_text("nan\n\nPatience is of two kinds."),
        metadata={"hadith_id": "h1", "text_ar": utils.compress_text("nan\n\nالصبر صبران")},
    )
    out = rerank_documents([(dense_doc, 0.9)], {"matches": []}, 5)
    assert len(out) == 1
    assert out[0]["page_content_en"] == "Patience is of two kinds."
    assert out[0]["page_content_ar"] == "الصبر صبران"
