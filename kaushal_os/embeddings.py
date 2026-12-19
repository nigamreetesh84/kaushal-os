"""Text vectors for clustering and routing.

Default: TF-IDF over word 1-2 grams plus character 2-5 grams. It runs offline on a CPU and copes
with Hinglish spelling variation (kab/kb, aayega/ayega), but it has no cross-lingual meaning:
Devanagari and romanised text only meet through shared tokens such as IDs, links and English loan
words. A multilingual sentence-embedding model is the obvious upgrade (see SentenceTransformerEmbedder).
"""
from __future__ import annotations

import numpy as np
from scipy import sparse
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.pipeline import FeatureUnion
from sklearn.preprocessing import normalize as l2

from .text import for_embedding


class TfidfEmbedder:
    name = "tfidf-char-word"

    def __init__(self, dims: int = 96, seed: int = 0):
        self.dims = dims
        self.seed = seed
        self.vec = FeatureUnion([
            ("word", TfidfVectorizer(analyzer="word", ngram_range=(1, 2), min_df=1, sublinear_tf=True,
                                     token_pattern=r"(?u)\b\w+\b")),
            ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=2, sublinear_tf=True)),
        ])
        self.svd: TruncatedSVD | None = None

    def fit(self, texts: list[str]) -> "TfidfEmbedder":
        X = self.vec.fit_transform([for_embedding(t) for t in texts])
        k = max(2, min(self.dims, X.shape[1] - 1, X.shape[0] - 1))
        self.svd = TruncatedSVD(n_components=k, random_state=self.seed).fit(X)
        return self

    def sparse(self, texts: list[str]) -> sparse.csr_matrix:
        return l2(self.vec.transform([for_embedding(t) for t in texts]))

    def dense(self, texts: list[str]) -> np.ndarray:
        assert self.svd is not None, "fit() first"
        return l2(self.svd.transform(self.vec.transform([for_embedding(t) for t in texts])))


class SentenceTransformerEmbedder:  # pragma: no cover - optional, needs a model download
    """Multilingual drop-in (e.g. 'paraphrase-multilingual-MiniLM-L12-v2'). Not installed by default."""
    name = "sentence-transformer"

    def __init__(self, model: str = "paraphrase-multilingual-MiniLM-L12-v2"):
        from sentence_transformers import SentenceTransformer  # noqa: WPS433

        self.model = SentenceTransformer(model)

    def fit(self, texts):
        return self

    def dense(self, texts):
        return np.asarray(self.model.encode(list(texts), normalize_embeddings=True))

    def sparse(self, texts):
        return sparse.csr_matrix(self.dense(texts))
