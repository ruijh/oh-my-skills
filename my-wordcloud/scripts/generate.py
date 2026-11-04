#!/usr/bin/env python3
"""Rounded CJK word clouds: deterministic glyph packing and portable vector export."""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
from collections import Counter
from dataclasses import dataclass
import html
import io
import json
import math
from pathlib import Path
import random
import re
import sys

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont
from scipy.ndimage import binary_dilation
from scipy.signal import fftconvolve
from scipy.spatial import ConvexHull
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.ttLib import TTFont

PALETTES = {
    'reference': ['#193d49', '#b32f31', '#193d49', '#3a7772', '#9a7b40', '#6c7476'],
    'fresh': ['#5687f5', '#a369e8', '#6ecbe5', '#69cf73', '#ffc729', '#ffaa39', '#ff6b65', '#f78fc4', '#2ea8a4', '#4865e9'],
    'warm': ['#e66d57', '#f2a33a', '#cc6382', '#e6bb48', '#a67698', '#cf7450'],
    'ocean': ['#386bd2', '#4b9ce2', '#26a4ae', '#65bad2', '#7773d0', '#286983'],
    'ink': ['#233c4b', '#466473', '#738a92', '#9ba9a9'],
}
STYLES = {
    'reference': dict(width=1800, height=760, margin=.025, vertical_ratio=.18,
                      min_font=25, max_font=170, weight_power=.55,
                      palette='reference', background='#fcfbf8', font_style='bold', vertical_mode='stacked'),
    'fresh': dict(palette='fresh', font_style='sans'),
    'warm': dict(palette='warm', font_style='serif'),
    'ocean': dict(palette='ocean', font_style='sans'),
    'ink': dict(palette='ink', font_style='kai'),
}
FONT_CANDIDATES = {
    'bold': ['C:/Windows/Fonts/msyhbd.ttc', '/System/Library/Fonts/STHeiti Medium.ttc', '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'],
    'sans': ['C:/Windows/Fonts/msyh.ttc', '/System/Library/Fonts/PingFang.ttc', '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'],
    'serif': ['C:/Windows/Fonts/simsun.ttc', '/System/Library/Fonts/Songti.ttc', '/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc'],
    'kai': ['C:/Windows/Fonts/simkai.ttf', '/System/Library/Fonts/Supplemental/Kaiti.ttc'],
    'fangsong': ['C:/Windows/Fonts/simfang.ttf', '/System/Library/Fonts/Supplemental/STFangsong.ttf'],
}


def apply_style(args):
    defaults = dict(width=1200, height=1000, margin=.07, vertical_ratio=.28,
                    min_font=None, max_font=None, weight_power=.65,
                    palette='fresh', background='#ffffff', font_style='sans', vertical_mode='rotated')
    defaults.update(STYLES[args.style])
    for key, value in defaults.items():
        if getattr(args, key) is None:
            setattr(args, key, value)
    return args
STOPWORDS = set('的 了 和 与 及 或 是 在 有 为 对 将 把 被 等 也 都 而 以 于 中 上 下 从 到 所 并 这 那 一个 我们 你们 他们 可以 进行 通过 以及 其中 相关 需要 the a an and or of to in on at for with by is are was were be been this that these those it as from not we you they'.split())


@dataclass
class Term:
    word: str
    weight: float
    color: str | None = None


def color_value(value: str) -> str:
    try:
        rgb = ImageColor.getrgb(str(value))
    except (ValueError, TypeError) as exc:
        raise ValueError(f'无效颜色：{value!r}；使用 #RRGGBB。') from exc
    if len(rgb) != 3:
        raise ValueError('颜色需为不透明 RGB；透明背景请用 --transparent。')
    return '#%02x%02x%02x' % rgb


def normalize(rows: list, warnings: list[str]) -> list[Term]:
    merged: dict[str, Term] = {}
    for index, row in enumerate(rows, 1):
        if isinstance(row, str):
            row = {'word': row, 'weight': 1}
        if not isinstance(row, dict):
            raise ValueError(f'第 {index} 项不是字符串或词语对象。')
        word = str(row.get('word', '')).strip()
        if not word or any(ord(ch) < 32 for ch in word):
            raise ValueError(f'第 {index} 项词语为空或含控制字符。')
        if len(word) > 100:
            raise ValueError(f'词语过长（最多 100 字符）：{word[:30]}')
        raw = row.get('weight', 1)
        if isinstance(raw, bool):
            raise ValueError(f'{word} 的权重必须是正数。')
        try:
            weight = float(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(f'{word} 的权重不是数字：{raw!r}') from exc
        if not math.isfinite(weight) or weight <= 0:
            raise ValueError(f'{word} 的权重必须是有限正数。')
        color = color_value(row['color']) if row.get('color') else None
        if word in merged:
            term = merged[word]
            term.weight += weight
            if not math.isfinite(term.weight):
                raise ValueError(f'{word} 合并后的权重溢出。')
            if color and term.color and color != term.color:
                warnings.append(f'{word} 的颜色冲突，保留第一次指定颜色 {term.color}。')
            term.color = term.color or color
        else:
            merged[word] = Term(word, weight, color)
    if not merged:
        raise ValueError('没有可用词语。')
    return sorted(merged.values(), key=lambda t: (-t.weight, t.word))


def read_input(args, warnings):
    path = Path(args.input)
    content = path.read_text(encoding='utf-8-sig')
    label = '输入权重（来源未声明）'
    if args.input_mode == 'mentions':
        if not args.keywords:
            raise ValueError('mentions 模式需要 --keywords 指定筛选后的词表。')
        rows = keyword_rows(args.keywords)
        names = list(dict.fromkeys([r['word'] for r in rows] + keyword_names(args.core_terms)))
        colors = {r['word']: r.get('color') for r in rows}
        counts = {word: content.count(word) for word in names}
        missing = [word for word, count in counts.items() if not count]
        if missing:
            raise ValueError('关键词未在统计正文中出现：' + '、'.join(missing))
        rows = [{'word': word, 'weight': count, 'color': colors.get(word)} for word, count in counts.items()]
        label = '正文全部提及次数（精确、区分大小写、非重叠字符串匹配，包含复合词）'
    elif args.input_mode == 'text':
        stop = set(STOPWORDS)
        if args.stopwords:
            stop.update(w.strip().lower() for w in Path(args.stopwords).read_text(encoding='utf-8-sig').splitlines() if w.strip())
        core = set(keyword_names(args.core_terms))
        if core & stop:
            raise ValueError('核心词与停用词冲突：' + '、'.join(sorted(core & stop)))
        if re.search(r'[\u3400-\u9fff]', content):
            try:
                import jieba
            except ImportError as exc:
                raise ValueError('中文原文分词需要 jieba：运行 python -m pip install jieba，或提供已分好的词表。') from exc
            jieba.setLogLevel(40)
            tokenizer = jieba.Tokenizer()
            if args.terms:
                for term in Path(args.terms).read_text(encoding='utf-8-sig').splitlines():
                    if term.strip():
                        tokenizer.add_word(term.strip(), freq=1000000)
            for term in core:
                tokenizer.add_word(term, freq=1000000)
            tokens = tokenizer.cut(content, HMM=False)
        else:
            tokens = re.findall(r"[A-Za-z][A-Za-z0-9'_-]*", content)
        counts = Counter(t.lower().strip() for t in tokens if len(t.strip()) >= args.min_token_length and re.search(r'[\w\u3400-\u9fff]', t) and not t.strip().isdigit() and t.lower().strip() not in stop)
        rows = [{'word': w, 'weight': n} for w, n in counts.items()]
        label = '原文分词计数（非子串计数）'
    elif path.suffix.lower() == '.json':
        data = json.loads(content)
        if isinstance(data, dict) and isinstance(data.get('words'), list):
            rows = data['words']
            label = str(data.get('weight_label', label))
            if not args.core_terms:
                embedded = data.get('core_terms', [])
                if not isinstance(embedded, list) or any(not isinstance(w, str) or not w.strip() for w in embedded):
                    raise ValueError('JSON core_terms 需要非空词语字符串数组。')
                args.embedded_core = [w.strip() for w in embedded]
        elif isinstance(data, dict):
            rows = [{'word': w, 'weight': n} for w, n in data.items()]
        elif isinstance(data, list):
            rows = data
        else:
            raise ValueError('JSON 需要词语数组、词语到权重的映射或包含 words 数组的对象。')
    elif path.suffix.lower() in ('.csv', '.tsv'):
        reader = csv.DictReader(io.StringIO(content), delimiter='\t' if path.suffix.lower() == '.tsv' else ',')
        aliases = {'词语': 'word', '关键词': 'word', '权重': 'weight', '词频': 'weight', '颜色': 'color', 'count': 'weight', 'frequency': 'weight'}
        fields = [aliases.get(str(k).strip().lower(), str(k).strip().lower()) for k in (reader.fieldnames or [])]
        if 'word' not in fields:
            raise ValueError('CSV/TSV 需要 word 或“词语”/“关键词”表头。')
        rows = []
        for row in reader:
            normalized = {aliases.get(str(k).strip().lower(), str(k).strip().lower()): v for k, v in row.items()}
            if not normalized.get('weight'):
                normalized['weight'] = 1
            rows.append(normalized)
    else:
        rows = []
        for line in content.splitlines():
            if line.strip():
                parts = line.strip().split('\t')
                if len(parts) > 3:
                    raise ValueError('TXT 每行最多三列：词语、权重、颜色（Tab 分隔）。')
                rows.append({'word': parts[0], 'weight': parts[1] if len(parts) > 1 else 1, 'color': parts[2] if len(parts) > 2 else None})
    return normalize(rows, warnings), args.weight_label or label


def keyword_rows(filename):
    """Read keyword identity/color, deliberately ignoring existing numeric weights."""
    path = Path(filename)
    content = path.read_text(encoding='utf-8-sig')
    if path.suffix.lower() == '.json':
        data = json.loads(content)
        data = data['words'] if isinstance(data, dict) and isinstance(data.get('words'), list) else data
        rows = list(data) if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ValueError('关键词 JSON 需要词语数组或词语映射。')
    elif path.suffix.lower() in ('.csv', '.tsv'):
        rows = []
        for row in csv.DictReader(io.StringIO(content), delimiter='\t' if path.suffix.lower() == '.tsv' else ','):
            word = row.get('word', row.get('关键词', row.get('词语')))
            if word is None:
                raise ValueError('关键词 CSV 需要 word、关键词或词语表头。')
            rows.append({'word': word, 'color': row.get('color', row.get('颜色'))})
    else:
        rows = [line.split('\t')[0].strip() for line in content.splitlines() if line.strip()]
    normalized = [{'word': row, 'weight': 1} if isinstance(row, str)
                  else dict(row, weight=1) for row in rows]
    return [vars(term) for term in normalize(normalized, [])]


def keyword_names(filename):
    return [row['word'] for row in keyword_rows(filename)] if filename else []


def core_names(args):
    return keyword_names(args.core_terms) if args.core_terms else getattr(args, 'embedded_core', [])


def select_terms(all_terms, args, warnings):
    core = set(core_names(args))
    by_word = {term.word: term for term in all_terms}
    missing = core - by_word.keys()
    if missing:
        raise ValueError('核心词缺少可用权重或未计入：' + '、'.join(sorted(missing)))
    if len(core) > args.max_words:
        raise ValueError('核心词数量超过 max-words，请增大上限。')
    pairs = [{'shorter': a.word, 'longer': b.word} for a in all_terms for b in all_terms
             if a.word != b.word and a.word in b.word]
    if pairs and args.containment == 'error':
        raise ValueError('词表存在包含关系：' + '；'.join(p['shorter']+' / '+p['longer'] for p in pairs))
    removed = set()
    if args.containment == 'prefer-core':
        for pair in pairs:
            a, b = pair['shorter'], pair['longer']
            if a in core and b not in core:
                removed.add(b)
            elif b in core and a not in core:
                removed.add(a)
    remaining = [t for t in all_terms if t.word not in removed]
    unresolved = [p for p in pairs if p['shorter'] not in removed and p['longer'] not in removed]
    if unresolved:
        warnings.append(f'{len(unresolved)} 对包含关系保留，见 analysis.json；未自动推断同义或累加频次。')
    reserved = [t for t in remaining if t.word in core]
    selected = reserved + [t for t in remaining if t.word not in core][:args.max_words-len(reserved)]
    selected.sort(key=lambda t: (-t.weight, t.word))
    selected_names = {t.word for t in selected}
    omitted = [{'word': t.word, 'weight': t.weight,
                'reason': '包含去重：优先保留核心词' if t.word in removed else '超过 max-words'}
               for t in all_terms if t.word not in selected_names]
    return selected, omitted, {'core_terms': sorted(core), 'containment_policy': args.containment,
                               'containment_pairs': pairs, 'unresolved_pairs': unresolved,
                               'removed_for_containment': sorted(removed)}


def load_font(args, terms):
    candidates = [args.font] if args.font else FONT_CANDIDATES[args.font_style] + [
        'C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/NotoSansSC-VF.ttf',
        'C:/Windows/Fonts/simhei.ttf', '/System/Library/Fonts/PingFang.ttc',
        '/System/Library/Fonts/STHeiti Light.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    ]
    required = {c for t in terms for c in t.word if not c.isspace()}
    failures = []
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        try:
            font = TTFont(candidate, fontNumber=args.font_index)
            cmap = font.getBestCmap() or {}
            missing = sorted(c for c in required if ord(c) not in cmap)
            if missing:
                failures.append(f'{Path(candidate).name} 缺少字形：{"".join(missing[:20])}')
                font.close()
                continue
            return str(Path(candidate).resolve()), font
        except Exception as exc:
            failures.append(f'{candidate}: {exc}')
    raise ValueError('找不到支持全部词语的字体。用 --font 指定中文 TTF/OTF/TTC。' + '；'.join(failures))


def glyph_tile(word, size, font_path, font_index, stacked=False):
    font = ImageFont.truetype(font_path, size, index=font_index, layout_engine=ImageFont.Layout.BASIC)
    advances, positions, boxes, cursor = [], [], [], 0.0
    for char in word:
        advances.append(cursor)
        x, y = (0, cursor) if stacked else (cursor, 0)
        positions.append((x, y))
        left, top, right, bottom = font.getbbox(char, anchor='ls')
        boxes.append((x + left, y + top, x + right, y + bottom))
        cursor += size * 1.02 if stacked else font.getlength(char)
    left = math.floor(min(b[0] for b in boxes))
    top = math.floor(min(b[1] for b in boxes))
    right = math.ceil(max(b[2] for b in boxes))
    bottom = math.ceil(max(b[3] for b in boxes))
    tile = Image.new('L', (max(1, right-left), max(1, bottom-top)))
    draw = ImageDraw.Draw(tile)
    glyph_positions = [(x-left, y-top) for x, y in positions]
    for char, xy in zip(word, glyph_positions):
        draw.text(xy, char, font=font, anchor='ls', fill=255)
    return tile, {'left': left, 'top': top, 'advances': advances, 'glyph_positions': glyph_positions,
                  'raw_width': tile.width, 'raw_height': tile.height}


def make_boundary(width, height, args):
    yy, xx = np.mgrid[:height, :width]
    rx, ry = width*(.5-args.margin), height*(.5-args.margin)
    if args.shape == 'circle':
        rx = ry = min(rx, ry)
    xn, yn = (xx+.5-width/2)/rx, (yy+.5-height/2)/ry
    radius = np.sqrt(xn*xn+yn*yn)
    limit = 1.0
    if args.shape == 'organic':
        angle = np.arctan2(yn, xn)
        limit = .95 + .028*np.cos(3*angle+.4) + .018*np.sin(5*angle)
    return radius <= limit, xn, yn


def word_envelope(ink):
    """Protect the interior of a whole word, retaining its tapered outer contour."""
    yy, xx = np.where(ink)
    if len(xx) < 3 or np.ptp(xx) == 0 or np.ptp(yy) == 0:
        return ink
    points = np.column_stack((xx, yy))
    hull = ConvexHull(points)
    envelope = Image.new('L', (ink.shape[1], ink.shape[0]))
    ImageDraw.Draw(envelope).polygon([tuple(map(int, p)) for p in points[hull.vertices]], fill=255)
    return (np.asarray(envelope) > 0) | ink


def pack(terms, args, font_path, warnings):
    ratio = min(1.0, (1000 if args.style == 'reference' else 800)/max(args.width, args.height))
    width, height = round(args.width*ratio), round(args.height*ratio)
    inside, xn, yn = make_boundary(width, height, args)
    blocked = ~inside
    rng = random.Random(args.seed)
    noise = np.random.default_rng(args.seed).uniform(0, .018, (height, width)).astype(np.float32)
    radial = (xn*xn+yn*yn).astype(np.float32)+noise
    min_size = max(1, math.ceil((args.min_font or min(args.width, args.height)*.022)*ratio))
    max_size = max(1, math.floor((args.max_font or min(args.width, args.height)*.22)*ratio))
    if min_size > max_size:
        if args.min_font is not None and args.max_font is not None:
            raise ValueError('字号范围在布局网格取整后为空，请扩大 min-font 与 max-font 的间隔。')
        if args.max_font is not None:
            min_size = max_size
        else:
            max_size = min_size
    gap = max(1, math.ceil(args.gap*ratio)) if args.gap else 0
    records, tiles, omitted = [], [], []
    core = set(core_names(args))
    ranked = {t.word: i for i, t in enumerate(terms)}
    placement_order = sorted(terms, key=lambda t: (t.word not in core, -t.weight, t.word))
    largest = max(t.weight for t in terms)
    for term in placement_order:
        i = ranked[term.word]
        desired = max(min_size, round(max_size*(term.weight/largest)**args.weight_power))
        preferred = rng.random() < args.vertical_ratio
        if i < 2 and args.vertical_ratio < 1:
            preferred = False
        if args.style == 'reference' and i < min(22, len(terms)//2) and args.vertical_ratio < 1:
            preferred = False
        orientations = [preferred] if args.vertical_ratio in (0, 1) else [preferred, not preferred]
        placed = False
        sizes = []
        size = desired
        while size >= min_size:
            sizes.append(size)
            size = min(size-1, math.floor(size*.92))
        if min_size not in sizes:
            sizes.append(min_size)
        for size in sizes:
            for vertical in orientations:
                stacked = vertical and args.vertical_mode == 'stacked'
                original, metrics = glyph_tile(term.word, size, font_path, args.font_index, stacked)
                rotated = vertical and not stacked
                tile = original.transpose(Image.Transpose.ROTATE_90) if rotated else original
                ink = np.asarray(tile) > 8
                # Keep small words out of the open strokes of large CJK characters.
                solid = word_envelope(ink)
                h, w = solid.shape
                if h >= height or w >= width or not ink.any():
                    continue
                hits = fftconvolve(blocked.astype(np.float32), solid[::-1, ::-1].astype(np.float32), mode='valid')
                yy, xx = np.where(hits < .5)
                if not len(xx):
                    continue
                scores = radial[np.minimum(yy+h//2, height-1), np.minimum(xx+w//2, width-1)]
                if stacked:
                    scores = scores + .5*np.maximum(0, .67-np.abs(xn[yy+h//2, xx+w//2]))
                best = int(scores.argmin())
                x, y = int(xx[best]), int(yy[best])
                word_mask = np.zeros_like(blocked)
                word_mask[y:y+h, x:x+w] = solid
                if gap:
                    word_mask = binary_dilation(word_mask, iterations=gap)
                blocked |= word_mask
                color = term.color or PALETTES[args.palette][i % len(PALETTES[args.palette])]
                if args.colors and not term.color:
                    color = args.colors[i % len(args.colors)]
                records.append({'word': term.word, 'weight': term.weight, 'core': term.word in core,
                                'color': color, 'x': x, 'y': y, 'width': w, 'height': h,
                                'target_font_size': desired, 'font_size': size,
                                'orientation': 'stacked' if stacked else 'rotated' if rotated else 'horizontal',
                                'rotation': -90 if rotated else 0, **metrics})
                tiles.append(tile)
                placed = True
                break
            if placed:
                break
        if not placed:
            omitted.append({'word': term.word, 'weight': term.weight, 'reason': '在最小字号下仍无法放入轮廓'})
    if not records:
        raise ValueError('所有词都无法放入画布；请增大画布或降低 --min-font。')
    if len(records) < 12:
        warnings.append('词语较少，轮廓可能较稀疏；没有重复词语补满。')
    return records, tiles, omitted, inside, ratio


def validate_layout(records, tiles, inside):
    occupied = np.zeros_like(inside)
    overlap = outside = 0
    for record, tile in zip(records, tiles):
        mask = np.asarray(tile) > 8
        x, y, w, h = (record[k] for k in ('x', 'y', 'width', 'height'))
        region = occupied[y:y+h, x:x+w]
        overlap += int(np.count_nonzero(region & mask))
        outside += int(np.count_nonzero(mask & ~inside[y:y+h, x:x+w]))
        region |= mask
    if overlap or outside:
        raise RuntimeError(f'排版校验失败：重叠像素 {overlap}，越界像素 {outside}。')
    ys, xs = np.where(occupied)
    return {'overlap_pixels': overlap, 'outside_pixels': outside, 'ink_coverage': round(float(occupied.sum()/inside.sum()), 4), 'bounds': [int(xs.min()), int(ys.min()), int(xs.max()+1), int(ys.max()+1)]}


def render_png(records, args, font_path, ratio):
    factor = args.scale/ratio
    background = (0, 0, 0, 0) if args.transparent else (*ImageColor.getrgb(args.background), 255)
    canvas = Image.new('RGBA', (round(args.width*args.scale), round(args.height*args.scale)), background)
    for record in records:
        font = ImageFont.truetype(font_path, max(1, round(record['font_size']*factor)), index=args.font_index, layout_engine=ImageFont.Layout.BASIC)
        # Use the exact layout metrics, with two extra transparent pixels for raster hinting.
        padding = 2
        mask = Image.new('L', (math.ceil(record['raw_width']*factor)+padding*2, math.ceil(record['raw_height']*factor)+padding*2))
        draw = ImageDraw.Draw(mask)
        for ch, (x, y) in zip(record['word'], record['glyph_positions']):
            draw.text((x*factor+padding, y*factor+padding), ch, font=font, anchor='ls', fill=255)
        if record['rotation']:
            mask = mask.transpose(Image.Transpose.ROTATE_90)
        tile = Image.new('RGBA', mask.size, record['color'])
        tile.putalpha(mask)
        canvas.alpha_composite(tile, (round(record['x']*factor)-padding, round(record['y']*factor)-padding))
    return canvas


def render_svg(records, args, font, ratio, label):
    glyph_set = font.getGlyphSet()
    cmap = font.getBestCmap()
    units = font['head'].unitsPerEm
    defs = []
    for char in sorted({c for record in records for c in record['word'] if not c.isspace()}):
        pen = SVGPathPen(glyph_set)
        glyph_set[cmap[ord(char)]].draw(pen)
        defs.append(f'<path id="g{ord(char):x}" d="{pen.getCommands()}"/>')
    content = []
    if not args.transparent:
        content.append(f'<rect width="100%" height="100%" fill="{args.background}"/>')
    content.append(f'<g transform="scale({1/ratio:.8f})">')
    for r in records:
        transform = f'translate({r["x"]},{r["y"]})'
        if r['rotation']:
            transform += f' translate(0,{r["raw_width"]}) rotate(-90)'
        content.append(f'<g transform="{transform}" fill="{r["color"]}"><title>{html.escape(r["word"])} · {r["weight"]:g}</title>')
        scale = r['font_size']/units
        for char, (x, y) in zip(r['word'], r['glyph_positions']):
            if not char.isspace():
                content.append(f'<use href="#g{ord(char):x}" transform="translate({x:.4f},{y:.4f}) scale({scale:.8f},{-scale:.8f})"/>')
        content.append('</g>')
    content.append('</g>')
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{args.width}" height="{args.height}" viewBox="0 0 {args.width} {args.height}" role="img" aria-labelledby="title desc"><title id="title">{html.escape(args.title)}</title><desc id="desc">{html.escape(label)}；圆润词云，{len(records)} 个词。文字已转为矢量路径。</desc><defs>{"".join(defs)}</defs>{"".join(content)}</svg>'


def data_uri(mime, data):
    if isinstance(data, str):
        data = data.encode('utf-8')
    return f'data:{mime};base64,'+base64.b64encode(data).decode('ascii')


def render_html(args, svg, png_bytes, records, label, omitted, words_json):
    title = html.escape(args.title)
    png = data_uri('image/png', png_bytes)
    vector = data_uri('image/svg+xml', svg)
    data = data_uri('application/json', words_json)
    rows = ''.join(f'<tr><td>{html.escape(r["word"])}</td><td>{r["weight"]:g}</td><td><span style="background:{r["color"]}"></span>{r["color"]}</td></tr>' for r in records)
    omission = f' · {len(omitted)} 个词未展示，详见布局 JSON' if omitted else ''
    return f'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
*{{box-sizing:border-box}}body{{margin:0;padding:36px 24px;background:#f4f5f8;color:#293341;font-family:"Microsoft YaHei",system-ui,sans-serif}}main{{max-width:1080px;margin:auto}}header{{display:flex;align-items:end;justify-content:space-between;gap:24px;flex-wrap:wrap;margin-bottom:22px}}h1{{font-size:26px;font-weight:600;margin:0 0 9px}}p{{font-size:13px;color:#697381;margin:0;line-height:1.8}}nav{{display:flex;gap:8px;flex-wrap:wrap}}a,button,select{{font:inherit;font-size:13px;border:1px solid #dce0e7;background:white;color:#344257;border-radius:8px;padding:10px 14px;text-decoration:none}}a:focus-visible,select:focus-visible{{outline:3px solid #82aafa}}.stage{{border-radius:20px;background:white;overflow:hidden;box-shadow:0 12px 50px #23344908;transition:background .2s}}.stage[data-bg="dark"]{{background:#182333}}.stage[data-bg="checker"]{{background:conic-gradient(#e8ebee 25%,white 0 50%,#e8ebee 0 75%,white 0) 0 0/24px 24px}}img{{display:block;width:100%;height:auto}}footer{{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-top:16px}}label{{font-size:13px}}details{{margin:24px 0;background:#fff;padding:18px 22px;border-radius:12px}}summary{{cursor:pointer;font-size:14px}}table{{border-collapse:collapse;width:100%;margin-top:16px;font-size:13px}}th,td{{text-align:left;border-bottom:1px solid #eef0f4;padding:10px}}td span{{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px}}@media(max-width:600px){{body{{padding:22px 12px}}h1{{font-size:23px}}footer{{align-items:start;flex-direction:column}}}}
</style><main><header><div><h1>{title}</h1><p>{len(records)} 个词 · {html.escape(label)}{omission}</p></div><nav aria-label="下载"><a href="{png}" download="wordcloud.png">下载 PNG</a><a href="{vector}" download="wordcloud.svg">下载 SVG</a><a href="{data}" download="words.json">下载词表</a></nav></header><div class="stage" data-bg="light"><img src="{png}" alt="{title}" width="{args.width}" height="{args.height}"></div><footer><p>{round(args.width*args.scale)} × {round(args.height*args.scale)} px · {'透明背景' if args.transparent else '有底色'} · SVG 为可缩放文字轮廓</p><label>预览背景 <select id="bg"><option value="light">浅色</option><option value="dark">深色</option><option value="checker">透明棋盘</option></select></label></footer><details><summary>查看词语与权重</summary><table><thead><tr><th>词语</th><th>权重</th><th>颜色</th></tr></thead><tbody>{rows}</tbody></table></details></main><script>document.querySelector('#bg').addEventListener('change',e=>document.querySelector('.stage').dataset.bg=e.target.value);</script></html>'''


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input', required=True, help='UTF-8 JSON/CSV/TSV/TXT input')
    p.add_argument('--output', required=True, help='Output prefix, e.g. results/cloud')
    p.add_argument('--input-mode', choices=['words', 'text', 'mentions'], default='words')
    p.add_argument('--keywords', help='mentions 模式的最终关键词文件（TXT/JSON/CSV/TSV）；重算权重')
    p.add_argument('--core-terms', help='必须保留的核心词文件（同关键词格式）')
    p.add_argument('--containment', choices=['report', 'error', 'prefer-core'], default='report')
    p.add_argument('--style', choices=list(STYLES), default='reference')
    p.add_argument('--font-style', choices=list(FONT_CANDIDATES))
    p.add_argument('--vertical-mode', choices=['stacked', 'rotated'])
    p.add_argument('--source-url', help='统计正文的来源网址，仅记录，不自动抓取')
    p.add_argument('--scope', help='统计正文的范围及排除项说明')
    p.add_argument('--title', default='my-wordcloud')
    p.add_argument('--weight-label')
    p.add_argument('--width', type=int)
    p.add_argument('--height', type=int)
    p.add_argument('--scale', type=float, default=2)
    p.add_argument('--shape', choices=['oval', 'circle', 'organic'], default='oval')
    p.add_argument('--margin', type=float)
    p.add_argument('--vertical-ratio', type=float)
    p.add_argument('--min-font', type=float)
    p.add_argument('--max-font', type=float)
    p.add_argument('--gap', type=float, default=3)
    p.add_argument('--weight-power', type=float)
    p.add_argument('--max-words', type=int, default=100)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--palette', choices=list(PALETTES))
    p.add_argument('--colors', help='Comma-separated RGB hex colors')
    p.add_argument('--background')
    p.add_argument('--transparent', action='store_true')
    p.add_argument('--font')
    p.add_argument('--font-index', type=int, default=0)
    p.add_argument('--terms', help='One custom CJK token per line (text mode)')
    p.add_argument('--stopwords', help='One extra stopword per line (text mode)')
    p.add_argument('--min-token-length', type=int, default=2)
    return p


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    parser = build_parser()
    args = apply_style(parser.parse_args(argv))
    try:
        if min(args.width, args.height) < 240 or max(args.width, args.height) > 8000:
            raise ValueError('width/height 必须在 240–8000 之间。')
        if not math.isfinite(args.scale) or not .25 <= args.scale <= 4 or args.width*args.height*args.scale**2 > 64000000:
            raise ValueError('scale 必须为 0.25–4，且 PNG 不超过 6400 万像素。')
        if not 0 <= args.vertical_ratio <= 1 or not 0 <= args.margin < .4:
            raise ValueError('vertical-ratio 需为 0–1，margin 需为 0–0.4（不含 0.4）。')
        if not 1 <= args.max_words <= 500 or not 0 <= args.gap <= 100 or not 0 < args.weight_power <= 3:
            raise ValueError('max-words 需为 1–500，gap 需为 0–100，weight-power 需为 0–3（不含 0）。')
        for size in (args.min_font, args.max_font):
            if size is not None and (not math.isfinite(size) or size < 1 or size > max(args.width, args.height)):
                raise ValueError('字体尺寸需为正数且不超过画布最大边长。')
        if args.min_font and args.max_font and args.min_font > args.max_font:
            raise ValueError('min-font 不得大于 max-font。')
        if args.seed < 0 or args.font_index < 0 or args.min_token_length < 1:
            raise ValueError('seed/font-index 不能为负，min-token-length 至少为 1。')
        prefix = Path(args.output).resolve()
        source_path = Path(args.input).resolve()
        suffixes = ('.png', '.svg', '.html', '.layout.json', '.words.json', '.analysis.json', '.counts.csv')
        inputs = {Path(value).resolve() for value in (args.input, args.keywords, args.core_terms, args.terms, args.stopwords) if value}
        if any(Path(str(prefix)+suffix) in inputs for suffix in suffixes):
            raise ValueError('输出路径不能覆盖输入文件。')
        args.background = color_value(args.background)
        if args.colors:
            args.colors = [color_value(c.strip()) for c in args.colors.split(',')]
        warnings = []
        all_terms, label = read_input(args, warnings)
        terms, omitted, analysis = select_terms(all_terms, args, warnings)
        font_path, vector_font = load_font(args, terms)
        if not args.font and font_path.replace('\\', '/') not in FONT_CANDIDATES[args.font_style]:
            warnings.append(f'未找到完整支持字形的 {args.font_style} 字体，已回退为 {font_path}。')
        records, tiles, missed, inside, ratio = pack(terms, args, font_path, warnings)
        core = set(analysis['core_terms'])
        original_max = args.max_font
        retries = 0
        while any(t['word'] in core for t in missed) and retries < 6:
            args.max_font = (args.max_font or min(args.width, args.height)*.22)*.88
            if args.min_font and args.max_font < args.min_font:
                break
            records, tiles, missed, inside, ratio = pack(terms, args, font_path, warnings)
            retries += 1
        if any(t['word'] in core for t in missed):
            vector_font.close()
            raise ValueError('核心词无法在最小字号下完整排入；请增大画布或降低字号：' + '、'.join(t['word'] for t in missed if t['word'] in core))
        analysis['layout_retries'] = retries
        analysis['requested_max_font'] = original_max
        omitted.extend(missed)
        quality = validate_layout(records, tiles, inside)
        if omitted:
            warnings.append(f'{len(omitted)} 个词未展示，见 omitted。')
        png = render_png(records, args, font_path, ratio)
        svg = render_svg(records, args, vector_font, ratio, label)
        font_name = vector_font['name'].getDebugName(1)
        vector_font.close()
        buffer = io.BytesIO()
        png.save(buffer, format='PNG', dpi=(144*args.scale, 144*args.scale))
        png_bytes = buffer.getvalue()
        words = {'weight_label': label, 'core_terms': sorted(core),
                 'words': [vars(t) for t in terms]}
        words_json = json.dumps(words, ensure_ascii=False, indent=2)
        analysis.update({'input_mode': args.input_mode, 'weight_label': label,
                         'source': str(source_path), 'source_url': args.source_url, 'scope': args.scope,
                         'source_sha256': hashlib.sha256(source_path.read_bytes()).hexdigest(),
                         'matching': 'case-sensitive exact non-overlapping substring' if args.input_mode == 'mentions' else None,
                         'counts': {t.word: t.weight for t in all_terms}, 'omitted': omitted})
        if args.input_mode == 'mentions':
            body = source_path.read_text(encoding='utf-8-sig')
            analysis['first_mentions'] = {}
            for term in all_terms:
                start = body.index(term.word)
                analysis['first_mentions'][term.word] = {'offset': start, 'line': body.count('\n', 0, start)+1,
                    'context': body[max(0, start-25):start+len(term.word)+35]}
        table = io.StringIO(newline='')
        writer = csv.writer(table)
        writer.writerow(['word', 'weight', 'core', 'displayed', 'reason'])
        shown = {r['word'] for r in records}
        reasons = {r['word']: r['reason'] for r in omitted}
        writer.writerows([t.word, t.weight, t.word in core, t.word in shown, reasons.get(t.word, '')] for t in all_terms)
        metadata = {'version': 2, 'title': args.title, 'weight_label': label, 'source': str(source_path), 'font': font_path, 'font_family': font_name, 'layout_scale': ratio, 'canvas': [args.width, args.height], 'png_pixels': list(png.size), 'options': vars(args), 'placed': len(records), 'omitted': omitted, 'warnings': warnings, 'quality': quality, 'layout': records, 'analysis': analysis}
        prefix.parent.mkdir(parents=True, exist_ok=True)
        outputs = {}
        for suffix, value in {'.png': png_bytes, '.svg': svg, '.html': render_html(args, svg, png_bytes, records, label, omitted, words_json), '.layout.json': json.dumps(metadata, ensure_ascii=False, indent=2), '.words.json': words_json, '.analysis.json': json.dumps(analysis, ensure_ascii=False, indent=2), '.counts.csv': '\ufeff'+table.getvalue()}.items():
            path = Path(str(prefix)+suffix)
            if isinstance(value, bytes):
                path.write_bytes(value)
            else:
                path.write_text(value, encoding='utf-8')
            outputs[suffix] = str(path)
        print(json.dumps({'placed': len(records), 'omitted': len(omitted), 'quality': quality, 'warnings': warnings, 'outputs': outputs}, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(2, f'错误：{exc}\n')


if __name__ == '__main__':
    sys.exit(main())
