#!/usr/bin/env python3
"""
extract_title.py - Tach title image (logo ten phim) tu poster thanh PNG nen trong suot.

Pipeline:
  1. Dinh vi title (tung dong chu):
       --detector ocr (mac dinh) : PaddleOCR text detector qua RapidOCR (ONNX, CPU).
                                   Title = dong chu co font lon nhat + cac dong lien ke.
       --detector heuristic      : khong can model, kem chinh xac voi poster nhieu chi tiet.
       --box x,y,w,h             : chi dinh tay (ghi de detector).
  2. Matting tung dong:
       - ban do net chu bang top-hat/black-hat do sang (kernel ~ chieu cao chu),
         polarity (chu sang/toi) chon rieng tung dong;
       - threshold Otsu (hoac --grabcut), loc component theo hinh hoc/mau/vi tri;
       - [--matting sam] tach bang SAM, 2 tang / dong: (1) prompt chi box, nhan neu
         score >= --sam-min-score; (2) neu khong, box + diem +/- sinh tu mask co dien,
         gioi han trong lan can net chu (--sam-margin); (3) fallback mask co dien;
       - lam muot alpha bang guided filter.
  3. Xuat PNG RGBA cat sat vien (+ anh debug neu --debug).

Phu thuoc: opencv-python-headless, numpy. Khuyen nghi: rapidocr-onnxruntime.
Tuy chon SAM: torch + ultralytics (weights tu tai ve thu muc hien hanh lan dau).

Vi du:
  python extract_title.py poster.jpg -o titles --debug
  python extract_title.py posters/*.jpg -o titles
  python extract_title.py poster.jpg --box 62,606,376,108 --polarity light
  python extract_title.py posters/*.jpg -o titles --matting sam --sam-model sam2.1_b.pt
"""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger("extract_title")


# --------------------------------------------------------------------------- #
# Data types
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Box:
    x: int
    y: int
    w: int
    h: int

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    def pad(self, px: int, py: int, img_w: int, img_h: int) -> "Box":
        x1, y1 = max(0, self.x - px), max(0, self.y - py)
        x2, y2 = min(img_w, self.x2 + px), min(img_h, self.y2 + py)
        return Box(x1, y1, x2 - x1, y2 - y1)

    def union(self, o: "Box") -> "Box":
        x1, y1 = min(self.x, o.x), min(self.y, o.y)
        x2, y2 = max(self.x2, o.x2), max(self.y2, o.y2)
        return Box(x1, y1, x2 - x1, y2 - y1)

    @staticmethod
    def parse(s: str) -> "Box":
        try:
            x, y, w, h = (int(v) for v in s.split(","))
        except ValueError as e:
            raise argparse.ArgumentTypeError("--box phai co dang x,y,w,h") from e
        if w <= 0 or h <= 0:
            raise argparse.ArgumentTypeError("w,h phai > 0")
        return Box(x, y, w, h)


# --------------------------------------------------------------------------- #
# Step 1: localization
# --------------------------------------------------------------------------- #
def _merge_rows(boxes: list[Box], max_gap: int) -> list[Box]:
    """Gop cac box chong lan/gan nhau theo chieu doc thanh 1 khoi title."""
    boxes = sorted(boxes, key=lambda b: b.y)
    merged: list[Box] = []
    for b in boxes:
        if merged:
            m = merged[-1]
            h_overlap = min(m.x2, b.x2) - max(m.x, b.x)
            if b.y - m.y2 <= max_gap and h_overlap > -max_gap:
                merged[-1] = m.union(b)
                continue
        merged.append(b)
    return merged


def locate_title_heuristic(img: np.ndarray) -> Box:
    """
    Tim khoi chu lon nhat dua tren mat do net + tinh 'stroke' ngang.
    Gia dinh: title la khoi chu lon, nam o 1/3 duoi hoac 1/4 tren poster.
    """
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.bilateralFilter(gray, 7, 50, 7)  # giam texture nen

    # Gradient hinh thai hoc lam noi net chu
    k = max(3, int(round(min(w, h) / 250)) | 1)
    grad = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT,
                            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    _, bw = cv2.threshold(grad, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    # Noi cac ky tu thanh dong chu
    kw = max(9, w // 25)
    kh = max(3, h // 150)
    connected = cv2.morphologyEx(bw, cv2.MORPH_CLOSE,
                                 cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh)))
    connected = cv2.morphologyEx(connected, cv2.MORPH_OPEN,
                                 cv2.getStructuringElement(cv2.MORPH_RECT, (kh, kh)))

    n, _, stats, _ = cv2.connectedComponentsWithStats(connected, 8)
    cands: list[tuple[float, Box]] = []
    for i in range(1, n):
        x, y, bw_, bh_, area = stats[i]
        if bw_ < w * 0.25 or bh_ < h * 0.025 or bh_ > h * 0.30:
            continue
        aspect = bw_ / bh_
        if aspect < 1.8:
            continue
        cy = (y + bh_ / 2) / h
        # uu tien vung duoi (title thuong o day), tiep theo la vung tren
        pos_w = 1.0 if cy > 0.62 else (0.6 if cy < 0.25 else 0.15)
        fill = area / (bw_ * bh_)
        score = bw_ * bh_ * pos_w * min(fill / 0.5, 1.0)
        cands.append((score, Box(int(x), int(y), int(bw_), int(bh_))))

    if not cands:
        log.warning("Heuristic khong tim thay title, fallback 25%% duoi poster.")
        return Box(0, int(h * 0.75), w, int(h * 0.25))

    cands.sort(key=lambda t: t[0], reverse=True)
    best = cands[0][1]
    # Gop them cac dong lan can (vd: dong "ANT-MAN AND THE WASP" phia tren)
    near = [b for _, b in cands
            if abs((b.y + b.h / 2) - (best.y + best.h / 2)) < best.h * 2.5]
    for b in _merge_rows(near, max_gap=int(best.h * 0.8)):
        if b.union(best) == b:  # khoi chua best
            return b
    return best


def locate_title_ocr(img: np.ndarray, min_score: float = 0.5) -> list[Box] | None:
    """
    Dinh vi bang text detector PaddleOCR (qua RapidOCR, chay ONNX, khong can torch).
    Title = dong chu cao nhat (font lon nhat) + cac dong lien ke co co chu tuong duong
    (vd: dong phu "ANT-MAN AND THE WASP" ngay tren "QUANTUMANIA").
    Tra ve danh sach box tung dong, hoac None neu khong co detector / khong thay chu.
    """
    try:
        from rapidocr_onnxruntime import RapidOCR  # optional dependency
    except ImportError:
        log.warning("Chua cai rapidocr-onnxruntime -> dung heuristic.")
        return None

    result, _ = RapidOCR()(img)
    boxes: list[Box] = []
    for quad, _text, score in result or []:
        if float(score) < min_score:
            continue
        pts = np.asarray(quad, dtype=np.float32)
        x, y, w, h = cv2.boundingRect(pts)
        boxes.append(Box(max(0, x), max(0, y), w, h))
    if not boxes:
        return None

    tallest = max(boxes, key=lambda b: b.h)
    # chi xet dong du lon (loai credit block, tagline nho)
    big = [b for b in boxes if b.h >= tallest.h * 0.15]
    group = [tallest]
    changed = True
    while changed:  # gop dan cac dong ke can theo chieu doc va chong lan theo chieu ngang
        changed = False
        for b in big:
            if b in group:
                continue
            g = group[0]
            for m in group[1:]:
                g = g.union(m)
            v_gap = max(b.y - g.y2, g.y - b.y2)
            h_overlap = min(b.x2, g.x2) - max(b.x, g.x)
            if v_gap <= tallest.h * 0.6 and h_overlap > 0:
                group.append(b)
                changed = True
    return sorted(group, key=lambda b: b.y)


# --------------------------------------------------------------------------- #
# Step 2: matting
# --------------------------------------------------------------------------- #
def _guided_filter(guide: np.ndarray, src: np.ndarray, r: int, eps: float) -> np.ndarray:
    """Guided filter (He et al.) - lam muot alpha theo bien anh goc."""
    I = guide.astype(np.float32) / 255.0
    p = src.astype(np.float32)
    box = lambda a: cv2.boxFilter(a, -1, (2 * r + 1, 2 * r + 1))  # noqa: E731
    mean_I, mean_p = box(I), box(p)
    var_I = box(I * I) - mean_I * mean_I
    a = (box(I * p) - mean_I * mean_p) / (var_I + eps)
    b = mean_p - a * mean_I
    return np.clip(box(a) * I + box(b), 0.0, 1.0)


def _glyph_map(crop: np.ndarray, inside: np.ndarray, kernel: int,
               polarity: str) -> tuple[np.ndarray, str]:
    """
    Ban do "net chu" dua tren top-hat/black-hat do sang:
    net chu hep hon kernel => noi bat so voi nen cuc bo (khu duoc nen gradient, texture lon).
    polarity: 'light' (chu sang tren nen toi), 'dark', hoac 'auto'.
    """
    L = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)[:, :, 0]
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel, kernel))
    top = cv2.morphologyEx(L, cv2.MORPH_TOPHAT, se).astype(np.float32)
    black = cv2.morphologyEx(L, cv2.MORPH_BLACKHAT, se).astype(np.float32)

    if polarity == "auto":
        # Chon cuc tinh co tuong phan trong/ngoai box lon hon
        def contrast(m: np.ndarray) -> float:
            return float(np.percentile(m[inside], 90) - np.percentile(m[~inside], 90))
        polarity = "light" if contrast(top) >= contrast(black) else "dark"
        log.info("polarity = %s", polarity)
    g = top if polarity == "light" else black
    return cv2.normalize(g, None, 0, 1, cv2.NORM_MINMAX), polarity


@dataclass(frozen=True)
class TextLine:
    area: Box   # vung matting (da mo rong ra khe ho giua cac dong)
    core: Box   # dai chu thuc te (dung de loc component)


def split_lines(img: np.ndarray, box: Box, polarity: str) -> tuple[list[TextLine], str]:
    """
    Tach box title thanh cac dong chu (logo thuong co dong phu nho + dong chinh lon,
    mau sac khac nhau) bang projection ngang cua ban do net chu.
    Tra ve (cac dong, polarity da xac dinh cho toan box).
    """
    H, W = img.shape[:2]
    pad = max(8, int(box.h * 0.15))
    region = box.pad(pad, pad, W, H)
    full = img[region.y:region.y2, region.x:region.x2]
    inside = np.zeros(full.shape[:2], bool)
    oy, ox = box.y - region.y, box.x - region.x
    inside[oy:oy + box.h, ox:ox + box.w] = True
    kernel = int(np.clip(box.h * 0.4, 9, 151)) | 1
    g, polarity = _glyph_map(full, inside, kernel, polarity)
    g = g[oy:oy + box.h, ox:ox + box.w]
    _, bw = cv2.threshold((g * 255).astype(np.uint8), 0, 255,
                          cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    prof = (bw > 0).mean(axis=1)
    prof = np.convolve(prof, np.ones(3) / 3, mode="same")
    on = prof > max(0.04, prof.max() * 0.15)

    cores: list[Box] = []
    y, min_h = 0, max(6, box.h // 12)
    while y < len(on):
        if on[y]:
            y0 = y
            while y < len(on) and on[y]:
                y += 1
            if y - y0 >= min_h:
                cores.append(Box(box.x, box.y + y0, box.w, y - y0))
        y += 1
    if not cores:
        return [TextLine(box, box)], polarity

    lines = []
    for i, c in enumerate(cores):
        top = box.y if i == 0 else (cores[i - 1].y2 + c.y) // 2
        bot = box.y2 if i == len(cores) - 1 else (c.y2 + cores[i + 1].y) // 2
        lines.append(TextLine(Box(box.x, top, box.w, bot - top), c))
    log.info("tach %d dong: %s", len(lines), [ln.core for ln in lines])
    return lines, polarity


def lines_from_boxes(boxes: list[Box], img_w: int) -> list[TextLine]:
    """Tao TextLine tu box OCR: mo rong ngang (OCR hay cat sat dau/cuoi chu cach dieu),
    mo rong doc toi diem giua khe ho voi dong ke ben."""
    boxes = sorted(boxes, key=lambda b: b.y)
    out = []
    for i, c in enumerate(boxes):
        px = int(c.h * 0.3)
        x1, x2 = max(0, c.x - px), min(img_w, c.x2 + px)
        top = c.y - int(c.h * 0.15) if i == 0 else (boxes[i - 1].y2 + c.y) // 2
        bot = c.y2 + int(c.h * 0.15) if i == len(boxes) - 1 else (c.y2 + boxes[i + 1].y) // 2
        top = min(top, c.y)
        bot = max(bot, c.y2)
        out.append(TextLine(Box(x1, top, x2 - x1, bot - top), Box(x1, c.y, x2 - x1, c.h)))
    return out


def matte_title(img: np.ndarray, box: Box, opts: argparse.Namespace,
                lines: list[TextLine] | None = None) -> tuple[np.ndarray, Box]:
    """Matting tung dong chu roi gop alpha (max) tren cung 1 vung."""
    H, W = img.shape[:2]
    if lines:
        box = lines[0].area
        for ln in lines[1:]:
            box = box.union(ln.area)
    else:
        lines, _ = split_lines(img, box, opts.polarity)
    pad = max(8, int(max(ln.area.h for ln in lines) * 0.15))
    region = box.pad(pad, pad, W, H)
    alpha = np.zeros((region.h, region.w), np.uint8)
    # polarity xac dinh rieng tung dong: logo hay pha chu sang/chu toi giua cac dong
    masks = [_line_hard_mask(img, ln, opts.polarity, opts) for ln in lines]
    if opts.matting == "sam":
        _get_sam(opts).refine(img, masks)
    for lm in masks:
        a, r = _soft_alpha(img, lm), lm.region
        ys, xs = r.y - region.y, r.x - region.x
        sub = alpha[ys:ys + r.h, xs:xs + r.w]
        np.maximum(sub, a, out=sub)
    return alpha, region


_SAM: "SamRefiner | None" = None


def _get_sam(opts: argparse.Namespace) -> "SamRefiner":
    """Nap model SAM 1 lan cho ca batch."""
    global _SAM
    if _SAM is None:
        _SAM = SamRefiner(opts.sam_model, opts.device, opts.sam_margin, opts.sam_min_score)
    return _SAM


def _filter_glyphs(hard: np.ndarray, crop: np.ndarray, core: Box,
                   origin: tuple[int, int], color_tol: float) -> np.ndarray:
    """
    Giu component giong ky tu, loai van nen (da, khoi, tia sang):
      1. Hinh hoc: tam doc nam trong dai chu, chieu cao tuong xung dai chu.
      2. Mau: ky tu cung dong thuong cung tong mau -> loai component lech mau chu dao.
      3. Vi tri ngang: chi giu cum chu chinh (khoang cach giua cac ky tu < ~1 chieu cao chu);
         component lech mau nhung nam giua cum chinh van duoc giu.
    """
    ox, oy = origin
    band_top, band_bot = core.y - oy, core.y2 - oy
    bh = core.h
    n, lbl, st, _ = cv2.connectedComponentsWithStats(hard, 8)
    if n <= 1:
        return hard

    # 1. hinh hoc
    keep = np.zeros(n, bool)
    for i in range(1, n):
        x, y, w, h, area = st[i]
        cy = y + h / 2
        in_band = band_top - bh * 0.15 <= cy <= band_bot + bh * 0.15
        overflow = max(0, band_top - y) + max(0, (y + h) - band_bot)
        keep[i] = (in_band and area >= max(4, bh * bh * 0.003)
                   and overflow <= bh * 0.45 and h <= bh * 1.6)
    ids = np.flatnonzero(keep)
    if len(ids) == 0:
        return np.zeros_like(hard)

    # 2. mau: median Lab co trong so dien tich
    lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB).astype(np.float32)
    means = np.array([lab[lbl == i].mean(axis=0) for i in ids])
    areas = st[ids, cv2.CC_STAT_AREA].astype(np.float64)
    order = np.argsort(-areas)
    ref = means[order[: max(1, int(np.ceil(len(ids) * 0.5)))]]
    ref = np.median(ref, axis=0)
    dist = np.linalg.norm(means - ref, axis=1)
    big_dist = dist[order[: max(1, len(ids) // 2)]]
    tol = max(color_tol, float(np.median(big_dist) * 3))
    geo_ids = ids
    ids = ids[dist <= tol]
    if len(ids) == 0:
        return np.zeros_like(hard)

    # 3. cum ngang lon nhat (theo tong dien tich)
    spans = sorted((st[i, 0], st[i, 0] + st[i, 2], st[i, 4], i) for i in ids)
    gap = bh * 1.0
    clusters: list[list] = []
    for x1, x2, area, i in spans:
        if clusters and x1 - clusters[-1][1] <= gap:
            c = clusters[-1]
            c[1] = max(c[1], x2); c[2] += area; c[3].append(i)
        else:
            clusters.append([x1, x2, area, [i]])
    main = max(clusters, key=lambda c: c[2])
    final = np.zeros(n, bool)
    final[main[3]] = True
    # Component lech mau nhung nam tron giua khoi chu (vd: chu nho "AND THE" khac mau)
    # thi giu lai - van nen lech mau thuong chi xuat hien o ria.
    for i in geo_ids:
        if not final[i] and st[i, 0] >= main[0] and st[i, 0] + st[i, 2] <= main[1]:
            final[i] = True
    return final[lbl].astype(np.uint8)


def _pick_polarity(crop: np.ndarray, core_mask: np.ndarray, core_h: int, kernel: int) -> str:
    """
    Chon polarity cho 1 dong chu. Prior: title poster da so la chu sang -> mac dinh 'light'.
    Chi chon 'dark' khi co bang chung ro rang ca 2 tieu chi:
      - so component "giong ky tu" (cao >= 45% dong, rong <= 1.5 lan cao) gap doi tro len;
      - mau cua mask dong nhat hon (chu thuong to 1 mau, nen giua cac chu thi hon tap).
    """
    lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB).astype(np.float32)
    stats = {}
    for pol in ("light", "dark"):
        g, _ = _glyph_map(crop, core_mask, kernel, pol)
        t, _ = cv2.threshold((g[core_mask] * 255).astype(np.uint8), 0, 255,
                             cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        bw = (g * 255 > t) & core_mask
        _, _, st, _ = cv2.connectedComponentsWithStats(bw.astype(np.uint8), 8)
        h, w = st[1:, cv2.CC_STAT_HEIGHT], st[1:, cv2.CC_STAT_WIDTH]
        n_char = int(((h >= core_h * 0.45) & (w <= core_h * 1.5)).sum())
        color_std = float(lab[bw].std(axis=0).mean()) if bw.any() else 1e9
        stats[pol] = (n_char, color_std)
    (cl, sl), (cd, sd) = stats["light"], stats["dark"]
    pol = "dark" if cd >= 2 * max(cl, 1) and sd < sl else "light"
    log.info("polarity = %s (light: chars=%d std=%.1f | dark: chars=%d std=%.1f)",
             pol, cl, sl, cd, sd)
    return pol


@dataclass
class LineMask:
    line: TextLine
    region: Box          # vung crop (toa do anh goc)
    outside: np.ndarray  # True = ngoai vung matting cua dong
    hard: np.ndarray     # mask nhi phan uint8 (0/1) tren crop


def _line_hard_mask(img: np.ndarray, line: TextLine, polarity: str,
                    opts: argparse.Namespace) -> LineMask:
    """Mask cung cua 1 dong bang xu ly anh co dien (dung truc tiep hoac lam prompt cho SAM)."""
    H, W = img.shape[:2]
    box = line.area
    pad = max(8, int(box.h * 0.15))
    region = box.pad(pad, pad, W, H)
    crop = img[region.y:region.y2, region.x:region.x2]
    ch, cw = crop.shape[:2]

    ox, oy = box.x - region.x, box.y - region.y
    outside = np.ones((ch, cw), bool)
    outside[oy:oy + box.h, ox:ox + box.w] = False

    kernel = int(np.clip(line.core.h * 0.6, 9, 151)) | 1
    core_mask = np.zeros((ch, cw), bool)
    cy = line.core.y - region.y
    core_mask[cy:cy + line.core.h, ox:ox + box.w] = True
    if polarity == "auto":
        polarity = _pick_polarity(crop, core_mask, line.core.h, kernel)
    sal, _ = _glyph_map(crop, core_mask, kernel, polarity)
    otsu, _ = cv2.threshold((sal[~outside] * 255).astype(np.uint8), 0, 255,
                            cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    t = otsu / 255.0

    if opts.grabcut:
        t_hi = t + (1 - t) * opts.fg_thresh
        mask = np.full((ch, cw), cv2.GC_BGD, np.uint8)
        mask[sal > t * 0.6] = cv2.GC_PR_BGD
        mask[sal > t] = cv2.GC_PR_FGD
        mask[sal > t_hi] = cv2.GC_FGD
        mask[outside] = cv2.GC_BGD
        if (mask == cv2.GC_FGD).any():
            bgd, fgd = np.zeros((1, 65)), np.zeros((1, 65))
            cv2.grabCut(crop, mask, None, bgd, fgd, opts.iters, cv2.GC_INIT_WITH_MASK)
        hard = np.isin(mask, (cv2.GC_FGD, cv2.GC_PR_FGD)).astype(np.uint8)
    else:
        # fg_thresh: 0 = Otsu thuan, >0 = chat hon (it nen lan vao), <0 = long hon
        hard = (sal > t * (1 + opts.fg_thresh)).astype(np.uint8)
        hard[outside] = 0

    # Opening cat cac soi texture manh dinh vao net chu, loc tren mask da opening,
    # sau do khoi phuc chi tiet manh cua net chu nam sat component duoc giu.
    # Kernel khong duoc vuot ~1/2 do day net chu, neu khong se xoa luon net manh
    # (chu but long, chu serif mong). Do day net ~ 2 x distance transform tren mask.
    dt = cv2.distanceTransform(hard, cv2.DIST_L2, 3)
    stroke = 2.0 * float(np.percentile(dt[dt > 0], 75)) if (dt > 0).any() else 6.0
    k = max(3, min(line.core.h // 24, int(stroke * 0.5))) | 1
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    opened = cv2.morphologyEx(hard, cv2.MORPH_OPEN, se)
    kept = _filter_glyphs(opened, crop, line.core, (region.x, region.y), opts.color_tol)
    hard = hard & cv2.dilate(kept, se)
    hard = cv2.morphologyEx(hard, cv2.MORPH_CLOSE,
                            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    return LineMask(line, region, outside, hard)


def _soft_alpha(img: np.ndarray, lm: LineMask) -> np.ndarray:
    """Lam muot mask cung theo bien anh goc (guided filter) -> alpha uint8."""
    r = lm.region
    gray = cv2.cvtColor(img[r.y:r.y2, r.x:r.x2], cv2.COLOR_BGR2GRAY)
    alpha = _guided_filter(gray, lm.hard.astype(np.float32),
                           r=max(2, lm.line.core.h // 30), eps=1e-3)
    alpha[lm.outside] = 0.0
    alpha[alpha < 0.05] = 0.0
    return (alpha * 255).astype(np.uint8)


# --------------------------------------------------------------------------- #
# Step 2b (tuy chon): tinh chinh mask bang SAM
# --------------------------------------------------------------------------- #
class SamRefiner:
    """
    Dung SAM (Segment Anything) qua Ultralytics de tach chu. Chien luoc 2 tang / dong chu:
      1. Box-only: prompt chi la box dong chu. Rat tot voi logo dang khoi (nhieu mau,
         vien, bevel) - khong phu thuoc mask co dien. Nhan neu score SAM >= min_score,
         mask khong tran ra ngoai vung dong va khong phu kin box.
      2. Classic-guided (khi tang 1 bi loai - thuong la chu texture/grunge hoac
         chu cung mau voi nen): box + diem (+) tam net chu, diem (-) khe nen, lay tu
         mask co dien; ket qua bi gioi han trong lan can net chu (margin).
      3. Neu ca 2 that bai -> giu mask co dien.
    Image embedding chi tinh 1 lan / anh, dung chung cho moi dong.
    Model: sam2.1_t/s/b/l.pt, sam_b.pt, mobile_sam.pt (tu tai ve lan dau).
    """

    def __init__(self, model: str, device: str | None, margin: float = 0.06,
                 min_score: float = 0.85, n_pos: int = 12, n_neg: int = 8):
        try:
            from ultralytics.models.sam import Predictor, SAM2Predictor
        except ImportError as e:
            raise SystemExit("Can 'pip install ultralytics' (kem torch) de dung --matting sam") from e
        cls = SAM2Predictor if "sam2" in Path(model).name.lower() else Predictor
        overrides = dict(task="segment", mode="predict", model=model, imgsz=1024,
                         conf=0.0, save=False, verbose=False)  # tu loc theo score
        if device:
            overrides["device"] = device
        self._predictor = cls(overrides=overrides)
        self.n_pos, self.n_neg, self.margin = n_pos, n_neg, margin
        self.min_score = min_score

    # -- prompt generation ------------------------------------------------- #
    def _prompts(self, lm: LineMask) -> tuple[list[float], list[list[int]], list[int]]:
        r, core = lm.region, lm.line.core
        ox, oy = r.x, r.y
        # positive: tam (max distance transform) cua cac component lon nhat
        pos: list[list[int]] = []
        _, lbl, st, _ = cv2.connectedComponentsWithStats(lm.hard, 8)
        dist_fg = cv2.distanceTransform(lm.hard, cv2.DIST_L2, 3)
        for i in (np.argsort(-st[1:, cv2.CC_STAT_AREA])[: self.n_pos] + 1 if len(st) > 1 else []):
            d = np.where(lbl == i, dist_fg, 0)
            y, x = np.unravel_index(int(d.argmax()), d.shape)
            pos.append([int(x + ox), int(y + oy)])

        # negative: chia box thanh cot, moi cot lay diem xa chu nhat
        y1, y2 = core.y - oy, core.y2 - oy
        x1, x2 = core.x - ox, core.x2 - ox
        bg = (1 - lm.hard).astype(np.uint8)
        dist_bg = cv2.distanceTransform(bg, cv2.DIST_L2, 3)
        min_d = max(2.0, core.h * 0.06)
        neg: list[list[int]] = []
        edges = np.linspace(x1, x2, self.n_neg + 1).astype(int)
        for c0, c1 in zip(edges[:-1], edges[1:]):
            sub = dist_bg[y1:y2, c0:max(c1, c0 + 1)]
            if sub.size == 0 or sub.max() < min_d:
                continue
            y, x = np.unravel_index(int(sub.argmax()), sub.shape)
            neg.append([int(x + c0 + ox), int(y + y1 + oy)])

        px, py = int(core.h * 0.1), int(core.h * 0.08)
        bbox = [float(core.x - px), float(core.y - py), float(core.x2 + px), float(core.y2 + py)]
        return bbox, pos + neg, [1] * len(pos) + [0] * len(neg)

    def _predict(self, bbox: list[float], points: list[list[int]] | None = None,
                 labels: list[int] | None = None) -> tuple[np.ndarray, float] | None:
        """Tra ve (mask bool HxW toa do anh goc, score SAM tu cham) hoac None."""
        kw = {"bboxes": [bbox]}
        if points:
            kw.update(points=[points], labels=[labels])
        res = self._predictor(**kw)
        if not res or res[0].masks is None:
            return None
        m = res[0].masks.data.cpu().numpy()
        if m.ndim != 3 or m.shape[0] == 0:
            return None
        conf = res[0].boxes.conf.cpu().numpy() if res[0].boxes is not None else np.ones(len(m))
        best = int(conf.argmax())
        return m[best] > 0.5, float(conf[best])

    def _box_only(self, lm: LineMask, bbox: list[float]) -> np.ndarray | None:
        """Tang 1: mask SAM chi voi box, kem kiem tra chat luong."""
        out = self._predict(bbox)
        if out is None:
            return None
        full, score = out
        r, core, area = lm.region, lm.line.core, lm.line.area
        total = int(full.sum())
        if total == 0:
            return None
        cov = full[core.y:core.y2, core.x:core.x2].mean()
        leak = 1 - full[area.y:area.y2, area.x:area.x2].sum() / total
        ok = score >= self.min_score and leak <= 0.15 and cov <= 0.9
        log.info("dong %s: SAM box-only score=%.2f cov=%.2f leak=%.2f -> %s",
                 core, score, cov, leak, "dung" if ok else "loai")
        if not ok:
            return None
        return (full[r.y:r.y2, r.x:r.x2] & ~lm.outside).astype(np.uint8)

    def _guided(self, lm: LineMask, bbox: list[float]) -> np.ndarray | None:
        """Tang 2: box + diem sinh tu mask co dien, gioi han quanh net chu."""
        if not lm.hard.any():
            return None
        _, pts, lbls = self._prompts(lm)
        out = self._predict(bbox, pts, lbls)
        if out is None:
            return None
        full, score = out
        r = lm.region
        sam = (full[r.y:r.y2, r.x:r.x2] & ~lm.outside).astype(np.uint8)
        log.info("dong %s: SAM classic-guided score=%.2f", lm.line.core, score)
        return self._fuse(sam, lm, self.margin)

    # -- public ------------------------------------------------------------ #
    def refine(self, img: np.ndarray, masks: list[LineMask]) -> None:
        """Thay lm.hard bang mask SAM theo chien luoc 2 tang. Sua tai cho."""
        self._predictor.set_image(img)
        try:
            for lm in masks:
                bbox, _, _ = self._prompts(lm)
                sam = self._box_only(lm, bbox)
                if sam is None:
                    sam = self._guided(lm, bbox)
                if sam is None:
                    log.warning("SAM that bai cho dong %s, giu mask co dien.", lm.line.core)
                    continue
                lm.hard = sam
        finally:
            self._predictor.reset_image()

    @staticmethod
    def _fuse(sam: np.ndarray, lm: LineMask, margin: float) -> np.ndarray:
        """
        Kiem soat loi SAM: chi giu component SAM chong lan voi mask co dien
        (SAM hay 'nuot' ca mang nen cung mau); fallback neu SAM bat ca box hoac gan rong.
        """
        core = lm.line.core
        cy, cx = core.y - lm.region.y, core.x - lm.region.x
        sam_cov = sam[cy:cy + core.h, cx:cx + core.w].sum() / max(1, core.w * core.h)
        if sam.sum() < lm.hard.sum() * 0.3 or sam_cov > 0.9:
            log.warning("Mask SAM bat thuong (phu %.0f%% box) -> giu mask co dien cho dong %s",
                        sam_cov * 100, core)
            return lm.hard
        n, lbl, st, _ = cv2.connectedComponentsWithStats(sam, 8)
        overlap = np.bincount(lbl[lm.hard > 0].ravel(), minlength=n)
        keep = np.zeros(n, bool)
        keep[1:] = overlap[1:] >= np.maximum(10, st[1:, cv2.CC_STAT_AREA] * 0.2)
        sam = keep[lbl].astype(np.uint8)
        # Gioi han SAM trong vung lan can net chu: giu vien/bevel/glow sat chu,
        # cat mang nen cung tong mau dinh lien ma SAM gop vao.
        if margin > 0:
            k = max(3, int(core.h * margin) * 2 + 1)
            near = cv2.dilate(lm.hard, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
            sam &= near
        return sam | lm.hard


# --------------------------------------------------------------------------- #
# Step 3: output
# --------------------------------------------------------------------------- #
def build_rgba(img: np.ndarray, alpha: np.ndarray, region: Box) -> np.ndarray:
    crop = img[region.y:region.y2, region.x:region.x2]
    rgba = cv2.cvtColor(crop, cv2.COLOR_BGR2BGRA)
    rgba[:, :, 3] = alpha
    ys, xs = np.nonzero(alpha)
    if len(xs) == 0:
        raise RuntimeError("Alpha rong - khong tach duoc title.")
    m = 2
    y1, y2 = max(0, ys.min() - m), min(alpha.shape[0], ys.max() + m + 1)
    x1, x2 = max(0, xs.min() - m), min(alpha.shape[1], xs.max() + m + 1)
    return rgba[y1:y2, x1:x2]


def save_debug(img: np.ndarray, box: Box, rgba: np.ndarray, path: Path) -> None:
    dbg = img.copy()
    cv2.rectangle(dbg, (box.x, box.y), (box.x2, box.y2), (0, 255, 0), 2)
    # preview tren nen ca-ro de thay ro do trong suot
    h, w = rgba.shape[:2]
    tile = 12
    checker = ((np.indices((h, w)).sum(axis=0) // tile) % 2 * 60 + 140).astype(np.uint8)
    checker = cv2.cvtColor(checker, cv2.COLOR_GRAY2BGR).astype(np.float32)
    a = rgba[:, :, 3:4].astype(np.float32) / 255.0
    prev = (rgba[:, :, :3] * a + checker * (1 - a)).astype(np.uint8)
    scale = dbg.shape[1] / w
    prev = cv2.resize(prev, (dbg.shape[1], max(1, int(h * scale))))
    cv2.imwrite(str(path), np.vstack([dbg, prev]))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Tach title image tu poster phim.")
    p.add_argument("input", type=Path, nargs="+", help="Anh poster (1 hoac nhieu file)")
    p.add_argument("-o", "--out-dir", type=Path, default=Path("titles"))
    p.add_argument("--box", type=Box.parse, help="Vung title thu cong: x,y,w,h")
    p.add_argument("--detector", choices=["ocr", "heuristic"], default="ocr",
                   help="ocr: RapidOCR (pip install rapidocr-onnxruntime); heuristic: khong can model")
    p.add_argument("--matting", choices=["classic", "sam"], default="classic",
                   help="classic: xu ly anh; sam: tinh chinh bang Segment Anything (pip install ultralytics)")
    p.add_argument("--sam-model", default="sam2.1_b.pt",
                   help="Weights SAM: sam2.1_t/s/b/l.pt, sam_b.pt, mobile_sam.pt")
    p.add_argument("--sam-margin", type=float, default=0.06,
                   help="Pham vi giu mask SAM quanh net chu (ti le chieu cao dong; 0 = khong gioi han)")
    p.add_argument("--sam-min-score", type=float, default=0.85,
                   help="Score SAM toi thieu de nhan mask box-only (thap hon -> dung classic-guided)")
    p.add_argument("--device", default=None, help="cpu / cuda:0 (mac dinh: tu chon)")
    p.add_argument("--grabcut", action="store_true",
                   help="Dung GrabCut (tot khi chu co mau khac han nen; mac dinh: threshold)")
    p.add_argument("--iters", type=int, default=5, help="So vong GrabCut")
    p.add_argument("--fg-thresh", type=float, default=0.0,
                   help="Dieu chinh nguong: >0 chat hon (it nen), <0 long hon (giu glow)")
    p.add_argument("--color-tol", type=float, default=22.0,
                   help="Do lech mau Lab toi da so voi mau chu dao cua dong chu")
    p.add_argument("--polarity", choices=["auto", "light", "dark"], default="auto",
                   help="Chu sang tren nen toi (light) / chu toi tren nen sang (dark)")
    p.add_argument("--debug", action="store_true", help="Ghi them anh debug")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def process(path: Path, args: argparse.Namespace) -> Path:
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Khong doc duoc anh: {path}")

    lines: list[TextLine] | None = None
    if args.box:
        box = args.box
    else:
        ocr = locate_title_ocr(img) if args.detector == "ocr" else None
        if ocr:
            lines = lines_from_boxes(ocr, img.shape[1])
            box = ocr[0]
            for b in ocr[1:]:
                box = box.union(b)
        else:
            box = locate_title_heuristic(img)
    log.info("%s: title box = %s", path.name, box)

    alpha, region = matte_title(img, box, args, lines)
    rgba = build_rgba(img, alpha, region)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    out = args.out_dir / f"{path.stem}_title.png"
    cv2.imwrite(str(out), rgba)
    if args.debug:
        save_debug(img, box, rgba, args.out_dir / f"{path.stem}_debug.jpg")
    return out


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")
    rc = 0
    for path in args.input:
        try:
            print(process(path, args))
        except Exception as e:  # tiep tuc voi cac file khac khi chay batch
            log.error("%s: %s", path, e)
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
