#!/usr/bin/env python3
"""
compare_images.py — Compare two product images from URLs.

Robust to:
  * rotation / mirroring (8 orientations, optional fine-angle sweep)
  * different framing and scale (product is cropped and normalized first)
  * color variants (silhouette + edge metrics don't depend on color)

Usage:
    python compare_images.py <url_wanted> <url_found> [--fine-step DEGREES]

Image 1 = the reference ("wanted", e.g. the Lumens image).
Image 2 = the candidate ("found", e.g. the competitor thumbnail).
"""

import sys
import io
import hashlib
import colorsys
from collections import Counter

import requests
import numpy as np
from PIL import Image, ImageChops, ImageOps
from skimage.metrics import structural_similarity as ssim
import cv2
from imagehash import phash, dhash, average_hash

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ImageCompareBot/1.0)"}
BG = (255, 255, 255)   # background for transparency / rotation padding
NORM_SIZE = 384        # normalized product crop size (square)

# Verdict thresholds for the shape-based rules (starting values: calibrate on known pairs)
SHAPE_OK = 0.65        # silhouette IoU needed to call a color variant "similar"
SHAPE_STRONG = 0.88    # silhouette IoU for same-color "similar silhouette"


# ---------- Loading ----------

def fetch_image(url: str) -> bytes:
    """Download image bytes from URL."""
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.content


def load_image(raw: bytes) -> Image.Image:
    """Open image, flatten any transparency onto white, return RGB."""
    img = Image.open(io.BytesIO(raw))
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, BG)
        bg.paste(img, mask=img.split()[-1])
        return bg
    return img.convert("RGB")


# ---------- Product normalization (framing / scale invariance) ----------

def _work_copy(img: Image.Image, max_side: int = 400) -> Image.Image:
    w, h = img.size
    scale = max_side / max(w, h)
    if scale < 1:
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    return img


def product_mask(arr: np.ndarray, tol: int = 35) -> np.ndarray:
    """Boolean mask of the product; background color is estimated from the corners."""
    h, w, _ = arr.shape
    k = max(3, min(h, w) // 50)
    corners = np.concatenate([
        arr[:k, :k].reshape(-1, 3), arr[:k, -k:].reshape(-1, 3),
        arr[-k:, :k].reshape(-1, 3), arr[-k:, -k:].reshape(-1, 3),
    ])
    bg = np.median(corners, axis=0).astype(int)
    dist = np.abs(arr.astype(int) - bg).max(axis=2)
    mask = (dist > tol).astype(np.uint8)

    # close small gaps, then fill holes (highlights on shiny parts)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros_like(mask)
    min_area = 0.005 * h * w
    for c in contours:
        if cv2.contourArea(c) >= min_area:
            cv2.drawContours(filled, [c], -1, 1, thickness=cv2.FILLED)
    return filled.astype(bool)


def normalize_product(img: Image.Image):
    """
    Crop to the product, center it on a white square, resize to NORM_SIZE.
    Returns (normalized RGB image, boolean silhouette mask of the same size).
    """
    arr = np.array(_work_copy(img.convert("RGB")))
    mask = product_mask(arr)

    if mask.sum() < 0.01 * mask.size:            # fallback: anything not near-white
        mask = arr.min(axis=2) < 235
        if mask.sum() < 0.01 * mask.size:        # white product on white: use whole frame
            mask = np.ones(mask.shape, dtype=bool)

    ys, xs = np.where(mask)
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    crop = arr[y0:y1, x0:x1].copy()
    cmask = mask[y0:y1, x0:x1]
    crop[~cmask] = 255                            # drop background/shadows

    h, w = cmask.shape
    side = int(max(h, w) * 1.1) + 2
    canvas = np.full((side, side, 3), 255, np.uint8)
    mcanvas = np.zeros((side, side), np.uint8)
    oy, ox = (side - h) // 2, (side - w) // 2
    canvas[oy:oy + h, ox:ox + w] = crop
    mcanvas[oy:oy + h, ox:ox + w] = cmask.astype(np.uint8)

    norm = Image.fromarray(canvas).resize((NORM_SIZE, NORM_SIZE), Image.LANCZOS)
    nmask = cv2.resize(mcanvas, (NORM_SIZE, NORM_SIZE), interpolation=cv2.INTER_NEAREST).astype(bool)
    return norm, nmask


# ---------- Orientation variants ----------

def orientation_variants(img: Image.Image, fine_step: int = 0):
    """
    Yield (name, image) for every orientation of img to test:
      - 4 rotations (0/90/180/270), each with and without a horizontal mirror
      - optionally arbitrary angles every `fine_step` degrees (with and without mirror)
    """
    seen = set()
    for mirrored in (False, True):
        base = ImageOps.mirror(img) if mirrored else img
        prefix = "mirrored+" if mirrored else ""

        for angle in (0, 90, 180, 270):
            seen.add((mirrored, angle))
            yield f"{prefix}rot{angle}", base.rotate(angle, expand=True, fillcolor=BG)

        if fine_step and fine_step > 0:
            for angle in range(fine_step, 360, fine_step):
                if (mirrored, angle) in seen:
                    continue
                seen.add((mirrored, angle))
                yield f"{prefix}rot{angle}", base.rotate(angle, expand=True, fillcolor=BG)


# ---------- Exact comparison (as-is only) ----------

def byte_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def pixel_identical(img1: Image.Image, img2: Image.Image) -> bool:
    if img1.size != img2.size:
        return False
    diff = ImageChops.difference(img1, img2)
    return diff.getbbox() is None


# ---------- Similarity metrics (run on normalized crops) ----------

def phash_distance(img1, img2) -> int:
    return int(phash(img1) - phash(img2))


def dhash_distance(img1, img2) -> int:
    return int(dhash(img1) - dhash(img2))


def ahash_distance(img1, img2) -> int:
    return int(average_hash(img1) - average_hash(img2))


def ssim_score(img1, img2, region=None) -> float:
    """SSIM; if `region` (bool mask) is given, average only inside it so the shared
    white background doesn't inflate the score."""
    a = np.array(img1.convert("L"))
    b = np.array(img2.convert("L").resize(img1.size))
    score, smap = ssim(a, b, full=True)
    if region is not None and region.any():
        return float(smap[region].mean())
    return float(score)


def _edge_magnitude(img: Image.Image) -> np.ndarray:
    """Contrast-normalized gradient magnitude (0-1): similar for dark and light finishes."""
    g = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2GRAY)
    g = cv2.GaussianBlur(g, (5, 5), 0).astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.hypot(gx, gy)
    mag = mag / (np.percentile(mag, 99) + 1e-6)
    mag = np.clip(mag, 0, 1)
    return cv2.GaussianBlur(mag, (7, 7), 0)


def edge_ssim(img1, img2, region=None) -> float:
    a, b = _edge_magnitude(img1), _edge_magnitude(img2)
    score, smap = ssim(a, b, full=True, data_range=1.0)
    if region is not None and region.any():
        return float(smap[region].mean())
    return float(score)


def shape_iou(m1: np.ndarray, m2: np.ndarray) -> float:
    """Silhouette overlap (intersection over union); independent of color."""
    union = np.logical_or(m1, m2).sum()
    if union == 0:
        return 0.0
    return float(np.logical_and(m1, m2).sum() / union)


def orb_match_score(img1, img2) -> float:
    """Feature-match score. Returns fraction of good matches."""
    g1 = cv2.cvtColor(np.array(img1), cv2.COLOR_RGB2GRAY)
    g2 = cv2.cvtColor(np.array(img2), cv2.COLOR_RGB2GRAY)

    orb = cv2.ORB_create(nfeatures=2000)
    kp1, des1 = orb.detectAndCompute(g1, None)
    kp2, des2 = orb.detectAndCompute(g2, None)

    if des1 is None or des2 is None or not kp1 or not kp2:
        return 0.0

    bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    matches = bf.match(des1, des2)
    if not matches:
        return 0.0

    good = [m for m in matches if m.distance < 50]
    return float(len(good) / min(len(kp1), len(kp2)))


def compute_metrics(n1, n2) -> dict:
    """n1, n2 = (normalized image, silhouette mask) from normalize_product()."""
    img1, m1 = n1
    img2, m2 = n2
    region = cv2.dilate(np.logical_or(m1, m2).astype(np.uint8),
                        np.ones((9, 9), np.uint8)).astype(bool)
    return {
        "phash_distance": phash_distance(img1, img2),
        "dhash_distance": dhash_distance(img1, img2),
        "ahash_distance": ahash_distance(img1, img2),
        "ssim": ssim_score(img1, img2, region),
        "edge_ssim": edge_ssim(img1, img2, region),
        "shape_iou": shape_iou(m1, m2),
        "orb_score": orb_match_score(img1, img2),
    }


def combined_score(m: dict) -> float:
    """Single number used to pick the best orientation (higher = more similar)."""
    ph = 1.0 - min(m["phash_distance"], 32) / 32.0
    return float(
        0.35 * m["shape_iou"]
        + 0.20 * max(m["edge_ssim"], 0.0)
        + 0.15 * max(m["ssim"], 0.0)
        + 0.15 * ph
        + 0.15 * min(m["orb_score"] * 2.0, 1.0)
    )


def best_orientation(n1, img2: Image.Image, fine_step: int = 0):
    """
    Test every orientation of img2 against the (already normalized) reference n1.
    Returns (name, metrics, score, all_rows).
    """
    rows = []
    for name, variant in orientation_variants(img2, fine_step):
        m = compute_metrics(n1, normalize_product(variant))
        rows.append((name, m, combined_score(m)))
    rows.sort(key=lambda r: r[2], reverse=True)
    name, m, score = rows[0]
    return name, m, score, rows


# ---------- Color detection ----------

def _classify_rgb(r: float, g: float, b: float) -> str:
    """Map an RGB pixel (0-1 floats) to a coarse color name."""
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    hue = h * 360.0

    if v < 0.20:
        return "black"
    if s < 0.18:  # low saturation -> neutral
        if v < 0.32:
            return "black"
        if v < 0.60:
            return "gray"
        if v < 0.85:
            return "silver"
        return "white"
    if 10 <= hue < 50 and v < 0.55:
        return "brown"
    if hue < 15 or hue >= 345:
        return "red"
    if hue < 35:
        return "orange"
    if hue < 70:
        return "gold" if s > 0.30 else "beige"
    if hue < 170:
        return "green"
    if hue < 260:
        return "blue"
    if hue < 300:
        return "purple"
    return "pink"


def dominant_color_name(norm) -> str:
    """Most common coarse color of the product pixels (silhouette only, edges eroded)."""
    img, mask = norm
    arr = np.array(img).astype(float) / 255.0
    inner = cv2.erode(mask.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    if inner.sum() < 0.01 * inner.size:
        inner = mask
    fg = arr[inner]
    if len(fg) == 0:
        return "white"
    names = [_classify_rgb(*px) for px in fg[::3]]  # subsample for speed
    return Counter(names).most_common(1)[0][0]


def color_info(n_wanted, n_found) -> dict:
    wanted = dominant_color_name(n_wanted)
    found = dominant_color_name(n_found)
    return {"wanted_color": wanted, "found_color": found, "color_match": wanted == found}


# ---------- Verdict logic ----------

def verdict(results: dict) -> str:
    if results["pixel_identical"]:
        return "IDENTICAL (pixel-perfect)"

    ph = results["phash_distance"]
    dh = results["dhash_distance"]
    ah = results["ahash_distance"]
    s = results["ssim"]
    es = results["edge_ssim"]
    iou = results["shape_iou"]
    orb = results["orb_score"]
    color_match = results.get("color_match", True)

    if ph == 0 and dh <= 2 and ah <= 2:
        label = "VISUALLY IDENTICAL (same image, re-encoded)"
    elif s >= 0.98 and ph <= 3:
        label = "NEARLY IDENTICAL (very minor differences)"
    elif s >= 0.90 or (ph <= 8 and orb >= 0.15):
        label = "VERY SIMILAR (likely same image, slight edits/resize)"
    elif s >= 0.75 or orb >= 0.25:
        label = "SIMILAR (possibly related — same subject or content)"
    elif not color_match and iou >= SHAPE_OK:
        label = "SIMILAR SHAPE, DIFFERENT COLOR (likely a color variant)"
    elif iou >= SHAPE_STRONG and es >= 0.40:
        label = "SIMILAR (same silhouette)"
    elif orb >= 0.10:
        return "WEAKLY RELATED (may share some content)"
    else:
        return "DIFFERENT"

    if results.get("orientation", "rot0") != "rot0":
        label += f" — after transform: {results['orientation']}"
    return label


# ---------- Main ----------

def compare_pil(img1: Image.Image, img2: Image.Image, fine_step: int = 0,
                sha_match: bool = False):
    """Core comparison on PIL images. Returns (results dict, orientation rows)."""
    n1 = normalize_product(img1)
    orient, metrics, score, rows = best_orientation(n1, img2, fine_step)
    n2 = normalize_product(img2)  # as-is orientation, used for color

    results = {
        "sha256_match": sha_match,
        "pixel_identical": pixel_identical(img1, img2),
        "orientation": orient,
        "orientation_score": round(float(score), 4),
        **metrics,
        **color_info(n1, n2),
    }
    results["verdict"] = verdict(results)
    return results, rows


def compare(url1: str, url2: str, fine_step: int = 0):
    print(f"Fetching:\n  1) {url1}\n  2) {url2}\n")
    raw1 = fetch_image(url1)
    raw2 = fetch_image(url2)
    img1 = load_image(raw1)
    img2 = load_image(raw2)

    print(f"Sizes: {img1.size}  vs  {img2.size}\n")

    results, rows = compare_pil(img1, img2, fine_step, sha_match=byte_hash(raw1) == byte_hash(raw2))

    print("=== Orientation scan (top 5) ===")
    for name, m, sc in rows[:5]:
        print(f"  {name:<18} score={sc:.3f}  iou={m['shape_iou']:.3f}  "
              f"edge={m['edge_ssim']:.3f}  ssim={m['ssim']:.3f}  "
              f"phash={m['phash_distance']:<3} orb={m['orb_score']:.3f}")
    print()

    print("=== Results (best orientation) ===")
    print(f"  Best orientation of image 2    : {results['orientation']}")
    print(f"  SHA-256 match (byte-identical) : {results['sha256_match']}")
    print(f"  Pixel-identical (as-is)        : {results['pixel_identical']}")
    print(f"  Silhouette IoU                 : {results['shape_iou']:.4f}  (color-independent)")
    print(f"  Edge SSIM                      : {results['edge_ssim']:.4f}  (color-independent)")
    print(f"  pHash distance                 : {results['phash_distance']}  (0=identical, ≤10 similar)")
    print(f"  dHash distance                 : {results['dhash_distance']}")
    print(f"  aHash distance                 : {results['ahash_distance']}")
    print(f"  SSIM                           : {results['ssim']:.4f}  (1.0=identical)")
    print(f"  ORB feature-match ratio        : {results['orb_score']:.4f}")
    print(f"  Color wanted (image 1)         : {results['wanted_color']}")
    print(f"  Color found  (image 2)         : {results['found_color']}  (match: {results['color_match']})")
    print()
    print(f"VERDICT → {results['verdict']}")
    return results


if __name__ == "__main__":
    args = sys.argv[1:]
    fine_step = 0
    if "--fine-step" in args:
        i = args.index("--fine-step")
        fine_step = int(args[i + 1])
        del args[i:i + 2]

    if len(args) == 2:
        url1, url2 = args
    else:
        # Defaults for quick testing: image 1 = Lumens (wanted), image 2 = Google card (found)
        url1 = "https://images.lumens.com/is/image/Lumens/KUZP308644?$Lumens.com-PDP-lightbox-large$"
        url2 = "https://encrypted-tbn3.gstatic.com/shopping?q=tbn:ANd9GcSbiZ5-EEU8lOqU8lZ9IFmsoWZdDb43-uiFWivVwqG3wDjfmIO7d_Ia-mwvwAzMzGTOz1QunDIL7cQHK_bBGUj1_hCVHS5ASNZrZaCBbASMEJOd7kjC0dt4"

    result = compare(url1, url2, fine_step=fine_step)
    print("Result : ", result)
