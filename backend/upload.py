import glob
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from dotenv import load_dotenv
import requests

load_dotenv()

STAGING_URL = os.getenv("STAGING_URL") or "https://vaidiktrivedi.ca/ig_staging.php"
IMAGE_DIR = os.getenv("IMAGE_DIR") or "insta_news_cards"
# Staging server accepts up to 200MB and Instagram Carousel VIDEO allows up to 100MB.
MAX_VIDEO_SIZE_MB = float(os.getenv("MAX_VIDEO_SIZE_MB") or 95.0)

# Stores the most recently staged 11-item carousel list in exact order:
# [{"type": "VIDEO", "name": "final-1.mp4", "path": ..., "url": ...}, {"type": "IMAGE", "name": "story_card_1.png", ...}, ...]
_LAST_STAGED_CAROUSEL_ITEMS: list[dict] = []


def _get_ffmpeg_binary() -> str:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"


def compress_video_if_needed(
    file_path: str,
    max_size_mb: float | None = None,
) -> str:
    """
    If `file_path` is an `.mp4` exceeding `max_size_mb` (default 18MB), compress it in-place
    using H.264 CRF 23 + 2.6Mbps maxrate (`+faststart`) so there is no visible quality loss
    and it stays well under PHP staging and Instagram Carousel size limits.
    """
    if not file_path or not os.path.isfile(file_path) or not file_path.lower().endswith(".mp4"):
        return file_path

    limit_mb = float(max_size_mb if max_size_mb is not None else MAX_VIDEO_SIZE_MB)
    size_bytes = os.path.getsize(file_path)
    size_mb = size_bytes / (1024 * 1024)
    if size_mb <= limit_mb:
        return file_path

    ffmpeg_bin = _get_ffmpeg_binary()
    tmp_path = f"{file_path}.compressed.mp4"
    print(f"🗜️ Compressing {os.path.basename(file_path)} ({size_mb:.1f} MB > {limit_mb:.1f} MB limit)...")
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        file_path,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-maxrate",
        "2600k",
        "-bufsize",
        "5200k",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        tmp_path,
    ]
    try:
        subprocess.run(cmd, check=True, timeout=300)
        if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
            new_mb = os.path.getsize(tmp_path) / (1024 * 1024)
            if os.path.getsize(tmp_path) < size_bytes:
                os.replace(tmp_path, file_path)
                print(f"✅ Compressed {os.path.basename(file_path)}: {size_mb:.1f} MB -> {new_mb:.1f} MB")
            else:
                os.remove(tmp_path)
    except Exception as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        print(f"⚠️ Video compression skipped for {file_path}: {exc}")
    return file_path


def resolve_carousel_media_files(
    task_dir: str | None = None,
    video_path: str | None = None,
    expected_cards: int = 10,
) -> list[str]:
    """
    Resolve the 11 carousel files in exact publication order:
      1. Final rendered video with captions & voiceover (`final-1.mp4`)
      2. Story cards `story_card_1.png` .. `story_card_10.png` (fallback to `post_0.png` .. `post_9.png`)
    """
    resolved_video = None
    if video_path and os.path.isfile(video_path):
        resolved_video = os.path.abspath(video_path)
    elif task_dir and os.path.isfile(os.path.join(task_dir, "final-1.mp4")):
        resolved_video = os.path.abspath(os.path.join(task_dir, "final-1.mp4"))
    elif os.path.isfile(os.path.join(IMAGE_DIR, "final-1.mp4")):
        resolved_video = os.path.abspath(os.path.join(IMAGE_DIR, "final-1.mp4"))
    else:
        repo_root = Path(__file__).resolve().parent.parent
        candidates = sorted(
            repo_root.glob("news_video_engine/storage/tasks/*/final-1.mp4"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            resolved_video = str(candidates[0].resolve())

    search_dirs: list[str] = []
    if task_dir and os.path.isdir(task_dir):
        search_dirs.append(os.path.abspath(task_dir))
    if resolved_video:
        vid_dir = os.path.dirname(resolved_video)
        if vid_dir not in search_dirs:
            search_dirs.append(vid_dir)
    if os.path.isdir(IMAGE_DIR):
        abs_img_dir = os.path.abspath(IMAGE_DIR)
        if abs_img_dir not in search_dirs:
            search_dirs.append(abs_img_dir)

    card_files: list[str] = []
    for d in search_dirs:
        numbered_cards = [
            os.path.join(d, f"story_card_{i}.png")
            for i in range(1, expected_cards + 1)
            if os.path.isfile(os.path.join(d, f"story_card_{i}.png"))
        ]
        if len(numbered_cards) >= 2:
            card_files = numbered_cards
            break

    if not card_files:
        for d in search_dirs:
            post_cards = [
                os.path.join(d, f"post_{i}.png")
                for i in range(expected_cards)
                if os.path.isfile(os.path.join(d, f"post_{i}.png"))
            ]
            if len(post_cards) >= 2:
                card_files = post_cards
                break

    media_files: list[str] = []
    if resolved_video:
        media_files.append(resolved_video)
    media_files.extend(card_files[:expected_cards])
    return media_files


def upload_file_to_stage(file_path: str) -> str:
    """Uploads a single file (video or image) to staging and returns its public URL."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")
    if file_path.lower().endswith(".mp4"):
        compress_video_if_needed(file_path)
    with open(file_path, "rb") as f:
        files = {"file": f}
        response = requests.post(f"{STAGING_URL}?action=upload", files=files, timeout=300)
    if response.status_code != 200:
        raise ConnectionError(f"Failed to upload file {file_path}: {response.text}")
    data = response.json()
    if "public_url" not in data:
        raise ConnectionError(f"Staging upload response missing public_url for {file_path}: {data}")
    return data["public_url"]


def upload_carousel_to_stage(
    task_dir: str | None = None,
    video_path: str | None = None,
) -> list[dict]:
    """
    Uploads the 11 carousel items (1 video `final-1.mp4` + 10 images `story_card_1..10.png`)
    to the staging server in exact order and returns their metadata dicts.
    """
    global _LAST_STAGED_CAROUSEL_ITEMS
    files_to_upload = resolve_carousel_media_files(task_dir=task_dir, video_path=video_path)
    if not files_to_upload:
        print(f"No carousel media files found in {task_dir or IMAGE_DIR}")
        return []

    print(f"Found {len(files_to_upload)} carousel items (video + story cards). Starting upload...")
    staged_items: list[dict] = []

    for file_path in files_to_upload:
        try:
            public_url = upload_file_to_stage(file_path)
            media_type = "VIDEO" if file_path.lower().endswith(".mp4") else "IMAGE"
            item = {
                "type": media_type,
                "name": os.path.basename(file_path),
                "path": file_path,
                "url": public_url,
            }
            staged_items.append(item)
            print(f"✅ Uploaded [{media_type}]: {item['name']} -> {public_url}")
        except Exception as exc:
            print(f"❌ Failed {file_path}: {exc}")

    _LAST_STAGED_CAROUSEL_ITEMS = list(staged_items)
    return staged_items


def get_last_staged_carousel_items() -> list[dict]:
    """Return the most recently staged ordered carousel items (`1 video + 10 story cards`)."""
    return list(_LAST_STAGED_CAROUSEL_ITEMS)


def upload_all_images() -> list[str]:
    """Uploads the full 11-item carousel (final video + story_card_1..10) and returns public URLs in order."""
    staged = upload_carousel_to_stage()
    return [item["url"] for item in staged]


def get_images():
    """Fetches the list of files currently on the server, sorted in carousel order (video first, then story_card_1..10)."""
    print("\nVerifying server state...")
    headers = {"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"}
    response = requests.get(f"{STAGING_URL}?action=getImagesMetadata&_t={time.time()}", headers=headers, timeout=30)
    if response.status_code == 200:
        images = response.json()
        if isinstance(images, list):
            def _sort_key(item: dict) -> tuple[int, int, str]:
                name = str(item.get("name") or item.get("url") or "").lower()
                if name.endswith(".mp4"):
                    return (0, 0, name)
                m = re.search(r"story_card_(\d+)", name)
                if m:
                    return (1, int(m.group(1)), name)
                m_post = re.search(r"post_(\d+)", name)
                if m_post:
                    return (2, int(m_post.group(1)), name)
                return (3, 999, name)
            images.sort(key=_sort_key)
        return images
    else:
        print("Failed to retrieve metadata.")
        raise ConnectionError("Something went wrong")


def cleanup_server(task_dir: str | None = None, video_path: str | None = None):
    """
    Triggers remote staging cleanup and removes local generated files ONLY after a successful publish.
    """
    global _LAST_STAGED_CAROUSEL_ITEMS
    print("\nTriggering server cleanup...")
    try:
        headers = {"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"}
        response = requests.post(f"{STAGING_URL}?action=cleanup&_t={time.time()}", headers=headers, timeout=30)
        if response.status_code == 200:
            print(f"Success: {response.json().get('deleted_count', 0)} files removed from server.")
        else:
            print("Cleanup failed.")
            return
        staged_snapshot = list(_LAST_STAGED_CAROUSEL_ITEMS)
        _LAST_STAGED_CAROUSEL_ITEMS = []
        remove_from_local(task_dir=task_dir, video_path=video_path, staged_items=staged_snapshot)
    except Exception as e:
        print(f"Error while removing file from stage - {e}")


def upload_to_stage(task_dir: str | None = None, video_path: str | None = None):
    if STAGING_URL is None or not os.path.exists(IMAGE_DIR):
        raise ValueError("Staging URL or Image Directory is missing, check .env")

    staged = upload_carousel_to_stage(task_dir=task_dir, video_path=video_path)
    if staged:
        print(f"Staged {len(staged)} carousel items in order:")
        for idx, item in enumerate(staged, start=1):
            print(f"  {idx}. [{item['type']}] {item['name']} -> {item['url']}")
    return staged


def remove_from_local(
    task_dir: str | None = None,
    video_path: str | None = None,
    staged_items: list[dict] | None = None,
):
    for ext in ('*.jpg', '*.jpeg', '*.png', '*.webp', '*.mp4', '*.txt', '*.json'):
        for file_path in glob.glob(os.path.join(IMAGE_DIR, ext)):
            try:
                os.remove(file_path)
                print(f"Removed: {file_path}")
            except Exception as e:
                print(f"Failed to remove {file_path}: {e}")

    tasks_root = (Path(__file__).resolve().parent.parent / "news_video_engine" / "storage" / "tasks").resolve()
    candidate_dirs: set[Path] = set()
    if task_dir:
        candidate_dirs.add(Path(task_dir).resolve())
    if video_path:
        candidate_dirs.add(Path(video_path).resolve().parent)
    for item in staged_items or []:
        p = item.get("path")
        if p:
            candidate_dirs.add(Path(str(p)).resolve().parent)

    for d in candidate_dirs:
        if d.is_dir() and tasks_root in d.parents:
            try:
                shutil.rmtree(d)
                print(f"Removed task directory: {d}")
            except Exception as e:
                print(f"Failed to remove task directory {d}: {e}")
    

if __name__ == "__main__":
    upload_to_stage()
    

if __name__ == "__main__1":
    get_images()
    cleanup_server()