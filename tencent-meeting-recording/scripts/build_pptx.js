// 图片型 PPTX：封面 + N 张去重截图（16:9 满幅）
//
// 用法：在含 slides/ 的工作目录下执行
//   node <skill路径>/scripts/build_pptx.js "<录制标题>" "<录制时间 YYYY-MM-DD HH:mm>" "<会议号>" [slidesDir] [outFile] [--force]
// 示例：
//   node build_pptx.js "<录制标题>" "<录制时间 YYYY-MM-DD HH:mm>" "<会议号>"
// slidesDir 缺省时优先用当前工作目录的 slides/，否则回退脚本所在目录。
// outFile 缺省为 "<录制标题>-录播截图.pptx"（输出到 slidesDir 的父目录）。
// 防覆盖：目标文件已存在时报错退出（避免静默覆盖历史交付物）；确认要覆盖时加 --force。
// 逐字稿备注：若 slidesDir 父目录存在 transcript.json（由录播页逐字稿面板抓取，
//   格式 [{t:秒, speaker, text}]），每页备注会附上该页展示期间的讲者发言。
const fs = require("fs");
const path = require("path");
const pptxgen = require("pptxgenjs");

const FORCE = process.argv.includes("--force");
const args = process.argv.slice(2).filter(a => a !== "--force");
const TITLE = args[0] || "会议录播截图";
const RECORDED_AT = args[1] || "";
const MEETING_ID = args[2] || "";
const argSlides = args[3];
const argOut = args[4];

const CANDIDATES = [process.cwd(), __dirname];
const KEPT = argSlides || CANDIDATES.map(d => path.join(d, "slides")).find(d => fs.existsSync(d)) || path.join(process.cwd(), "slides");
const OUT = argOut || path.join(path.dirname(KEPT), `${TITLE}-录播截图.pptx`);

if (fs.existsSync(OUT) && !FORCE) {
  console.error(`拒绝覆盖已存在的文件: ${OUT}`);
  console.error(`确认要覆盖时加 --force 参数重新执行。`);
  process.exit(1);
}

// 逐字稿（可选）
const transcriptPath = path.join(path.dirname(KEPT), "transcript.json");
const transcript = fs.existsSync(transcriptPath)
  ? JSON.parse(fs.readFileSync(transcriptPath, "utf-8"))
  : null;
if (transcript) console.log("transcript entries:", transcript.length);

const files = fs.readdirSync(KEPT).filter(f => f.endsWith(".png")).sort();
console.log("slides:", files.length);

const pres = new pptxgen();
pres.layout = "LAYOUT_WIDE"; // 13.33 x 7.5
pres.author = "ZCode";
pres.title = `${TITLE} - 录播截图`;

const BG = "0B1F3A", ACCENT = "3B82F6", TEXT = "FFFFFF", MUTED = "94A3B8";
const W = 13.33, H = 7.5;

// 封面
const cover = pres.addSlide();
cover.background = { color: BG };
cover.addText(TITLE, {
  x: 0.8, y: 2.6, w: W - 1.6, h: 1.2, margin: 0,
  fontSize: 44, bold: true, color: TEXT, fontFace: "微软雅黑",
});
const metaLine2 = [
  RECORDED_AT ? `录制时间：${RECORDED_AT}` : null,
  MEETING_ID ? `会议号 ${MEETING_ID}` : null,
].filter(Boolean).join(" · ");
cover.addText([
  { text: "会议录播逐页截图 · 共 " + files.length + " 页", options: { breakLine: true } },
  { text: metaLine2, options: {} },
], {
  x: 0.8, y: 3.9, w: W - 1.6, h: 1.0, margin: 0,
  fontSize: 18, color: MUTED, fontFace: "微软雅黑", paraSpaceAfter: 6,
});
cover.addShape(pres.shapes.RECTANGLE, {
  x: 0.8, y: 2.35, w: 0.9, h: 0.08, fill: { color: ACCENT }, line: { type: "none" },
});

// 图片页：满幅 + 时间点备注（+ 逐字稿，若有）
const fmt = (t) => {
  const m = Math.floor(t / 60), s = t % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
};
const times = files.map(f => parseInt(f.slice(1, 6), 10));
for (let i = 0; i < files.length; i++) {
  const f = files[i], t = times[i];
  const nextT = times[i + 1] || Infinity;
  const slide = pres.addSlide();
  slide.background = { color: "000000" };
  slide.addImage({ path: path.join(KEPT, f), x: 0, y: 0, w: W, h: H });
  let notes = "录播时间点 " + fmt(t);
  if (transcript) {
    const spoken = transcript.filter(e => e.t >= t && e.t < nextT && e.text && e.text.trim())
      .map(e => `${e.speaker || "?"}: ${e.text.trim()}`)
      .join("\n");
    if (spoken) notes += "\n\n—— 本页展示期间 ——\n" + spoken;
  }
  slide.addNotes(notes);
}

pres.writeFile({ fileName: OUT }).then(() => {
  const kb = Math.round(fs.statSync(OUT).size / 1024);
  console.log("written:", OUT, kb + " KB");
});
