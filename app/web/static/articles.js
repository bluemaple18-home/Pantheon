import { initPantheonAnimatedLogos } from "./pantheon-logo.js?v=articles-hub-20260711-balanced-1";
import { initPantheonMotionVisuals } from "./pantheon-motion-visual.js?v=articles-hub-20260711-mobile-motion-1";

export const ARTICLE_HUB_DISPLAY_LIMIT = 12;

const SEARCH_SNIPPETS = {
  "mbti-meaning": "MBTI 用四組偏好組成 16 型人格，常用來理解自我、溝通和工作模式，但不能當心理診斷。",
  "16-personalities": "16 型人格整理每一型常見特質、感情、人際和工作傾向，適合先建立快速對照。",
  "mbti-test": "做 MBTI 測驗前，先知道題目會受狀態和情境影響，結果適合參考，不適合直接貼標籤。",
  "mbti-accuracy": "MBTI 讓人覺得準，多半因為它描述偏好；但偏好不是固定人格，也不是科學診斷。",
  "intj-meaning": "INTJ 常見關鍵字是策略、長期規劃和系統思考；感情與工作仍要看實際情境。",
  "infp-meaning": "INFP 常重視價值感、真實關係與內在一致，不等於脆弱，也不等於不切實際。",
  "infj-meaning": "INFJ 常被連到洞察、理想和深層關係；稀有不代表優越，也不能決定人生結果。",
  "enfp-meaning": "ENFP 常擅長看見可能性和建立連結；熱情不等於三分鐘熱度，也不代表沒有方向。",
  "tarot-card-meanings": "塔羅牌意思先看你正在問的問題，再分清它提醒的是情緒、行動、資源還是界線。",
  "upright-reversed": "塔羅正位逆位不是單純好壞，而是看能量順不順、是否過度、阻塞或需要調整。",
  "birth-chart-meaning": "命盤是把出生資料轉成命理系統的分析語言；八字、紫微和星盤看的角度不同。",
  "birth-chart-astrology": "星盤用行星、宮位和星座看性格與生命主題，不能只看太陽星座就下結論。",
};

if (typeof document !== "undefined") {
  initPantheonAnimatedLogos();
  if (document.body.dataset.productTheme || !document.querySelector("[data-pantheon-motion-visual]")) {
    initCardLight();
  } else {
    initHubVisual().then(() => import("./pantheon-four.js?v=four-1")).catch(initCardLight);
  }
}

// 首頁用即時渲染的圓球；分類頁用該主題的刻版圖（樣式處理）；不支援時退回原本的圖片與影片。
async function initHubVisual() {
  if (document.body.dataset.productTheme) return;
  const target = document.querySelector("[data-pantheon-motion-visual]");
  try {
    const { mountPantheonOrb } = await import("./pantheon-orb.js?v=orb-20261227-7");
    if (target && mountPantheonOrb(target)) return;
  } catch { /* 改用下方原本的視覺 */ }
  initPantheonMotionVisuals();
}

// 卡片上的光跟著游標走；觸控裝置不啟用。
function initCardLight() {
  if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) return;
  document.addEventListener("pointermove", (event) => {
    const card = event.target.closest?.(".home-article-card, .content-hub-grid a");
    if (!card) return;
    const box = card.getBoundingClientRect();
    card.style.setProperty("--light-x", `${(event.clientX - box.left).toFixed(0)}px`);
    card.style.setProperty("--light-y", `${(event.clientY - box.top).toFixed(0)}px`);
  }, { passive: true });
}

// 沿既有 producer 注入查詢函式，瀏覽器不再載入全站 registry。
export function projectArticleHubCards(articles, { getArticlePath, getProductThemeRecord, limit = ARTICLE_HUB_DISPLAY_LIMIT }) {
  return pickBalancedArticles(articles, limit).map((article, position) => {
    const productTheme = getProductThemeRecord(article.product);
    return {
      position,
      path: getArticlePath(article),
      product: article.product,
      themeGlyph: productTheme.glyph,
      serial: article.serial,
      productLabel: productTheme.label,
      primaryKeyword: article.primaryKeyword,
      title: article.title,
      description: SEARCH_SNIPPETS[article.slug] || article.description,
    };
  });
}

export function pickLatestArticles(articles) {
  return pickBalancedArticles(articles, ARTICLE_HUB_DISPLAY_LIMIT);
}

export function pickBalancedArticles(articles, limit = ARTICLE_HUB_DISPLAY_LIMIT) {
  const buckets = new Map();
  articles.forEach((article) => {
    const key = article.articleCategory || article.section || article.product;
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(article);
  });
  buckets.forEach((bucket) => bucket.sort(compareNewestArticles));

  const selected = [];
  while (selected.length < limit && [...buckets.values()].some((bucket) => bucket.length)) {
    buckets.forEach((bucket) => {
      if (selected.length < limit && bucket.length) selected.push(bucket.shift());
    });
  }
  return selected;
}

export function compareNewestArticles(a, b) {
  const aDate = String(a.updated || a.published || a.date || "");
  const bDate = String(b.updated || b.published || b.date || "");
  return bDate.localeCompare(aDate)
    || String(b.serial || "").localeCompare(String(a.serial || ""), "zh-Hant", { numeric: true });
}
