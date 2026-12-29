from douyin_insight.text_clean import (
    alnum_length,
    clean_text,
    extract_emoji_tokens,
    is_meaningful,
    tokenize,
)


def test_clean_removes_url_mention_and_platform_emoji():
    raw = "作品优秀[赞][玫瑰] @张三 https://example.com/x 真的好看！"
    cleaned = clean_text(raw)
    assert "作品优秀" in cleaned
    assert "好看" in cleaned
    assert "张三" not in cleaned
    assert "example" not in cleaned
    assert "[" not in cleaned and "]" not in cleaned


def test_emoji_tokens_are_extracted_before_cleaning():
    raw = "[赞][赞][比心]作品优秀"
    tokens = extract_emoji_tokens(raw)
    assert tokens == ["赞", "赞", "比心"]
    assert clean_text(raw) == "作品优秀"


def test_meaningful_threshold():
    assert not is_meaningful("好")
    assert is_meaningful("好看")
    assert not is_meaningful("")
    assert alnum_length("abc 123") == 6


def test_tokenize_filters_stopwords_and_one_char_tokens():
    tokens = tokenize("真的 很喜欢 这个 舞蹈 起来 太美")
    assert "喜欢" in tokens
    assert "舞蹈" in tokens
    assert "真的" not in tokens
    assert "起来" not in tokens
    assert all(len(token) >= 2 for token in tokens)

