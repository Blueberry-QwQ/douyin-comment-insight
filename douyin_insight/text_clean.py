"""评论清洗、表情符号词典与中文分词。

清洗策略：
- 统一全角/半角；
- 去除 URL、@提及、平台表情 token、标点和不可见字符；
- 保留中文、英文、数字，生成 text_clean；
- 原始表情 token 保留到 emoji_tokens 字段，用于情感分析。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Iterable

import jieba

# 平台评论里常见的表情 token，例如 [赞][玫瑰][比心]。
EMOJI_TOKEN_RE = re.compile(r"\[([^\[\]]{1,12})\]", flags=re.UNICODE)
URL_RE = re.compile(r"(?:https?://|www\.)[^\s]+", flags=re.IGNORECASE)
# 抖音评论里的 @ 提及（不吞掉后面的 [表情] token）。
MENTION_RE = re.compile(r"@[\u4e00-\u9fffA-Za-z0-9_\-·.]+")
HAN_ALNUM_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def extract_emoji_tokens(text: str) -> list[str]:
    return EMOJI_TOKEN_RE.findall(text or "")


def clean_text(text: str) -> str:
    """返回适合分词和词频统计的文本。"""
    value = unicodedata.normalize("NFKC", text or "")
    value = URL_RE.sub(" ", value)
    value = MENTION_RE.sub(" ", value)
    # 平台表情 token 整体去除，避免把“玫瑰”“比心”等当成普通词。
    value = EMOJI_TOKEN_RE.sub(" ", value)
    # 只保留中文、英文与数字，其他标点/符号/emoji 统一变空格。
    value = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip().lower()
    return value


def alnum_length(text: str) -> int:
    return len(HAN_ALNUM_RE.findall(text or ""))


def is_meaningful(text: str) -> bool:
    """至少两个中文/字母/数字，才进入关键词与主题挖掘。"""
    return alnum_length(text) >= 2


# 常见虚词、代词、平台用语和评论区高频噪声词。
# 注意：不把“好看/喜欢/好吃”等有分析价值的评价词放进来。
STOPWORDS = set(
    """
    的 了 是 我 你 他 她 它 们 在 有 就 都 也 很 啊 呀 吧 吗 呢 哦 哇 哈 嗯 哎 唉 嘿
    这 那 这个 那个 这些 那些 一个 一些 一下 一样 一直 一点 有点 没有 不是 不会 不能 不要 不用 不说
    不 没 和 与 及 或 而 但 但是 可是 因为 所以 如果 就是 还是 然后 而且 并且 虽然 不过 只是
    可以 可能 应该 需要 觉得 感觉 认为 知道 看到 听到 来说 来说 这样 那样 这么 那么 怎么 什么 为什么
    哪里 哪个 多少 几个 怎样 如何 是不是 有没有 能不能 好不好
    自己 大家 我们 你们 他们 她们 咱们 别人 人家
    视频 作品 抖音 评论 回复 点赞 关注 分享 直播间 直播 主播 作者 老师 博主 官方 小助手
    真的 确实 其实 还是 已经 正在 现在 今天 昨天 明天 时候 时间 这个 那个
    说 看 听 想 来 去 到 给 把 被 让 对 跟 向 从 以 为 于 之 其 此 也 又 再 才 更 最 太
    能 会 要 可 得 着 过 地 得 来着 哈哈 哈哈哈 哈哈哈哈 嘿嘿 呵呵 嘻嘻
    啊 啦 嘛 吧 呗 咯 喽 呐 喔 噢 哟 呀 哇 诶 欸 额 呃
    点赞 赞 支持 打卡 路过 前排 来了 报道 收藏 转发 已阅
    起来 开始 终于 之前 之后 时候 还有 出来 一起 很多 特别 非常 真的 确实 其实
    希望 所有 每个 这次 这种 那种 一定 肯定 好像 一样 这里 那里 这么 那么 多么
    东西 事情 样子 一下下 一点点 有点点 看看 试试 等等 然后 而且 因为 所以
    """.split()
)


def tokenize(text: str) -> list[str]:
    """jieba 分词 + 停用词过滤，供 TF-IDF 与主题聚类使用。"""
    tokens: list[str] = []
    for token in jieba.lcut(text or ""):
        token = token.strip().lower()
        if len(token) < 2:
            continue
        if token in STOPWORDS:
            continue
        if token.isdigit():
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", token):
            continue
        tokens.append(token)
    return tokens


def tokenize_with_stopwords_visible(text: str) -> list[str]:
    """调试辅助：返回全部分词，不做停用词过滤。"""
    return [t.strip().lower() for t in jieba.lcut(text or "") if t.strip()]


def count_tokens(texts: Iterable[str]) -> Counter[str]:
    counter: Counter[str] = Counter()
    for text in texts:
        counter.update(tokenize(text))
    return counter


def describe_noise(texts: list[str]) -> dict[str, int]:
    """为报告生成清洗前后规模摘要。"""
    return {
        "raw": len(texts),
        "meaningful": sum(1 for t in texts if is_meaningful(clean_text(t))),
        "empty_after_clean": sum(1 for t in texts if not clean_text(t)),
    }
