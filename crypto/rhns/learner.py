"""The learned (sub-symbolic) layer: an online logistic model over hashed text features.

It estimates p_offer, the probability that a listing is a genuine paid offer, from the words of
its title, body and labels plus a few structured cues. It learns from two kinds of labels:

* weak labels from the symbolic layer (a listing vetoed as noise is a negative; a listing with a
  stated amount or a payout platform that cleared the content rules is a positive), so it can
  generalise past the exact wording the rules were written for;
* strong labels from a person's feedback (paid, real, not_real, scam), weighted higher.

The model never vetoes on its own. When it is mature it can only add doubt: a PURSUE_NOW it
disagrees with goes to a person, and a content veto it disagrees with is listed for review.
Pure Python with a stable hash (zlib.crc32), so results are reproducible across runs and machines.
"""
from __future__ import annotations

import math
import re
import zlib

DIM = 1 << 16
WORD = re.compile(r"[a-z0-9$€£]+(?:[.,][0-9]+)?")
MIN_POSITIVES, MIN_NEGATIVES = 20, 100


def words(text: str, limit: int = 300) -> list:
    return WORD.findall(str(text or "").lower())[:limit]


def feature_names(title: str, body: str, labels, cues: dict) -> list:
    t = words(title, 40)
    names = ["t:" + w for w in t] + ["tb:%s_%s" % pair for pair in zip(t, t[1:])]
    names += ["b:" + w for w in words(body, 300)]
    names += ["l:" + w for lab in (labels or []) for w in words(lab, 6)]
    names += ["c:%s=%s" % (k, v) for k, v in sorted(cues.items())]
    return names


def hash_features(names, dim: int = DIM) -> dict:
    idx = {zlib.crc32(n.encode("utf-8")) % dim for n in names}
    if not idx:
        return {}
    v = 1.0 / math.sqrt(len(idx))
    return {j: v for j in idx}


def _sigmoid(z: float) -> float:
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + math.exp(-z))


class OnlineLogit:
    """Logistic regression trained by SGD, with a decaying learning rate and lazy L2."""

    def __init__(self, weights: dict | None = None, bias: float = 0.0, updates: int = 0, positives: int = 0,
                 negatives: int = 0, lr: float = 0.5, l2: float = 1e-5):
        self.w = dict(weights or {})
        self.bias, self.updates, self.positives, self.negatives = bias, updates, positives, negatives
        self.lr, self.l2 = lr, l2

    def predict(self, x: dict) -> float:
        return _sigmoid(self.bias + sum(self.w.get(j, 0.0) * v for j, v in x.items()))

    def update(self, x: dict, y: int, weight: float = 1.0):
        g = (self.predict(x) - y) * weight
        lr = self.lr / math.sqrt(1.0 + self.updates / 500.0)
        for j, v in x.items():
            w = self.w.get(j, 0.0)
            w -= lr * (g * v + self.l2 * w)
            if abs(w) < 1e-9:
                self.w.pop(j, None)
            else:
                self.w[j] = w
        self.bias -= lr * g
        self.updates += 1

    def fit(self, examples: list, epochs: int = 2):
        """examples: (x, y, weight). Classes are balanced within the batch (at most 10:1), so a run
        with 400 noise listings and 5 offers still moves the model toward the offers."""
        pos = sum(1 for _, y, _ in examples if y == 1)
        neg = len(examples) - pos
        scale = {1: min(10.0, neg / pos) if pos and neg > pos else 1.0,
                 0: min(10.0, pos / neg) if neg and pos > neg else 1.0}
        for _ in range(epochs):
            for x, y, w in examples:
                self.update(x, y, w * scale[y])
        self.positives += pos
        self.negatives += neg

    def mature(self) -> bool:
        return self.positives >= MIN_POSITIVES and self.negatives >= MIN_NEGATIVES

    def describe(self) -> dict:
        return {"examples": self.positives + self.negatives, "positives": self.positives,
                "negatives": self.negatives, "features": len(self.w), "updates": self.updates,
                "mature": self.mature()}
