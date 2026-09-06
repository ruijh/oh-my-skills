// 感知哈希（dhash 9x8 = 64bit）近重复去重
// 1) 过滤近黑帧  2) 时间序全局去重：与任一已保留帧汉明距离 < 阈值 → 重复，跳过
//
// 用法：在含 frames/ 的工作目录下执行
//   node <skill路径>/scripts/dedupe.js [framesDir] [slidesDir] [threshold]
// 目录参数缺省时：优先用当前工作目录的 frames/ 和 slides/，
// 若工作目录没有 frames/ 则回退到脚本所在目录（兼容把脚本复制进 frames 同级的旧用法）。
const fs = require("fs");
const path = require("path");
const { PNG } = require("pngjs");

const argFrames = process.argv[2];
const argKept = process.argv[3];

const CANDIDATES = [process.cwd(), __dirname];
const FRAMES = argFrames || CANDIDATES.map(d => path.join(d, "frames")).find(d => fs.existsSync(d)) || path.join(process.cwd(), "frames");
const KEPT = argKept || path.join(path.dirname(FRAMES), "slides");
if (!fs.existsSync(KEPT)) fs.mkdirSync(KEPT, { recursive: true });

const THRESHOLD = parseFloat(process.argv[4]) || 8;  // dhash 汉明距离阈值（64bit）
const BLACK_MEAN = 12;    // 平均亮度低于此视为黑帧
const BLACK_STD = 10;     // 且标准差低于此（纯色帧）

// 缩放到 9x8 灰度
function dhash(png) {
  const W = 9, H = 8;
  // 简单盒采样缩放
  const gray = new Float64Array(W * H);
  const { width, height, data } = png;
  for (let y = 0; y < H; y++) {
    for (let x = 0; x < W; x++) {
      const x0 = Math.floor(x * width / W), x1 = Math.max(x0 + 1, Math.floor((x + 1) * width / W));
      const y0 = Math.floor(y * height / H), y1 = Math.max(y0 + 1, Math.floor((y + 1) * height / H));
      let sum = 0, n = 0;
      for (let yy = y0; yy < y1; yy++) {
        for (let xx = x0; xx < x1; xx++) {
          const i = (yy * width + xx) * 4;
          sum += 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
          n++;
        }
      }
      gray[y * W + x] = sum / n;
    }
  }
  let hash = [];
  for (let y = 0; y < H; y++)
    for (let x = 0; x < W - 1; x++)
      hash.push(gray[y * W + x] < gray[y * W + x + 1] ? 1 : 0);
  return hash;
}

const hamming = (a, b) => { let d = 0; for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) d++; return d; };

// 全图亮度统计（下采样）
function stats(png) {
  const { width, height, data } = png;
  let sum = 0, sum2 = 0, n = 0;
  const step = Math.max(1, Math.floor((width * height) / 20000));
  for (let p = 0; p < width * height; p += step) {
    const i = p * 4;
    const g = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
    sum += g; sum2 += g * g; n++;
  }
  const mean = sum / n;
  const std = Math.sqrt(Math.max(0, sum2 / n - mean * mean));
  return { mean, std };
}

const files = fs.readdirSync(FRAMES).filter(f => /^t\d{5}\.png$/.test(f)).sort();

const kept = [];   // {file, hash}
const dropped = []; // {file, reason, similarTo}
const TINY_BYTES = 8 * 1024; // 小于 8KB 的 PNG 必然是纯色帧（黑屏/切页过渡）

for (const f of files) {
  const fpath = path.join(FRAMES, f);
  // 1) 廉价判据：极小的 PNG 直接按纯色帧丢弃，跳过解码
  if (fs.statSync(fpath).size < TINY_BYTES) { dropped.push({ f, reason: "tiny" }); continue; }
  const png = PNG.sync.read(fs.readFileSync(fpath));
  const { mean, std } = stats(png);
  if (mean < BLACK_MEAN && std < BLACK_STD) { dropped.push({ f, reason: "black" }); continue; }
  const h = dhash(png);
  let dupOf = null;
  for (const k of kept) {
    if (hamming(h, k.hash) < THRESHOLD) { dupOf = k.file; break; }
  }
  if (dupOf) {
    // 2) 保留末帧：逐条显示（bullet build）类幻灯片，重复序列应停在最终状态。
    //    仅当重复对象是紧邻的上一张保留帧时替换；若匹配到更早的帧（讲者翻回旧页）则照常丢弃。
    if (kept.length && kept[kept.length - 1].file === dupOf) {
      const prev = kept[kept.length - 1];
      fs.rmSync(path.join(KEPT, prev.file), { force: true });
      fs.copyFileSync(fpath, path.join(KEPT, f));
      prev.file = f; prev.hash = h;
      dropped.push({ f: prev.file, reason: "replaced-by-later", similarTo: f });
    } else {
      dropped.push({ f, reason: "dup", similarTo: dupOf });
    }
    continue;
  }
  kept.push({ file: f, hash: h });
  fs.copyFileSync(fpath, path.join(KEPT, f));
}

console.log("total:", files.length, "kept:", kept.length, "dropped:", dropped.length);
console.log("\n--- kept ---");
kept.forEach((k, i) => console.log(String(i + 1).padStart(3), k.file));
console.log("\n--- dropped (前40) ---");
dropped.slice(0, 40).forEach(d => console.log(d.f, "->", d.reason, d.similarTo || ""));
