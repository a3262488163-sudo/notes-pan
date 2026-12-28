"""Integration tests for the locally trained CRF NER model (notes-pan-ml)."""
import unittest
from pathlib import Path

from notespan.ner import NerTagger, NerUnavailable, bio_to_spans

MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "ner" / "cluener2020_crf.model"


class TestBioSpans(unittest.TestCase):
    def test_bio_to_spans(self):
        tags = ["O", "B-name", "I-name", "O", "B-address", "I-address", "O"]
        self.assertEqual(
            bio_to_spans(tags),
            [(1, 3, "name"), (4, 6, "address")],
        )
        self.assertEqual(bio_to_spans(["O", "I-name", "O"]), [])


@unittest.skipUnless(MODEL_PATH.is_file(), "NER model not installed in models/ner/")
class TestNerTagger(unittest.TestCase):
    def test_meta_and_known_sentence(self):
        tagger = NerTagger()
        info = tagger.info
        self.assertTrue(info["exists"])
        self.assertIn("name", info["entities"])
        text = "北京勘察设计协会副会长兼秘书长周荫如"
        ents = tagger.tag(text)
        self.assertTrue(ents)
        labels = {e["label"] for e in ents}
        self.assertIn("name", labels)
        for e in ents:
            self.assertEqual(text[e["start"]:e["end"]], e["text"])
            self.assertIn("kind", e)
            self.assertIn("kind_label", e)
        names = [e["text"] for e in ents if e["label"] == "name"]
        self.assertTrue(any("周" in n or "荫如" in n for n in names), ents)

    def test_empty_text(self):
        self.assertEqual(NerTagger().tag(""), [])


class TestNerUnavailable(unittest.TestCase):
    def test_missing_model_raises(self):
        tagger = NerTagger(model_path=Path(__file__).resolve().parent / "no_such_model.crf")
        self.assertFalse(tagger.info["exists"])
        with self.assertRaises(NerUnavailable):
            tagger.tag("测试")


if __name__ == "__main__":
    unittest.main()
