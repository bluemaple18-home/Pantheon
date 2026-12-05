// 此檔內容異動時須同步更新 article.js 的固定內容 token。
const STRING_FIELDS = [
  "title", "pageTitle", "description", "locale", "htmlLang", "inLanguage", "ogLocale",
  "canonicalPath", "sourcePath", "canonicalUrl", "product", "productLabel", "productHref",
  "productSchemaHref", "articlesHubPath", "section", "productCrumb", "productCrumbLabel",
  "slug", "serial", "author", "published", "updated", "sectionDescription", "productTheme",
  "productThemeLabel", "productThemeGlyph", "productThemeDescription", "intent",
  "localeSourcePath", "localeSourceSha256", "answer",
];
const strings = (items) => Array.isArray(items) && items.every((item) => typeof item === "string");
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const links = (items, fields) => Array.isArray(items) && items.every((item) => object(item)
  && fields.every((key) => typeof item[key] === "string"));

function validContent(content, pathname) {
  if (!object(content) || content.contentType !== "Article" || content.locale !== "zh-Hant"
      || content.canonicalPath !== pathname || content.sourcePath !== pathname
      || content.localeSourcePath !== pathname
      || !STRING_FIELDS.every((key) => typeof content[key] === "string")
      || !["keywords", "tags", "displayTags"].every((key) => strings(content[key]))
      || !object(content.uiMessages) || !Object.values(content.uiMessages).every((value) => typeof value === "string")
      || !links(content.languageLinks, ["locale", "label", "hreflang", "href"])
      || !links(content.displayTagLinks, ["label", "href"])
      || !links(content.navigationLinks, ["label", "href", "kind"])
      || !links(content.relatedLinks, ["label", "href", "kind"])
      || !links(content.faq, ["question", "answer"])
      || content.cta !== null || content.hubVisibleLinks !== null
      || !Array.isArray(content.bodySections) || !content.bodySections.length
      || !content.bodySections.every((section) => object(section) && typeof section.heading === "string"
        && strings(section.paragraphs) && (section.links === undefined || links(section.links, ["label", "href", "kind"])))) return false;
  if (!content.bodySections.some((section) => section.paragraphs.some((paragraph) => paragraph.trim()))) return false;
  try {
    const canonical = new URL(content.canonicalUrl);
    return /^https?:$/.test(canonical.protocol) && canonical.pathname === pathname
      && !canonical.search && !canonical.hash;
  } catch {
    return false;
  }
}

// 新 article.js 以命名匯入核實缺資料保底能力，混入舊 loader 時在連結階段拒絕執行。
export const articleHydrationPayloadRequiredV1 = true;

export async function loadArticleContent({ pathname, origin, defaults = {}, payload, legacy, requirePayload = false }) {
  // 外語與集合／raw 沿原 builder；不可套用中文 payload。
  const canonicalPath = pathname.replace(/\/$/, "");
  if (requirePayload && (!/^\/articles\/(?!intents\/)[^/]+\/[^/]+$/.test(canonicalPath) || payload == null)) return null;
  if (!/^\/articles\/(?!intents\/)[^/]+\/[^/]+$/.test(canonicalPath) || payload == null) {
    return legacy(pathname, origin, defaults);
  }
  try {
    const envelope = JSON.parse(payload);
    if (envelope.version !== 1 || envelope.path !== canonicalPath || !validContent(envelope.content, canonicalPath)) return null;
    return { ...envelope.content, canonicalUrl: `${origin}${canonicalPath}` };
  } catch {
    // 壞資料不得清掉已存在的 SSR 正文，也不重載全站來掩蓋錯誤。
    return null;
  }
}
