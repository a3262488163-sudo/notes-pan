"""Local CRF NER tagger trained in the separate notes-pan-ml project.

Model: CLUENER2020 fine-grained Chinese NER (10 labels) with char + jieba
features, exported as a python-crfsuite model. Optional dependencies:
`python-crfsuite` and `jieba` (see requirements-extract.txt). When they or the
model file are missing, callers get `NerUnavailable` and should fall back to
rule/dictionary candidates.
"""
import json
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_DIR = BASE_DIR / "models" / "ner"
MODEL_FILENAME = "cluener2020_crf.model"

# CLUENER label -> notes-pan element candidate kind
LABEL_TO_KIND = {
    "name": ("character", "角色/姓名"),
    "address": ("place", "地点/地址"),
    "scene": ("place", "场景/景点"),
    "organization": ("organization", "组织/势力"),
    "company": ("organization", "组织/势力"),
    "government": ("organization", "机构/政府"),
    "position": ("position", "职位/身份"),
    "game": ("work", "作品/游戏"),
    "movie": ("work", "作品/电影"),
    "book": ("work", "作品/书籍"),
}


class NerUnavailable(RuntimeError):
    pass


def bio_to_spans(labels):
    spans = []
    start = None
    cur = None
    for i, tag in enumerate(labels):
        if tag.startswith("B-"):
            if cur is not None:
                spans.append((start, i, cur))
            cur = tag[2:]
            start = i
        elif tag.startswith("I-") and cur is not None and tag[2:] == cur:
            continue
        else:
            if cur is not None:
                spans.append((start, i, cur))
            cur = None
            start = None
    if cur is not None:
        spans.append((start, len(labels), cur))
    return spans


class NerTagger:
    def __init__(self, model_path=None, model_dir=None):
        directory = Path(model_dir) if model_dir else DEFAULT_MODEL_DIR
        self.model_path = Path(model_path) if model_path else directory / MODEL_FILENAME
        self._tagger = None
        self._meta = {}
        meta_path = self.model_path.with_name("labels.json")
        if meta_path.is_file():
            try:
                self._meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                self._meta = {}

    @property
    def info(self) -> dict:
        return {
            "model": str(self.model_path),
            "exists": self.model_path.is_file(),
            "with_jieba": bool(self._meta.get("with_jieba", True)),
            "entities": self._meta.get("entities") or sorted(
                {lab for lab, _ in LABEL_TO_KIND.items()}
            ),
        }

    def _ensure(self):
        if self._tagger is not None:
            return
        if not self.model_path.is_file():
            raise NerUnavailable(f"NER 模型不存在：{self.model_path}")
        try:
            import pycrfsuite  # noqa: F401
        except Exception as e:  # pragma: no cover - optional dep
            raise NerUnavailable("未安装 python-crfsuite（pip install python-crfsuite）") from e
        try:
            from . import ner_features  # noqa: F401
        except Exception as e:  # pragma: no cover - optional dep
            raise NerUnavailable("未安装 jieba（pip install jieba）") from e
        try:
            import pycrfsuite
            tagger = pycrfsuite.Tagger()
            tagger.open(str(self.model_path))
        except Exception as e:
            raise NerUnavailable(f"加载 NER 模型失败：{e}") from e
        self._tagger = tagger

    def tag(self, text: str) -> list:
        """Return entity candidates: [{start, end, text, label, kind, kind_label}]."""
        if not text:
            return []
        self._ensure()
        from .ner_features import featurize
        feats = featurize(text, with_jieba=bool(self._meta.get("with_jieba", True)))
        if not feats:
            return []
        tags = self._tagger.tag(feats)
        out = []
        for start, end, label in bio_to_spans(tags):
            kind, kind_label = LABEL_TO_KIND.get(label, ("entity", label))
            out.append({
                "start": start,
                "end": end,
                "text": text[start:end],
                "label": label,
                "kind": kind,
                "kind_label": kind_label,
            })
        return out


_default = None


def default_tagger() -> NerTagger:
    global _default
    if _default is None:
        _default = NerTagger()
    return _default


def tag_text(text: str) -> list:
    return default_tagger().tag(text)


def main(argv=None):
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    texts = args or ["北京勘察设计协会副会长兼秘书长周荫如"]
    tagger = default_tagger()
    for text in texts:
        print(text)
        print(json.dumps(tagger.tag(text), ensure_ascii=False))


if __name__ == "__main__":
    main()
