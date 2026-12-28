"""產品與標籤文章共用的靜態分頁導覽。"""
PAGE_SIZE = 12
LABELS = {
    "zh-Hant": ("上一頁", "下一頁", "第 {n} 頁", "文章分頁"),
    "en": ("Previous", "Next", "Page {n}", "Article pages"),
    "ja": ("前のページ", "次のページ", "{n} ページ", "記事一覧のページ"),
    "ko": ("이전", "다음", "{n}페이지", "글 목록 페이지"),
    "es": ("Anterior", "Siguiente", "Página {n}", "Páginas de artículos"),
    "th": ("ก่อนหน้า", "ถัดไป", "หน้า {n}", "หน้ารายการบทความ"),
}


def route_for(base, number):
    return base if number == 1 else f"{base}/page/{number}"


def navigation(base, current, total, locale, anchor="latest-articles-title"):
    prev, following, label, title = LABELS[locale]
    def link(number, text, rel):
        url = route_for(base, number)
        return f'<a rel="{rel}" href="{url}#{anchor}">{text}</a>'
    items = []
    if current > 1:
        items.append(link(current - 1, prev, "prev"))
    items.append(f'<span aria-current="page">{label.format(n=current)} / {total}</span>')
    if current < total:
        items.append(link(current + 1, following, "next"))
    return f'<nav class="product-pagination" aria-label="{title}">' + "".join(items) + "</nav>"
