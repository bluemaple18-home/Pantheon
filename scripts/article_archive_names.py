"""塔羅與命格的在地名稱；同一個概念在各語系沿用同一個網址。"""
from functools import lru_cache
import re
import unicodedata

try:
    from scripts import article_link_terms as T
except ModuleNotFoundError:
    import article_link_terms as T

LANGS = ("zh-Hant", "en", "ja", "ko", "es", "th")
# 每格第一個名稱用於顯示，其餘為同一概念的別名。
PALACES = """
life;命宮;Life Palace|Destiny Palace;命宮;명궁;Palacio de la Vida;เรือนชะตา
siblings;兄弟宮;Siblings Palace|Palace of Siblings;兄弟宮;형제궁;Palacio de los Hermanos;เรือนพี่น้อง
spouse;夫妻宮;Spouse Palace|Marriage Palace|Palace of Marriage;夫妻宮|夫婦宮;부처궁|배우자궁;Palacio del Matrimonio;เรือนคู่ครอง
children;子女宮;Children Palace|Children's Palace|Palace of Children;子女宮;자녀궁;Palacio de los Hijos;เรือนบุตร
wealth;財帛宮;Wealth Palace|Palace of Wealth;財帛宮;재백궁;Palacio de la Riqueza;เรือนทรัพย์
health;疾厄宮;Health Palace|Palace of Illness|Illness Palace;疾厄宮;질액궁;Palacio de la Salud;เรือนสุขภาพ
travel;遷移宮;Travel Palace|Relocation Palace|Palace of Travel;遷移宮;천이궁;Palacio de los Viajes;เรือนเดินทาง
friends;交友宮|僕役宮|奴僕宮;Friends Palace|Interpersonal Palace|Social Palace|Palace of Friends;交友宮|奴僕宮|僕役宮;교우궁|노복궁;Palacio de las Amistades;เรือนมิตรสหาย
career;官祿宮|事業宮;Career Palace|Palace of Career;官禄宮|事業宮;관록궁|사업궁;Palacio de la Carrera;เรือนการงาน
property;田宅宮;Property Palace|Real Estate Palace;田宅宮;전택궁;Palacio de las Propiedades;เรือนอสังหาริมทรัพย์
wellbeing;福德宮;Wellbeing Palace|Well-being Palace|Palace of Virtue;福徳宮|福德宮;복덕궁;Palacio del Bienestar;เรือนวาสนา
parents;父母宮;Parents Palace|Parental Palace|Palace of Parents;父母宮;부모궁;Palacio de los Padres;เรือนบิดามารดา
"""
GODS = """
bijian;比肩;Bi Jian|Bijian|Friend Star;比肩;비견;Bi Jian|Bijian;ปีเกียน|Bi Jian
jiecai;劫財;Jie Cai|Jiecai|Rob Wealth;劫財;겁재;Jie Cai|Jiecai;เกียบไช้|Jie Cai
shishen;食神;Eating God|Shi Shen|Shishen;食神;식신;Dios de la Comida|Shi Shen;เจี๊ยะซิ้ง|Shi Shen
shangguan;傷官;Hurting Officer|Shang Guan|Shangguan;傷官;상관;Oficial Herido|Shang Guan;เซียงกัว|Shang Guan
piancai;偏財;Indirect Wealth|Pian Cai|Piancai;偏財;편재;Riqueza Indirecta|Pian Cai;เพียงไช้|Pian Cai
zhengcai;正財;Direct Wealth|Zheng Cai|Zhengcai;正財;정재;Riqueza Directa|Zheng Cai;เจี่ยไช้|Zheng Cai
qisha;七殺;Seven Killings|Seven Kills|Qi Sha|Qisha;七殺|偏官;칠살|편관;Siete Muertes|Qi Sha;ชิกสั่วะ|Qi Sha
zhengguan;正官;Direct Officer|Zheng Guan|Zhengguan;正官;정관;Oficial Directo|Zheng Guan;เจี่ยกัว|Zheng Guan
pianyin;偏印;Indirect Resource|Pian Yin|Pianyin;偏印;편인;Recurso Indirecto|Pian Yin;เพียงอิ่ง|Pian Yin
zhengyin;正印;Direct Resource|Zheng Yin|Zhengyin;正印|印綬;정인;Recurso Directo|Zheng Yin;เจี่ยอิ่ง|Zheng Yin
"""
PATTERNS = """
zifu-tonggong;紫府同宮;Zi Fu Tong Gong;紫府同宮;자부동궁;Zi Fu Tong Gong;Zi Fu Tong Gong
jiyue-tongliang;機月同梁;Ji Yue Tong Liang;機月同梁;기월동량;Ji Yue Tong Liang;Ji Yue Tong Liang
shapolang;殺破狼;Sha Po Lang|Shapolang;殺破狼;살파랑;Sha Po Lang;Sha Po Lang
sanqi-jiahui;三奇嘉會;San Qi Jia Hui;三奇嘉会;삼기가회;San Qi Jia Hui;San Qi Jia Hui
huotan;火貪格;Huo Tan;火貪格;화탐격;Huo Tan;Huo Tan
lingtan;鈴貪格;Ling Tan;鈴貪格;영탐격;Ling Tan;Ling Tan
"""

def normal(text):
    return unicodedata.normalize("NFKC", text).replace("’", "'").strip()


@lru_cache(maxsize=None)
def fortune_names(locale):
    entries = {}
    for prefix, rows in (("ziwei-palace-", PALACES), ("bazi-", GODS), ("ziwei-pattern-", PATTERNS)):
        for row in rows.strip().splitlines():
            slug, *columns = row.split(";")
            forms = columns[LANGS.index(locale)].split("|")
            entries[prefix + slug] = forms
            if prefix == "bazi-":
                pattern = dict(zip(LANGS, ("{}格", "{} Pattern", "{}格", "{}격", "Patrón {}", "โครงสร้าง {}")))[locale]
                entries[prefix + slug + "-ge"] = [pattern.format(form) for form in forms]
    return entries


@lru_cache(maxsize=None)
def fortune_patterns(locale):
    return {key: re.compile(T.alternation([re.escape(form) for form in forms], locale), re.I)
            for key, forms in fortune_names(locale).items()}


def fortune_entities(locale, title, tags, section=""):
    title = normal(title)
    fields = [title, *(normal(t) for t in tags)]
    bazi = section == "bazi" or any(re.search(T.BAZI_HINT[locale], s, re.I) for s in fields)
    entries = {}
    for slug, pattern in fortune_patterns(locale).items():
        if not any(pattern.search(s) for s in fields):
            continue
        if slug == "bazi-qisha" and (section == "ziwei" or re.search(r"七殺星|칠살성|qi ?sha star", title, re.I)):
            continue
        if slug.startswith("bazi-") and not (bazi or slug.endswith("-ge")):
            continue
        entries[slug] = ("bazi" if slug.startswith("bazi-") else "ziwei", fortune_names(locale)[slug][0])
    for slug in tuple(entries):
        if slug.endswith("-ge"):
            entries.pop(slug[:-3], None)
    return entries


@lru_cache(maxsize=None)
def card_patterns(locale):
    result = {}
    for key, rx in T.compile_terms(locale).items():
        if key.startswith("tarot:"):
            result[key] = re.compile(rx.pattern, re.I)
    return result


def cards_in(text, locale):
    text = normal(text)
    if locale == "ja":
        text = re.sub(r"スペード(?=の?[1-9])", "ソード", text)
        ranks = "エース ツー スリー フォー ファイブ シックス セブン エイト ナイン テン ペイジ ナイト クイーン キング".split()
        for roman, rank in zip(ranks, T.cells(T.RANKS, "ja"), strict=True):
            text = re.sub(roman + r"[・ ]?オブ[・ ]?(ワンド|カップス?|ソード|ペンタクルス?)",
                          lambda m: m[1] + "の" + rank[0], text)
        text = re.sub(r"(?<=[ァ-ヶ])\([^)]+\)(?=の)", "", text)
    if locale == "ko":
        text = re.sub(r"소장\s*(?=\d+번)", "소드 ", text)
    minors = {key: list(rx.finditer(text)) for key, rx in card_patterns(locale).items()}
    found = [key for key, matches in minors.items() if matches]
    # 移除小牌全名，以免錢幣皇后同時被解讀成皇后大牌。
    for matches in minors.values():
        for m in matches:
            text = text[:m.start()] + " " * len(m[0]) + text[m.end():]
    majors = []
    for i, forms in enumerate(T.cells(T.MAJORS, locale)):
        if locale == "ko":
            if i == 3:
                forms = [*forms, "엠프레스", "여왕(?=\\s*카드)"]
            expr = r"(?<![가-힣])" + T.alternation(forms, locale) + r"(?=$|[^가-힣]|카드|[이가을를은는의](?:\s|$))"
        else:
            expr = T.alternation(forms, locale)
        for match in re.finditer(expr, text, re.I):
            majors.append((match.start(), -len(match[0]), i))
    end = -1
    for start, neglen, i in sorted(majors):
        if start >= end:
            found.append(f"tarot:major-{i}")
            end = start - neglen
    return list(dict.fromkeys(found))
