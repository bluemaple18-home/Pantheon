// 減少動態或無法建立 WebGL 畫布時，保留系列色與靜態圖層。
const sky = document.querySelector(".family-sky");
const preference = matchMedia("(prefers-reduced-motion: reduce)");
const kind = document.body.dataset.familyScene;
const strength = {product: 1, topic: .65, tag: .35}[kind];
let x = .5, y = .5, frame = 0, fade = 0, pulse;

// 讓類型索引的錨點避開各語系在手機上換行後的導覽高度。
if (kind === "product") {
  const directory = document.querySelector(".product-reading-rail .product-index-disclosure");
  if (directory) {
    const desktop = matchMedia("(min-width: 761px)");
    const setDirectory = () => { directory.open = desktop.matches; };
    setDirectory();
    desktop.addEventListener("change", setDirectory);
  }
  const header = document.querySelector(".app-topbar");
  if (header) new ResizeObserver(() => {
    document.body.style.setProperty("--product-header-offset", (header.offsetHeight + 12) + "px");
  }).observe(header);
}

function paint() {
  frame = 0;
  const depth = Math.sin(window.scrollY / 520);
  sky.style.setProperty("--sky-x", ((x - .5) * 36 * strength) + "px");
  sky.style.setProperty("--sky-y", ((depth * 35 + (y - .5) * 18) * strength) + "px");
  sky.style.setProperty("--sky-turn", (-12 + depth * 16 * strength) + "deg");
  sky.style.setProperty("--sheen-x", ((x - .5) * 80) + "vw");
  sky.style.setProperty("--sheen-y", ((y - .5) * 80) + "vh");
}

function schedule() {
  if (!frame && !document.hidden && !preference.matches) frame = requestAnimationFrame(paint);
}
function aim(e) {
  if (preference.matches || !e.isPrimary || document.getElementById("pantheon-sky")) return;
  x = e.clientX / innerWidth;
  y = e.clientY / innerHeight;
  schedule();
  sky.classList.add("is-lit");
  clearTimeout(fade);
  fade = setTimeout(() => sky.classList.remove("is-lit"), 850);
}
window.addEventListener("scroll", schedule, {passive:true});
window.addEventListener("pointermove", aim, {passive:true});
window.addEventListener("pointerdown", e => {
  aim(e);
  if (preference.matches || !e.isPrimary || e.button !== 0 || kind === "tag" || document.getElementById("pantheon-sky")) return;
  sky.style.setProperty("--tap-x", e.clientX + "px");
  sky.style.setProperty("--tap-y", e.clientY + "px");
  pulse?.cancel();
  pulse = sky.querySelector(".family-ripple").animate([
    {transform:"translate(-50%,-50%) scale(.12)",opacity:.85},
    {transform:"translate(-50%,-50%) scale(1.25)",opacity:0}
  ], {duration:720,easing:"ease-out"});
}, {passive:true});
preference.addEventListener("change", () => {
  if (preference.matches) {
    cancelAnimationFrame(frame);
    frame = 0;
    pulse?.cancel();
    sky.classList.remove("is-lit");
  } else schedule();
});

function mountHomeSky() {
  if (!preference.matches) import("./pantheon-four.js?v=family-sky-2").catch(() => {});
}
mountHomeSky();
preference.addEventListener("change", mountHomeSky);
