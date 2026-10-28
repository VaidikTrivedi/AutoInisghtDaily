import hashlib
import io
import math
import os
import re
import subprocess
from typing import Any
from urllib.parse import quote

import numpy as np
import requests
from loguru import logger
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from app.models.schema import VideoAspect
from app.services import material as material_service
from app.services import subtitle as subtitle_service
from app.utils import utils

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
}

# Category accent colors (R, G, B) for visual variety across the 10 stories
_CATEGORY_ACCENTS: list[tuple[tuple[int, int, int], tuple[int, int, int]]] = [
    ((225, 29, 72), (56, 189, 248)),    # Rose Red + Sky Cyan
    ((14, 165, 233), (250, 204, 21)),   # Electric Blue + Gold
    ((245, 158, 11), (56, 189, 248)),   # Amber + Cyan
    ((16, 185, 129), (250, 204, 21)),   # Emerald + Gold
    ((139, 92, 246), (244, 63, 94)),    # Violet + Rose
]


def _word_tokens(text: str) -> list[str]:
    return [
        w.lower()
        for w in re.findall(r"[A-Za-z0-9']+", str(text or ""))
        if len(w) >= 2
    ]


def align_story_segments_to_subtitles(
    story_segments: list[dict[str, Any]],
    subtitle_path: str,
    audio_duration: float,
) -> list[float]:
    """
    Compute exact per-story durations (in seconds) synchronized with `subtitle.srt` and `audio_duration`.
    Ensures every story scene switches at the exact moment the voiceover transitions to that story.
    """
    n_stories = len(story_segments)
    total_duration = max(1.0, float(audio_duration) + 0.15)
    if n_stories <= 0:
        return []
    if n_stories == 1:
        return [total_duration]

    narration_weights: list[float] = []
    for seg in story_segments:
        narration = str(seg.get("narration") or seg.get("summary") or seg.get("headline") or "")
        wc = len(_word_tokens(narration))
        narration_weights.append(float(max(8, wc)))

    total_weight = sum(narration_weights) or float(n_stories)

    srt_items: list[tuple[float, float, str]] = []
    if subtitle_path and os.path.exists(subtitle_path):
        try:
            raw_subs = subtitle_service.file_to_subtitles(subtitle_path)
            for _idx, timing, text in raw_subs:
                m = re.match(
                    r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)",
                    str(timing).strip(),
                )
                if m:
                    s_h, s_m, s_s, s_ms, e_h, e_m, e_s, e_ms = [int(x) for x in m.groups()]
                    start_t = s_h * 3600 + s_m * 60 + s_s + s_ms / 1000.0
                    end_t = e_h * 3600 + e_m * 60 + e_s + e_ms / 1000.0
                    srt_items.append((start_t, end_t, str(text or "").strip()))
        except Exception as exc:
            logger.warning(f"failed to parse subtitle timings for story alignment: {exc}")

    boundaries: list[float] = [0.0]
    cum_w = 0.0
    for w in narration_weights[:-1]:
        cum_w += w
        boundaries.append(total_duration * (cum_w / total_weight))
    boundaries.append(total_duration)

    if srt_items:
        for i in range(1, n_stories):
            expected_t = boundaries[i]
            prev_t = boundaries[i - 1] + 1.8
            next_max_t = total_duration - (n_stories - i) * 1.8
            if prev_t >= next_max_t:
                continue

            seg = story_segments[i]
            narration_words = _word_tokens(str(seg.get("narration") or ""))[:5]
            headline_words = [
                w for w in _word_tokens(str(seg.get("headline") or ""))
                if len(w) >= 4 and w not in {"what", "when", "where", "after", "before", "with", "from", "into"}
            ][:5]

            best_t: float | None = None
            best_score = 0.0
            for idx_sub, (sub_start, _sub_end, _sub_text) in enumerate(srt_items):
                if sub_start < prev_t or sub_start > next_max_t:
                    continue
                if abs(sub_start - expected_t) > 4.0:
                    continue
                window_text = " ".join(
                    srt_items[k][2] for k in range(idx_sub, min(len(srt_items), idx_sub + 2))
                )
                window_words = set(_word_tokens(window_text))
                if not window_words:
                    continue

                overlap_narration = sum(1 for w in narration_words if w in window_words)
                overlap_headline = sum(1.5 for w in headline_words if w in window_words)
                time_penalty = abs(sub_start - expected_t) * 0.25
                score = overlap_narration + overlap_headline - time_penalty
                if score > best_score and (overlap_narration >= 2 or overlap_headline >= 1.5):
                    best_score = score
                    best_t = sub_start

            if best_t is not None:
                boundaries[i] = best_t

    min_seg_dur = min(1.8, total_duration / max(1, n_stories))
    for i in range(1, n_stories):
        min_allowed = boundaries[i - 1] + min_seg_dur
        max_allowed = total_duration - (n_stories - i) * min_seg_dur
        boundaries[i] = max(min_allowed, min(boundaries[i], max_allowed))

    durations = [
        max(0.5, boundaries[i + 1] - boundaries[i])
        for i in range(n_stories)
    ]
    scale = total_duration / sum(durations)
    return [d * scale for d in durations]


def _fetch_wikipedia_image_bytes(query: str) -> bytes | None:
    """Lookup an entity portrait/photo from Wikipedia REST or MediaWiki pageimages search API."""
    q = (query or "").strip()
    if len(q) < 3:
        return None

    # 1. Direct summary endpoint
    try:
        api_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(q.replace(' ', '_'))}"
        resp = requests.get(api_url, headers=_HTTP_HEADERS, timeout=4)
        if resp.status_code == 200:
            data = resp.json()
            img_url = (
                (data.get("originalimage") or {}).get("source")
                or (data.get("thumbnail") or {}).get("source")
                or ""
            )
            if img_url and not str(img_url).lower().endswith(".svg"):
                img_resp = requests.get(img_url, headers=_HTTP_HEADERS, timeout=5)
                if img_resp.status_code == 200 and len(img_resp.content) > 3500:
                    return img_resp.content
    except Exception:
        pass

    # 2. Fuzzy pageimages search endpoint
    try:
        resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": q,
                "gsrlimit": 3,
                "prop": "pageimages",
                "piprop": "original|thumbnail",
                "pithumbsize": 900,
                "format": "json",
            },
            headers=_HTTP_HEADERS,
            timeout=4,
        )
        if resp.status_code == 200:
            pages = (resp.json().get("query") or {}).get("pages") or {}
            for page in sorted(pages.values(), key=lambda x: x.get("index", 99)):
                img_url = (page.get("original") or {}).get("source") or (page.get("thumbnail") or {}).get("source")
                if img_url and not str(img_url).lower().endswith(".svg"):
                    img_resp = requests.get(img_url, headers=_HTTP_HEADERS, timeout=5)
                    if img_resp.status_code == 200 and len(img_resp.content) > 3500:
                        return img_resp.content
    except Exception:
        pass

    return None


def _fetch_wikipedia_fallback_image(headline: str) -> bytes | None:
    """Fallback entity image lookup from Wikipedia if article image download fails."""
    candidates = re.findall(
        r"\b([A-Z][a-zA-Z0-9]+(?:\s+[A-Z][a-zA-Z0-9]+){0,2})\b",
        str(headline or ""),
    )
    stop_entities = {"Why", "How", "What", "When", "Where", "The", "And", "For", "With", "From", "Full", "Here", "Top", "Early"}
    for cand in candidates:
        cand_clean = cand.strip()
        if cand_clean in stop_entities or len(cand_clean) < 3:
            continue
        content = _fetch_wikipedia_image_bytes(cand_clean)
        if content:
            return content
    return None


def _download_cached_image(image_url: str, cache_dir: str, prefix: str) -> Image.Image | None:
    url = (image_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    cached_path = os.path.join(cache_dir, f"{prefix}_{url_hash}.png")
    if os.path.exists(cached_path):
        try:
            return Image.open(cached_path).convert("RGB")
        except Exception:
            pass
    try:
        resp = requests.get(url, headers=_HTTP_HEADERS, timeout=7)
        if resp.status_code == 200 and len(resp.content) > 2500:
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            if img.width >= 180 and img.height >= 140:
                img.save(cached_path)
                return img
    except Exception as exc:
        logger.warning(f"failed to download image {url}: {exc}")
    return None


def _load_story_hero_image(
    seg: dict[str, Any],
    cache_dir: str,
    fallback_video_paths: list[str] | None = None,
    story_idx: int = 0,
) -> Image.Image:
    """
    Download and open the editorial hero image (`image_url`) for a story segment.
    Falls back to Wikipedia entity image, Pexels video frame, or a styled newsroom studio card.
    """
    image_url = str(seg.get("image_url") or "").strip()
    headline = str(seg.get("headline") or "").strip()

    img = _download_cached_image(image_url, cache_dir, f"story_img_{story_idx + 1}")
    if img is not None:
        return img

    wiki_bytes = _fetch_wikipedia_fallback_image(headline)
    if wiki_bytes:
        try:
            wiki_img = Image.open(io.BytesIO(wiki_bytes)).convert("RGB")
            if wiki_img.width >= 180 and wiki_img.height >= 140:
                return wiki_img
        except Exception:
            pass

    if fallback_video_paths:
        clip_path = fallback_video_paths[story_idx % len(fallback_video_paths)]
        if clip_path and os.path.exists(clip_path):
            frame_path = os.path.join(cache_dir, f"fallback_frame_{story_idx + 1}.jpg")
            try:
                subprocess.run(
                    [
                        utils.get_ffmpeg_binary(),
                        "-y",
                        "-ss",
                        "1.0",
                        "-i",
                        clip_path,
                        "-frames:v",
                        "1",
                        frame_path,
                    ],
                    capture_output=True,
                    timeout=8,
                    check=False,
                )
                if os.path.exists(frame_path):
                    return Image.open(frame_path).convert("RGB")
            except Exception:
                pass

    fallback = Image.new("RGB", (1200, 675), (15, 23, 42))
    draw = ImageDraw.Draw(fallback)
    for y in range(675):
        r = int(15 + 25 * (y / 675))
        g = int(23 + 45 * (y / 675))
        b = int(42 + 85 * (y / 675))
        draw.line([(0, y), (1200, y)], fill=(r, g, b))
    return fallback


def _infer_runtime_scene_spec(seg: dict[str, Any]) -> tuple[str, list[str], str]:
    """
    Ensure `scene_mode`, `entities`, and `action_badge` are always populated even if a caller
    passed raw story segments without pre-computed scene metadata.
    """
    scene_mode = str(seg.get("scene_mode") or "").strip()
    entities = [str(e).strip().upper() for e in (seg.get("entities") or []) if str(e).strip()]
    action_badge = str(seg.get("action_badge") or "").strip().upper()
    headline = str(seg.get("headline") or "").strip()
    summary = str(seg.get("summary") or "").strip()
    category = str(seg.get("category") or "NEWS").strip().upper()
    comb = f"{headline}. {summary}"
    hl_lower = headline.lower()

    if not entities:
        m_vs = re.search(
            r"\b([A-Z][A-Za-z0-9'.&-]+(?:\s+[A-Z][A-Za-z0-9'.&-]+){0,2})\s+(?:vs\.?|versus|competing\s+with|breaks|beats|beating)\s+([A-Z][A-Za-z0-9'.&-]+(?:\s+[A-Z][A-Za-z0-9'.&-]+){0,2})",
            headline,
        )
        m_duo = re.search(r"\b([A-Z][a-z]+\s+[A-Z][a-z]+)\s*[-–]\s*([A-Z][a-z]+\s+[A-Z][a-z]+)\b", headline)
        for m in (m_vs, m_duo):
            if m:
                entities = [m.group(1).strip().upper()[:20], m.group(2).strip().upper()[:20]]
                break
        if len(entities) < 2:
            stop = {"WHY", "HOW", "WHAT", "WHEN", "WHERE", "THE", "THIS", "FULL", "TOP", "EARLY", "NEW", "FIRST"}
            cands = re.findall(r"\b([A-Z][a-zA-Z0-9&'.]+(?:\s+[A-Z][a-zA-Z0-9&'.]+){0,1})\b", headline)
            for c in cands:
                cu = c.strip().upper()
                if len(cu) >= 3 and cu not in stop and not any(cu in ex or ex in cu for ex in entities):
                    entities.append(cu[:20])
                if len(entities) >= 2:
                    break

    if not scene_mode:
        cues = ("vs", "versus", "competing", "trade", "breaks", "record", "challenging", "attacking", "beats", "beating", "call with", "replaced by")
        if len(entities) >= 2 and (any(c in comb.lower() for c in cues) or "SPORTS" in category):
            scene_mode = "vs_matchup"
        else:
            scene_mode = "action_split"

    if not action_badge:
        if "breaks" in hl_lower or "record" in hl_lower:
            action_badge = "RECORD CLASH • HEAD-TO-HEAD"
        elif scene_mode == "vs_matchup":
            action_badge = "HEAD-TO-HEAD SHOWDOWN"
        else:
            action_badge = f"{category[:16]} LIVE BRIEF"

    return scene_mode, entities[:2], action_badge[:28]


def _load_secondary_competitor_image(
    seg: dict[str, Any],
    hero_img: Image.Image,
    entities: list[str],
    cache_dir: str,
    story_idx: int,
) -> tuple[Image.Image, Image.Image]:
    """
    Return `(left_competitor_img, right_competitor_img)` for `vs_matchup` scenes.
    Uses `secondary_image_url` or Wikipedia lookup for the second entity; if unavailable and `hero_img`
    is a wide dual-subject image, splits `hero_img` into left and right halves so both subjects appear side-by-side.
    """
    sec_url = str(seg.get("secondary_image_url") or "").strip()
    sec_img = _download_cached_image(sec_url, cache_dir, f"story_sec_{story_idx + 1}") if sec_url else None

    if sec_img is None and len(entities) >= 2:
        for ent in (entities[1], entities[0]):
            wiki_bytes = _fetch_wikipedia_image_bytes(ent.title())
            if wiki_bytes:
                try:
                    cand = Image.open(io.BytesIO(wiki_bytes)).convert("RGB")
                    if cand.width >= 160 and cand.height >= 140 and cand.size != hero_img.size:
                        sec_img = cand
                        break
                except Exception:
                    continue

    if sec_img is not None:
        w, h = hero_img.size
        left_crop = hero_img.crop((0, 0, int(w * 0.56), h)) if w >= int(h * 1.35) else hero_img
        return left_crop, sec_img

    # shortcut: when only a single wide composite photo is available, split into left and right subject halves; upgrade to face-detector crop if needed
    w, h = hero_img.size
    if w >= int(h * 1.15):
        mid = w // 2
        overlap = int(w * 0.06)
        left_half = hero_img.crop((0, 0, min(w, mid + overlap), h))
        right_half = hero_img.crop((max(0, mid - overlap), 0, w, h))
        return left_half, right_half

    return hero_img, ImageEnhance.Color(hero_img).enhance(1.15)


def _resolve_story_broll_video(
    seg: dict[str, Any],
    story_idx: int,
    fallback_video_paths: list[str] | None,
    used_video_paths: set[str],
) -> str:
    """
    Find or download a real moving Pexels B-roll video clip matching the story's `visual_term`
    (e.g., `'cricket stadium match'`, `'soccer stadium match'`, `'astronaut spacewalk earth'`).
    """
    visual_term = str(seg.get("visual_term") or seg.get("category") or "breaking news").strip()
    try:
        candidates = material_service.search_videos_pexels(
            search_term=visual_term,
            minimum_duration=3,
            video_aspect=VideoAspect.portrait,
        )
        if not candidates:
            candidates = material_service.search_videos_pexels(
                search_term=visual_term,
                minimum_duration=3,
                video_aspect=VideoAspect.landscape,
            )
        for item in candidates[:4]:
            saved = material_service.save_video(video_url=item.url)
            if saved and os.path.exists(saved):
                if saved not in used_video_paths or len(candidates) == 1:
                    used_video_paths.add(saved)
                    return saved
    except Exception as exc:
        logger.debug(f"pexels lookup skipped for '{visual_term}': {exc}")

    if fallback_video_paths:
        valid = [p for p in fallback_video_paths if p and os.path.exists(p)]
        if valid:
            return valid[story_idx % len(valid)]
    return ""


def _decode_broll_frames(
    video_path: str,
    width: int,
    height: int,
    n_frames: int,
    fps: int = 30,
) -> list[Image.Image]:
    """
    Decode `n_frames` from `video_path` scaled & center-cropped to `(width, height)` via FFmpeg pipe.
    Returns a list of `PIL.Image` frames so every story has real 30fps moving video footage.
    """
    if not video_path or not os.path.exists(video_path) or n_frames <= 0:
        return []

    frame_bytes_len = width * height * 3
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
    cmd = [
        utils.get_ffmpeg_binary(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-stream_loop",
        "-1",
        "-i",
        video_path,
        "-vf",
        vf,
        "-r",
        str(fps),
        "-frames:v",
        str(n_frames),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    frames: list[Image.Image] = []
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        for _ in range(n_frames):
            raw = proc.stdout.read(frame_bytes_len)
            if len(raw) < frame_bytes_len:
                break
            frames.append(Image.frombytes("RGB", (width, height), raw))
        proc.stdout.close()
        proc.wait(timeout=10)
    except Exception as exc:
        logger.warning(f"failed to decode b-roll frames from {video_path}: {exc}")
    return frames


def _wrap_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 3,
) -> list[str]:
    words = str(text or "").split()
    if not words:
        return [""]
    lines: list[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_width:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                break

    consumed = sum(len(line.split()) for line in lines)
    remaining = words[consumed:]
    if remaining:
        last_line = " ".join(remaining)
        while len(last_line) > 4:
            bbox = draw.textbbox((0, 0), last_line, font=font)
            if bbox[2] - bbox[0] <= max_width:
                break
            last_line = " ".join(last_line.split()[:-1]) + "..."
            if "..." in last_line and len(last_line.split()) <= 1:
                break
        lines.append(last_line)
    return lines[:max_lines]


def _crop_and_zoom_subject(
    img: Image.Image,
    target_w: int,
    target_h: int,
    zoom: float,
    pan_x: float = 0.5,
    pan_y: float = 0.35,
    preserve_full_width: bool = False,
) -> Image.Image:
    """
    Smoothly resize & crop `img` into `(target_w, target_h)` at the given `zoom` and `(pan_x, pan_y)` focus.
    """
    iw, ih = img.size
    aspect = iw / max(1, ih)
    stage_aspect = target_w / max(1, target_h)

    if preserve_full_width and aspect >= stage_aspect * 1.05:
        zw = max(target_w, int(round(target_w * zoom)))
        zh = max(1, int(round(zw / aspect)))
        fg = img.resize((zw, zh), Image.Resampling.BILINEAR)
        cx = int(round(max(0, zw - target_w) * max(0.0, min(1.0, pan_x))))
        if zh >= target_h:
            cy = int(round(max(0, zh - target_h) * max(0.0, min(1.0, pan_y))))
            return fg.crop((cx, cy, cx + target_w, cy + target_h))
        bg_scale = max(target_w / max(1, iw), target_h / max(1, ih))
        bw, bh = max(target_w, int(iw * bg_scale)), max(target_h, int(ih * bg_scale))
        canvas = ImageEnhance.Brightness(
            img.resize((bw, bh), Image.Resampling.BILINEAR)
            .crop(((bw - target_w) // 2, (bh - target_h) // 2, (bw - target_w) // 2 + target_w, (bh - target_h) // 2 + target_h))
            .filter(ImageFilter.GaussianBlur(radius=14))
        ).enhance(0.45)
        fg_crop = fg.crop((cx, 0, cx + target_w, zh))
        canvas.paste(fg_crop, (0, (target_h - zh) // 2))
        return canvas

    base_scale = max(target_w / max(1, iw), target_h / max(1, ih))
    zw = max(target_w, int(round(iw * base_scale * zoom)))
    zh = max(target_h, int(round(ih * base_scale * zoom)))
    resized = img.resize((zw, zh), Image.Resampling.BILINEAR)
    cx = int(round(max(0, zw - target_w) * max(0.0, min(1.0, pan_x))))
    cy = int(round(max(0, zh - target_h) * max(0.0, min(1.0, pan_y))))
    return resized.crop((cx, cy, cx + target_w, cy + target_h))


def _render_vs_matchup_stage(
    stage_w: int,
    stage_h: int,
    broll_frame: Image.Image,
    left_img: Image.Image,
    right_img: Image.Image,
    entities: list[str],
    action_badge: str,
    primary_accent: tuple[int, int, int],
    secondary_accent: tuple[int, int, int],
    progress: float,
    fonts: dict[str, Any],
) -> Image.Image:
    """
    Render a full-screen Side-by-Side "VS" Competition / Showdown scene inside `(stage_w, stage_h)` (1080x1410):
      - Top Live Stadium / Context Arena (`560px` tall, full 1080px width) playing real 30fps B-roll video
      - Left & Right Competitor Split Stage (`850px` tall, full 1080px width) with opposing 30fps zoom/pan,
        slide-in clash entrance, player/entity nameplates, electric clash divider, and pulsing center 'VS' emblem.
    """
    canvas = Image.new("RGB", (stage_w, stage_h), (11, 19, 37))
    arena_h = int(round(stage_h * 0.40))  # ~564px tall full-width live stadium video
    comp_y = arena_h
    comp_h = stage_h - arena_h  # ~846px tall side-by-side VS showcase
    half_w = stage_w // 2

    # 1. Top Live Stadium / Context Video Arena (real moving 30fps B-roll covering full width)
    arena_crop = _crop_and_zoom_subject(
        broll_frame,
        target_w=stage_w,
        target_h=arena_h,
        zoom=1.02 + 0.06 * progress,
        pan_x=0.5,
        pan_y=0.45,
    )
    arena_crop = ImageEnhance.Brightness(arena_crop).enhance(0.90)
    canvas.paste(arena_crop, (0, 0))

    # 2. Opposing 30fps camera zoom & slide-in clash for Left and Right subjects
    eased = 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, progress)))
    entrance_t = min(1.0, progress / 0.12)
    entrance_ease = 1.0 - (1.0 - entrance_t) ** 3  # cubic-out spring

    left_zoom = 1.02 + 0.12 * eased
    right_zoom = 1.14 - 0.11 * eased
    left_panel = _crop_and_zoom_subject(left_img, half_w, comp_h, zoom=left_zoom, pan_x=0.35 + 0.3 * eased, pan_y=0.28)
    right_panel = _crop_and_zoom_subject(right_img, stage_w - half_w, comp_h, zoom=right_zoom, pan_x=0.65 - 0.3 * eased, pan_y=0.28)

    # Blend subtle stadium lighting from `broll_frame` into competitor panels so they feel inside the live arena
    stadium_tint = ImageEnhance.Brightness(
        broll_frame.resize((stage_w, comp_h), Image.Resampling.BILINEAR)
    ).enhance(0.35)
    left_blended = Image.blend(left_panel, stadium_tint.crop((0, 0, half_w, comp_h)), 0.14)
    right_blended = Image.blend(right_panel, stadium_tint.crop((half_w, 0, stage_w, comp_h)), 0.14)

    slide_offset = int(round((1.0 - entrance_ease) * 120))
    canvas.paste(left_blended, (-slide_offset, comp_y))
    canvas.paste(right_blended, (half_w + slide_offset, comp_y))

    overlay = Image.new("RGBA", (stage_w, stage_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Gradients at bottom of arena video and bottom of competitor panels for HUD readability
    for y in range(arena_h - 64, arena_h):
        a = int(195 * ((y - (arena_h - 64)) / 64))
        draw.line([(0, y), (stage_w, y)], fill=(8, 14, 28, a))
    for y in range(stage_h - 190, stage_h):
        a = int(235 * ((y - (stage_h - 190)) / 190))
        draw.line([(0, y), (stage_w, y)], fill=(6, 11, 24, a))

    # Top "LIVE ARENA" indicator positioned below the floating top broadcast bar (y=152)
    draw.rounded_rectangle([28, 152, 232, 192], radius=20, fill=(15, 23, 42, 220), outline=(255, 255, 255, 100), width=1)
    pulse_r = 6 + int(2 * abs(math.sin(progress * math.pi * 6)))
    draw.ellipse([46 - pulse_r, 172 - pulse_r, 46 + pulse_r, 172 + pulse_r], fill=(239, 68, 68, 255))
    draw.text((62, 161), "LIVE ARENA", font=fonts["small"], fill=(255, 255, 255, 255))

    badge_text = re.sub(r"[^\x20-\x7E•]", "", action_badge).strip() or "HEAD-TO-HEAD CLASH"
    bb = draw.textbbox((0, 0), badge_text, font=fonts["cat"])
    bw = (bb[2] - bb[0]) + 48
    bx0 = (stage_w - bw) // 2
    by0 = arena_h - 62
    draw.rounded_rectangle(
        [bx0, by0, bx0 + bw, by0 + 48],
        radius=24,
        fill=(15, 23, 42, 242),
        outline=(*secondary_accent, 235),
        width=2,
    )
    draw.text((bx0 + 24, by0 + 12), badge_text, font=fonts["cat"], fill=(*secondary_accent, 255))

    # Electric center divider line + glowing aura
    draw.line([(0, arena_h), (stage_w, arena_h)], fill=(255, 255, 255, 150), width=3)
    draw.line([(half_w, comp_y), (half_w, stage_h - 80)], fill=(*primary_accent, 145), width=9)
    draw.line([(half_w, comp_y), (half_w, stage_h - 80)], fill=(255, 255, 255, 245), width=3)

    # Pulsing Center "VS" Clash Emblem
    vs_cx, vs_cy = half_w, comp_y + (comp_h - 140) // 2
    ring_r = 52 + int(7 * abs(math.sin(progress * math.pi * 5)))
    draw.ellipse(
        [vs_cx - ring_r, vs_cy - ring_r, vs_cx + ring_r, vs_cy + ring_r],
        fill=(255, 255, 255, 42),
        outline=(*secondary_accent, 220),
        width=3,
    )
    draw.ellipse(
        [vs_cx - 42, vs_cy - 42, vs_cx + 42, vs_cy + 42],
        fill=(*primary_accent, 255),
        outline=(255, 255, 255, 255),
        width=3,
    )
    vs_bbox = draw.textbbox((0, 0), "VS", font=fonts["vs"])
    draw.text(
        (vs_cx - (vs_bbox[2] - vs_bbox[0]) // 2, vs_cy - (vs_bbox[3] - vs_bbox[1]) // 2 - 4),
        "VS",
        font=fonts["vs"],
        fill=(255, 255, 255, 255),
    )

    # Left & Right Entity Nameplates above the category/hashtag strip
    left_label = (entities[0] if len(entities) >= 1 else "CONTENDER 1")[:18]
    right_label = (entities[1] if len(entities) >= 2 else "CONTENDER 2")[:18]
    np_y0 = stage_h - 148
    np_y1 = stage_h - 94

    # Left nameplate
    draw.rounded_rectangle(
        [28, np_y0, half_w - 22, np_y1],
        radius=14,
        fill=(15, 23, 42, 238),
        outline=(*primary_accent, 245),
        width=2,
    )
    draw.rounded_rectangle([28, np_y0, 38, np_y1], radius=5, fill=(*primary_accent, 255))
    lb = draw.textbbox((0, 0), left_label, font=fonts["cat"])
    lx = 38 + ((half_w - 60) - (lb[2] - lb[0])) // 2
    draw.text((max(44, lx), np_y0 + 15), left_label, font=fonts["cat"], fill=(255, 255, 255, 255))

    # Right nameplate
    draw.rounded_rectangle(
        [half_w + 22, np_y0, stage_w - 28, np_y1],
        radius=14,
        fill=(15, 23, 42, 238),
        outline=(*secondary_accent, 245),
        width=2,
    )
    draw.rounded_rectangle([stage_w - 38, np_y0, stage_w - 28, np_y1], radius=5, fill=(*secondary_accent, 255))
    rb = draw.textbbox((0, 0), right_label, font=fonts["cat"])
    rx = half_w + 22 + ((half_w - 60) - (rb[2] - rb[0])) // 2
    draw.text((max(half_w + 28, rx), np_y0 + 15), right_label, font=fonts["cat"], fill=(*secondary_accent, 255))

    return Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")


def _render_action_split_stage(
    stage_w: int,
    stage_h: int,
    broll_frame: Image.Image,
    hero_img: Image.Image,
    entities: list[str],
    action_badge: str,
    primary_accent: tuple[int, int, int],
    secondary_accent: tuple[int, int, int],
    progress: float,
    direction: int,
    fonts: dict[str, Any],
) -> Image.Image:
    """
    Render a Full-Screen 2-Shot Broadcast Action Scene inside `(stage_w, stage_h)` (1080x1410):
      - Shot 1 (`0.0 -> 0.48`): Full-Width Cinema Split — Huge 30fps live B-roll video (`850px` tall, 1080px wide)
        + animated editorial hero photo below (`560px` tall, 1080px wide).
      - Shot 2 (`0.48 -> 1.0`): Full-Stage Live Video (`1080x1410` covering 74% of the screen!) with a sleek
        floating editorial photo showcase card in the top-right corner.
    """
    eased = 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, progress)))
    pan_x = (0.2 + 0.6 * eased) if direction >= 0 else (0.8 - 0.6 * eased)

    # In Shot 1 (0..0.48), live video is 850px tall; in Shot 2 (0.58..1.0), live video expands to full stage_h (1410px)!
    split_video_h = int(round(stage_h * 0.60))  # ~846px tall live video in Shot 1
    if progress < 0.48:
        cur_video_h = split_video_h
    elif progress < 0.58:
        t_cut = (progress - 0.48) / 0.10
        ease_cut = 0.5 - 0.5 * math.cos(math.pi * t_cut)
        cur_video_h = int(round(split_video_h + (stage_h - split_video_h) * ease_cut))
    else:
        cur_video_h = stage_h

    canvas = Image.new("RGB", (stage_w, stage_h), (11, 19, 37))

    # 1. Render huge 30fps live B-roll video in `(stage_w, cur_video_h)`
    broll_top = _crop_and_zoom_subject(
        broll_frame,
        target_w=stage_w,
        target_h=cur_video_h,
        zoom=1.02 + 0.06 * progress,
        pan_x=0.5,
        pan_y=0.45,
    )
    canvas.paste(broll_top, (0, 0))

    # 2. If in Shot 1 (`cur_video_h < stage_h`), render animated editorial photo in bottom portion
    rem_h = stage_h - cur_video_h
    if rem_h > 20:
        hero_stage = _crop_and_zoom_subject(
            hero_img,
            target_w=stage_w,
            target_h=rem_h,
            zoom=1.01 + 0.11 * eased,
            pan_x=pan_x,
            pan_y=0.35,
            preserve_full_width=True,
        )
        canvas.paste(hero_stage, (0, cur_video_h))

    overlay = Image.new("RGBA", (stage_w, stage_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Top "LIVE VIDEO" badge below the floating top broadcast bar (y=152)
    draw.rounded_rectangle([28, 152, 218, 192], radius=20, fill=(15, 23, 42, 220), outline=(255, 255, 255, 100), width=1)
    pulse_r = 6 + int(2 * abs(math.sin(progress * math.pi * 6)))
    draw.ellipse([46 - pulse_r, 172 - pulse_r, 46 + pulse_r, 172 + pulse_r], fill=(239, 68, 68, 255))
    draw.text((62, 161), "LIVE VIDEO", font=fonts["small"], fill=(255, 255, 255, 255))

    # When in Shot 2 (`rem_h <= 80`, full-stage live video), display floating Editorial Photo Showcase card in top-right
    if rem_h <= 80:
        pip_w, pip_h = 330, 210
        pip_x, pip_y = stage_w - pip_w - 28, 152
        pip_frame = _crop_and_zoom_subject(hero_img, pip_w, pip_h, zoom=1.04, pan_x=pan_x, pan_y=0.35)
        draw.rounded_rectangle(
            [pip_x - 4, pip_y - 4, pip_x + pip_w + 4, pip_y + pip_h + 4],
            radius=18,
            fill=(15, 23, 42, 235),
            outline=(*secondary_accent, 235),
            width=3,
        )
        overlay.paste(pip_frame.convert("RGBA"), (pip_x, pip_y))
        draw.rounded_rectangle([pip_x + 10, pip_y + 10, pip_x + 142, pip_y + 38], radius=10, fill=(15, 23, 42, 230))
        draw.text((pip_x + 20, pip_y + 14), "NEWS PHOTO", font=fonts["small"], fill=(*secondary_accent, 255))
    else:
        draw.line([(0, cur_video_h), (stage_w, cur_video_h)], fill=(*secondary_accent, 235), width=3)

    # Bottom gradient for callout & category badges
    for y in range(stage_h - 190, stage_h):
        a = int(235 * ((y - (stage_h - 190)) / 190))
        draw.line([(0, y), (stage_w, y)], fill=(6, 11, 24, a))

    # Visual Impact / Action Nature Callout Pill above the category/hashtag strip
    entity_prefix = f"{entities[0]}  •  " if entities else ""
    clean_badge = re.sub(r"[^\x20-\x7E•]", "", action_badge).strip()
    callout_text = f"{entity_prefix}{clean_badge}"[:38]
    cb = draw.textbbox((0, 0), callout_text, font=fonts["cat"])
    cw = min(stage_w - 56, (cb[2] - cb[0]) + 48)
    cx0 = 28
    cy0 = stage_h - 146
    draw.rounded_rectangle(
        [cx0, cy0, cx0 + cw, cy0 + 50],
        radius=14,
        fill=(15, 23, 42, 238),
        outline=(*primary_accent, 245),
        width=2,
    )
    draw.rounded_rectangle([cx0, cy0, cx0 + 10, cy0 + 50], radius=5, fill=(*primary_accent, 255))
    draw.text((cx0 + 24, cy0 + 13), callout_text, font=fonts["cat"], fill=(255, 255, 255, 255))

    return Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")


def _build_story_foreground_hud(
    seg: dict[str, Any],
    video_width: int,
    video_height: int,
    fonts: dict[str, Any],
) -> tuple[Image.Image, Image.Image, tuple[int, int, int, int]]:
    """
    Pre-render the transparent foreground HUD layers (`top_hud_rgba`, `headline_card_rgba`, `stage_box`)
    for a Full-Screen Broadcast Layout where the video stage covers `y = 0..1410` (74% of the 1920px screen)
    and the compact lower-third (`y = 1418..1920`) holds the News Headline Card and Voiceover Caption.
    """
    story_num = int(seg.get("story_number") or 1)
    total_stories = int(seg.get("total_stories") or 10)
    headline = str(seg.get("headline") or "Breaking Global News").strip()
    source_name = str(seg.get("source_name") or "Global News").strip().upper()
    category = str(seg.get("category") or "TOP STORY").strip().upper()
    hashtag = str(seg.get("hashtag") or "#BreakingNews").strip()

    primary_accent, secondary_accent = _CATEGORY_ACCENTS[(story_num - 1) % len(_CATEGORY_ACCENTS)]

    stage_h = 1410
    hud = Image.new("RGBA", (video_width, video_height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(hud)

    # Subtle top readability vignette over the top of the full-bleed video stage (y = 0..155)
    for y in range(155):
        alpha = int(170 * (1 - y / 155))
        draw.line([(0, y), (video_width, y)], fill=(4, 8, 18, alpha))

    # Bottom lower-third dock background (y = 1410..1920)
    for y in range(stage_h, video_height):
        alpha = int(215 + 35 * ((y - stage_h) / max(1, video_height - stage_h)))
        draw.line([(0, y), (video_width, y)], fill=(6, 11, 23, min(250, alpha)))
    draw.line([(0, stage_h), (video_width, stage_h)], fill=(*primary_accent, 220), width=3)

    # Top Broadcast Header Pill floating over full-bleed video (y = 52..112)
    pill_x0, pill_y0, pill_x1, pill_y1 = 28, 52, video_width - 28, 112
    draw.rounded_rectangle(
        [pill_x0, pill_y0, pill_x1, pill_y1],
        radius=30,
        fill=(15, 23, 42, 230),
        outline=(255, 255, 255, 85),
        width=2,
    )
    badge_w = 248
    draw.rounded_rectangle(
        [pill_x0, pill_y0, pill_x0 + badge_w, pill_y1],
        radius=30,
        fill=(*primary_accent, 255),
    )
    draw.text((pill_x0 + 48, pill_y0 + 16), f"TOP {total_stories} NEWS", font=fonts["badge"], fill=(255, 255, 255, 255))

    right_header = f"STORY #{story_num} OF {total_stories}  •  {source_name[:18]}"
    rh_bbox = draw.textbbox((0, 0), right_header, font=fonts["badge"])
    rh_w = rh_bbox[2] - rh_bbox[0]
    rh_x = pill_x0 + badge_w + ((pill_x1 - (pill_x0 + badge_w)) - rh_w) // 2
    draw.text((rh_x, pill_y0 + 16), right_header, font=fonts["badge"], fill=(248, 250, 252, 255))

    # Category & Hashtag pills overlaid near the bottom of the full-screen video stage (y = 1344..1390)
    cat_bbox = draw.textbbox((0, 0), category, font=fonts["cat"])
    cat_pw = (cat_bbox[2] - cat_bbox[0]) + 36
    cat_y0 = stage_h - 68
    draw.rounded_rectangle(
        [28, cat_y0, 28 + cat_pw, cat_y0 + 46],
        radius=12,
        fill=(*primary_accent, 255),
    )
    draw.text((46, cat_y0 + 11), category, font=fonts["cat"], fill=(255, 255, 255, 255))

    tag_label = f"{hashtag.upper()}  •  {source_name}"
    tag_bbox = draw.textbbox((0, 0), tag_label, font=fonts["cat"])
    tag_pw = (tag_bbox[2] - tag_bbox[0]) + 36
    tag_x0 = max(40 + cat_pw, video_width - 28 - tag_pw)
    draw.rounded_rectangle(
        [tag_x0, cat_y0, video_width - 28, cat_y0 + 46],
        radius=12,
        fill=(15, 23, 42, 235),
        outline=(*secondary_accent, 185),
        width=2,
    )
    draw.text((tag_x0 + 18, cat_y0 + 11), tag_label, font=fonts["cat"], fill=(*secondary_accent, 255))

    # Compact Lower-Third Headline Card sprite (y = 1424..1658) leaving bottom space (y = 1675..1850) for voiceover captions
    hl_w, hl_h = video_width - 56, 234
    hl_sprite = Image.new("RGBA", (hl_w + 12, hl_h + 12), (0, 0, 0, 0))
    hl_draw = ImageDraw.Draw(hl_sprite)
    hl_draw.rounded_rectangle(
        [0, 0, hl_w + 8, hl_h + 9],
        radius=24,
        fill=(0, 0, 0, 150),
    )
    hl_draw.rounded_rectangle(
        [4, 4, hl_w + 4, hl_h + 4],
        radius=22,
        fill=(15, 23, 42, 248),
        outline=(255, 255, 255, 90),
        width=2,
    )
    hl_draw.rounded_rectangle(
        [24, 24, 36, hl_h - 18],
        radius=6,
        fill=(*primary_accent, 255),
    )

    hl_lines = _wrap_text_lines(hl_draw, headline.upper(), fonts["headline"], max_width=hl_w - 82, max_lines=3)
    line_spacing = 44
    total_text_h = len(hl_lines) * line_spacing
    start_ty = 4 + max(18, (hl_h - 42 - total_text_h) // 2)
    for idx_line, line in enumerate(hl_lines):
        ty = start_ty + idx_line * line_spacing
        hl_draw.text((54, ty + 2), line, font=fonts["headline"], fill=(0, 0, 0, 195))
        hl_draw.text((52, ty), line, font=fonts["headline"], fill=(255, 255, 255, 255))

    sub_text = f"VERIFIED REPORT  •  {source_name}  •  WATCH TILL #{total_stories}"
    hl_draw.text((54, hl_h - 32), sub_text, font=fonts["sub"], fill=(148, 163, 184, 240))

    return hud, hl_sprite, (0, 0, video_width, stage_h)


def render_story_segments_video(
    task_id: str,
    story_segments: list[dict[str, Any]],
    subtitle_path: str,
    audio_duration: float,
    output_file: str,
    video_width: int = 1080,
    video_height: int = 1920,
    fps: int = 30,
    fallback_video_paths: list[str] | None = None,
) -> str:
    """
    Render a full `1080x1920` 30fps Broadcast Story Video (`combined-1.mp4`) where each of the N stories
    combines real moving Pexels B-roll video with either:
      - Side-by-Side "VS" Competition / Matchup scenes (`vs_matchup`), or
      - Multi-Cut Live Video + Picture-in-Picture Editorial Showcase scenes (`action_split`),
    plus smooth whip-slide transitions, animated headline cards, and a live filling progress bar.
    """
    output_dir = os.path.dirname(output_file)
    os.makedirs(output_dir, exist_ok=True)
    font_path = os.path.join(utils.font_dir(), "Montserrat-Bold.ttf")
    if not os.path.exists(font_path):
        font_path = os.path.join(utils.font_dir(), "STHeitiMedium.ttc")

    try:
        fonts = {
            "badge": ImageFont.truetype(font_path, 23),
            "cat": ImageFont.truetype(font_path, 22),
            "small": ImageFont.truetype(font_path, 19),
            "headline": ImageFont.truetype(font_path, 35),
            "sub": ImageFont.truetype(font_path, 21),
            "vs": ImageFont.truetype(font_path, 30),
        }
    except Exception:
        default_font = ImageFont.load_default()
        fonts = {k: default_font for k in ("badge", "cat", "small", "headline", "sub", "vs")}

    durations = align_story_segments_to_subtitles(
        story_segments=story_segments,
        subtitle_path=subtitle_path,
        audio_duration=audio_duration,
    )
    logger.info(
        f"rendering {len(story_segments)} dynamic broadcast scenes "
        f"(total={sum(durations):.2f}s): {[round(d, 2) for d in durations]}"
    )

    ffmpeg_bin = utils.get_ffmpeg_binary()
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{video_width}x{video_height}",
        "-r",
        str(fps),
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        output_file,
    ]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    used_video_paths: set[str] = set()
    prev_last_frame: Image.Image | None = None

    try:
        assert proc.stdin is not None
        for idx, (seg, seg_duration) in enumerate(zip(story_segments, durations)):
            story_num = int(seg.get("story_number") or (idx + 1))
            total_stories = int(seg.get("total_stories") or len(story_segments))
            primary_accent, secondary_accent = _CATEGORY_ACCENTS[(story_num - 1) % len(_CATEGORY_ACCENTS)]

            scene_mode, entities, action_badge = _infer_runtime_scene_spec(seg)
            hero_img = _load_story_hero_image(
                seg=seg,
                cache_dir=output_dir,
                fallback_video_paths=fallback_video_paths,
                story_idx=idx,
            )

            left_img, right_img = (
                _load_secondary_competitor_image(seg, hero_img, entities, output_dir, idx)
                if scene_mode == "vs_matchup"
                else (hero_img, hero_img)
            )

            n_frames = max(1, int(round(seg_duration * fps)))
            broll_path = _resolve_story_broll_video(
                seg=seg,
                story_idx=idx,
                fallback_video_paths=fallback_video_paths,
                used_video_paths=used_video_paths,
            )
            # Decode at 720x1280 HD vertical resolution for crisp full-screen stage video
            broll_frames = _decode_broll_frames(
                video_path=broll_path,
                width=720,
                height=1280,
                n_frames=n_frames,
                fps=fps,
            )

            logger.info(
                f"story #{story_num}/{total_stories}: mode={scene_mode}, entities={entities}, "
                f"badge='{action_badge}', broll={bool(broll_frames)} ({os.path.basename(broll_path) if broll_path else 'pan_fallback'})"
            )

            hud_rgba, hl_sprite, stage_box = _build_story_foreground_hud(
                seg=seg,
                video_width=video_width,
                video_height=video_height,
                fonts=fonts,
            )
            sx, sy, sw, sh = stage_box

            direction = 1 if idx % 2 == 0 else -1
            bar_x0, bar_y0, bar_x1, bar_y1 = 32, 124, video_width - 32, 134
            total_bar_w = bar_x1 - bar_x0
            seg_gap = 6
            seg_w = max(8, (total_bar_w - seg_gap * max(0, total_stories - 1)) // max(1, total_stories))

            for f_idx in range(n_frames):
                progress = f_idx / max(1, n_frames - 1)

                # 1. Moving 30fps background frame (from live Pexels B-roll or animated pan)
                if broll_frames:
                    raw_broll = broll_frames[f_idx % len(broll_frames)]
                else:
                    raw_broll = _crop_and_zoom_subject(
                        hero_img,
                        target_w=720,
                        target_h=1280,
                        zoom=1.08 + 0.14 * progress,
                        pan_x=progress if direction > 0 else (1.0 - progress),
                        pan_y=0.5,
                    )

                bg_frame = ImageEnhance.Brightness(
                    raw_broll.filter(ImageFilter.GaussianBlur(radius=12)).resize(
                        (video_width, video_height), Image.Resampling.BILINEAR
                    )
                ).enhance(0.30)

                # 2. Render dynamic 30fps full-screen story stage (`1080x1410`, covering 74% of screen)
                if scene_mode == "vs_matchup":
                    stage_img = _render_vs_matchup_stage(
                        stage_w=sw,
                        stage_h=sh,
                        broll_frame=raw_broll,
                        left_img=left_img,
                        right_img=right_img,
                        entities=entities,
                        action_badge=action_badge,
                        primary_accent=primary_accent,
                        secondary_accent=secondary_accent,
                        progress=progress,
                        fonts=fonts,
                    )
                else:
                    stage_img = _render_action_split_stage(
                        stage_w=sw,
                        stage_h=sh,
                        broll_frame=raw_broll,
                        hero_img=hero_img,
                        entities=entities,
                        action_badge=action_badge,
                        primary_accent=primary_accent,
                        secondary_accent=secondary_accent,
                        progress=progress,
                        direction=direction,
                        fonts=fonts,
                    )

                bg_frame.paste(stage_img, (sx, sy))

                # 3. Composite floating broadcast HUD shell over the full-screen stage + lower-third dock
                frame_rgba = Image.alpha_composite(bg_frame.convert("RGBA"), hud_rgba)
                frame_rgb = frame_rgba.convert("RGB")

                # 4. Animate Lower-Third Headline Card entrance (y = 1424..1658, leaving y = 1675..1850 for captions)
                hl_entrance = min(1.0, f_idx / max(1.0, fps * 0.32))
                hl_ease = 1.0 - (1.0 - hl_entrance) ** 3
                hl_y = 1422 + int(round((1.0 - hl_ease) * 44))
                frame_rgb.paste(hl_sprite, (24, hl_y), hl_sprite)

                # 5. Live pulsing broadcast dot & continuously filling segmented progress bar
                live_draw = ImageDraw.Draw(frame_rgb)
                dot_r = 7 + int(2 * abs(math.sin(f_idx * 0.25)))
                live_draw.ellipse([58 - dot_r, 82 - dot_r, 58 + dot_r, 82 + dot_r], fill=(255, 255, 255))

                for s_idx in range(total_stories):
                    bx0 = bar_x0 + s_idx * (seg_w + seg_gap)
                    bx1 = min(bar_x1, bx0 + seg_w) if s_idx < total_stories - 1 else bar_x1
                    if s_idx + 1 < story_num:
                        live_draw.rounded_rectangle([bx0, bar_y0, bx1, bar_y1], radius=5, fill=primary_accent)
                    elif s_idx + 1 == story_num:
                        live_draw.rounded_rectangle([bx0, bar_y0, bx1, bar_y1], radius=5, fill=(45, 58, 78))
                        fill_w = max(6, int(round((bx1 - bx0) * progress)))
                        live_draw.rounded_rectangle([bx0, bar_y0, min(bx1, bx0 + fill_w), bar_y1], radius=5, fill=secondary_accent)
                    else:
                        live_draw.rounded_rectangle([bx0, bar_y0, bx1, bar_y1], radius=5, fill=(45, 58, 78))

                # 6. Whip-slide transition across the first 7 frames (0.23s) between consecutive stories
                if idx > 0 and prev_last_frame is not None and f_idx < 7:
                    t_trans = (f_idx + 1) / 7.0
                    ease_trans = 1.0 - (1.0 - t_trans) ** 3
                    offset_x = int(round(video_width * (1.0 - ease_trans)))
                    trans_canvas = Image.new("RGB", (video_width, video_height))
                    if offset_x > 0:
                        trans_canvas.paste(
                            prev_last_frame.crop((video_width - offset_x, 0, video_width, video_height)),
                            (0, 0),
                        )
                    trans_canvas.paste(
                        frame_rgb.crop((0, 0, video_width - offset_x, video_height)),
                        (offset_x, 0),
                    )
                    frame_rgb = trans_canvas

                if f_idx == int(min(n_frames - 1, fps * 0.45)):
                    # Save standalone news card image for separate Instagram carousel/story upload
                    cards_dir = os.getenv("IMAGE_DIR") or os.path.join(utils.root_dir(), "..", "insta_news_cards")
                    try:
                        os.makedirs(cards_dir, exist_ok=True)
                        frame_rgb.save(os.path.join(cards_dir, f"post_{idx}.png"))
                        frame_rgb.save(os.path.join(cards_dir, f"story_card_{idx + 1}.png"))
                        frame_rgb.save(os.path.join(output_dir, f"story_card_{idx + 1}.png"))
                    except Exception as save_exc:
                        logger.debug(f"could not save standalone card post_{idx}.png: {save_exc}")

                if f_idx == n_frames - 1:
                    prev_last_frame = frame_rgb.copy()

                proc.stdin.write(frame_rgb.tobytes())

        proc.stdin.close()
        stderr_bytes = proc.stderr.read() if proc.stderr else b""
        ret = proc.wait(timeout=180)
        if ret != 0:
            raise RuntimeError(
                f"ffmpeg story renderer exited with code {ret}: {stderr_bytes.decode('utf-8', errors='ignore')[-400:]}"
            )
    except Exception:
        proc.kill()
        raise

    logger.success(f"rendered synchronized story video: {output_file}")
    return output_file
