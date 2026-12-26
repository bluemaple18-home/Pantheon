// 64 型人格兩個延伸字母的唯一說法來源。
// quiz：本站測驗名稱，須和 app/calculators/mbti.py 一致；popular：網路上的通用叫法。
// 「64 型人格」是網路流行的延伸分類，不是官方 MBTI，也不是本站自創。
const BRANCH_LETTERS = {
  A: { quiz: "自穩篤定", popular: "果斷" },
  O: { quiz: "波動敏銳", popular: "糾結" },
  H: { quiz: "和諧協調", popular: "溫暖" },
  C: { quiz: "冷靜定錨", popular: "高冷" },
};

function joinNames(branch, field) {
  return [...branch].map((letter) => BRANCH_LETTERS[letter][field]).join(" × ");
}

export function mbtiBranchLabel(branch) {
  return joinNames(branch, "quiz");
}

export function mbtiBranchPopularName(branch) {
  return joinNames(branch, "popular");
}

export function mbtiBranchOrigin(type, branch) {
  const [first, second] = branch;
  const code = `${type}-${branch}`;
  return `${code} 出自網路上流行的「64 型人格」說法，做法是在 ${type} 後面再加兩個字母，也有人寫成 ${type}-${first}-${second}。`
    + `網路上通常把 ${code} 的 ${first} 叫「${BRANCH_LETTERS[first].popular}」、${second} 叫「${BRANCH_LETTERS[second].popular}」；`
    + `本站測驗對應的名稱是「${mbtiBranchLabel(branch)}」，意思相近。${code} 這種延伸分法不是官方 MBTI 的正式類型。`;
}
