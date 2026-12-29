"""关键词与主题聚类：TF-IDF + KMeans。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np
from sklearn.cluster import KMeans
from sklearn.feature_extraction.text import TfidfVectorizer

from .text_clean import tokenize


@dataclass
class TopicResult:
    topic_id: int
    label: str
    terms: list[tuple[str, float]]
    size: int


def tfidf_keywords(texts: Sequence[str], top_k: int = 60) -> list[tuple[str, float]]:
    """对一组文本按 TF-IDF 权重汇总，返回全局关键词。"""
    usable = [t for t in texts if t and tokenize(t)]
    if not usable:
        return []
    vectorizer = TfidfVectorizer(
        tokenizer=tokenize,
        token_pattern=None,
        lowercase=False,
        min_df=1,
        # 单视频筛选时可能只剩 1—4 条评论；此时 0.85 的 max_df 会小于 min_df。
        max_df=0.85 if len(usable) >= 6 else 1.0,
        max_features=1200,
        sublinear_tf=True,
        norm="l2",
    )
    matrix = vectorizer.fit_transform(usable)
    scores = np.asarray(matrix.sum(axis=0)).ravel()
    names = vectorizer.get_feature_names_out()
    order = np.argsort(-scores)[:top_k]
    return [(str(names[i]), round(float(scores[i]), 6)) for i in order]


def fit_topics(
    texts: Sequence[str],
    *,
    n_clusters: int = 5,
    random_state: int = 42,
    cluster_min_chars: int = 4,
) -> tuple[list[TopicResult], dict[int, tuple[int, str]]]:
    """对 length>=cluster_min_chars 的文本聚类。

    Returns:
        topics: 可解释主题列表，id 从 1 开始；
        assignment: 输入文本下标 -> (topic_id, topic_label)。未进入聚类的文本由调用方
            标为“表情/短评”，不在此处强制分配。
    """
    eligible_indices = [
        i for i, text in enumerate(texts) if len(text) >= cluster_min_chars and tokenize(text)
    ]
    if len(eligible_indices) < 8:
        return [], {}
    usable = [texts[i] for i in eligible_indices]
    vectorizer = TfidfVectorizer(
        tokenizer=tokenize,
        token_pattern=None,
        lowercase=False,
        min_df=2 if len(usable) >= 60 else 1,
        max_df=0.85,
        max_features=1200,
        sublinear_tf=True,
        norm="l2",
    )
    matrix = vectorizer.fit_transform(usable)
    k = min(max(2, n_clusters), len(usable))
    model = KMeans(n_clusters=k, random_state=random_state, n_init=10)
    labels = model.fit_predict(matrix)
    names = vectorizer.get_feature_names_out()

    topics: list[TopicResult] = []
    centers = model.cluster_centers_
    for cluster_idx in range(k):
        order = np.argsort(-centers[cluster_idx])[:8]
        terms = [(str(names[i]), round(float(centers[cluster_idx][i]), 6)) for i in order]
        label = "/".join(name for name, _ in terms[:3]) if terms else f"主题{cluster_idx + 1}"
        size = int(np.sum(labels == cluster_idx))
        topics.append(
            TopicResult(
                topic_id=cluster_idx + 1,
                label=label,
                terms=terms,
                size=size,
            )
        )
    assignment: dict[int, tuple[int, str]] = {}
    for local_idx, doc_idx in enumerate(eligible_indices):
        cid = int(labels[local_idx])
        assignment[int(doc_idx)] = (topics[cid].topic_id, topics[cid].label)
    return topics, assignment
