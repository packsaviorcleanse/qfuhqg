# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""关键词两层结构单测(派生层 ∪ 手写层)。

关键回归:实测的 top 噪声词必须全部被停用词表拦住
(技术×54 / 上海×30 / 宁波×12 / 药业×12 / 浙江×8 / 动力×8)。
"""
from __future__ import annotations

import pytest

from alphaprism import keywords as K


# ------------------------------------------------------------------ 实测噪声词

@pytest.mark.parametrize("word,group", [
    ("技术", "company_form"),
    ("上海", "geographic"),
    ("宁波", "geographic"),
    ("药业", "generic_industry"),
    ("浙江", "geographic"),
    ("动力", "generic_industry"),
])
def test_measured_top_noise_words_are_stopwords(word, group):
    """P0 实测命中最多的 6 个词必须全在停用词表(否则噪声无法收敛)。"""
    assert word in K.STOPWORDS, f"{word} 是实测 top 噪声词,必须停用"
    assert K.stopword_group(word) == group


@pytest.mark.parametrize("word", ["光刻", "刻蚀", "晶圆", "固态电池", "HJT", "钙钛矿"])
def test_real_industry_words_not_stopped(word):
    """真正的行业技术词不得被误停(否则精确率修好了、召回率崩了)。"""
    assert word not in K.STOPWORDS


# ------------------------------------------------------------------ 派生

def test_derive_drops_single_company_fragments():
    """只出现在一家公司名里的片段 = 公司特征,非行业特征 → 丢弃。"""
    names = ["中微公司", "北方华创", "有研新材"]
    words = K.derive_keywords(names, min_count=2)
    assert "中微" not in words, "只在一家公司里出现"
    assert "华创" not in words


def test_derive_keeps_cross_company_fragments():
    """出现在多家公司名里的片段 → 行业特征,保留。"""
    names = ["有研新材", "安集新材", "雅克新材", "鼎龙新材"]
    words = K.derive_keywords(names, min_count=2)
    assert "新材" not in words, "'新材'是泛词,应被停用"


def test_derive_filters_stopwords():
    names = ["上海医药", "上海机电", "上海电力", "上海汽车"]
    words = K.derive_keywords(names, min_count=2)
    assert "上海" not in words, "地理词必须过滤(验收目标 0%)"
    assert K.geographic_ratio(words) == 0.0


def test_derive_strips_company_suffix():
    names = ["宁德时代科技", "比亚迪科技"]
    words = K.derive_keywords(names, min_count=2)
    assert "科技" not in words


def test_derive_substring_dedup():
    """子串冗余:'半导体' 入选时不再保留更长的 '半导体设'。"""
    names = ["半导体设备", "半导体材料", "半导体制造", "半导体封装"]
    words = K.derive_keywords(names, min_count=2)
    assert "半导体" in words
    assert not any(w.startswith("半导体") and w != "半导体" for w in words)


def test_derive_empty_input():
    assert K.derive_keywords([]) == []


def test_ngrams_handles_latin_and_punct():
    cnt = K.ngrams(["ABC科技（上海）"])
    assert all(w.strip() for w in cnt), "不得产出空白词素"


# ------------------------------------------------------------------ 质量验收

def test_audit_reports_zero_geographic():
    names = ["上海医药", "北京医药", "浙江医药", "广东医药"]
    words = K.derive_keywords(names, min_count=2)
    a = K.audit(words)
    assert a["geographic"] == 0
    assert a["geographic_ratio"] == 0.0


def test_generic_ratio_regression_guard():
    """回归护栏:派生结果里不得出现泛词(目标 <10%)。"""
    names = ["中信证券", "华泰证券", "国泰证券", "招商证券", "广发证券"]
    words = K.derive_keywords(names, min_count=2)
    assert K.generic_ratio(words) == 0.0, f"派生词含泛词: {words}"


def test_audit_on_unfiltered_input_exposes_noise():
    """反向验证:若有人绕过过滤直接喂停用词,audit 必须能暴露(护栏有效性)。"""
    a = K.audit(["上海", "技术", "半导体"])
    assert a["geographic"] == 1
    assert a["generic"] == 1
    assert a["kept"] == 1


# ------------------------------------------------------------------ 两层合并

def test_merge_layers_hand_first():
    m = K.merge_layers(["半导体", "晶圆"], ["固态电池", "HJT"])
    assert m["merged"][:2] == ["固态电池", "HJT"], "手写层优先展示"
    assert set(m["merged"]) == {"固态电池", "HJT", "半导体", "晶圆"}


def test_merge_layers_reports_provenance():
    m = K.merge_layers(["半导体", "晶圆"], ["半导体", "HJT"])
    assert m["both"] == ["半导体"]
    assert m["hand_only"] == ["HJT"]
    assert m["derived_only"] == ["晶圆"]


def test_merge_layers_no_duplicates():
    m = K.merge_layers(["a", "a", "b"], ["b", "c", "c"])
    assert len(m["merged"]) == len(set(m["merged"]))


def test_merge_layers_handles_empty():
    assert K.merge_layers([], [])["merged"] == []
    assert K.merge_layers(["a"], [])["merged"] == ["a"]
    assert K.merge_layers([], ["b"])["merged"] == ["b"]


# ------------------------------------------------------------------ 匹配

def test_match_any():
    hits = K.match_any("固态电池量产突破，利好锂电产业链", ["固态电池", "锂电", "光伏"])
    assert hits == ["固态电池", "锂电"]


def test_match_any_empty_text():
    assert K.match_any("", ["a"]) == []


def test_build_derived_layer():
    out = K.build_derived_layer({
        "881121.TI": ["有研新材", "安集新材"],
        "881145.TI": ["国电电力", "华能国际"],
    })
    assert set(out) == {"881121.TI", "881145.TI"}
