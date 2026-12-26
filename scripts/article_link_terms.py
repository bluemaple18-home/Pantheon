"""站內連結用詞表：四語共用同一組主題代號，只差各語言的寫法。"""
from __future__ import annotations

import re

LOCALES = ("zh-Hant", "en", "ja", "ko")
MBTI_TYPES = ("INTJ", "INTP", "ENTJ", "ENTP", "INFJ", "INFP", "ENFJ", "ENFP",
              "ISTJ", "ISFJ", "ESTJ", "ESFJ", "ISTP", "ISFP", "ESTP", "ESFP")

# 順序固定；每格可用「|」列出同義寫法，第一個是顯示名稱。
SIGNS = {
    "zh-Hant": "牡羊座|白羊座 金牛座 雙子座 巨蟹座 獅子座 處女座 天秤座 天蠍座 射手座 摩羯座 水瓶座 雙魚座",
    "en": "Aries Taurus Gemini Cancer Leo Virgo Libra Scorpio Sagittarius Capricorn Aquarius Pisces",
    "ja": "牡羊座|おひつじ座 牡牛座|おうし座 双子座|ふたご座 蟹座|かに座 獅子座|しし座 乙女座|おとめ座 "
          "天秤座|てんびん座 蠍座|さそり座 射手座|いて座 山羊座|やぎ座 水瓶座|みずがめ座 魚座|うお座",
    "ko": "양자리 황소자리 쌍둥이자리 게자리 사자자리 처녀자리 천칭자리 전갈자리 사수자리|궁수자리 염소자리 물병자리 물고기자리",
}
PLANETS = {  # 上升、月亮、金星、水星、火星、木星、土星
    "zh-Hant": "上升 月亮 金星 水星 火星 木星 土星",
    "en": "Rising|Ascendant Moon Venus Mercury Mars Jupiter Saturn",
    "ja": "アセンダント|上昇 月 金星 水星 火星 木星 土星",
    "ko": "상승 달 금성 수성 화성 목성 토성",
}
MAJORS = {
    "zh-Hant": "愚者 魔術師 女祭司 皇后 皇帝 教皇 戀人 戰車 力量 隱者 命運之輪 正義 吊人 死神 節制 惡魔 高塔 星星 月亮 太陽 審判 世界",
    "en": "Fool Magician High_Priestess Empress Emperor Hierophant Lovers Chariot Strength Hermit Wheel_of_Fortune "
          "Justice Hanged_Man Death Temperance Devil Tower Star Moon Sun Judgement|Judgment World",
    "ja": "愚者 魔術師 女教皇|女祭司 女帝 皇帝 教皇|法王 恋人 戦車 力 隠者 運命の輪 正義 吊るされた男|吊人 死神 節制 悪魔 塔 星 月 太陽 審判 世界",
    "ko": "바보|광대 마법사 여사제 여황제 황제 교황 연인 전차 힘 은둔자 운명의_수레바퀴 정의 매달린_사람|행맨 죽음 절제 악마 탑|타워 별 달 태양 심판 세계",
}
SUITS = ("wands", "cups", "swords", "pentacles")
SUIT_NAMES = {
    "zh-Hant": "權杖 聖杯 寶劍 錢幣",
    "en": "Wands Cups Swords Pentacles",
    "ja": "ワンド カップス|カップ|聖杯 ソード|スウォード|剣 ペンタクルス|ペンタクル|金貨",
    "ko": "완드|완즈|지팡이 컵|성배 소드|검 펜타클|동전",
}
RANKS = {  # 一到十、侍者、騎士、皇后、國王
    "zh-Hant": "一 二 三 四 五 六 七 八 九 十 侍者 騎士 皇后 國王",
    "en": "Ace Two Three Four Five Six Seven Eight Nine Ten Page Knight Queen King",
    "ja": "エース|1 2 3 4 5 6 7 8 9 10 ペイジ|小姓|従者 ナイト|騎士 クイーン|クィーン|女王|王妃 キング|国王|王",
    "ko": "에이스|1 2 3 4 5 6 7 8 9 10 시종|페이지 기사|나이트 여왕|퀸 왕|킹",
}
STARS = {
    "zh-Hant": "紫微 天機 太陽 武曲 天同 廉貞 天府 太陰 貪狼 巨門 天相 天梁 七殺 破軍",
    "en": "Zi_?wei Tian_?ji Sun|Tai_?yang Wu_?qu Tian_?tong|Harmony Lian_?zhen Tian_?fu Tai_?yin Tan_?lang Ju_?men Tian_?xiang Tian_?liang Qi_?sha Po_?jun",
    "ja": "紫微 天機 太陽 武曲 天同 廉貞 天府 太陰 貪狼 巨門 天相 天梁 七殺 破軍",
    "ko": "자미 천기 태양 무곡 천동 염정 천부 태음 탐랑 거문 천상 천량 칠살 파군",
}
# 紫微十四主星、十二宮的主文編號（中文原文，譯文沿用同一編號）。
STAR_ENTRY = (15, 16, 17, 18, 19, 20, 21, 27, 28, 29, 30, 31, 32, 33)
PLANET_ENTRY = (2, 3, 5, 6, 7, 8, 9)

# 只有中文有齊全的名詞解釋文章；其他語言有同編號譯文時才會用到。
GLOSSARY = {
    "zh-Hant": (
        ("fortune", 4, "命宮"), ("fortune", 5, "夫妻宮"), ("fortune", 6, "財帛宮"), ("fortune", 7, "福德宮"),
        ("fortune", 8, "田宅宮"), ("fortune", 9, "事業宮"), ("fortune", 10, "兄弟宮"), ("fortune", 11, "子女宮"),
        ("fortune", 12, "遷移宮"), ("fortune", 13, "疾厄宮"), ("fortune", 14, "交友宮"), ("fortune", 22, "日主"),
        ("fortune", 24, "十神"), ("fortune", 25, "大運"), ("fortune", 26, "流年"), ("fortune", 34, "天干"),
        ("fortune", 35, "地支"), ("fortune", 36, "四柱"), ("fortune", 37, "月令"), ("fortune", 38, "藏干"),
        ("fortune", 39, "用神"), ("fortune", 43, "納音"), ("fortune", 44, "大限"), ("fortune", 23, "五行"),
        ("astrology", 2, "上升星座"), ("astrology", 3, "月亮星座"), ("astrology", 5, "金星星座"),
        ("astrology", 6, "水星星座"), ("astrology", 7, "火星星座"), ("astrology", 10, "宮位"),
        ("astrology", 23, "相位"), ("astrology", 1, "星盤"),
        ("personality", 2, "16 型人格|十六型人格"), ("tarot", 2, "逆位"), ("tarot", 1, "塔羅牌"),
    ),
    "en": (
        ("fortune", 11, "Children Palace"), ("fortune", 12, "Relocation Palace"), ("fortune", 25, "[Ll]uck [Cc]ycles?"),
        ("astrology", 2, "[Aa]scendant|[Rr]ising sign"), ("astrology", 3, "[Mm]oon [Ss]ign"),
        ("tarot", 1, "[Tt]arot card meanings?"),
    ),
    "ja": (
        ("fortune", 7, "福徳宮"), ("fortune", 39, "用神"), ("fortune", 43, "納音"),
        ("astrology", 2, "アセンダント"), ("astrology", 3, "月星座"), ("tarot", 1, "タロットカード"),
    ),
    "ko": (
        ("fortune", 7, "복덕궁"), ("fortune", 11, "자녀궁"), ("fortune", 12, "천이궁"), ("fortune", 13, "질액궁"),
        ("fortune", 14, "교우궁"), ("fortune", 25, "대운"), ("fortune", 26, "세운"),
        ("astrology", 2, "상승궁"), ("astrology", 3, "달 별자리"), ("tarot", 1, "타로카드"),
    ),
}

# 主題頁用詞：前五個是專有名詞，其餘是湊不到兩個連結時才用的一般詞。
TOPIC_TERMS = {
    "zh-Hant": {
        "mbti": "MBTI", "tarot": "塔羅牌|塔羅", "astrology": "星盤|占星|(?<![亮陽升星])星座", "ziwei": "紫微斗數",
        "bazi": "八字", "fortune": "命盤", "love": "感情", "career": "工作|職場", "interpersonal": "人際",
        "wealth": "金錢|財富", "life-direction": "人生方向", "personality": "人格", "reversed": "逆位", "upright": "正位"},
    "en": {
        "mbti": "MBTI|16 [Pp]ersonalit(?:y types|ies)", "tarot": r"\b[Tt]arot\b", "ziwei": r"\bZi ?[Ww]ei [Dd]ou ?[Ss]hu\b",
        "bazi": r"\bBa ?[Zz]i\b", "astrology": r"\b(?:[Aa]strology|[Zz]odiac|[Bb]irth chart|[Aa]strological)\b",
        "fortune": r"\b[Bb]irth chart\b", "love": r"\b(?:[Rr]omance|[Rr]omantic|[Ll]ove)\b", "career": r"\b(?:[Cc]areer|[Ww]orkplace)\b",
        "interpersonal": r"\b[Ii]nterpersonal\b", "wealth": r"\b(?:[Ff]inances|[Ff]inancial)\b",
        "personality": r"\b[Pp]ersonality types?\b", "reversed": r"\b[Rr]eversed\b", "upright": r"\b[Uu]pright\b"},
    "ja": {
        "mbti": "MBTI|16タイプ", "tarot": "タロットカード|タロット", "ziwei": "紫微斗数", "bazi": "四柱推命|八字",
        "astrology": "占星術|ホロスコープ|(?<=の)星座", "fortune": "命盤", "love": "恋愛", "career": "仕事", "interpersonal": "人間関係",
        "wealth": "金銭|お金", "personality": "性格タイプ", "reversed": "逆位置", "upright": "正位置"},
    "ko": {
        "mbti": "MBTI|16가지 성격", "tarot": "타로카드|타로", "ziwei": "자미두수", "bazi": "사주",
        "astrology": "점성술|별자리", "fortune": "명반", "love": "연애", "career": "직장|업무", "interpersonal": "대인관계|인간관계",
        "wealth": "금전|재정", "personality": "성격 유형", "reversed": "역방향", "upright": "정방향"},
}
CORE_TOPICS = ("mbti", "ziwei", "bazi", "tarot", "astrology", "fortune")

# 介面文字。
UI = {
    "zh-Hant": {"count": "目前收錄 {n} 篇文章，依主題分組。", "n": "{n} 篇", "entity": "{x} 相關文章", "topics": "依主題看全部文章",
                "major": "大阿爾克那", "stars": "紫微斗數", "bazi": "八字", "houses": "命盤與宮位", "other": "其他文章",
                "general": "入門與綜合"},
    "en": {"count": "{n} articles, grouped by subject.", "n": "{n} articles", "entity": "More about {x}", "topics": "Browse all articles by topic",
           "major": "Major Arcana", "stars": "Zi Wei Dou Shu", "bazi": "BaZi", "houses": "Charts and palaces", "other": "More articles",
           "general": "Guides and basics"},
    "ja": {"count": "全{n}記事をテーマ別にまとめています。", "n": "{n}記事", "entity": "{x}の関連記事", "topics": "テーマ別にすべての記事を見る",
           "major": "大アルカナ", "stars": "紫微斗数", "bazi": "四柱推命", "houses": "命盤と宮", "other": "その他の記事",
           "general": "入門・総合"},
    "ko": {"count": "총 {n}개의 글을 주제별로 정리했습니다.", "n": "{n}개", "entity": "{x} 관련 글", "topics": "주제별로 모든 글 보기",
           "major": "메이저 아르카나", "stars": "자미두수", "bazi": "사주", "houses": "명반과 궁", "other": "다른 글",
           "general": "입문과 종합"},
}
BAZI_HINT = {"zh-Hant": "八字|十神|日主|五行|大運|流年|天干|地支|月令|藏干|用神|喜忌|合沖|納音", "en": r"\bBa ?[Zz]i\b|Ten Gods",
             "ja": "四柱推命|八字|用神|納音", "ko": "사주|납음|용신"}
STAR_HINT = {"zh-Hant": "紫微斗數|星代表什麼|星是什麼", "en": "[Zz]i ?[Ww]ei|Star", "ja": "紫微斗数|星とは", "ko": "자미두수|성은|성이란|성 의미"}


def cells(table: dict[str, str], locale: str) -> list[list[str]]:
    """把一列詞表拆成逐格的同義寫法；底線代表空白。"""
    return [[form.replace("_", " ") for form in cell.split("|")] for cell in table[locale].split()]


def alternation(forms: list[str], locale: str) -> str:
    body = "|".join(sorted(forms, key=len, reverse=True))
    return rf"\b(?:{body})\b" if locale == "en" else f"(?:{body})"


def compile_terms(locale: str) -> dict[str, re.Pattern[str]]:
    """主題代號 → 標題／內文比對式。"""
    terms: dict[str, re.Pattern[str]] = {}
    for kind in MBTI_TYPES:
        terms[f"mbti:{kind}"] = re.compile(rf"(?<![A-Za-z-]){kind}(?![A-Za-z-])")
    signs = cells(SIGNS, locale)
    for index, forms in enumerate(signs):
        prefix = "(?<!태)" if locale == "ko" else ""
        terms[f"sign:{index}"] = re.compile(prefix + alternation(forms, locale))
    suits, ranks = cells(SUIT_NAMES, locale), cells(RANKS, locale)
    for suit, suit_forms in zip(SUITS, suits):
        for rank, rank_forms in enumerate(ranks):
            s, r = "|".join(suit_forms), "|".join(rank_forms)
            if locale == "en":
                pattern = rf"\b(?:{r}) of (?:{s})\b"
            elif locale == "zh-Hant":
                pattern = rf"(?:{s})(?:{r})"
            else:
                pattern = rf"(?:{s})(?:の|의 | )?(?:{r})(?!\d)" + (r"(?:번)?" if locale == "ko" else "")
                if locale == "ko":
                    pattern += rf"|(?:{r}) 오브 (?:{s})"
            terms[f"tarot:{suit}-{rank}"] = re.compile(pattern)
    return terms
