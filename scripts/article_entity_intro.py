"""將獨立標籤的意義寫進頁首與搜尋摘要。"""
import csv
from functools import lru_cache
from pathlib import Path

from scripts.article_archive_names import LANGS

# 各列依序使用繁中、英、日、韓、西、泰語。
FRAMES = {
    "tarot": ("在塔羅解讀中，{label}的主題是{idea}。", "In tarot readings, {label} represents {idea}.",
              "タロットで{label}が象徴するのは、{idea}です。", "타로에서 {label}의 주제는 {idea}입니다.",
              "En el tarot, la carta {label} representa {idea}.", "ในการอ่านไพ่ {label} สื่อถึง{idea}"),
    "star": ("{label}是紫微斗數的主星，解讀時常用來觀察{idea}。", "In Zi Wei Dou Shu, {label} is a principal star associated with {idea}.",
             "{label}は紫微斗数の主星で、{idea}を象徴します。", "{label}은 자미두수에서 {idea}와 관련해 살펴보는 주성입니다.",
             "En Zi Wei Dou Shu, {label} es un astro principal asociado con {idea}.", "ในโหราศาสตร์จื่อเวย {label} เป็นดาวหลักที่สื่อถึง{idea}"),
    "palace": ("{label}是紫微斗數十二宮之一，著眼於{idea}。", "In Zi Wei Dou Shu, the {label} is one of twelve chart sectors. Its focus is {idea}.",
               "{label}は紫微斗数の十二宮の一つで、{idea}を読み解く領域です。", "{label}은 자미두수의 열두 궁 중 하나로, {idea}에 초점을 둡니다.",
               "En Zi Wei Dou Shu, {label} es uno de los doce sectores de la carta. Su tema es {idea}.", "{label} เป็นหนึ่งในสิบสองเรือนของจื่อเวย ใช้พิจารณา{idea}"),
    "pattern": ("{label}是紫微斗數的一種星曜組合，描述{idea}。", "In Zi Wei Dou Shu, {label} is a configuration describing {idea}.",
                "{label}は紫微斗数の星の組み合わせで、{idea}を表します。", "자미두수에서 {label}은 {idea}에 관한 별의 배치입니다.",
                "En Zi Wei Dou Shu, {label} es una configuración que describe {idea}.", "ในจื่อเวย {label} คือรูปแบบการเรียงดาวที่อธิบาย{idea}"),
    "god": ("{label}是八字十神之一，從日主與其他干支的關係觀察{idea}。", "In BaZi, {label} is one of the Ten Gods. Its relation to the Day Master is read in terms of {idea}.",
            "{label}は四柱推命の通変星の一つで、日主との関係から{idea}を読みます。", "{label}은 사주의 십신 중 하나로 일간과의 관계에서 {idea}를 살펴봅니다.",
            "En BaZi, {label} es uno de los Diez Dioses y se asocia con {idea} en relación con el Maestro del Día.", "ในปาจื้อ {label} เป็นหนึ่งในสิบเทพที่ใช้อ่าน{idea}จากความสัมพันธ์กับดิถี"),
    "structure": ("{label}是八字格局名稱。判讀時會看{idea}如何在整體命局中發揮作用。", "In BaZi, {label} names a chart pattern in which {idea} takes a central role.",
                  "{label}は四柱推命の格局で、{idea}が命式全体で果たす役割を見ます。", "{label}은 사주 격국으로, 명식 전체에서 {idea}의 역할을 봅니다.",
                  "En BaZi, {label} designa una configuración en la que cobra importancia {idea}.", "ในปาจื้อ {label} คือรูปแบบดวงที่พิจารณาบทบาทของ{idea}ในภาพรวม"),
    "type": ("在 MBTI 人格類型中，{label}常被用來描述這種偏好：{idea}。", "In MBTI, {label} describes a preference for {idea}.",
             "MBTIの{label}は、{idea}を好む傾向として説明されます。", "MBTI에서 {label}의 선호 경향은 {idea}로 설명됩니다.",
             "En el MBTI, {label} describe una preferencia por {idea}.", "ในกรอบ MBTI แนวโน้มของ {label} เกี่ยวข้องกับ{idea}"),
    "sign": ("在占星的象徵語言裡，{label}常用來描述{idea}。", "In astrological symbolism, {label} is associated with {idea}.",
             "占星術で{label}は、{idea}を象徴します。", "점성술에서 {label}은 {idea}와 연결되는 상징입니다.",
             "En la tradición astrológica, {label} se asocia con {idea}.", "ในทางโหราศาสตร์ {label} เป็นสัญลักษณ์ของ{idea}"),
}


@lru_cache(maxsize=1)
def meanings():
    path = Path(__file__).resolve().parents[1] / "config/article_entity_meanings.tsv"
    with path.open(encoding="utf-8") as file:
        return {row["slug"]: row for row in csv.DictReader(file, delimiter="\t")}


def introduction(slug, label, locale):
    if slug == "ziwei-qisha" and locale == "zh-Hant":
        return "七殺星是紫微斗數的十四主星之一，象徵在壓力下做決定、打破僵局的行動力。看它落在哪個宮位、與哪些星同宮，可以進一步理解這份果斷會用在工作、關係，還是其他生活情境。"
    if slug == "ziwei-palace-career" and locale == "zh-Hant":
        return "官祿宮又稱事業宮，是紫微斗數觀察工作角色與職責的宮位。除了職業選擇，也可以從這裡看一個人習慣怎麼做事、在什麼場合容易發揮專長。"
    if slug == "bazi-qisha" and locale == "zh-Hant":
        return "七殺又稱偏官，是八字十神之一，指與日主同陰陽、五行上剋制日主的關係。它常被用來討論外在壓力、約束，以及人在壓力下採取行動的方式。"
    if slug.startswith("ziwei-"):
        kind = "palace" if slug.startswith("ziwei-palace-") else "pattern" if slug.startswith("ziwei-pattern-") else "star"
    elif slug.startswith("bazi-"):
        kind = "structure" if slug.endswith("-ge") else "god"
    elif slug.startswith("tarot-"):
        kind = "tarot"
    else:
        kind = "type" if len(slug) == 4 and slug.isalpha() and slug.upper() == label else "sign"
    idea = meanings()[slug.removesuffix("-ge")][locale]
    if locale == "zh-Hant" and kind in {"type", "sign"}:
        return idea
    return FRAMES[kind][LANGS.index(locale)].format(label=label, idea=idea)
