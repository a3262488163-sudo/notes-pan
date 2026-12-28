"""Character + jieba word/POS features for CRF sequence labeling."""
import jieba
import jieba.posseg as pseg

jieba.setLogLevel(20)


def _char_type(ch):
    if ch.isdigit():
        return "digit"
    if ch.isascii() and ch.isalpha():
        return "alpha_lower" if ch.islower() else "alpha_upper"
    if "一" <= ch <= "鿿" or "㐀" <= ch <= "䶿":
        return "cjk"
    if ch.isspace():
        return "space"
    return "punct"


def _align_words(text):
    """Return per-char (word, flag, index_in_word, word_len) aligned with text."""
    try:
        pairs = [(w, f) for w, f in pseg.lcut(text)]
    except Exception:
        pairs = [(w, "x") for w in jieba.lcut(text)]
    if sum(len(w) for w, _ in pairs) != len(text):
        return [(None, None, 0, 0)] * len(text)
    out = []
    for w, flag in pairs:
        n = len(w)
        for k in range(n):
            out.append((w, flag, k, n))
    return out


def featurize(text, with_jieba=True):
    """Return list of feature dicts, one per character."""
    n = len(text)
    if n == 0:
        return []
    words = _align_words(text) if with_jieba else [(None, None, 0, 0)] * n

    def ch(j):
        if j < 0:
            return "<BOS>"
        if j >= n:
            return "<EOS>"
        return text[j]

    def wf(j):
        if j < 0 or j >= n:
            return ("<BOS>", "bos", 0, 0)
        w, flag, k, wl = words[j]
        return (w or "", flag or "x", k, wl)

    feats = []
    for i in range(n):
        c = text[i]
        w, flag, k, wl = wf(i)
        pw, pflag, _, _ = wf(max(0, i - 1)) if i > 0 else ("<BOS>", "bos", 0, 0)
        nw, nflag, _, _ = wf(i + 1) if i + 1 < n else ("<EOS>", "eos", 0, 0)
        pos_tag = "O"
        if k == 0 and wl == 1:
            pos_tag = "S"
        elif k == 0:
            pos_tag = "B"
        elif k == wl - 1:
            pos_tag = "E"
        else:
            pos_tag = "I"
        f = {
            "bias": 1.0,
            "ch": c,
            "ch_low": c.lower(),
            "ctype": _char_type(c),
            "prev": ch(i - 1),
            "next": ch(i + 1),
            "prev2": ch(i - 2),
            "next2": ch(i + 2),
            "bigram_prev": ch(i - 1) + c,
            "bigram_next": c + ch(i + 1),
            "bigram_tri": ch(i - 1) + c + ch(i + 1),
            "rel_pos": int(i * 4 / max(1, n)),
        }
        if with_jieba and w:
            f["word"] = w if len(w) <= 8 else f"<long:{len(w)}>"
            f["flag"] = flag
            f["wpos"] = f"{flag}:{pos_tag}"
            f["word_flag"] = f"{w[:6]}:{flag}" if len(w) <= 6 else f"<w:{len(w)}>:{flag}"
            f["wlen"] = str(min(wl, 5))
            f["prev_flag"] = pflag
            f["next_flag"] = nflag
        feats.append(f)
    return feats
