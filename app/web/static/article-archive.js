// 分頁連結一律可直接使用；完整索引備妥後才啟用跨頁搜尋。
const index = document.querySelector(".archive-index");
const filters = [...index.querySelectorAll("[data-filter]")];
const list = index.querySelector(".archive-list");
const pageSections = [...list.children];
const pager = index.querySelector(".product-pagination");
let fullSections = pageSections;
const search = index.querySelector("input");
const searchBox = index.querySelector(".archive-search");
const empty = index.querySelector(".archive-empty");
let group = "all";
const normalize = text => text.normalize("NFKC").toLocaleLowerCase().trim();

function showMatches() {
  const query = normalize(search.value);
  const filtering = Boolean(query) || group !== "all";
  const sections = filtering ? fullSections : pageSections;
  if (list.firstElementChild !== sections[0]) list.replaceChildren(...sections);
  if (pager) pager.hidden = filtering;
  let total = 0;
  for (const section of sections) {
    let visible = 0;
    for (const row of section.querySelectorAll("li")) {
      row.hidden = (group !== "all" && group !== section.id) || !normalize(row.textContent).includes(query);
      if (!row.hidden) visible++;
    }
    section.hidden = visible === 0;
    total += visible;
  }
  for (const filter of filters) {
    if (filter.dataset.filter === group) filter.setAttribute("aria-current", "true");
    else filter.removeAttribute("aria-current");
  }
  index.querySelector("output").textContent = query ? String(total) : "";
  empty.hidden = total !== 0;
}
async function enableSearch() {
  if (index.dataset.catalog) {
    const response = await fetch(index.dataset.catalog);
    if (!response.ok) return;
    const groups = await response.json();
    fullSections = groups.map(([id, label, rows]) => {
      const section = document.createElement("section");
      section.id = id;
      section.className = "archive-section";
      const heading = document.createElement("h3");
      heading.textContent = label;
      const articles = document.createElement("ul");
      // 列的 HTML 與靜態清單共用產生器，標題與網址均由產生器逸出。
      articles.innerHTML = rows;
      section.append(heading, articles);
      return section;
    });
  }
  for (const filter of filters) {
    filter.addEventListener("click", event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      group = filter.dataset.filter;
      showMatches();
    });
  }
  empty.querySelector("button").addEventListener("click", () => {
    search.value = "";
    group = "all";
    showMatches();
    search.focus();
  });
  search.addEventListener("input", showMatches);
  searchBox.hidden = false;
}
enableSearch().catch(() => {
  // 讀不到索引時，保留原生分頁與分類連結。
});
