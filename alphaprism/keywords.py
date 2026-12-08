# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""关键词两层结构:派生层 ∪ 手写层。

## 为什么需要两层(实测结论)

P0 补充实证用 147 条真实快讯对比了两层的表现:

| | 召回(对手写层能抓到的覆盖) | 精确率(多出的命中里有用比例) |
|---|---|---|
| 派生层 | **23/27 = 85%** ✅ | **18/72 = 25%** ❌ |

即:**召回不是瓶颈,精确率才是**。多出的 72 条命中里 31% 是公司公告、31% 是泛词、
14% 是地理词(命中最多的词:技术×54、上海×30、宁波×12、药业×12、浙江×8、动力×8)。

因此:
- **停用词表是决定项**,不是可选优化——目标「泛词占比 <10%、地理词 0%」。
- **手写层不可删**:它不只是补充召回,更承担**降噪**职责(人工洞察词精确率高)。
- 派生层只从**结构性数据**(成分股名称)派生,零 LLM(原则)。

## 派生规则(确定性)

成分股名称 → 中文 2/3 元组 → 过滤停用词 → 保留在 ≥`min_count` 只成分股中出现的词素。
阈值 ≥2 的用意:只出现在一家公司名里的片段是**公司特征**,不是**行业特征**。
"""
from __future__ import annotations

import collections
import re

# ------------------------------------------------------------------ 停用词表

# 分类存放,便于验收指标分开度量(泛词 <10%、地理词 0%)
STOPWORD_GROUPS: dict[str, set[str]] = {
    # ① 地理:省/直辖市/自治区 + 常见城市。实测 "上海×30 / 宁波×12 / 浙江×8" 全是噪声——
    # 公司注册地与该板块的新闻相关性无关。
    "geographic": {
        "北京", "上海", "天津", "重庆", "河北", "山西", "辽宁", "吉林", "黑龙江",
        "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
        "广东", "广西", "海南", "四川", "贵州", "云南", "西藏", "陕西", "甘肃",
        "青海", "宁夏", "新疆", "内蒙古", "香港", "澳门", "台湾",
        "深圳", "广州", "杭州", "宁波", "南京", "苏州", "无锡", "常州", "温州",
        "绍兴", "嘉兴", "金华", "台州", "青岛", "济南", "烟台", "潍坊", "淄博",
        "大连", "沈阳", "哈尔滨", "长春", "石家庄", "唐山", "郑州", "洛阳",
        "武汉", "长沙", "南昌", "合肥", "福州", "厦门", "泉州", "成都", "绵阳",
        "贵阳", "昆明", "西安", "兰州", "银川", "西宁", "乌鲁木齐", "太原",
        "呼和浩特", "南宁", "海口", "东莞", "佛山", "珠海", "中山", "汕头",
        "中国", "中华", "全国", "东方", "南方", "北方", "西部", "东部", "中部",
        "华夏", "长江", "黄河", "珠江", "沿海", "内地",
    },
    # ② 公司组织形式:出现在几乎每家公司名里,零区分度。
    "company_form": {
        "股份", "有限", "公司", "集团", "控股", "实业", "发展", "国际", "科技",
        "高新技术", "技术", "工业", "产业", "企业", "总部", "分公司", "子公司",
        "上市", "证券", "投资", "资本", "资产", "基金", "银行", "保险",
    },
    # ③ 泛行业词:跨多个板块通用,单独出现无法定位到具体行业。
    "generic_industry": {
        "电子", "材料", "新材", "能源", "环保", "智能", "信息", "网络", "数据",
        "软件", "系统", "工程", "装备", "精密", "光电", "通信", "机电", "电气",
        "电源", "化学", "化工", "金属", "机械", "汽车", "食品", "农业", "建设",
        "交通", "物流", "传媒", "文化", "教育", "旅游", "酒店", "零售", "贸易",
        "生物", "医药", "药业", "制药", "医疗", "健康", "动力", "重工", "轻工",
        "制造", "加工", "生产", "销售", "服务", "管理", "咨询", "设计", "研发",
        "资源", "矿业", "冶金", "纺织", "服装", "家电", "家居", "建材", "建筑",
    },
    # ④ 通用后缀/虚词
    "particle": {
        "股份", "集团", "公司", "厂", "总厂", "厂区", "研究所", "研究院", "中心",
        "基地", "园区", "开发区", "项目", "产品", "品牌", "市场", "行业",
    },
}

STOPWORDS: set[str] = set().union(*STOPWORD_GROUPS.values())


def stopword_group(word: str) -> str | None:
    """返回该词所属停用词组(用于验收度量:泛词/地理词分开统计)。"""
    for grp in ("geographic", "company_form", "generic_industry", "particle"):
        if word in STOPWORD_GROUPS[grp]:
            return grp
    return None


def is_geographic(word: str) -> bool:
    return word in STOPWORD_GROUPS["geographic"]


# ------------------------------------------------------------------ 派生

_STRIP_RE = re.compile(r"[A-Za-z0-9*Ａ-Ｚａ-ｚ\s\-—·、,.，。（）()]+")
# 常见公司名后缀:派生时先剥掉,避免"××科技"整体成为一个"词"
_SUFFIXES = sorted(
    ["股份有限公司", "有限公司", "集团", "股份", "控股", "科技", "实业", "公司"],
    key=len, reverse=True,
)


def _clean_name(name: str) -> str:
    s = _STRIP_RE.sub("", str(name or ""))
    for suf in _SUFFIXES:
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    return s


def ngrams(names: list[str], sizes: tuple[int, ...] = (2, 3)) -> collections.Counter:
    """成分股名 → 中文 n 元组计数(已剥公司后缀)。"""
    cnt: collections.Counter = collections.Counter()
    for nm in names:
        core = _clean_name(nm)
        for n in sizes:
            for i in range(len(core) - n + 1):
                gram = core[i:i + n]
                if gram.strip():
                    cnt[gram] += 1
    return cnt


def derive_keywords(
    names: list[str],
    min_count: int = 2,
    stopwords: set[str] | None = None,
    sizes: tuple[int, ...] = (2, 3),
) -> list[str]:
    """成分股名 → 该板块的派生关键词(确定性,零 LLM)。

    `min_count=2`:只出现在一家公司名里的片段是公司特征而非行业特征,丢弃。
    """
    sw = STOPWORDS if stopwords is None else stopwords
    cnt = ngrams(names, sizes)
    words = {w for w, c in cnt.items() if c >= min_count and w not in sw}
    # 子串去冗:"半导体设" 若 "半导体" 已入选则丢弃(保留更短更通用的)
    out = [w for w in words if not any(w != o and w in o and o in words for o in words)]
    # 稳定排序:长词优先,便于人工阅读
    return sorted(out, key=lambda w: (-len(w), w))


def build_derived_layer(members_by_sector: dict[str, list[str]],
                        stopwords: set[str] | None = None) -> dict[str, list[str]]:
    """{sector_code: [成分股名]} → {sector_code: [派生词]}。"""
    return {code: derive_keywords(names, stopwords=stopwords)
            for code, names in members_by_sector.items()}


# ------------------------------------------------------------------ 质量度量(验收)

def generic_ratio(words: list[str], stopwords: set[str] | None = None) -> float:
    """泛词占比(验收目标 <10%)。

    注意:派生时已过滤停用词,故正常路径该值应为 0;此函数用于**回归检验**——
    若有人放宽过滤,这里会立刻暴露。
    """
    sw = STOPWORDS if stopwords is None else stopwords
    if not words:
        return 0.0
    return sum(1 for w in words if w in sw) / len(words)


def geographic_ratio(words: list[str]) -> float:
    """地理词占比(验收目标 = 0%)。"""
    if not words:
        return 0.0
    return sum(1 for w in words if is_geographic(w)) / len(words)


def audit(words: list[str]) -> dict:
    """派生词质量审计,供单测/CLI 验收。"""
    grp = collections.Counter(stopword_group(w) or "kept" for w in words)
    return {
        "n": len(words),
        "kept": grp.get("kept", 0),
        "generic": grp.get("company_form", 0) + grp.get("generic_industry", 0),
        "geographic": grp.get("geographic", 0),
        "particle": grp.get("particle", 0),
        "generic_ratio": generic_ratio(words),
        "geographic_ratio": geographic_ratio(words),
    }


# ------------------------------------------------------------------ 两层合并

def merge_layers(derived: list[str], hand: list[str]) -> dict:
    """派生层 ∪ 手写层。返回合并词表 + 各层来源(可解释性)。

    - 手写层**优先展示**(人工洞察更精确,便于复盘时先看人写的);
    - 派生层补充召回,不覆盖手写层;
    - 两层都不为空时才算"双确认"(可选加严)。
    """
    d = [w for w in dict.fromkeys(derived or []) if w]
    h = [w for w in dict.fromkeys(hand or []) if w]
    dset, hset = set(d), set(h)
    return {
        "merged": h + [w for w in d if w not in hset],
        "hand": h,
        "derived": d,
        "both": sorted(hset & dset),
        "hand_only": [w for w in h if w not in dset],
        "derived_only": [w for w in d if w not in hset],
    }


def match_any(text: str, words: list[str]) -> list[str]:
    """文本命中的词(与 prestate.match_text 同风格:包含即命中)。"""
    return [w for w in (words or []) if w and w in str(text or "")]
