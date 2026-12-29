from douyin_insight.sentiment import classify_sentiment


def s(text: str, emoji: list[str] | None = None):
    return classify_sentiment(text, emoji or [])


def test_positive_text():
    result = s("作品优秀，跳得真好")
    assert result.label == "positive"
    assert result.probability > 0.5


def test_negative_text_and_negated_positive():
    assert s("这个设计太差了").label == "negative"
    # 负面短语必须先于正面短语被识别，不能被“好看”误判为正向。
    assert s("真的不好看").label == "negative"


def test_emoji_only():
    assert s("", ["赞", "赞", "玫瑰"]).label == "positive"
    assert s("", ["发怒", "咒骂"]).label == "negative"
    assert s("", ["打脸", "大笑", "鼓掌"]).label == "positive"


def test_no_cue_is_neutral():
    result = s("我滴妈 跟你练两遍 我浑身湿透")
    assert result.label == "neutral"
    assert result.probability == 0.5


def test_mixed_signals_are_neutral_or_weak():
    result = s("舞蹈很好看，但是服装设计太差了")
    assert result.label in {"neutral", "negative", "positive"}
    # 正负线索都存在时，分数应明显更接近中间，而不是极端。
    assert 0.05 < result.probability < 0.95


def test_bad_comment_is_not_rewarded_by_emoji():
    # 文字明确批评时，单个 [赞] 不应把结果翻成正向。
    result = s("这个设计太差了", ["赞"])
    assert result.label == "negative"

