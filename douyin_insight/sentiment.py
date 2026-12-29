"""评论情感分析：SnowNLP + 平台表情规则。

这不是为了宣称完美情感识别，而是给课程项目一个可解释、可复现的基线：
- 有文本且至少有 2 个有效字符：使用 SnowNLP 的积极概率；
- 有平台表情 token：叠加表情极性（文本权重 0.8，表情权重 0.2）；
- 纯表情/空文本：按表情 token 极性判断；
- 无文本也无表情：中性。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from snownlp import SnowNLP

POPULAR_EMOJI_POSITIVE = {
    "赞",
    "玫瑰",
    "比心",
    "爱心",
    "鼓掌",
    "感谢",
    "福",
    "撒花",
    "抱抱你",
    "加油",
    "笑",
    "大笑",
    "偷笑",
    "笑哭",
    "可爱",
    "喜欢",
    "太开心",
    "心",
    "发财",
    "礼物",
    "666",
    "中国赞",
    "胜利",
    "握手",
    "摸头",
    "星星",
    "祝福",
    "阖家欢乐",
    "事事如意",
    "大吉",
    "耶",
    "棒",
    "拳头",
    "吃瓜",
    "灵机一动",
    "得意",
    "色",
}

POPULAR_EMOJI_NEGATIVE = {
    "流泪",
    "哭泣",
    "泣不成声",
    "伤心",
    "难过",
    "心碎",
    "愤怒",
    "发怒",
    "咒骂",
    "讨厌",
    "吐",
    "恶心",
    "惊恐",
    "害怕",
    "委屈",
    "叹气",
    "无语",
    "裂开",
    "生病",
    "衰",
    "困",
    "哈欠",
    "白眼",
    "傲慢",
    "尴尬",
    "流汗",
    "疯了",
    "我想静静",
    "绝望",
    "闭嘴",
    "尴尬",
    "衰",
}

POSITIVE_EMOJI = POPULAR_EMOJI_POSITIVE
NEGATIVE_EMOJI = POPULAR_EMOJI_NEGATIVE


def emoji_polarity(tokens: list[str]) -> float:
    if not tokens:
        return 0.0
    score = 0.0
    for token in tokens:
        if token in POSITIVE_EMOJI:
            score += 1
        elif token in NEGATIVE_EMOJI:
            score -= 1
    return score / max(1, len(tokens))


@lru_cache(maxsize=20000)
def snownlp_probability(text: str) -> float:
    try:
        return float(SnowNLP(text).sentiments)
    except Exception:
        return 0.5


@dataclass(frozen=True)
class SentimentResult:
    label: str
    probability: float
    snow_probability: float
    emoji_score: float
    method: str


def classify_sentiment(text_clean: str, emoji_tokens: list[str]) -> SentimentResult:
    meaningful = len(text_clean) >= 2
    snow_prob = snownlp_probability(text_clean) if meaningful else 0.5
    emo = emoji_polarity(emoji_tokens)

    if meaningful:
        # snownlp 概率 0-1 转为 -1 到 1，再融合表情。
        text_polarity = snow_prob * 2 - 1
        if emoji_tokens:
            polar = 0.8 * text_polarity + 0.2 * emo
            method = "snownlp+emoji"
        else:
            polar = text_polarity
            method = "snownlp"
        prob = (polar + 1) / 2
    elif emoji_tokens:
        polar = emo
        prob = (polar + 1) / 2
        method = "emoji_rule"
    else:
        polar = 0.0
        prob = 0.5
        method = "empty_neutral"

    # 0.6/0.4 的阈值使大多数极端短评能够明确落入正/负，连续分数仍保留。
    if prob >= 0.60:
        label = "positive"
    elif prob <= 0.40:
        label = "negative"
    else:
        label = "neutral"
    return SentimentResult(
        label=label,
        probability=round(prob, 6),
        snow_probability=round(snow_prob, 6),
        emoji_score=round(emo, 6),
        method=method,
    )

