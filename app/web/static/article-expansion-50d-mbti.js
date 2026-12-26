import { mbtiBranchLabel, mbtiBranchOrigin, mbtiBranchPopularName } from "./article-mbti-branches.js?v=mbti-branch-20261226-2";

// 說法須和 personality.js 的測驗題一致；名稱一律取自 article-mbti-branches.js。
const branchReaction = {
  AH: "事情有變動時較能先穩住自己，也會留意現場的人能不能各退一步",
  AC: "被質疑時較不急著推翻方向，討論升溫時會先把界線與待處理的事說清楚",
  OH: "對回應與評價較敏感，常想再確認一次，同時會想把氣氛帶回彼此能接受的地方",
  OC: "心裡對細節與反應感受很快，外在卻傾向先暫停，釐清眼前要處理哪一件事",
};

const branchHabit = {
  AH: "是真的有共識，還是你先穩住了場面，卻沒把疑慮說出來",
  AC: "是真的想清楚了，還是太快把別人的感受放到後面",
  OH: "是事情真的需要再確認，還是你把別人的沉默先當成不滿",
  OC: "是真的冷靜下來了，還是只有表面平靜，心裡仍在反覆檢查",
};

const profiles = [
  ["ENTJ", "AH", "掌控感、事業推進與關係壓力", "新團隊的交付期限", "伴侶臨時改變週末安排", "把目標拆成節點，同時保留情緒回應的時間"],
  ["ENTJ", "AC", "決策力、責任與工作節奏", "跨部門會議的責任分工", "家人臨時請你處理一件急事", "先定優先順序，再讓方案保留修正空間"],
  ["ENTJ", "OH", "野心、變動與人生方向", "收到外地職涯邀請", "朋友臨時邀你加入新計畫", "在推進野心時補做風險盤點"],
  ["ENTJ", "OC", "策略、自由度與合作界線", "專案方向突然被改寫", "約會中對方不想立刻定義關係", "讓策略服務選擇，而不是讓控制感代替對話"],
  ["ENTP", "AH", "辯論感、創意與工作壓力", "提案被主管要求限時落地", "朋友聚會中話題突然轉向敏感議題", "保留創意，也替承諾設定可追蹤的收尾"],
  ["ENTP", "AC", "點子多、承諾感與關係節奏", "同時收到三個合作邀請", "伴侶希望你把下月旅行訂下來", "在新鮮感和可靠回應之間建立明確節點"],
  ["ENTP", "OH", "探索欲、分心與人生方向", "下班後開始研究另一個專業", "在咖啡店遇到邀你換城市生活的人", "把探索變成低成本試驗，不急著宣布答案"],
  ["ENTP", "OC", "彈性、界線與工作落地", "自由接案同時面對多個客戶", "朋友常在深夜找你討論新點子", "保留彈性但說清可回覆的時間與交付條件"],
  ["ISFJ", "AH", "照顧責任、關係壓力與界線", "同事請你接手沒有人整理的檔案", "家族聚餐時大家把照顧長輩交給你", "先確認自己願意承擔的範圍，再安排照顧"],
  ["ISFJ", "AC", "組織力、他人期待與工作壓力", "主管臨時調整值班表", "朋友希望你替大家安排旅行細節", "把責任列明並允許計畫依現況調整"],
  ["ISFJ", "OH", "溫柔穩定、探索與人生方向", "熟悉的工作邀你試做新職能", "獨旅途中有人邀你參加陌生活動", "帶著安全感探索，而不是用害怕否定可能性"],
  ["ISFJ", "OC", "細節感、彈性與關係需求", "專案規格在最後一週反覆變動", "伴侶突然想改變共同生活的日常", "說出需要的穩定條件，也接受關係有協商空間"],
  ["ENFJ", "AH", "照顧責任、關係壓力與界線", "團隊士氣低落時大家來找你打氣", "伴侶爭執後仍期待你先安撫氣氛", "照顧連結前先分辨哪些責任不該由你獨自承擔"],
  ["ENFJ", "AC", "組織力、他人期待與工作壓力", "社群活動的志工臨時缺席", "家人對你的生涯安排各有意見", "用清楚分工和可調整方案承接他人的期待"],
  ["ENFJ", "OH", "熱情、理想與人生方向", "你想把專業投入一個公益計畫", "旅行途中遇到讓你重新思考生活的人", "讓理想保有熱度，同時用小步驟檢查可行性"],
  ["ENFJ", "OC", "連結感、彈性與關係界線", "合作夥伴希望改變原本的活動形式", "朋友群組的情緒開始互相感染", "保留連結也保留拒絕、休息與重新協商的權利"],
];

const profileByType = {
  ENTJ: "ENTJ 常先看方向、資源與推進順序，遇到混亂時容易直接進入解題模式。這種偏好可以幫助事情往前走，卻不等於每次都要由你決定，也不等於別人的遲疑就是效率問題。",
  ENTP: "ENTP 常先看可能性、矛盾與替代方案，對新鮮問題的反應可能比對固定流程更快。這種靈活可以帶來創意，卻不等於可以忽略承諾，也不等於不喜歡規則就是不負責。",
  ISFJ: "ISFJ 常先留意具體需求、熟悉節奏與身邊人的安全感，很多可靠表現藏在日常細節裡。這種細心可以支撐關係，卻不等於你必須永遠照顧，也不等於拒絕就是自私。",
  ENFJ: "ENFJ 常先留意群體氣氛、他人的需要與共同方向，容易把連結和責任一起放在心上。這種組織與同理可以促進合作，卻不等於你要替所有人維持和諧，也不等於衝突都該由你收拾。",
};

function makeBody(type, branch, focus, sceneOne, sceneTwo, practice) {
  const code = `${type}-${branch}`;
  const profile = profileByType[type].replaceAll("。", `；${code} 的分支焦點也要回到具體情境。`);
  return [
    {
      heading: `${code} 是什麼：先把分支當成偏好語言`,
      paragraphs: [
        `${code} 可以理解為 ${type} 核心偏好加上「${mbtiBranchLabel(branch)}」的分支，適合用來觀察你怎麼安排注意力、回應壓力與理解關係。${code} 的分支重點是${branchReaction[branch]}。${profile}所以讀 ${code} 時，先把它當成自我提問的起點，而不是把四個字母和兩個分支字母當成不可改變的身份。`,
        mbtiBranchOrigin(type, branch),
        `在「${sceneOne}」這個場景裡，你可能會先${type === "ENTJ" ? "整理目標和責任" : type === "ENTP" ? "提出幾種可能方案" : type === "ISFJ" ? "確認每個人的具體需要" : "察覺現場的情緒與期待"}；在「${sceneTwo}」裡，則可能更清楚看見自己對穩定、自由、效率或連結的取捨。這些觀察能補充 ${code} 的描述，不能用來替你替別人下判斷。`,
      ],
    },
    {
      heading: `${code} 在生活裡怎麼觀察`,
      paragraphs: [
        `若你正在處理「${focus}」，可以記下事情發生前的期待、當下做出的選擇，以及事後誰承擔了結果。${code} 的重點不是哪個反應比較高明，而是你是否看見自己的慣性：${branchHabit[branch]}。`,
        `例如「${sceneOne}」可能讓你想立即給出方案，但對方需要的也許是被聽見；「${sceneTwo}」可能讓你先答應再調整，事後卻發現時間或情緒已經超出負荷。把這兩個場景寫成可觀察的動詞，例如確認、詢問、拒絕、修改與回報，會比只說自己很像 ${code} 更有幫助。`,
      ],
    },
    {
      heading: `${code} 在感情、工作與人際的提醒`,
      paragraphs: [
        `在感情裡，${code} 可以協助你說清楚需要的是明確安排、討論空間、穩定回應，還是被理解的情緒；它不能替伴侶解讀沉默，關係走向仍要看雙方互動與實際選擇。在工作裡，則可把「${focus}」拆成角色、期限、資源和回饋，確認你是在主動選擇，還是在習慣性補位。`,
        `在人際互動中，${code} 也可能呈現一個值得練習的交換：你可以表達期待，也讓對方保有不同節奏；你可以提供協助，也先問自己是否有餘裕；你可以挑戰想法，也注意語氣是否讓對方只能防衛。${practice}；對 ${code} 來說，這些細節比類型標籤更能說明一段互動是否健康。`,
      ],
    },
    {
      heading: `${code} 的限制與可執行練習`,
      paragraphs: [
        `${code} 不是心理診斷、能力評分或命運判定，不能單獨決定你適合哪份工作、誰適合和你交往，亦不能替真實事件下定論。測驗答案會受近期狀態、角色要求和題目理解影響；同一個人也可能在安全、疲憊或高壓情境裡表現不同（${code} 仍需回到事件核對）。`,
        `你可以用一週做一個小練習：遇到「${sceneOne}」時先停十秒，寫下事實與猜測；遇到「${sceneTwo}」時提出一個清楚需求，再觀察對方如何回應。若 ${code} 讓你更理解自己，就保留這個語言；若它讓你合理化控制、逃避、過度付出或傷害，也要回到行為、界線與適當支援。`,
      ],
    },
  ];
}

function makeRecord([type, branch, focus, sceneOne, sceneTwo, practice], index) {
  const code = `${type}-${branch}`;
  const slug = `${type.toLowerCase()}-${branch.toLowerCase()}-meaning`;
  return {
    id: `MBTI-64-${code}`,
    serial: `personality-${String(37 + index).padStart(4, "0")}`,
    section: "mbti",
    slug,
    primaryKeyword: `${code} 是什麼`,
    secondaryKeywords: [`${code} 人格`, `${code} 感情`, `${code} 工作`, `${type} 64 型人格`, `${type}-${branch[0]}-${branch[1]}`],
    title: `${code} 是什麼？${focus}怎麼看`,
    description: `${code}（${mbtiBranchPopularName(branch)}）是網路流行的 64 型人格之一。本文從${focus}整理生活觀察；人格偏好不是診斷、能力評分或命運判定。`,
    answer: `${code} 可用來整理 ${type} 在${focus}中的偏好差異，但不能代表一個人的全部，也不能替現實選擇下結論。`,
    tags: [code, type, "16 型人格", "64 分支人格", "感情", "工作", "人際"],
    published: "2026-07-16",
    updated: "2026-12-26",
    faq: [
      { question: `${code} 是什麼意思？`, answer: `${code} 是 ${type} 與「${mbtiBranchLabel(branch)}」的分支描述，網路上常叫「${mbtiBranchPopularName(branch)}」，適合整理偏好，不是固定身份。` },
      { question: `${code} 在感情裡會怎樣？`, answer: `可以觀察 ${code} 如何表達需求、安排互動與面對衝突，但不能用類型替伴侶下結論。` },
      { question: `${code} 適合什麼工作？`, answer: `可從${focus}思考工作環境，但不能用人格類型替代能力、經驗、薪資與職務條件評估。` },
      { question: `${code} 是不是能力比較好？`, answer: `不是。64 型人格只描述偏好與情境反應，不是能力排行榜，也不代表人格高低。` },
    ],
  };
}

export const EXPANSION_50D_MBTI_ARTICLE_RECORDS = profiles.map(makeRecord);

export const EXPANSION_50D_MBTI_ARTICLE_BODY_LIBRARY = Object.fromEntries(
  profiles.map((profile) => {
    const [type, branch, focus, sceneOne, sceneTwo, practice] = profile;
    return [`${type.toLowerCase()}-${branch.toLowerCase()}-meaning`, makeBody(type, branch, focus, sceneOne, sceneTwo, practice)];
  }),
);
