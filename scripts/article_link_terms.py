"""站內連結用詞表：各語言共用同一組主題代號，只差各語言的寫法。"""
from __future__ import annotations

import re

try:
    from scripts.pantheon_locales import SITE_LOCALE_CODES
except ModuleNotFoundError:  # 直接執行單檔時
    from pantheon_locales import SITE_LOCALE_CODES  # type: ignore[no-redef]

LOCALES = SITE_LOCALE_CODES
# 靠空白斷詞的語言才能用 \b；泰文的字母也算「字」，改看前後是不是英文字母。
WORD_LOCALES = ("en", "es")
MBTI_TYPES = ("INTJ", "INTP", "ENTJ", "ENTP", "INFJ", "INFP", "ENFJ", "ENFP",
              "ISTJ", "ISFJ", "ESTJ", "ESFJ", "ISTP", "ISFP", "ESTP", "ESFP")

# 順序固定；每格可用「|」列出同義寫法，第一個是顯示名稱。
SIGNS = {
    "zh-Hant": "牡羊座|白羊座 金牛座 雙子座 巨蟹座 獅子座 處女座 天秤座 天蠍座 射手座 摩羯座 水瓶座 雙魚座",
    "en": "Aries Taurus Gemini Cancer Leo Virgo Libra Scorpio Sagittarius Capricorn Aquarius Pisces",
    "ja": "牡羊座|おひつじ座 牡牛座|おうし座 双子座|ふたご座 蟹座|かに座 獅子座|しし座 乙女座|おとめ座 "
          "天秤座|てんびん座 蠍座|さそり座 射手座|いて座 山羊座|やぎ座 水瓶座|みずがめ座 魚座|うお座",
    "ko": "양자리 황소자리 쌍둥이자리 게자리 사자자리 처녀자리 천칭자리 전갈자리 사수자리|궁수자리 염소자리 물병자리 물고기자리",
    "es": "Aries Tauro Géminis Cáncer Leo Virgo Libra Escorpio Sagitario Capricornio Acuario Piscis",
    "th": "ราศีเมษ ราศีพฤษภ ราศีเมถุน ราศีกรกฎ ราศีสิงห์ ราศีกันย์ ราศีตุลย์|ราศีตุล ราศีพิจิก ราศีธนู ราศีมังกร ราศีกุมภ์ ราศีมีน",
}
PLANETS = {  # 上升、月亮、金星、水星、火星、木星、土星
    "zh-Hant": "上升 月亮 金星 水星 火星 木星 土星",
    "en": "Rising|Ascendant Moon Venus Mercury Mars Jupiter Saturn",
    "ja": "アセンダント|上昇 月 金星 水星 火星 木星 土星",
    "ko": "상승 달 금성 수성 화성 목성 토성",
    "es": "Ascendente Luna Venus Mercurio Marte Júpiter Saturno",
    "th": "ลัคนา ราศีจันทร์|ดวงจันทร์ ดาวศุกร์ ดาวพุธ ดาวอังคาร ดาวพฤหัสบดี|ดาวพฤหัส ดาวเสาร์",
}
MAJORS = {
    "zh-Hant": "愚者 魔術師 女祭司 皇后 皇帝 教皇 戀人 戰車 力量 隱者 命運之輪 正義 吊人 死神 節制 惡魔 高塔 星星 月亮 太陽 審判 世界",
    "en": "Fool Magician High_Priestess Empress Emperor Hierophant Lovers Chariot Strength Hermit Wheel_of_Fortune "
          "Justice Hanged_Man Death Temperance Devil Tower Star Moon Sun Judgement|Judgment World",
    "ja": "愚者 魔術師 女教皇|女祭司 女帝 皇帝 教皇|法王 恋人 戦車 力 隠者 運命の輪 正義 吊るされた男|吊人 死神 節制 悪魔 塔 星 月 太陽 審判 世界",
    "ko": "바보|광대 마법사 여사제 여황제 황제 교황 연인 전차 힘 은둔자 운명의_수레바퀴 정의 매달린_사람|행맨 죽음 절제 악마 탑|타워 별 달 태양 심판 세계",
    "es": "El_Loco|Loco El_Mago|Mago La_Sacerdotisa|Sacerdotisa|La_Suma_Sacerdotisa La_Emperatriz|Emperatriz El_Emperador|Emperador "
          "El_Hierofante|Hierofante|El_Papa|El_Sumo_Sacerdote Los_Enamorados|Enamorados|Los_Amantes El_Carro|Carro La_Fuerza|Fuerza "
          "El_Ermitaño|Ermitaño La_Rueda_de_la_Fortuna|Rueda_de_la_Fortuna La_Justicia|Justicia El_Colgado|Colgado La_Muerte|Muerte "
          "La_Templanza|Templanza El_Diablo|Diablo La_Torre|Torre La_Estrella|Estrella La_Luna|Luna El_Sol|Sol El_Juicio|Juicio El_Mundo|Mundo",
    # 泰國讀者直接用英文牌名搜尋。
    "th": "The_Fool|Fool The_Magician|Magician The_High_Priestess|High_Priestess The_Empress|Empress The_Emperor|Emperor "
          "The_Hierophant|Hierophant The_Lovers|Lovers The_Chariot|Chariot Strength The_Hermit|Hermit Wheel_of_Fortune Justice "
          "The_Hanged_Man|Hanged_Man Death Temperance The_Devil|Devil The_Tower|Tower The_Star|Star The_Moon|Moon The_Sun|Sun "
          "Judgement|Judgment The_World|World",
}
SUITS = ("wands", "cups", "swords", "pentacles")
SUIT_NAMES = {
    "zh-Hant": "權杖 聖杯 寶劍 錢幣",
    "en": "Wands Cups Swords Pentacles",
    "ja": "ワンド カップス|カップ|聖杯 ソード|スウォード|剣 ペンタクルス|ペンタクル|金貨",
    "ko": "완드|완즈|지팡이 컵|성배 소드|검 펜타클|동전",
    "es": "Bastos Copas Espadas Oros|Pentáculos",
    "th": "Wands Cups Swords Pentacles",
}
RANKS = {  # 一到十、侍者、騎士、皇后、國王
    "zh-Hant": "一 二 三 四 五 六 七 八 九 十 侍者 騎士 皇后 國王",
    "en": "Ace Two Three Four Five Six Seven Eight Nine Ten Page Knight Queen King",
    "ja": "エース|1 2 3 4 5 6 7 8 9 10 ペイジ|小姓|従者 ナイト|騎士 クイーン|クィーン|女王|王妃 キング|国王|王",
    "ko": "에이스|1 2 3 4 5 6 7 8 9 10 시종|페이지 기사|나이트 여왕|퀸 왕|킹",
    "es": "As Dos Tres Cuatro Cinco Seis Siete Ocho Nueve Diez Sota|Paje Caballero Reina Rey",
    "th": "Ace Two Three Four Five Six Seven Eight Nine Ten Page Knight Queen King",
}
STARS = {
    "zh-Hant": "紫微 天機 太陽 武曲 天同 廉貞 天府 太陰 貪狼 巨門 天相 天梁 七殺 破軍",
    "en": "Zi_?wei Tian_?ji Sun|Tai_?yang Wu_?qu Tian_?tong|Harmony Lian_?zhen Tian_?fu Tai_?yin Tan_?lang Ju_?men Tian_?xiang Tian_?liang Qi_?sha Po_?jun",
    "ja": "紫微 天機 太陽 武曲 天同 廉貞 天府 太陰 貪狼 巨門 天相 天梁 七殺 破軍",
    "ko": "자미 천기 태양 무곡 천동 염정 천부 태음 탐랑 거문 천상 천량 칠살 파군",
    "es": "Zi_?[Ww]ei Tian_?[Jj]i Tai_?[Yy]ang Wu_?[Qq]u Tian_?[Tt]ong Lian_?[Zz]hen Tian_?[Ff]u Tai_?[Yy]in Tan_?[Ll]ang Ju_?[Mm]en Tian_?[Xx]iang Tian_?[Ll]iang Qi_?[Ss]ha Po_?[Jj]un",
    "th": "Zi_?[Ww]ei Tian_?[Jj]i Tai_?[Yy]ang Wu_?[Qq]u Tian_?[Tt]ong Lian_?[Zz]hen Tian_?[Ff]u Tai_?[Yy]in Tan_?[Ll]ang Ju_?[Mm]en Tian_?[Xx]iang Tian_?[Ll]iang Qi_?[Ss]ha Po_?[Jj]un",
}
# 介紹文章的標題寫法：「X 是什麼」一類。符合的文章自動成為 X 的入口，不登記編號。
DEFINITION = {
    "zh-Hant": (r"^(?P<term>[^？?，,：:。]{2,14}?) ?(?:是什麼|意思|代表什麼|怎麼看)(?=[？?：:]|$)",),
    "en": (r"^What (?:Is|Are|Does) (?:[Tt]he |[Aa]n? )?(?P<term>[^?:]{2,40}?)(?: Mean| Represent)?\?",
           r"^(?:Understanding )?(?:The )?(?P<term>[^?:]{2,40}?) (?:Tarot (?:Card )?|Card )?Meanings?:",
           r"^How to Read (?:[Tt]he |[Aa]n? )?(?P<term>[^?:]{2,40}?)[?:]"),
    "ja": (r"^(?P<term>[^？?、｜：:]{1,20}?)(?:の意味|の基本)?とは", r"^(?P<term>[^？?、｜：:]{1,20}?)の(?:意味|読み方)(?=[：:｜]|$)"),
    "ko": (r"^(?P<term>[^?:,]{1,20}?)(?:의)? (?:의미|해석)(?:란)?(?=[?:]|$)", r"^(?P<term>[^?:,]{1,20}?)(?:을|를) 읽는 법",
           r"^(?P<term>[^?:,]{1,20}?)(?:이란|란|은|는) (?:무엇|어떤)", r"^(?P<term>[^?:,]{1,20}?)(?:이란|란)\?"),
    "es": (r"^¿Qué (?:es|son|significan?) (?:(?:el|la|los|las|un|una) )?(?P<term>[^?:]{2,40}?)(?: en el tarot)?\?",
           r"^(?P<term>[^?¿:]{2,40}?) en el tarot(?=:)", r"^(?:La p|P)ersonalidad (?P<term>[A-Z-]{4,7})(?=[:,?]|$)"),
    "th": (r"^ความหมายไพ่ ?(?P<term>[A-Za-z ]{2,30}?)(?=[:?]| [^A-Za-z]|$)",
           r"^(?P<term>[^?:]{2,30}?) ?(?:คืออะไร|คือคน|คือ|หมายถึงอะไร|ความหมาย)",),
}
# 帶有情境或兩方比較的標題不是名詞介紹。
NOT_A_TERM = {
    "zh-Hant": r"[在和與跟的中]|現在|什麼|怎麼|為什麼", "en": r"\b(?:in|for|and|with|at|during|your|on)\b|\bof (?!Fortune)",
    "ja": r"[がはをでと]|における|の(?!輪)", "ko": r"(?:에서|가|이|와|과|의|를|을) ",
    "es": r"\b(?:en|para|por|y|e|con|sin|tu|sobre|entre)\b", "th": r"ใน|กับ|และ|ของ|เมื่อ|ความรัก|การงาน",
}
# 名詞前後的類別字，去掉後才是名詞本身；例如「八字日主」的「日主」、「太陽牌」的「太陽」。
AFFIX = {
    "zh-Hant": (r"^(?:塔羅|八字|紫微斗數|星盤)(?=..)", r"(?:牌|星座|星)$"),
    "en": (r"^(?:Tarot |Bazi |BaZi )", r" (?:Tarot Card|Tarot|Card|Star|Sign)$"),
    "ja": (r"^(?:タロットカード|タロット|四柱推命の|紫微斗数の)(?=.)", r"(?:のカード|カード|星座|星)$"),
    "ko": (r"^(?:타로카드 |타로 |사주 |자미두수 )", r"(?: 타로 카드| 카드| 타로|성| 별자리)$"),
    "es": (r"^(?:[Cc]arta (?:de |del )?|[Ss]igno )", r" (?:en el tarot|del tarot)$"),
    "th": (r"^(?:ไพ่(?:ยิปซี|ทาโรต์)? ?)?", r" ?(?:ในไพ่ยิปซี)$"),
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
    "es": {
        "mbti": r"\bMBTI\b|\b16 personalidades\b", "tarot": r"\b[Tt]arot\b", "ziwei": r"\bZi ?[Ww]ei [Dd]ou ?[Ss]hu\b", "bazi": r"\bBa ?[Zz]i\b",
        "astrology": r"\b(?:[Aa]strología|[Zz]odiaco|[Zz]odíaco|[Cc]arta astral|[Cc]arta natal)\b", "fortune": r"\b[Aa]strología china\b",
        "love": r"\b(?:[Aa]mor|[Rr]elación de pareja)\b", "career": r"\b(?:[Tt]rabajo|carrera profesional)\b", "interpersonal": r"\brelaciones personales\b",
        "wealth": r"\b(?:[Dd]inero|[Ff]inanzas)\b", "personality": r"\btipos? de personalidad\b", "reversed": r"\binvertidas?\b", "upright": r"\bal derecho\b"},
    "th": {
        "mbti": "MBTI|บุคลิกภาพ 16 แบบ", "tarot": "ไพ่ยิปซี|ไพ่ทาโรต์", "ziwei": "จื่อเวย", "bazi": "ปาจื้อ", "astrology": "โหราศาสตร์|ผังดวง",
        "fortune": "ดวงจีน", "love": "ความรัก", "career": "การงาน|ที่ทำงาน", "interpersonal": "ความสัมพันธ์กับผู้อื่น", "wealth": "การเงิน",
        "personality": "ประเภทบุคลิกภาพ", "reversed": "ไพ่กลับหัว|กลับหัว", "upright": "ไพ่หัวตั้ง|หัวตั้ง"},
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
    "es": {"count": "{n} artículos, agrupados por tema.", "n": "{n} artículos", "entity": "Más sobre {x}", "topics": "Ver todos los artículos por tema",
           "major": "Arcanos mayores", "stars": "Zi Wei Dou Shu", "bazi": "Bazi", "houses": "Carta y palacios", "other": "Otros artículos",
           "general": "Guías y conceptos básicos"},
    "th": {"count": "รวม {n} บทความ จัดกลุ่มตามหัวข้อ", "n": "{n} บทความ", "entity": "บทความเกี่ยวกับ {x}", "topics": "เลือกอ่านบทความทั้งหมดตามหัวข้อ",
           "major": "ไพ่ชุดใหญ่ (Major Arcana)", "stars": "จื่อเวย", "bazi": "ปาจื้อ", "houses": "ผังดวงและเรือนชะตา", "other": "บทความอื่น ๆ",
           "general": "พื้นฐานและภาพรวม"},
}
BAZI_HINT = {"zh-Hant": "八字|十神|日主|五行|大運|流年|天干|地支|月令|藏干|用神|喜忌|合沖|納音", "en": r"\bBa ?[Zz]i\b|Ten Gods",
             "ja": "四柱推命|八字|用神|納音", "ko": "사주|납음|용신", "es": r"\bBa ?[Zz]i\b", "th": "ปาจื้อ"}
STAR_HINT = {"zh-Hant": "紫微斗數|星代表什麼|星是什麼", "en": "[Zz]i ?[Ww]ei|Star", "ja": "紫微斗数|星とは", "ko": "자미두수|성은|성이란|성 의미",
             "es": "[Zz]i ?[Ww]ei|[Ee]strella", "th": "จื่อเวย"}
# 主題在內文裡的寫法與頁面上的稱呼；{x} 是該主題的同義寫法。
MAJOR_IN_TEXT = {
    "zh-Hant": "(?:{x})牌", "en": r"\b(?:The )?(?:{x})(?: [Tt]arot)? [Cc]ard\b|\bThe (?:{x})\b", "ja": "(?:{x})(?:の)?カード|「(?:{x})」",
    "ko": "(?:{x}) 카드", "es": r"\b(?:{named})\b", "th": r"ไพ่ ?(?:{x})(?![A-Za-z])|(?<![A-Za-z])(?:{named})(?![A-Za-z])",
}
MAJOR_LABEL = {"zh-Hant": "{x}牌", "en": "the {x} card", "ja": "「{x}」", "ko": "{x} 카드", "es": "{x}", "th": "ไพ่ {x}"}
MINOR_LABEL = {"zh-Hant": "{suit}{rank}", "en": "{rank} of {suit}", "ja": "{suit}の{rank}", "ko": "{suit} {rank}", "es": "{rank} de {suit}",
               "th": "ไพ่ {rank} of {suit}"}
STAR_IN_TEXT = {"zh-Hant": "(?:{x})星(?!斗)", "en": "(?:{x}) [Ss]tar", "ja": "(?:{x})星?(?!斗)", "ko": "(?:{x})성",
                "es": "[Ee]strella (?:{x})", "th": "ดาว ?(?:{x})"}
STAR_LABEL = {"zh-Hant": "{x}星", "en": "{x} Star", "ja": "{x}星", "ko": "{x}성", "es": "Estrella {x}", "th": "ดาว {x}"}


def major_in_text(forms: list[str], locale: str) -> str:
    """大牌名稱在內文的寫法；西文與泰文只認帶冠詞的牌名，避免把一般名詞當成牌。"""
    named = [form for form in forms if form.split(" ")[0] in ("El", "La", "Los", "The")] or [f"ไพ่ {form}" for form in forms]
    return MAJOR_IN_TEXT[locale].replace("{x}", "|".join(forms)).replace("{named}", "|".join(named))


def cells(table: dict[str, str], locale: str) -> list[list[str]]:
    """把一列詞表拆成逐格的同義寫法；底線代表空白。"""
    return [[form.replace("_", " ") for form in cell.split("|")] for cell in table[locale].split()]


def alternation(forms: list[str], locale: str) -> str:
    body = "|".join(sorted(forms, key=len, reverse=True))
    if locale in WORD_LOCALES:
        return rf"\b(?:{body})\b"
    return rf"(?<![A-Za-z])(?:{body})(?![A-Za-z])" if locale == "th" else f"(?:{body})"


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
            if locale in ("en", "th"):
                pattern = rf"(?<![A-Za-z])(?:{r}) of (?:{s})(?![A-Za-z])"
            elif locale == "es":
                pattern = rf"\b(?:{r}) de (?:{s})\b"
            elif locale == "zh-Hant":
                pattern = rf"(?:{s})(?:{r})"
            else:
                pattern = rf"(?:{s})(?:の|의 | )?(?:{r})(?!\d)" + (r"(?:번)?" if locale == "ko" else "")
                if locale == "ko":
                    pattern += rf"|(?:{r}) 오브 (?:{s})"
            terms[f"tarot:{suit}-{rank}"] = re.compile(pattern)
    return terms
