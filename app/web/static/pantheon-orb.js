// 首頁主視覺：六條刻紋緞帶真正交錯編成的圓球，即時打光、可拖曳並保留慣性。
// 不支援 WebGL 時回傳 false，由呼叫端改用原本的圖片與影片。

const TAU = Math.PI * 2;
const PHI = (1 + Math.sqrt(5)) / 2;
// 正二十面體的六條軸，讓緞帶平均交錯，像藤球一樣一上一下。
const AXES = [[0, 1, PHI], [0, -1, PHI], [1, PHI, 0], [-1, PHI, 0], [PHI, 0, 1], [PHI, 0, -1]].map(normalize);
// 顏色為線性光數值：[緞帶底色, 刻紋鑲線色]
const COLORS = [
  [[0.50, 0.30, 0.095], [0.035, 0.022, 0.014]],
  [[0.045, 0.125, 0.095], [0.92, 0.60, 0.22]],
  [[0.175, 0.032, 0.042], [0.92, 0.60, 0.22]],
  [[0.058, 0.078, 0.160], [0.92, 0.62, 0.26]],
  [[0.36, 0.175, 0.125], [0.05, 0.022, 0.016]],
  [[0.145, 0.205, 0.155], [0.95, 0.66, 0.28]],
];
const STEPS = 220;
const WEAVE = 0.042;

const VERTEX = `
attribute vec3 aPos; attribute vec3 aNor; attribute vec3 aTan; attribute vec4 aUv;
uniform mat4 uProj; uniform mat3 uRot; uniform float uScale; uniform float uDist;
varying vec3 vNor; varying vec3 vTan; varying vec3 vPos; varying vec4 vUv;
void main(){
  vec3 p = uRot * (aPos * uScale);
  vPos = p; vNor = uRot * aNor; vTan = uRot * aTan; vUv = aUv;
  gl_Position = uProj * vec4(p.xy, p.z - uDist, 1.0);
}`;

const LIGHTING = `
precision highp float;
uniform float uDist; uniform vec3 uKey; uniform float uTime; uniform float uAlpha;
float hash(vec2 p){ p = fract(p * vec2(123.34, 456.21)); p += dot(p, p + 45.32); return fract(p.x * p.y); }
vec3 studio(vec3 d, float rough){
  vec3 c = mix(vec3(.010,.014,.030), vec3(.075,.095,.150), smoothstep(-.7, 1., d.y));
  float key = smoothstep(.80 - rough * .55, 1.02, dot(d, uKey));
  c += vec3(1., .82, .56) * key * (3.4 - rough * 1.6);
  float strip = 1. - smoothstep(.03, .16 + rough * .35, abs(dot(d, normalize(vec3(.86, .22, -.28))) - .74));
  c += vec3(.34, .52, .95) * strip * .85;
  float floorGlow = 1. - smoothstep(.0, .5 + rough * .3, abs(d.y + .62));
  c += vec3(.55, .28, .10) * floorGlow * .32;
  float horizon = 1. - smoothstep(.0, .12 + rough * .4, abs(d.y - .08));
  return c + vec3(.32, .30, .34) * horizon * .22;
}
vec3 tone(vec3 c){ c = (c * (2.51 * c + .03)) / (c * (2.43 * c + .59) + .14); return pow(clamp(c, 0., 1.), vec3(1. / 2.2)); }
vec4 finish(vec3 c, float a){
  c = tone(c) + (hash(gl_FragCoord.xy + uTime) - .5) * .028;
  return vec4(c * a, a);
}`;

const RIBBON = `${LIGHTING}
varying vec3 vNor; varying vec3 vTan; varying vec3 vPos; varying vec4 vUv;
uniform sampler2D uTex; uniform vec3 uBase; uniform vec3 uInlay; uniform float uCore;
void main(){
  vec3 n = normalize(vNor); vec3 t = normalize(vTan); vec3 b = cross(n, t);
  vec3 view = normalize(vec3(0., 0., uDist) - vPos);
  float outer = vUv.z; float under = vUv.w;
  vec2 e = vec2(1. / 2048., 1. / 256.);
  float h = texture2D(uTex, vUv.xy).r * outer;
  float hx = texture2D(uTex, vUv.xy + vec2(e.x, 0.)).r - texture2D(uTex, vUv.xy - vec2(e.x, 0.)).r;
  float hy = texture2D(uTex, vUv.xy + vec2(0., e.y)).r - texture2D(uTex, vUv.xy - vec2(0., e.y)).r;
  n = normalize(n + (t * hx + b * hy) * .9 * outer);
  float brushed = hash(vec2(floor(vUv.y * 190.), floor(vUv.x * 60.)));
  float rough = mix(.16, .30, brushed) + .12 * (1. - outer);
  vec3 refl = reflect(-view, n);
  float facing = clamp(dot(n, view), 0., 1.);
  vec3 metal = mix(uBase, uInlay, smoothstep(.35, .75, h));
  vec3 spec = studio(refl, rough) * mix(metal * 2.5 + .035, vec3(1.), pow(1. - facing, 5.) * .7);
  float wrap = clamp(dot(n, uKey) * .5 + .5, 0., 1.);
  vec3 col = spec + metal * (wrap * wrap * .30 + .03);
  // 被上層緞帶壓住的地方較暗，內側則映著核心的金光。
  float occlusion = mix(1., .34, under * outer);
  vec3 toCore = -normalize(vPos);
  float glow = clamp(dot(n, toCore), 0., 1.) * uCore;
  col = col * occlusion * mix(.42, 1., outer) + vec3(1., .56, .2) * metal * glow * .9 + vec3(.5, .26, .07) * glow * .10;
  col *= mix(.20, 1.08, smoothstep(-1.05, .75, vPos.z));
  gl_FragColor = finish(col, uAlpha);
}`;

const CORE = `${LIGHTING}
varying vec3 vNor; varying vec3 vPos; uniform float uCore;
void main(){
  vec3 n = normalize(vNor); vec3 view = normalize(vec3(0., 0., uDist) - vPos); vec3 r = reflect(-view, n);
  float facing = clamp(dot(n, view), 0., 1.);
  float bands = smoothstep(.0, .35, abs(sin(r.y * 5.2 + r.x * 2.1))) * .55 + .45;
  vec3 c = studio(r, .10) * vec3(1.05, .60, .20) * bands + vec3(.30, .135, .026) * (.25 + .75 * facing) * uCore;
  c += vec3(1., .52, .16) * pow(1. - facing, 3.) * .42;
  gl_FragColor = finish(c, uAlpha);
}`;

const DISC = `${LIGHTING}
varying vec3 vPos; varying vec4 vUv; uniform sampler2D uTex;
void main(){
  float ink = texture2D(uTex, vUv.xy).r;
  float sweep = pow(clamp(dot(normalize(vPos.xy + 1e-4), normalize(uKey.xy)) * .5 + .5, 0., 1.), 3.);
  float depth = mix(.30, 1., smoothstep(-1.7, 1.2, vPos.z));
  float a = ink * uAlpha * depth * mix(.5, 1.25, sweep);
  gl_FragColor = vec4(mix(vec3(.74, .56, .30), vec3(1., .90, .66), sweep) * a, a);
}`;

const DUST_VERTEX = `
attribute vec4 aDust; uniform mat4 uProj; uniform mat3 uRot; uniform float uDist; uniform float uTime; uniform float uPx;
varying float vAlpha; varying float vSoft;
void main(){
  vec3 p = aDust.xyz; float a = uTime * (.02 + .03 * fract(aDust.w * 7.)) ; float c = cos(a), s = sin(a);
  p = uRot * vec3(p.x * c - p.z * s, p.y + sin(uTime * .3 + aDust.w * 40.) * .05, p.x * s + p.z * c);
  gl_Position = uProj * vec4(p.xy, p.z - uDist, 1.0);
  float blur = abs(p.z - .4) / 2.6; vSoft = blur;
  gl_PointSize = uPx * (2.2 + 5. * fract(aDust.w * 13.) + blur * 15.) / (uDist - p.z);
  vAlpha = (.55 + .45 * sin(uTime * (.6 + fract(aDust.w * 3.)) + aDust.w * 60.)) * mix(.95, .12, clamp(blur, 0., 1.));
}`;
const DUST = `
precision mediump float; varying float vAlpha; varying float vSoft; uniform float uAlpha;
void main(){
  float d = length(gl_PointCoord - .5) * 2.; float a = pow(clamp(1. - d, 0., 1.), mix(2.6, 1.3, vSoft)) * vAlpha * uAlpha;
  gl_FragColor = vec4(vec3(1., .84, .56) * a, a * .35);
}`;

// 符號以線條自繪（0–24 座標），避免不同裝置把字元換成彩色貼圖。
const SIGNS = [
  "M12 21V10C12 5 9 3 6.5 4C4 5 4 8.5 6.5 9.500M12 10C12 5 15 3 17.500 4C20 5 20 8.500 17.500 9.500",
  "M12 21A5.500 5.500 0 1 0 12 10A5.500 5.500 0 1 0 12 21M5 3C6 8 8.500 10 12 10C15.500 10 18 8 19 3",
  "M5 3.500C9 6 15 6 19 3.500M5 20.500C9 18 15 18 19 20.500M9 5.500V18.500M15 5.500V18.500",
  "M7 12A2.600 2.600 0 1 0 7 6.800A2.600 2.600 0 1 0 7 12M4.500 8.500C7 4 15 3.500 20 7M17 17.200A2.600 2.600 0 1 0 17 12A2.600 2.600 0 1 0 17 17.200M19.500 15.500C17 20 9 20.500 4 17",
  "M7 17A3 3 0 1 0 7 11A3 3 0 1 0 7 17M9.300 12C6 7 8 3 12.500 3.500C18 4 17 9 15 13C13.500 16.500 14 20.500 18.500 19.500",
  "M3.500 5C5.500 5 5.500 6.500 5.500 8.500V18M5.500 8.500C5.500 4.500 9.500 4.500 9.500 8.500V18M9.500 8.500C9.500 4.500 13.500 4.500 13.500 8.500V16.500C13.500 19 15 21 18.500 21M13.500 11C16 7.500 20 9.500 18.500 13C17.500 16 14 18.500 11.500 20",
  "M4 20H20M4 16H9C5.500 13 6.500 6 12 6C17.500 6 18.500 13 15 16H20",
  "M3 5C5 5 5 6.500 5 8.500V18M5 8.500C5 4.500 9 4.500 9 8.500V18M9 8.500C9 4.500 13 4.500 13 8.500V16C13 19 15 19.500 19.500 19.500M17 16.800L20 19.500L17 22.200",
  "M5 19.500L19.500 5M11.500 4.500H19.800V12.800M7 10.500L13.800 17.300",
  "M4 4.500C7 4.500 7 7.500 7 10.500V16M7 10C7 4.500 13 4.500 13 10V16.500C13 19.500 11.500 21 9 21M13 15.500C13 11.500 20 11.500 20 15.500C20 19.500 13 19.500 13 15.500",
  "M3 10L6.800 7L10.200 10L13.800 7L17.200 10L21 7M3 17L6.800 14L10.200 17L13.800 14L17.200 17L21 14",
  "M6.500 3.500C10 8.500 10 15.500 6.500 20.500M17.500 3.500C14 8.500 14 15.500 17.500 20.500M4.500 12H19.500",
];
const BRANCHES = [..."子丑寅卯辰巳午未申酉戌亥"];
const TRIGRAMS = ["111", "110", "101", "100", "011", "010", "001", "000"];

function normalize(v) { const l = Math.hypot(...v) || 1; return v.map((x) => x / l); }
function cross(a, b) { return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]; }
function dot(a, b) { return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]; }
function multiply(a, b) {
  return [a[3] * b[0] + a[0] * b[3] + a[1] * b[2] - a[2] * b[1], a[3] * b[1] - a[0] * b[2] + a[1] * b[3] + a[2] * b[0],
    a[3] * b[2] + a[0] * b[1] - a[1] * b[0] + a[2] * b[3], a[3] * b[3] - a[0] * b[0] - a[1] * b[1] - a[2] * b[2]];
}
function spin(axis, angle) { const s = Math.sin(angle / 2); return [axis[0] * s, axis[1] * s, axis[2] * s, Math.cos(angle / 2)]; }
function matrix([x, y, z, w]) {
  return new Float32Array([1 - 2 * (y * y + z * z), 2 * (x * y + z * w), 2 * (x * z - y * w), 2 * (x * y - z * w), 1 - 2 * (x * x + z * z),
    2 * (y * z + x * w), 2 * (x * z + y * w), 2 * (y * z - x * w), 1 - 2 * (x * x + y * y)]);
}

function frame(axis) {
  const e1 = normalize(cross(Math.abs(axis[1]) > 0.9 ? [1, 0, 0] : [0, 1, 0], axis));
  return [e1, cross(axis, e1)];
}

// 每條大圓與其他五條各交會兩次、間隔 36 度；找出讓每個交會點剛好一上一下的相位。
function weavePhases() {
  const frames = AXES.map(frame);
  const crossings = [];
  for (let i = 0; i < 6; i += 1) for (let j = i + 1; j < 6; j += 1) {
    const point = normalize(cross(AXES[i], AXES[j]));
    crossings.push([i, j, ...[i, j].map((k) => Math.atan2(dot(point, frames[k][1]), dot(point, frames[k][0])))]);
  }
  const start = AXES.map((_, k) => crossings.find((c) => c[0] === k || c[1] === k)).map((c, k) => (c[0] === k ? c[2] : c[3]));
  let best = null;
  for (let mask = 0; mask < 64; mask += 1) {
    const height = (k, angle) => Math.cos(5 * (angle - start[k])) * (mask >> k & 1 ? -1 : 1);
    const score = crossings.reduce((sum, [i, j, a, b]) => sum + (height(i, a) * height(j, b) < -0.5 ? 1 : 0), 0);
    if (!best || score > best.score) best = { score, height };
  }
  return { frames, height: best.height };
}

function ribbonGeometry(index, weave) {
  const [e1, e2] = weave.frames[index]; const axis = AXES[index];
  const half = 0.152; const thick = 0.017; const position = []; const elements = [];
  // 截面：外側微凸、兩側倒角、內側平面；[寬度位置, 徑向位置, 法線寬度, 法線徑向, 外側旗標, 貼圖直向]
  const profile = [];
  for (let k = 0; k <= 8; k += 1) { const v = k / 4 - 1; profile.push([v * half, 0.010 * (1 - v * v), v * 0.30, 1, 1, k / 8]); }
  profile.push([half, 0, 1, 0.35, 0, 1], [half, -thick, 1, -0.35, 0, 1], [half, -thick, 0, -1, 0, 1], [-half, -thick, 0, -1, 0, 0],
    [-half, -thick, -1, -0.35, 0, 0], [-half, 0, -1, 0.35, 0, 0]);
  for (let s = 0; s <= STEPS; s += 1) {
    const angle = s / STEPS * TAU; const c = Math.cos(angle); const n = Math.sin(angle);
    const radial = [0, 1, 2].map((i) => e1[i] * c + e2[i] * n); const tangent = [0, 1, 2].map((i) => e2[i] * c - e1[i] * n);
    const height = weave.height(index, angle); const radius = 1 + height * WEAVE;
    for (const [w, r, nw, nr, outer, v] of profile) {
      const normal = normalize([0, 1, 2].map((i) => axis[i] * nw + radial[i] * nr));
      position.push(...[0, 1, 2].map((i) => radial[i] * (radius + r) + axis[i] * w), ...normal, ...tangent,
        s / STEPS * 2 + index * 0.137, v, outer, Math.max(0, -height) ** 2);
    }
  }
  const n = profile.length;
  for (let s = 0; s < STEPS; s += 1) for (let k = 0; k < n; k += 1) {
    if (k === 8 || k === 10 || k === 12) continue;
    const a = s * n + k; const b = s * n + (k + 1) % n; elements.push(a, b, a + n, b, b + n, a + n);
  }
  return { position, elements };
}

function sphereGeometry(radius) {
  const position = []; const elements = []; const rows = 28; const columns = 44;
  for (let y = 0; y <= rows; y += 1) for (let x = 0; x <= columns; x += 1) {
    const a = y / rows * Math.PI; const b = x / columns * TAU; const n = [Math.sin(a) * Math.cos(b), Math.cos(a), Math.sin(a) * Math.sin(b)];
    position.push(...n.map((v) => v * radius), ...n, 1, 0, 0, 0, 0, 0, 0);
  }
  for (let y = 0; y < rows; y += 1) for (let x = 0; x < columns; x += 1) {
    const a = y * (columns + 1) + x; elements.push(a, a + 1, a + columns + 1, a + 1, a + columns + 2, a + columns + 1);
  }
  return { position, elements };
}

function discGeometry(inner, outer) {
  const position = []; const elements = []; const steps = 160;
  for (let s = 0; s <= steps; s += 1) {
    const a = s / steps * TAU;
    for (const [r, v] of [[inner, 1], [outer, 0]]) position.push(Math.cos(a) * r, 0, Math.sin(a) * r, 0, 1, 0, 1, 0, 0, s / steps, v, 0, 0);
  }
  for (let s = 0; s < steps; s += 1) { const a = s * 2; elements.push(a, a + 1, a + 2, a + 1, a + 3, a + 2); }
  return { position, elements };
}

function canvas(width, height) {
  const node = document.createElement("canvas"); node.width = width; node.height = height;
  const context = node.getContext("2d"); context.fillStyle = "#000"; context.fillRect(0, 0, width, height);
  context.strokeStyle = context.fillStyle = "#fff"; context.lineCap = context.lineJoin = "round";
  return [node, context];
}

// 緞帶刻紋：中央導線串起菱形、羽紋、卦象與星座符號；外層淡線讓刻痕有斜面。
function ribbonTexture() {
  const [node, g] = canvas(2048, 256);
  const engrave = (draw, x, scale = 1) => {
    for (const [width, alpha] of [[13, 0.16], [9, 0.3], [5.5, 1]]) {
      g.save(); g.translate(x, 128); g.scale(scale, scale); g.lineWidth = width / scale; g.globalAlpha = alpha; draw(); g.restore();
    }
  };
  const path = (d) => () => g.stroke(new Path2D(d));
  const items = [
    ["M0 -52L38 0L0 52L-38 0ZM0 -26L18 0L0 26L-18 0Z", 1], SIGNS[4], ["M-34 -34L0 0L-34 34M-8 -34L26 0L-8 34M18 -34L52 0L18 34", 1], "110", SIGNS[9],
    ["M0 -46A46 46 0 1 0 .1 -46ZM0 -20V20M-20 0H20", 1], SIGNS[7], ["M0 -44L30 0L0 44L-30 0Z", 1], "010", SIGNS[2],
    ["M-40 -34L-6 0L-40 34M40 -34L6 0L40 34", 1], SIGNS[10],
  ];
  const gap = 2048 / items.length;
  items.forEach((item, i) => {
    const x = (i + 0.5) * gap;
    if (Array.isArray(item)) engrave(path(item[0]), x, item[1]);
    else if (/^[01]{3}$/.test(item)) engrave(path([...item].map((solid, k) => (solid === "1" ? `M-36 ${36 - k * 36}H36` : `M-36 ${36 - k * 36}H-9M9 ${36 - k * 36}H36`)).join("")), x);
    else engrave(() => { g.scale(4.4, 4.4); g.lineWidth /= 4.4; g.translate(-12, -12); g.stroke(new Path2D(item)); }, x);
    engrave(path(`M62 0H${gap - 62}`), x);
    engrave(() => { g.beginPath(); g.arc(gap / 2, 0, 7, 0, TAU); g.fill(); }, x);
  });
  g.globalAlpha = 0.8; g.lineWidth = 3;
  for (const y of [20, 236]) { g.beginPath(); g.moveTo(0, y); g.lineTo(2048, y); g.stroke(); }
  return node;
}

// 外圈天盤：刻度、十二星座與十二地支。
function discTexture() {
  const [node, g] = canvas(4096, 256);
  g.lineWidth = 3;
  for (const [y, alpha] of [[8, 1], [62, 0.6], [196, 0.6], [246, 1]]) { g.globalAlpha = alpha; g.beginPath(); g.moveTo(0, y); g.lineTo(4096, y); g.stroke(); }
  g.globalAlpha = 0.85;
  for (let i = 0; i < 180; i += 1) { const x = (i + 0.5) / 180 * 4096; const y = i % 15 === 7 ? 62 : i % 5 === 2 ? 44 : 28; g.beginPath(); g.moveTo(x, 8); g.lineTo(x, y); g.stroke(); }
  g.globalAlpha = 1; g.textAlign = "center"; g.textBaseline = "middle"; g.font = '600 86px "Songti TC","Noto Serif TC","PMingLiU",serif';
  for (let i = 0; i < 24; i += 1) {
    const x = (i + 0.5) / 24 * 4096;
    g.save(); g.translate(x, 129);
    if (i % 2) g.fillText(BRANCHES[(i - 1) / 2], 0, 0);
    else { g.scale(3.9, 3.9); g.lineWidth = 1.5; g.translate(-12, -12); g.stroke(new Path2D(SIGNS[i / 2])); }
    g.restore();
  }
  return node;
}

function compile(gl, vertex, fragment) {
  const program = gl.createProgram();
  for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
    const shader = gl.createShader(type); gl.shaderSource(shader, source); gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(shader));
    gl.attachShader(program, shader);
  }
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program));
  const uniforms = {}; const attributes = {};
  for (let i = 0; i < gl.getProgramParameter(program, gl.ACTIVE_UNIFORMS); i += 1) { const { name } = gl.getActiveUniform(program, i); uniforms[name] = gl.getUniformLocation(program, name); }
  for (let i = 0; i < gl.getProgramParameter(program, gl.ACTIVE_ATTRIBUTES); i += 1) { const { name } = gl.getActiveAttrib(program, i); attributes[name] = gl.getAttribLocation(program, name); }
  return { program, uniforms, attributes };
}

export function mountPantheonOrb(target) {
  const surface = document.createElement("canvas");
  const gl = surface.getContext("webgl", { alpha: true, antialias: true, premultipliedAlpha: true, powerPreference: "low-power" });
  if (!gl) return false;
  let scene;
  try { scene = createScene(gl); } catch { return false; }

  const stage = document.createElement("div");
  stage.className = "pantheon-orb";
  stage.append(surface);
  stage.insertAdjacentHTML("beforeend", '<span class="pantheon-orb-hint" aria-hidden="true"><svg viewBox="0 0 48 16" width="48" height="16"><path d="M2 5C14 15 34 15 46 5M6.500 11.500L2 5L9.500 3.500M41.500 11.500L46 5L38.500 3.500" fill="none" stroke="currentColor" stroke-width="1.300" stroke-linecap="round" stroke-linejoin="round"/></svg></span>');
  target.classList.add("has-orb");
  target.append(stage);

  const still = window.matchMedia("(prefers-reduced-motion: reduce)");
  let orientation = multiply(spin([1, 0, 0], 0.42), spin([0, 1, 0], -0.5));
  let velocity = [0, 0, 0]; let light = [0, 0]; let lightGoal = [0, 0]; let grab = null;
  let visible = true; let request = 0; let previous = 0; let clock = 0;

  const resize = () => {
    const ratio = Math.min(window.devicePixelRatio || 1, 2); const size = Math.max(2, Math.round(surface.clientWidth * ratio));
    if (surface.width !== size) { surface.width = surface.height = size; }
  };
  const draw = (now) => {
    request = 0;
    const step = Math.min(0.05, previous ? (now - previous) / 1000 : 0.016); previous = now;
    const calm = still.matches;
    if (!calm) clock += step;
    const settled = calm ? 9 : clock;
    if (!grab) {
      // 放手後保有慣性，再慢慢回到自轉。
      const ease = 1 - Math.exp(-step / 1.5); const drift = calm ? [0, 0, 0] : [0.03, 0.17, 0];
      velocity = velocity.map((v, i) => v + (drift[i] - v) * ease);
    }
    const speed = Math.hypot(...velocity);
    if (speed > 1e-4 && !grab) orientation = multiply(spin(velocity.map((v) => v / speed), speed * step), orientation);
    const length = Math.hypot(...orientation); orientation = orientation.map((v) => v / length);
    const follow = 1 - Math.exp(-step / 0.22); light = light.map((v, i) => v + (lightGoal[i] - v) * follow);
    resize(); scene.render(orientation, light, settled);
    if (visible && !document.hidden && (!calm || grab || speed > 0.01)) request = requestAnimationFrame(draw);
  };
  const wake = () => { if (!request && visible && !document.hidden) { previous = 0; request = requestAnimationFrame(draw); } };

  new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; wake(); }, { rootMargin: "80px" }).observe(stage);
  new ResizeObserver(wake).observe(stage);
  document.addEventListener("visibilitychange", wake); still.addEventListener("change", wake);
  surface.addEventListener("webglcontextlost", (event) => { event.preventDefault(); visible = false; target.classList.remove("has-orb"); stage.remove(); });

  surface.addEventListener("pointerdown", (event) => {
    grab = { id: event.pointerId, x: event.clientX, y: event.clientY, time: event.timeStamp };
    velocity = [0, 0, 0]; surface.setPointerCapture(event.pointerId); stage.classList.add("is-held", "is-known"); wake();
  });
  window.addEventListener("pointermove", (event) => {
    const box = surface.getBoundingClientRect();
    lightGoal = [((event.clientX - box.left) / box.width - 0.5) * 1.5, (0.5 - (event.clientY - box.top) / box.height) * 1.5].map((v) => Math.max(-1.1, Math.min(1.1, v)));
    if (!grab || event.pointerId !== grab.id) return;
    const dx = event.clientX - grab.x; const dy = event.clientY - grab.y; const elapsed = Math.max(8, event.timeStamp - grab.time) / 1000;
    const turn = [dy, dx, 0].map((v) => v / box.width * 4.4); const amount = Math.hypot(...turn);
    if (amount) orientation = multiply(spin(turn.map((v) => v / amount), amount), orientation);
    velocity = velocity.map((v, i) => v * 0.6 + Math.max(-7, Math.min(7, turn[i] / elapsed)) * 0.4);
    grab = { id: grab.id, x: event.clientX, y: event.clientY, time: event.timeStamp };
  }, { passive: true });
  const release = (event) => { if (grab && event.pointerId === grab.id) { if (event.timeStamp - grab.time > 90) velocity = [0, 0, 0]; grab = null; stage.classList.remove("is-held"); wake(); } };
  surface.addEventListener("pointerup", release); surface.addEventListener("pointercancel", release);
  wake();
  return true;
}

function createScene(gl) {
  const ribbon = compile(gl, VERTEX, RIBBON); const core = compile(gl, VERTEX, CORE); const disc = compile(gl, VERTEX, DISC); const dust = compile(gl, DUST_VERTEX, DUST);
  const upload = ({ position, elements }) => {
    const vertices = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, vertices); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(position), gl.STATIC_DRAW);
    const indices = gl.createBuffer(); gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, indices); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(elements), gl.STATIC_DRAW);
    return { vertices, indices, count: elements.length };
  };
  const texture = (image) => {
    const id = gl.createTexture(); gl.bindTexture(gl.TEXTURE_2D, id); gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, image); gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR); gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    const sharp = gl.getExtension("EXT_texture_filter_anisotropic");
    if (sharp) gl.texParameterf(gl.TEXTURE_2D, sharp.TEXTURE_MAX_ANISOTROPY_EXT, Math.min(8, gl.getParameter(sharp.MAX_TEXTURE_MAX_ANISOTROPY_EXT)));
    return id;
  };
  const weave = weavePhases();
  const ribbons = AXES.map((_, i) => upload(ribbonGeometry(i, weave))); const ball = upload(sphereGeometry(0.36));
  const ring = upload(discGeometry(1.42, 1.66)); const ribbonMap = texture(ribbonTexture()); const ringMap = texture(discTexture());
  const specks = 190; const data = [];
  for (let i = 0; i < specks; i += 1) {
    const seed = (k) => { const v = Math.sin((i + 1) * k) * 43758.5453; return v - Math.floor(v); };
    const y = seed(12.9898) * 2 - 1; const a = seed(78.233) * TAU; const r = 1.25 + seed(37.719) * 1.05; const flat = Math.sqrt(1 - y * y);
    data.push(Math.cos(a) * flat * r, y * r, Math.sin(a) * flat * r, seed(94.673));
  }
  const dustBuffer = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, dustBuffer); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);

  const distance = 7.2; const fov = 2 * Math.atan(1.76 / distance); const focal = 1 / Math.tan(fov / 2); const near = 3; const far = 12;
  const projection = new Float32Array([focal, 0, 0, 0, 0, focal, 0, 0, 0, 0, (far + near) / (near - far), -1, 0, 0, 2 * far * near / (near - far), 0]);
  // 臨界阻尼：先快後慢、不回彈過頭。
  const arrive = (time, delay, pace) => { const t = Math.max(0, time - delay) * pace; return 1 - (1 + t) * Math.exp(-t); };

  const bind = (kit, mesh) => {
    gl.bindBuffer(gl.ARRAY_BUFFER, mesh.vertices); gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, mesh.indices);
    for (const [name, size, offset] of [["aPos", 3, 0], ["aNor", 3, 3], ["aTan", 3, 6], ["aUv", 4, 9]]) {
      const slot = kit.attributes[name]; if (slot === undefined) continue;
      gl.enableVertexAttribArray(slot); gl.vertexAttribPointer(slot, size, gl.FLOAT, false, 52, offset * 4);
    }
  };
  const common = (kit, rotation, key, time, alpha, scale) => {
    const u = kit.uniforms; gl.useProgram(kit.program); gl.uniformMatrix4fv(u.uProj, false, projection); gl.uniformMatrix3fv(u.uRot, false, rotation);
    gl.uniform1f(u.uDist, distance); if (u.uKey) gl.uniform3fv(u.uKey, key); if (u.uTime) gl.uniform1f(u.uTime, time % 97); if (u.uAlpha) gl.uniform1f(u.uAlpha, alpha); if (u.uScale) gl.uniform1f(u.uScale, scale);
  };
  const paint = (mesh) => gl.drawElements(gl.TRIANGLES, mesh.count, gl.UNSIGNED_SHORT, 0);

  return {
    render(orientation, light, time) {
      gl.viewport(0, 0, gl.drawingBufferWidth, gl.drawingBufferHeight); gl.clearColor(0, 0, 0, 0); gl.depthMask(true); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.enable(gl.DEPTH_TEST); gl.enable(gl.BLEND); gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      const key = normalize([-0.52 + light[0] * 0.75, 0.70 + light[1] * 0.6, 0.62]); const pulse = 0.82 + Math.sin(time * 0.9) * 0.14;
      const lit = arrive(time, 0.1, 3.2);
      common(core, matrix(orientation), key, time, Math.min(1, lit * 1.4), 0.55 + 0.45 * lit); gl.uniform1f(core.uniforms.uCore, pulse * lit); bind(core, ball); paint(ball);
      ribbons.forEach((mesh, i) => {
        const p = arrive(time, 0.25 + i * 0.13, 3.4); if (p < 0.004) return;
        const turn = multiply(orientation, spin(AXES[(i + 2) % 6], (1 - p) * 1.9));
        common(ribbon, matrix(turn), key, time, Math.min(1, p * 1.5), 1.42 - 0.42 * p); const u = ribbon.uniforms;
        gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, ribbonMap); gl.uniform1i(u.uTex, 0);
        gl.uniform3fv(u.uBase, COLORS[i][0]); gl.uniform3fv(u.uInlay, COLORS[i][1]); gl.uniform1f(u.uCore, pulse * lit); bind(ribbon, mesh); paint(mesh);
      });
      gl.depthMask(false);
      const reveal = arrive(time, 1.0, 2.0);
      const tilt = multiply(multiply(spin([0, 0, 1], -0.36 + light[0] * 0.05), spin([1, 0, 0], 0.34 - light[1] * 0.06)), spin([0, 1, 0], time * 0.045 + (1 - reveal) * 1.2));
      common(disc, matrix(tilt), key, time, reveal, 0.92 + 0.08 * reveal); gl.bindTexture(gl.TEXTURE_2D, ringMap); gl.uniform1i(disc.uniforms.uTex, 0); bind(disc, ring); paint(ring);
      common(dust, matrix(spin([0, 1, 0], light[0] * 0.12)), key, time, reveal, 1); gl.uniform1f(dust.uniforms.uPx, gl.drawingBufferWidth / 100);
      if (dust.uniforms.uTime) gl.uniform1f(dust.uniforms.uTime, time);
      gl.bindBuffer(gl.ARRAY_BUFFER, dustBuffer); gl.enableVertexAttribArray(dust.attributes.aDust); gl.vertexAttribPointer(dust.attributes.aDust, 4, gl.FLOAT, false, 16, 0); gl.drawArrays(gl.POINTS, 0, specks);
    },
  };
}
