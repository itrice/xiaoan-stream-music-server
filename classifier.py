"""上传 / 导入共用的曲库分类规则（由 tools/zmusic_classify.py 抽出，去除绝对路径依赖）。

规则优先级从具体到宽泛；文件名优先于 ID3 标签（SD 目录大量标签为 GBK 被按 Latin-1 解读的乱码）。
"""
from __future__ import annotations

import re
from pathlib import Path

from config import FIXED_CATEGORIES, valid_category

# ---- 关键词规则（按顺序匹配，先命中先归类）----
RULES = [
    ('story', r'有声[书读]|评书|相声|朗诵|广播剧|小说连播|故事会|睡前故事|讲坛|朗读|童话故事|Leo Tolstoy|Tolstoy|托尔斯泰'),
    ('children', r'儿歌|童谣|少儿|儿童歌曲|宝宝|摇篮曲|小星星|两只老虎|拔萝卜|喜羊羊|熊出没|佩奇|童话镇|小白船|春天在哪里|世上只有|数鸭子|小燕子|采蘑菇|让我们荡起双桨|歌声与微笑|丢手绢|虫儿飞'),
    ('classical', r'交响|协奏|奏鸣曲|古典音乐|莫扎特|贝多芬|巴赫|肖邦|李斯特|柴可夫斯基|施特劳斯|帕赫贝尔|卡农|钢琴曲|小提琴曲|大提琴|歌剧选段|圆舞曲'),
    ('light', r'轻音乐|纯音乐|器乐|演奏曲|伴奏|二胡|古筝|笛子|葫芦丝|萨克斯|钢琴版|Bandari|班得瑞|神秘园|Secret Garden|轻音乐'),
    ('quiet-study', r'白噪音|白噪声|助眠|冥想|氛围音乐|背景音乐|学习音乐|专注|雨声|海浪|ASMR|催眠|安静音乐|治愈系|轻缓|八音盒'),
    ('dance-dj', r'(?i)dj|舞曲|慢摇|摇头|迪士高|disco|的士高|嗨曲|劲爆|串烧|广场舞|中三|中四|并四|平四|快三|慢四|伦巴|探戈|三步踩|桑巴|恰恰|交谊舞|舞厅|电音|remix|混音|舞曲基地|jy75|hcdj|包房|的吧|迪吧|音乐★'),
]

FOLK_ARTISTS = {
    '蒋大为', '彭丽媛', '李谷一', '宋祖英', '郑绪岚', '才旦卓玛', '乌兰托娅', '降央卓玛',
    '容中尔甲', '腾格尔', '索朗扎西', '卓依婷', '韩宝仪', '高胜美', '严凤英', '祖海',
    '张也', '阎维文', '邓玉华', '李双江', '玖月奇迹', '牟玄甫', '张佩君', '德乾旺姆',
    '云朵', '汤灿', '严当当', '李飞', '杨洪基', '杜聪', '童丽',
}
FOLK_WORDS = re.compile(
    r'民歌|山歌|红歌|军歌|草原|高原|西藏|雪山|格桑|映山红|十送红军|我的祖国|唱支山歌|洪湖水|红梅赞|茉莉花|送别|驼铃|牡丹之歌|九九艳阳天|十五的月亮|在那桃花|敖包相会|乌苏里船歌|北国之春|乡恋|难忘今宵|父老乡亲|好日子|祝酒歌|梁祝|化蝶|枉凝眉|葬花吟|叹香菱|牧羊曲|我的家乡|边疆的泉水|九九女儿红|小放牛|逛新城|采槟榔|龙船调|夫妻双双把家还|军港之夜|在希望的田野上|当那一天来临|中国红|天路|青藏高原|家乡沂蒙山|跑马溜溜'
)
DANCE_ARTIST = re.compile(r'(?i)^DJ|DJ-Songo|dj\.v8v8|DJ总统|闪灵DJ|舞曲|www\.jy75|456jy|djyule')


def repair(s: str) -> str:
    """尽力把 GBK 被按 Latin-1 解读的乱码标签还原为中文；失败则原样返回。"""
    if not s:
        return ''
    try:
        fixed = s.encode('latin1').decode('gbk')
        if sum(1 for c in fixed if '\u4e00' <= c <= '\u9fff') >= 1 or fixed.isascii():
            return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return s


def classify(x: dict) -> tuple[str, str, float]:
    """核心规则判定，返回 (category, reason, confidence)。"""
    rel = x['rel']
    parts = Path(rel).parts
    top = parts[0] if len(parts) > 1 else ''
    stem = Path(rel).stem
    tag_title = repair(x.get('title') or '')
    tag_artist = repair(x.get('artist') or '')
    tag_album = repair(x.get('album') or '')
    hay = ' | '.join([stem, tag_title, tag_artist, tag_album])

    for cat, pat in RULES:
        if re.search(pat, hay):
            return cat, 'keyword:' + cat, 0.9

    if tag_artist in FOLK_ARTISTS or any(a in FOLK_ARTISTS for a in re.split(r'[,;/&、]| & ', tag_artist)):
        return 'folk-classic', 'folk-artist:' + tag_artist, 0.85
    if FOLK_WORDS.search(hay):
        return 'folk-classic', 'folk-keyword', 0.8
    if DANCE_ARTIST.search(tag_artist) or DANCE_ARTIST.search(stem):
        return 'dance-dj', 'dance-artist', 0.85

    # 结构性兜底：整张专辑/整个目录的歌手（仅批量导入带目录的 rel 会命中）
    if top == 'Jay':
        return 'pop', 'dir:Jay(周杰伦)', 0.95
    if top == 'SD' and len(parts) > 2 and parts[1] == '凤凰传奇':
        return 'pop', 'dir:凤凰传奇', 0.9
    if top == 'SD':
        return 'pop', 'dir:SD(流行/舞曲合集)', 0.7
    if tag_artist or tag_title:
        return 'pop', 'default:has-tags', 0.6
    if re.search(r'[\u4e00-\u9fffA-Za-z]{2,}', stem) and not re.fullmatch(r'[0-9a-fA-F]{16,}|[0-9]+[-_]?[0-9]*', stem):
        return 'pop', 'default:filename', 0.6
    return 'other', 'no-signal', 0.3


def classify_upload(*, rel: str, title: str = "", artist: str = "",
                    album: str = "", genre_tag: str = "") -> dict:
    """上传入口：源文件 genre 标签 > 关键词/歌手规则 > 兜底。

    返回 {category, reason, confidence, needs_review}；confidence < 0.8 建议界面提示复核。
    """
    g = repair(genre_tag).strip().lower()
    if valid_category(g) and g != "other":
        return {"category": g, "reason": "tag:genre",
                "confidence": 0.95, "needs_review": False}
    cat, reason, conf = classify(
        {"rel": rel, "title": title, "artist": artist, "album": album}
    )
    cat = cat if cat in FIXED_CATEGORIES else "other"
    return {"category": cat, "reason": reason,
            "confidence": conf, "needs_review": conf < 0.8}
