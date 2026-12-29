"""评论情感分析：可解释的情感词典 + 平台表情规则。

调研结论（详见 docs/sentiment_eval.md）：
- SnowNLP 在电商/通用语料上表现稳定，但直接迁移到抖音评论时，会把大量正常的
  “跟练反馈”“提问”“盖饭”等中性短评误判为负面；
- 本项目采用“先否定/负面短语、再正面短语、最后平台表情”的规则分类，并把
  SnowNLP 概率保留为数据库字段（snow_probability）用于对照分析。

标签只描述文本表层情绪，不代表对事实的判断；反讽、玩梗和复杂观点仍然可能误判，
报告中会明确这一局限。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from snownlp import SnowNLP

POPULAR_EMOJI_POSITIVE = {
    "赞", "玫瑰", "比心", "爱心", "鼓掌", "感谢", "福", "撒花", "抱抱你", "加油",
    "笑", "大笑", "偷笑", "笑哭", "可爱", "喜欢", "太开心", "心", "发财", "礼物",
    "666", "中国赞", "胜利", "握手", "摸头", "星星", "祝福", "阖家欢乐", "事事如意",
    "大吉", "耶", "棒", "拳头", "灵机一动", "得意", "色", "红包", "狗头",
}
POPULAR_EMOJI_NEGATIVE = {
    "流泪", "哭泣", "泣不成声", "伤心", "难过", "心碎", "愤怒", "发怒", "咒骂", "讨厌",
    "吐", "恶心", "惊恐", "害怕", "委屈", "叹气", "无语", "裂开", "生病", "衰", "困",
    "哈欠", "白眼", "傲慢", "尴尬", "流汗", "疯了", "我想静静", "绝望", "闭嘴",
    "恐惧", "冷汗",
}

POSITIVE_EMOJI = POPULAR_EMOJI_POSITIVE
NEGATIVE_EMOJI = POPULAR_EMOJI_NEGATIVE

# 先匹配否定/负面短语，避免“不好看”被“好看”正向计数。
NEGATIVE_PHRASES = sorted(
    {
        "不好看", "不好听", "不好吃", "不好玩", "不好用", "不喜欢", "不爱", "不美", "不漂亮",
        "不优秀", "不推荐", "不值得", "不划算", "不满意", "不舒服", "不开心", "不快乐",
        "不幸福", "不厉害", "不棒", "不专业", "不认真", "不负责", "不行", "不可信",
        "不真实", "不靠谱", "不合理", "不合适", "不适合", "不怎么样", "不咋地", "不好",
        "一般般", "一般", "差劲", "太差", "很差", "真差", "差评", "失望", "太失望",
        "令人失望", "难看", "难听", "难吃", "难受", "恶心", "反感", "讨厌", "烦死",
        "垃圾", "烂片", "无聊", "尴尬", "离谱", "荒谬", "可笑", "骗人", "骗子", "虚假",
        "造假", "太假", "假的", "摆拍", "剧本", "广告", "带货", "营销", "圈钱", "割韭菜",
        "智商税", "举报", "退钱", "浪费", "愤怒", "生气", "气死", "质疑", "反对", "担心",
        "害怕", "危险", "恐怖", "可怕", "焦虑", "失业", "翻车", "下降", "不如", "夸张",
        "夸大", "炒作", "毛病", "瑕疵", "缺点", "不足", "遗憾", "可惜", "无奈", "心疼",
        "难过", "伤心", "不对", "错误", "误导", "骗局", "太坑", "坑人", "下头", "踩雷",
        "避雷", "浪费钱", "不好看啊", "胡说", "扯淡", "太夸张", "不科学", "没意思",
        "没有意思", "无趣", "没营养", "没帮助", "没意义", "标题党", "蹭热度", "蹭流量",
        "博眼球", "低俗", "恶俗", "营销号", "带节奏", "黑子", "喷子", "内卷", "失业潮",
        "替代", "取代", "抢饭碗", "细思极恐", "后怕", "不放心", "不踏实", "太扯", "怀疑",
        "可疑", "举报了", "下架", "退费", "骗流量", "骗钱", "酸了", "羡慕嫉妒恨",
        "受不了", "受不了了", "少了灵魂", "没有灵魂", "不过瘾", "太短", "不够",
        "图不对文", "ai味", "AI味", "好敷衍", "敷衍", "太热", "会化", "着火",
    },
    key=len,
    reverse=True,
)

POSITIVE_PHRASES = sorted(
    {
        "太棒了", "太棒", "真棒", "很棒", "棒极了", "棒棒哒", "绝了", "太绝了", "真不错",
        "不错", "好棒", "好厉害", "真厉害", "太厉害", "优秀", "优秀啊", "好看", "好美",
        "太美了", "太美", "很美", "真美", "美极了", "漂亮", "真漂亮", "太漂亮", "好听",
        "真好听", "太好听", "好听极了", "百听不厌", "百看不厌", "喜欢", "太喜欢",
        "非常喜欢", "喜欢极了", "爱了", "太爱", "热爱", "可爱", "好可爱", "真可爱",
        "迷人", "惊艳", "震撼", "完美", "绝美", "优美", "优雅", "精彩", "给力", "厉害",
        "有才", "有创意", "有想法", "有质感", "高级", "丝滑", "流畅", "精致", "专业",
        "真诚", "温暖", "治愈", "幸福", "快乐", "开心", "感动", "看哭", "享受", "欣赏",
        "陶醉", "满意", "支持", "点赞", "赞", "加油", "感谢", "谢谢", "辛苦", "期待",
        "推荐", "值得", "经典", "进步", "创意", "真实", "逼真", "自然", "清晰", "温柔",
        "大气", "有气质", "多才多艺", "有水平", "有技术", "有深度", "有思想", "开阔",
        "长知识", "学到了", "受教", "致敬", "感谢分享", "谢谢分享", "爱死", "动听",
        "身临其境", "美妙", "牛", "牛逼", "太牛", "真牛", "牛啊", "哇塞", "好样的",
        "不错哦", "好棒啊", "大饱眼福", "大饱耳福", "有感情", "用心", "走心", "动人",
        "感人", "好香", "太香", "真香", "美味", "好吃", "馋了", "有细节", "大片",
        "大片感", "艺术", "nice", "good", "beautiful", "amazing", "awesome", "棒棒",
        "好棒棒", "不错不错", "真好看", "真好吃", "真的牛", "真的美", "太精彩",
        "太给力", "太可以", "可以啊", "漂亮极了", "优秀极了", "真优秀", "太优秀",
        "真优秀", "太有趣", "有趣", "有意思", "高级感", "有质感", "很惊艳", "很舒服",
        "很治愈", "很温暖", "很专业", "很用心", "很厉害", "太有才", "有才华", "有水平",
        "最美", "美丽", "美美", "美美哒", "女神", "仙女", "舒展", "到位", "整齐",
        "标准", "连贯", "协调", "帅气", "好帅", "太帅", "真帅", "好酷", "太酷",
        "飒", "有范", "有气场", "有感染力", "有魅力", "有亲和力", "有活力", "有精神",
        "有灵气", "有生命力", "有张力", "层次感", "氛围感", "高级感", "精美", "栩栩如生",
        "放松", "解压", "愉悦", "顶级", "天花板", "无敌", "太强", "很强", "好强", "强大",
        "有实力", "有才华", "细心", "耐心", "细致", "敬业", "良心", "有诚意", "还行",
        "端庄", "灵动", "轻盈", "稳当", "跳得好", "唱得好", "做得好", "讲得好",
        "说得好", "画得好", "拍得好", "写得好", "编得好", "教得好", "做得很棒",
        "讲得真好", "跳得真好", "唱得真好", "练起来", "学起来", "动起来", "坚持",
        "努力", "好用心", "好专业", "好有才", "好温馨", "好自在", "好美啊",
        "太有趣了", "好有趣", "真有趣", "超级棒", "超级美", "超级好看", "好治愈",
        "好喜欢", "好漂亮", "真优秀", "真厉害", "真好看", "真好听", "真好玩",
        "轻松", "友好", "很好", "太好了", "挺好", "挺好的", "蛮好", "好多了",
        "有效", "有用", "实用", "方便", "易懂", "详细", "贴心", "舒适", "愉快",
        "不错啊", "真不错啊", "太可以了", "非常好", "非常棒", "非常漂亮", "非常好看",
    },
    key=len,
    reverse=True,
)


def _count_phrases(text: str, phrases: list[str]) -> tuple[int, str]:
    """按短语类型计数（同一短语只计 1 次），并返回移除已匹配短语后的文本。"""
    remaining = f" {text} "
    hits = 0
    for phrase in phrases:
        if not phrase:
            continue
        needle = phrase.lower()
        if needle in remaining:
            hits += 1
            remaining = remaining.replace(needle, " ")
    return hits, remaining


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
    """保留 SnowNLP 概率作为对照字段；不直接决定最终标签。"""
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
    positive_hits: int = 0
    negative_hits: int = 0


def classify_sentiment(text_clean: str, emoji_tokens: list[str]) -> SentimentResult:
    text = (text_clean or "").lower()
    meaningful = len(text) >= 1
    emo = emoji_polarity(emoji_tokens)
    snow_prob = snownlp_probability(text) if meaningful else 0.5

    # 1) 先扣掉否定式/负面短语，再在剩余文本上计数正面短语。
    negative_hits, remaining = _count_phrases(text, NEGATIVE_PHRASES)
    positive_hits, _ = _count_phrases(remaining, POSITIVE_PHRASES)
    if positive_hits and negative_hits:
        method = "lexicon_mixed"
    elif positive_hits or negative_hits:
        method = "lexicon+emoji" if emoji_tokens else "lexicon"
    elif emoji_tokens:
        method = "emoji_rule"
    else:
        method = "no_cue_neutral"

    # 2) 平台表情只作为有界加权证据，避免一串 [赞] 压过文本本身。
    positive_weight = positive_hits + max(0.0, emo) * 0.5
    negative_weight = negative_hits + max(0.0, -emo) * 0.5
    total = positive_weight + negative_weight
    if total <= 0:
        probability = 0.5
    else:
        probability = 0.5 + 0.5 * (positive_weight - negative_weight) / total

    if positive_weight - negative_weight > 0.25:
        label = "positive"
    elif negative_weight - positive_weight > 0.25:
        label = "negative"
    else:
        label = "neutral"

    return SentimentResult(
        label=label,
        probability=round(probability, 6),
        snow_probability=round(snow_prob, 6),
        emoji_score=round(emo, 6),
        method=method,
        positive_hits=positive_hits,
        negative_hits=negative_hits,
    )
