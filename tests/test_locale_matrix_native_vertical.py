from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from scripts import agy_multilingual_pipeline as multilingual
from scripts.pantheon_locales import NATIVE_LOCALES, TRANSLATION_LOCALES


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROW_ID = "V2-ZODIAC-ARIES-WORK"
MATRIX_ROOT = Path("artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en")
ORIGIN = "https://native-vertical.example.invalid"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.name=LM05 Fixture", "-c", "user.email=lm05@example.invalid", *args],
        cwd=root, check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


def _event(name: str, **facts) -> None:
    print(json.dumps({"boundary": name, **facts}, ensure_ascii=False), flush=True)


def _english_payload() -> dict:
    """測試自有英文產物；沒有中文source或翻譯請求。"""
    scenarios = [
        ("Pause before accepting the urgent task", "When a teammate posts an urgent request during a planning meeting, ask which deadline would move if you accepted it. Write the answer beside your current commitments before offering help. A quick response is useful only when the scope and ownership are clear."),
        ("Make the handoff visible", "Before sending work to a colleague in another time zone, list the unfinished questions and name the next person responsible for each answer. Share the link in the agreed channel, then check that the recipient can open it. Speed without a usable handoff simply moves the delay."),
        ("Ask for examples in a feedback conversation", "If a manager says your updates feel rushed, ask for one recent example and repeat the concern in your own words. Compare that example with the message you sent. Choose one change to try in the next weekly update rather than defending every earlier decision."),
        ("Leave room for quieter teammates", "During a design discussion, put your first proposal in writing and invite each colleague to add a concern before deciding. Wait for the agreed review window to close. An immediate answer from one confident speaker does not show that everyone supports the plan."),
        ("Check a career story against real evidence", "After a difficult week, review your notes from two different projects before calling yourself bad at teamwork. Identify what you did, what others could observe, and what changed afterward. Ask a trusted colleague whether your summary misses a practical constraint."),
        ("Use astrology as a reflection prompt", "Aries career descriptions are cultural prompts, not a test of ability or a prediction of promotion. Someone who identifies with a different sign may face exactly the same meeting problem. Judge the usefulness of a suggestion by its effect on communication, not by whether it confirms a zodiac label."),
    ]
    return {"articles": [{
        "slot": "article-01", "primaryKeyword": "Aries career",
        "secondaryKeywords": ["Aries teamwork", "career reflection"],
        "title": "Aries career at work: communication, teamwork, and feedback",
        "description": "Explore Aries career themes as reflection prompts, with practical ways to handle urgent requests, share work, and hear feedback; not a prediction of career outcomes.",
        "answer": "Aries career themes can prompt reflection on initiative and direct communication. Compare them with specific workplace examples, ask for feedback, and test one small change; a zodiac sign cannot diagnose ability or predict a career outcome.",
        "tags": ["Pantheon", "Aries", "Career", "Teamwork", "Astrology", "Communication", "Workplace", "Feedback", "Reflection"],
        "faq": [{"question": "Can an Aries career profile tell me which job to choose?", "answer": "No. Compare the demands of a role with your experience, interests, and constraints. Use a zodiac description only as a prompt for questions you can check."},
                {"question": "What can I try after receiving critical feedback?", "answer": "Ask for one concrete example, repeat what you heard, and agree on one observable change. Review the result together after a suitable interval."},
                {"question": "Does a zodiac label explain every disagreement?", "answer": "No. Workload, role expectations, and missing information can explain a disagreement without reference to astrology. Check those practical explanations first."}],
        "bodySections": [{"heading": heading, "paragraphs": [("Aries career themes can prompt a question about workplace communication. " if index == 0 and number == 0 else "") + sentence for number, sentence in enumerate(re.split(r"(?<=[.!?])\s+", paragraph))]} for index, (heading, paragraph) in enumerate(scenarios)],
    }]}


def _fixture_payload(locale: str) -> dict:
    """同一路徑的母語測試資料，不代表任何正式SEO批准。"""
    if locale == "en":
        return _english_payload()
    profiles = {
        "ja": {
            "primaryKeyword": "牡羊座の仕事", "title": "牡羊座の仕事を振り返る：伝え方とチームワークの工夫",
            "description": "牡羊座の仕事という見方をきっかけに、急な依頼、引き継ぎ、フィードバックへの対応を具体的に振り返ります。占星術は能力の診断や昇進の予測ではありません。",
            "answer": "牡羊座の仕事という見方は、行動の早さや率直な伝え方を振り返るきっかけになります。実際の会議や引き継ぎの例を確認し、周囲の意見も聞きながら小さな改善を試しましょう。星座だけで適職や将来の結果を決めることはできません。",
            "secondaryKeywords": ["牡羊座のチームワーク", "仕事の振り返り"],
            "tags": ["Pantheon", "牡羊座", "仕事", "チームワーク", "占星術", "伝え方", "振り返り", "引き継ぎ", "フィードバック"],
            "faq": [("星座で向いている仕事が決まりますか？", "決まりません。経験、興味、生活上の条件と仕事の内容を比べることが先です。星座の説明は、確かめられる質問を考えるための材料として使います。"), ("厳しい指摘を受けたらどうすればよいですか？", "最近の具体例を一つ聞き、理解した内容を自分の言葉で確かめます。次の仕事で試す行動を一つ決め、その結果を相手と振り返ります。"), ("意見の違いは星座のせいですか？", "作業量、役割の認識、情報不足など、ほかの理由も考えられます。占星術の説明に当てはめる前に、実際の状況を確認してください。")],
            "sections": [
                ("急な依頼を受ける前に確認する", ["牡羊座の仕事という見方は、急ぎの依頼への対応を振り返るきっかけになります。", "会議中に追加作業を頼まれたら、今の仕事のどれを後ろに回すのかを上司と確認します。", "内容と期限を書き残し、その場の勢いだけで返事をしないようにします。"]),
                ("引き継ぎの情報を見える形にする", ["別の時間帯で働く同僚に作業を渡すときは、未解決の質問を一覧にします。", "それぞれの質問を誰が確認するのかを記し、合意した連絡先に共有します。", "相手が資料を開けるかも確かめると、速さだけを優先した行き違いを減らせます。"]),
                ("フィードバックを具体例で聞く", ["報告が急ぎすぎていると言われたら、最近の例を一つ挙げてもらいます。", "送った文章と相手の受け取り方を比べ、理解した内容を自分の言葉で確認します。", "過去の判断をすべて説明するより、次の週報で変える点を一つ決めます。"]),
                ("静かな同僚にも考える時間を残す", ["打ち合わせでは、最初の案を書いてから気になる点を一人ずつ聞きます。", "その場で答えを求めず、確認の期限を決めて返事を待つ方法もあります。", "声の大きい一人がすぐ賛成しても、全員が納得しているとは限りません。"]),
                ("実際の仕事の記録と比べる", ["うまくいかなかった週は、別々の二つの仕事について残した記録を読みます。", "自分がしたこと、周囲から見えたこと、その後変わったことを分けて書きます。", "信頼できる同僚にも見てもらい、条件の違いを見落としていないか確かめます。"]),
                ("占星術を振り返りの問いにとどめる", ["星座の説明は文化的な見方であり、能力を測る検査や昇進の予測ではありません。", "別の星座に親しむ人も、同じ会議の行き違いに直面することがあります。", "提案が役立つかは、星座の説明に合うかではなく、実際の伝わり方で判断します。"]),
            ],
        },
        "ko": {
            "primaryKeyword": "양자리 직장 생활", "title": "양자리 직장 생활 돌아보기: 소통과 협업을 조정하는 방법",
            "description": "양자리 직장 생활이라는 관점으로 급한 요청, 인수인계, 피드백 상황을 구체적으로 살펴봅니다. 별자리 해석은 능력 진단이나 승진 예측이 아니며 실제 업무 조건을 대신하지 않습니다.",
            "answer": "양자리 직장 생활이라는 관점은 빠른 실행과 솔직한 표현을 돌아보는 질문이 될 수 있습니다. 실제 회의와 인수인계 사례를 확인하고 동료의 의견을 들으며 작은 변화를 시험해 보세요. 별자리만으로 적성이나 경력의 결과를 결정할 수는 없습니다.",
            "secondaryKeywords": ["양자리 협업", "직장 소통 돌아보기"],
            "tags": ["Pantheon", "양자리", "직장", "협업", "점성술", "소통", "피드백", "인수인계", "자기성찰"],
            "faq": [("별자리로 적합한 직업을 정할 수 있나요?", "그럴 수 없습니다. 경험과 관심사, 생활 조건을 직무의 실제 요구와 비교하는 일이 먼저입니다. 별자리 설명은 확인할 수 있는 질문을 만드는 참고 자료로만 활용하세요."), ("비판적인 피드백을 받으면 어떻게 하나요?", "최근의 구체적인 사례를 하나 요청하고 이해한 내용을 자신의 말로 확인합니다. 다음 업무에서 바꿀 행동을 하나 정한 뒤 적절한 시점에 결과를 함께 살펴보세요."), ("의견 충돌을 별자리로 설명해도 되나요?", "업무량이나 역할에 대한 이해, 정보 부족 같은 다른 이유도 있습니다. 별자리 설명에 맞추기 전에 실제 상황과 서로의 기대를 먼저 확인하는 편이 좋습니다.")],
            "sections": [
                ("급한 요청에 답하기 전에 확인하기", ["양자리 직장 생활이라는 관점은 급한 요청에 어떻게 반응했는지 돌아보는 계기가 됩니다.", "회의 중 추가 업무를 부탁받으면 기존 일정 중 무엇을 미뤄야 하는지 담당자와 확인합니다.", "요청 내용과 마감일을 기록한 다음 즉시 답해야 한다는 압박에서 잠시 거리를 두세요."]),
                ("인수인계 정보를 보이게 정리하기", ["다른 시간대에서 일하는 동료에게 업무를 넘길 때는 아직 풀리지 않은 질문을 목록으로 만듭니다.", "각 질문을 누가 확인할지 적고 합의한 연락 채널에 자료를 공유합니다.", "상대가 자료를 열 수 있는지도 확인하면 빠르게 넘기기만 해서 생기는 지연을 줄일 수 있습니다."]),
                ("피드백을 구체적인 사례로 듣기", ["업무 보고가 성급하다는 말을 들으면 최근의 사례를 하나 요청합니다.", "자신이 보낸 문장과 상대가 이해한 내용을 비교하고 핵심을 자신의 말로 다시 확인합니다.", "이전 판단을 모두 방어하기보다 다음 주간 보고에서 바꿀 점을 하나 선택해 보세요."]),
                ("조용한 동료에게도 생각할 시간 주기", ["회의에서는 첫 제안을 글로 정리한 뒤 각 동료에게 우려하는 점을 물어봅니다.", "그 자리에서 답을 요구하지 않고 검토할 시간을 정해 의견을 기다릴 수도 있습니다.", "한 사람이 바로 찬성했다고 해서 모두가 동의한 것은 아니라는 점을 기억하세요."]),
                ("실제 업무 기록과 비교하기", ["어려운 한 주를 보냈다면 서로 다른 두 업무의 기록을 읽으며 상황을 돌아봅니다.", "자신이 한 행동과 다른 사람이 관찰한 점, 그 뒤 달라진 결과를 나누어 적어 보세요.", "신뢰하는 동료에게도 내용을 보여 주고 실제 조건을 빠뜨리지 않았는지 확인합니다."]),
                ("별자리 해석을 성찰의 질문으로 쓰기", ["별자리 설명은 문화적 관점이며 능력 검사나 승진에 대한 예측이 아닙니다.", "다른 별자리에 공감하는 사람도 같은 회의 문제나 소통의 어려움을 겪을 수 있습니다.", "제안의 가치는 별자리 설명을 확인해 주는지보다 실제 대화에 도움이 되는지로 판단하세요."]),
            ],
        },
        "es": {
            "primaryKeyword": "Aries en el trabajo", "title": "Aries en el trabajo: cómo mejorar la comunicación y el equipo",
            "description": "Aries en el trabajo como punto de partida para revisar encargos urgentes, traspasos y comentarios de otras personas; no predice ascensos ni sustituye una valoración profesional.",
            "answer": "Hablar de Aries en el trabajo sirve para pensar en la iniciativa y en la forma directa de comunicar. Compara la idea con reuniones y traspasos reales, pide opinión a tus compañeros y prueba un cambio pequeño; el signo no determina tu capacidad ni tu carrera.",
            "secondaryKeywords": ["Aries y el trabajo en equipo", "reflexión profesional"],
            "tags": ["Pantheon", "Aries", "Trabajo", "Equipo", "Astrología", "Comunicación", "Reuniones", "Comentarios", "Reflexión"],
            "faq": [("¿El signo Aries indica qué trabajo debo elegir?", "No. Compara las exigencias reales del puesto con tu experiencia, tus intereses y tus circunstancias. La descripción del signo solo ayuda a formular preguntas que después puedes comprobar."), ("¿Qué hago después de recibir una crítica dura?", "Pide un ejemplo reciente, repite con tus palabras lo que has entendido y acuerda un cambio observable. Más adelante, revisad juntos si ese cambio ha funcionado."), ("¿Se explican los desacuerdos por el signo?", "No siempre. La carga de trabajo, las expectativas sobre cada función o la falta de información también explican un desacuerdo. Revisa primero esos motivos prácticos.")],
            "sections": [
                ("Haz una pausa antes de aceptar lo urgente", ["Aries en el trabajo es una imagen útil para observar cómo respondes a un encargo urgente.", "Si te piden otra tarea en plena reunión, pregunta qué entrega se retrasaría si la aceptas.", "Anota el alcance y la fecha antes de contestar, aunque te apetezca decir que sí enseguida."]),
                ("Deja el traspaso a la vista de todos", ["Cuando pases una tarea a alguien de otro turno, escribe las preguntas que siguen abiertas.", "Indica quién resolverá cada una y comparte el documento en el canal acordado.", "Comprueba también que la otra persona puede abrirlo; la rapidez no sirve si nadie encuentra los datos."]),
                ("Pide ejemplos cuando recibas comentarios", ["Si te dicen que tus informes parecen apresurados, pide un caso concreto de las últimas semanas.", "Compara el mensaje que enviaste con lo que entendió la otra persona y resume la diferencia.", "Elige un solo cambio para el siguiente informe en lugar de defender todas tus decisiones."]),
                ("Da tiempo a quien habla menos", ["En una reunión, presenta tu propuesta por escrito y pregunta a cada persona qué le preocupa.", "No hace falta cerrar la decisión allí mismo; puedes fijar un plazo y esperar las respuestas.", "Que una voz segura apoye la idea no demuestra que todo el equipo esté de acuerdo."]),
                ("Contrasta la historia con tus notas", ["Después de una semana difícil, relee los apuntes de dos proyectos distintos antes de juzgarte.", "Separa lo que hiciste, lo que vieron los demás y lo que cambió después.", "Enseña el resumen a alguien de confianza para detectar condiciones que hayas pasado por alto."]),
                ("Usa la astrología como una pregunta", ["La descripción de un signo es una referencia cultural, no una prueba de capacidad ni un pronóstico de ascenso.", "Una persona de otro signo puede vivir exactamente el mismo malentendido en una reunión.", "Valora cada sugerencia por su efecto en la conversación, no por lo bien que encaje con el signo."]),
            ],
        },
        "th": {
            "primaryKeyword": "ราศีเมษกับการทำงาน", "title": "ราศีเมษกับการทำงาน: ทบทวนการสื่อสารและการทำงานเป็นทีม",
            "description": "ใช้มุมมองราศีเมษกับการทำงานเพื่อทบทวนงานด่วน การส่งต่องาน และการรับฟังความเห็น เนื้อหานี้ไม่ใช่การทำนายการเลื่อนตำแหน่งและไม่ใช่การวัดความสามารถ",
            "answer": "ราศีเมษกับการทำงานเป็นมุมมองที่ช่วยให้คุณทบทวนความกล้าเริ่มต้นและการพูดตรงไปตรงมา ลองเทียบกับการประชุมและการส่งต่องานจริง ถามความเห็นเพื่อนร่วมงาน แล้วปรับทีละเรื่อง ราศีไม่ได้กำหนดความสามารถหรืออนาคตของคุณ",
            "secondaryKeywords": ["ราศีเมษกับทีม", "ทบทวนการทำงาน"],
            "tags": ["Pantheon", "ราศีเมษ", "การทำงาน", "ทีมงาน", "โหราศาสตร์", "การสื่อสาร", "การประชุม", "ความเห็น", "ทบทวนตัวเอง"],
            "faq": [("ราศีเมษบอกได้ไหมว่าควรเลือกงานอะไร?", "บอกไม่ได้ ควรเทียบลักษณะงานจริงกับประสบการณ์ ความสนใจ และเงื่อนไขชีวิตของคุณก่อน คำอธิบายราศีใช้ได้เพียงเป็นคำถามตั้งต้นที่คุณนำไปตรวจสอบต่อ"), ("ถ้าถูกติแรง ๆ ควรทำอย่างไร?", "ขอตัวอย่างล่าสุดหนึ่งเรื่อง ทวนสิ่งที่เข้าใจด้วยคำของตัวเอง แล้วตกลงกันว่าจะปรับพฤติกรรมใดหนึ่งอย่าง จากนั้นค่อยกลับมาดูผลด้วยกันในเวลาที่เหมาะสม"), ("ความเห็นไม่ตรงกันเป็นเพราะราศีหรือเปล่า?", "ไม่จำเป็น ปริมาณงาน ความเข้าใจเรื่องหน้าที่ และข้อมูลที่ขาดหายก็เป็นสาเหตุได้ ลองตรวจเรื่องเหล่านี้ก่อนจะนำคำอธิบายราศีมาใช้")],
            "sections": [
                ("หยุดคิดก่อนรับงานด่วน", ["ราศีเมษกับการทำงานเป็นภาพที่ช่วยให้คุณสังเกตว่าตัวเองตอบรับงานด่วนอย่างไร", "ถ้ามีคนขอให้ทำงานเพิ่มกลางที่ประชุม ให้ถามว่างานชิ้นใดต้องเลื่อนออกไป", "จดขอบเขตและกำหนดส่งไว้ก่อนตอบ แม้ใจจะอยากรับปากทันทีก็ตาม"]),
                ("ทำให้การส่งต่องานมองเห็นได้", ["เมื่อส่งงานให้เพื่อนร่วมงานอีกกะ ให้เขียนคำถามที่ยังค้างอยู่เป็นรายการ", "ระบุว่าใครจะเป็นคนหาคำตอบแต่ละข้อ แล้วแชร์เอกสารในช่องทางที่ตกลงกันไว้", "ตรวจด้วยว่าอีกฝ่ายเปิดเอกสารได้ เพราะความเร็วไม่มีประโยชน์ถ้าหาข้อมูลไม่เจอ"]),
                ("ขอตัวอย่างเมื่อได้รับความเห็น", ["ถ้าหัวหน้าบอกว่ารายงานของคุณดูรีบ ให้ขอตัวอย่างจากช่วงไม่กี่สัปดาห์ที่ผ่านมา", "เทียบข้อความที่คุณส่งกับสิ่งที่อีกฝ่ายเข้าใจ แล้วสรุปความต่างด้วยคำของตัวเอง", "เลือกปรับเพียงเรื่องเดียวในรายงานครั้งหน้า แทนที่จะอธิบายการตัดสินใจเก่าทุกข้อ"]),
                ("ให้เวลากับคนที่พูดน้อย", ["ในที่ประชุม ลองเขียนข้อเสนอแรกออกมา แล้วถามทีละคนว่ากังวลเรื่องใด", "ไม่ต้องตัดสินใจตรงนั้นก็ได้ กำหนดวันตอบกลับแล้วรอความเห็นให้ครบ", "การที่คนเสียงดังหนึ่งคนเห็นด้วยไม่ได้แปลว่าทุกคนในทีมเห็นด้วย"]),
                ("เทียบเรื่องเล่ากับบันทึกจริง", ["หลังสัปดาห์ที่เหนื่อย ให้อ่านบันทึกของงานสองชิ้นที่ต่างกันก่อนตัดสินตัวเอง", "แยกให้ชัดว่าคุณทำอะไร คนอื่นเห็นอะไร และหลังจากนั้นมีอะไรเปลี่ยนไป", "ให้เพื่อนร่วมงานที่ไว้ใจช่วยอ่านสรุป เผื่อมีเงื่อนไขที่คุณมองข้าม"]),
                ("ใช้โหราศาสตร์เป็นคำถามชวนคิด", ["คำอธิบายราศีเป็นมุมมองทางวัฒนธรรม ไม่ใช่แบบทดสอบความสามารถหรือคำทำนายเรื่องตำแหน่ง", "คนราศีอื่นก็เจอความเข้าใจผิดแบบเดียวกันในที่ประชุมได้", "ประเมินคำแนะนำจากผลที่เกิดกับการพูดคุยจริง ไม่ใช่จากความตรงกับคำอธิบายราศี"]),
            ],
        },
    }
    profile = profiles[locale]
    article = {key: value for key, value in profile.items() if key not in {"sections", "faq"}}
    article.update(slot="article-01", faq=[{"question": question, "answer": answer} for question, answer in profile["faq"]],
                   bodySections=[{"heading": heading, "paragraphs": paragraphs} for heading, paragraphs in profile["sections"]])
    return {"articles": [article]}


def _remove_fixture_topic(actor: Path, locale: str) -> None:
    """私有fixture移除同題既有native及已對題舊翻譯；正式守衛完全保留。"""
    for contributor in (actor / "app/web/static").glob("article-locale-*.js"):
        text = contributor.read_text()
        match = re.fullmatch(r"(.*?export const [A-Z0-9_]+ = )(\[.*\]);\s*", text, re.S)
        if match is None:
            continue
        records = json.loads(match[2])
        remaining = [record for record in records if not (
            record.get("locale") == locale and (
                (record.get("origin") == "native" and record.get("articleId") == ROW_ID)
                or (record.get("topicRef") or {}).get("rowId") == ROW_ID
            )
        )]
        if len(remaining) != len(records):
            contributor.write_text(match[1] + json.dumps(remaining, ensure_ascii=False, indent=2) + ";\n")


@pytest.fixture
def native_vertical_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str) -> Path:
    """私有Git及本機bare origin；draft資料只在fixture成為approved path。"""
    monkeypatch.setenv("UV_NO_SYNC", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    _event("toolchain", uv_no_sync=os.environ["UV_NO_SYNC"], uv_offline=os.environ["UV_OFFLINE"])
    actor = tmp_path / "actor"
    # 含封面資產的隔離副本實測需 84 秒；準備預算不改變後續品質與交易檢查。
    started = time.monotonic()
    subprocess.run(["git", "clone", "--shared", "--no-hardlinks", "--quiet", str(PROJECT_ROOT), str(actor)],
                   check=True, capture_output=True, text=True, timeout=180,
                   env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"})
    _event("actor_clone", seconds=round(time.monotonic() - started, 3), timeout_seconds=180)
    _git(actor, "checkout", "-B", "main")
    for relative in {*publisher.TRANSACTION_RUNTIME_PATHS,
                     "scripts/agy_gemini_runner.py", "main.py", "tests/test_web.py", "tests/test_article_hub_load.py", "app/web/static/article-locales.js",
                     "app/web/static/article-meta.js", "app/web/static/article-registry.js"}:
        destination = actor / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative, destination)
    _remove_fixture_topic(actor, locale)
    draft = json.loads((PROJECT_ROOT / MATRIX_ROOT / "draft/content-matrix-v2.json").read_text())
    row = next(row for row in draft["rows"] if row["id"] == ROW_ID)
    assert row["primaryKeyword"] == "Aries career" and row["entity"] == "Aries"
    if locale != "en":
        article = _fixture_payload(locale)["articles"][0]
        row.update(primaryKeyword=article["primaryKeyword"], title=article["title"],
                   entity={"ja": "牡羊座", "ko": "양자리", "es": "Aries", "th": "ราศีเมษ"}[locale],
                   intent=article["description"])
    row.pop("legacyArticleIds", None)
    row.pop("legacyHoldArticleIds", None)
    directory = actor / MATRIX_ROOT.with_name(locale)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cluster_plan.md").write_text(
        f'| P1 | {ROW_ID} | {row["primaryKeyword"]} | {row["title"]} | informational |\n', encoding="utf-8")
    (directory / "content-matrix-v2.json").write_text(
        json.dumps({"schemaVersion": "content-matrix-v2.0", "total": 1, "rows": [row]}), encoding="utf-8")
    _git(actor, "add", ".")
    _git(actor, "commit", "--allow-empty", "-qm", "LM05 private fixture, not formal SEO approval")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "--bare", "--shared", "--quiet", str(actor), str(origin)],
                   check=True, capture_output=True, text=True, timeout=30)
    _git(actor, "remote", "set-url", "origin", str(origin))
    _git(actor, "fetch", "origin", "main")
    (actor / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    return actor


@pytest.mark.parametrize("locale", NATIVE_LOCALES)
def test_native_create_writer_reviewer_publisher_and_locale_render(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    actor = native_vertical_repo
    queue, state_root = tmp_path / "queue", tmp_path / "publisher-state"
    # 正式服務一定帶這個位置；語系配額啟用後，少了它送稿會直接停下。
    monkeypatch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", str(state_root))
    provider_roles = []
    payload = _fixture_payload(locale)
    article = payload["articles"][0]
    language_name = multilingual.LOCALE_LABELS[locale]
    keyword = article["primaryKeyword"]
    with publisher._isolated_transaction_worktree(actor, state_root) as root:
        monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
        inventory = pipeline._registry_inventory(root)
        assert not any(record["id"] == ROW_ID for record in inventory)
        assert not any(record["article_id"] == ROW_ID and record["locale"] == locale
                       for record in publisher._locale_published_slot_metadata(root))
        commit = _git(root, "rev-parse", "HEAD")
        assert commit == _git(root, "rev-parse", "origin/main")
        source = pipeline.build_locale_matrix_source(root, locale, commit)
        brief_path = pipeline.prepare_matrix_runs(
            root, f"lm05-{locale}-native", output_root=tmp_path / "runs", limit=1,
            matrix_source=source, inventory_snapshot=inventory, as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date(),
        )[0]
        brief = json.loads(brief_path.read_text())
        assert brief["mode"] == "create" and brief["source"]["locale"] == locale
        assert brief["articles"][0]["target"]["id"] == ROW_ID
        assert "source" not in brief["articles"][0]
        journal = publisher.MutationJournal(root, publisher.run_git)
        with journal.state_scope(state_root) as admitted:
            assert admitted
            state = coordinator.register_run(brief_path.parent, queue, publisher_journal=journal)
            _event("registered", mode=brief["mode"], locale=source["locale"], article_id=ROW_ID,
                   source_commit=commit, no_chinese_original=True, no_translation_dependency=True)

        # 送稿與寫審都在鎖外執行，與正式服務一致；登記時才持鎖。
        def fixture_generation(role, model, prompt, schema):
            provider_roles.append(role)
            language = pipeline.public_model_brief(brief)["writingPolicy"]["language"]
            _event(role + "_provider_boundary", policy_language=language, model=model,
                   prompt_has_keyword=keyword in prompt)
            assert language == language_name, "native create must send its target-language writing contract"
            assert json.dumps(language_name, ensure_ascii=False) in prompt and keyword in prompt
            assert '\"mode\": \"translate_existing\"' not in prompt
            if role == "writer":
                return payload
            candidate_match = re.search(r"public candidate:\n(.+)\npublic deterministic findings:", prompt, re.S)
            assert candidate_match is not None
            public_candidate = json.loads(candidate_match[1])
            disclosure = public_candidate["articles"][0]["publicationPolicy"]["evidence"]["disclosure"]
            _event("reviewer_policy", locale=locale, disclosure=disclosure)
            assert multilingual._metadata_matches_target_language(locale, disclosure)
            assert "繁體中文、英文殘字" not in prompt
            assert "中文字為初稿目標" not in prompt
            return {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": [],
                                   "non_blocking_observations": []}]}

        for turn in range(3):
            status = coordinator._advance(queue, state, outbox.run_pipeline_tick, job_queue_root=queue / "lanes/new")
            _event("coordinator_tick", turn=turn, status=status)
            if status == "complete":
                break
            assert status == "pending"
            processed = runner.process_once(queue / "lanes/new", generate_json=fixture_generation, lane="new")
            _event("runner_response", **processed)
            assert processed["status"] == "processed"
        _event("writer_reviewer_handoff", status=status, provider_roles=provider_roles, error_type=state.get("error_type"))
        if status != "complete":
            for artifact in sorted(brief_path.parent.glob("attempts/*/deterministic-findings.json")):
                _event("deterministic_rejection", findings=json.loads(artifact.read_text()))
        assert status == "complete"
        assert provider_roles == ["writer", "reviewer"]
        result = publisher.publish_ready_runs(root, queue, state_root, push=False, run_tests=True,
                                               release_gate=False)
        _event("publisher", status=result["status"], published=result.get("published"), external_push=False,
               quarantine=publisher._load_ledger(state_root)["quarantined_runs"])
        assert result["status"] == "PUBLISHED" and result["run_ids"] == [state["run_id"]]
        target = brief["articles"][0]["target"]
        path = f"/{locale}/articles/astrology/" + target["urlSlug"]
        assert not re.fullmatch(r"astrology-\d{4}", target["urlSlug"])
        script = """
import { listArticleRecords } from './app/web/static/article-registry.js';
import { listArticleLocaleRecords } from './app/web/static/article-locales.js';
import { buildArticleContent, createArticleContentBatch } from './app/web/static/article-meta.js';
const path = PATH_VALUE;
console.log(JSON.stringify({ originals: listArticleRecords().filter(r => r.id === ROW_VALUE),
 locales: listArticleLocaleRecords().filter(r => r.articleId === ROW_VALUE && r.locale === LOCALE_VALUE),
 direct: buildArticleContent(path, ORIGIN_VALUE), context: createArticleContentBatch()(path, ORIGIN_VALUE) }));
""".replace("PATH_VALUE", json.dumps(path)).replace("ROW_VALUE", json.dumps(ROW_ID)).replace("ORIGIN_VALUE", json.dumps(ORIGIN)).replace("LOCALE_VALUE", json.dumps(locale))
        rendered = json.loads(pipeline._run_registry_node_script(root, script).stdout)
        assert rendered["originals"] == []
        assert len(rendered["locales"]) == 1 and rendered["locales"][0]["locale"] == locale
        for view in (rendered["direct"], rendered["context"]):
            assert view["locale"] == view["htmlLang"] == view["inLanguage"] == locale
            assert view["canonicalPath"] == path
            assert view["answer"] == article["answer"]
            assert view["bodySections"] == article["bodySections"]
            assert not any(link.get("locale") == "zh-Hant" for link in view.get("languageLinks", []))
        generated_html = root / "app/web/seo" / path.strip("/") / "index.html"
        markup = generated_html.read_text(encoding="utf-8")
        assert re.search(rf'<html\b[^>]*\blang="{locale}"', markup)
        assert f'https://www.mysticpantheon.com{path}' in markup
        assert article["answer"] in markup
        # 驗靜態規則首個命中與artifact，不能以本機HTTP成功代替Pages rewrite。
        import fnmatch
        redirect_rows = [line.split() for line in (root / "app/web/_redirects").read_text().splitlines()
                         if line.strip() and not line.startswith("#")]
        hit = next(row for row in redirect_rows if fnmatch.fnmatchcase(path, row[0]))
        assert hit == [path, "/seo" + path + "/", "200"]
        assert redirect_rows.count(hit) == 1
        assert (root / "app/web" / hit[1].strip("/") / "index.html").resolve() == generated_html.resolve()
        translations = [r for r in multilingual._locale_inventory(root)
                        if r.get("origin") != "native" and r["locale"] == locale]
        representatives = {}
        for row in translations:
            route = f"/{locale}" + row["sourcePath"]
            exists = (root / "app/web/seo" / route.strip("/") / "index.html").is_file()
            representatives.setdefault(exists, route)
        if locale in TRANSLATION_LOCALES:
            assert representatives, "fixture須保留真實舊翻譯metadata"
        else:
            assert not translations, "只走母語寫作的語言不得出現翻譯紀錄"
        for exists, route in representatives.items():
            assert next(row for row in redirect_rows if fnmatch.fnmatchcase(route, row[0])) == [f"/{locale}/articles/*", "/article", "200"]
        _event("static_native_route", locale=locale, hit=hit, translation_artifact_cases=sorted(representatives))
        article_jsonld = json.loads(re.search(
            r'<script type="application/ld\+json" id="article-jsonld">(.*?)</script>', markup, re.S,
        ).group(1))
        assert article_jsonld["inLanguage"] == locale
        assert not (root / "app/web/seo/articles/astrology" / target["urlSlug"] / "index.html").exists()
        assert f"https://www.mysticpantheon.com{path}" in (root / "app/web/sitemap.xml").read_text(encoding="utf-8")
        # 各語言首頁只放自己的文章：新文要出現在該語言首頁，不得出現在中文首頁。
        card = r'<a class="home-article-card"[^>]* href="([^"]+)"'
        assert path not in re.findall(card, (root / "app/web/articles.html").read_text(encoding="utf-8"))
        hub_markup = (root / f"app/web/seo/{locale}/articles/index.html").read_text(encoding="utf-8")
        hub_paths = re.findall(card, hub_markup)
        assert hub_paths and all(item.startswith(f"/{locale}/") for item in hub_paths)
        assert hub_paths.count(path) == 1
        assert '<meta name="robots" content="noindex' not in hub_markup
        _event("article_hub", locale=locale, canonical=path, native_card_count=hub_paths.count(path),
               total_cards=len(hub_paths))
        assert len(list((queue / "runs").glob("*.json"))) == 1
        assert not (queue / "translation-pending-dependencies").exists()
        ledger = publisher._load_ledger(state_root)
        assert not ledger["published_runs"][0].get("translation_run_ids")
        with journal.state_scope(state_root) as admitted:
            assert admitted
            assert publisher._seed_pending_translations(root, queue, state_root, publisher_journal=journal) == []
        assert len(list((queue / "runs").glob("*.json"))) == 1
        _event("direct_and_context_render", canonical=path, locale=locale, target_language_body=True, fake_chinese_page=False,
               provider_calls=provider_roles, extra_translation_runs=0)
