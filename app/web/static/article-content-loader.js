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

const SOURCE_ROUTE = /^\/articles\/(?!intents\/)[^/?#]+\/[^/?#]+$/;
// 語言清單在 site-locales.js；此檔每篇文章都會載入，只驗身分形狀，不帶入整份文字。
const LOCALE_CODE = /^[a-z]{2}$/;
const LOCALIZED_ROUTE = /^\/([a-z]{2})(\/articles\/[^/?#]+\/[^/?#]+)$/;

function validIdentity(content, pathname, version, sourceKind) {
  if (version === 1) {
    return SOURCE_ROUTE.test(pathname) && content.locale === "zh-Hant"
      && content.sourcePath === pathname && content.localeSourcePath === pathname;
  }
  const route = pathname.match(LOCALIZED_ROUTE);
  if (!route || !SOURCE_ROUTE.test(route[2])) return false;
  const [, locale, sourcePath] = route;
  if (content.locale !== locale || content.htmlLang !== locale || content.inLanguage !== locale
      || !new RegExp(`^${locale}_[A-Z]{2}$`).test(content.ogLocale) || content.slug !== pathname.split("/").at(-1)
      || content.localeSourcePath !== content.sourcePath) return false;
  if (sourceKind === "native") {
    return content.sourcePath === pathname && content.localeSourceSha256 === ""
      && content.languageLinks.length === 0;
  }
  if (sourceKind !== "translation" || content.sourcePath !== sourcePath
      || !/^[a-f0-9]{64}$/.test(content.localeSourceSha256)) return false;
  const locales = new Set(content.languageLinks.map((link) => link.locale));
  return locales.size === content.languageLinks.length && locales.has(locale) && locales.has("zh-Hant")
    && content.languageLinks.every((link) => link.hreflang === link.locale
      && (link.locale === "zh-Hant" ? link.href === sourcePath
        : LOCALE_CODE.test(link.locale) && link.href === `/${link.locale}${sourcePath}`));
}

function validContent(content, pathname, version, sourceKind, pagesPrerender) {
  if (!object(content) || content.contentType !== "Article" || Object.hasOwn(content, "redirectTo")
      || content.canonicalPath !== pathname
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
  if (!validIdentity(content, pathname, version, sourceKind)
      || !content.bodySections.some((section) => section.paragraphs.some((paragraph) => paragraph.trim()))) return false;
  try {
    const canonical = new URL(content.canonicalUrl);
    return /^https?:$/.test(canonical.protocol) && canonical.pathname === pathname
      && !canonical.search && !canonical.hash
      && (!pagesPrerender || canonical.origin === "https://www.mysticpantheon.com");
  } catch {
    return false;
  }
}

// 以命名匯入檢查快取的 loader 能否驗證 Pages 新版身分。
export const articleHydrationPayloadRequiredV1 = true;
export const articleHydrationPayloadRequiredV2 = true;

export async function loadArticleContent({
  pathname, origin, defaults = {}, payload, legacy, requirePayload = false, pagesPrerender = false,
}) {
  const canonicalPath = pathname.replace(/\/$/, "");
  if (payload == null) {
    return requirePayload ? null : legacy(pathname, origin, defaults);
  }
  if (!SOURCE_ROUTE.test(canonicalPath) && !requirePayload && !pagesPrerender) {
    return legacy(pathname, origin, defaults);
  }
  try {
    const envelope = JSON.parse(payload);
    if (!object(envelope) || envelope.path !== canonicalPath
        || (envelope.version !== 1 && !(envelope.version === 2 && requirePayload && pagesPrerender))
        || !validContent(envelope.content, canonicalPath, envelope.version, envelope.sourceKind, pagesPrerender)) return null;
    return pagesPrerender ? envelope.content : { ...envelope.content, canonicalUrl: `${origin}${canonicalPath}` };
  } catch {
    // 壞資料保留 SSR 正文，不重載全站文章。
    return null;
  }
}
