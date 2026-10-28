from dotenv import load_dotenv
import requests
import time
import os
from .upload import (
    get_images,
    get_last_staged_carousel_items,
    upload_carousel_to_stage,
)

load_dotenv()

ACCESS_TOKEN = os.getenv("ACCESS_TOKEN")
IG_USER_ID = os.getenv("IG_USER_ID")
GRAPH_VERSION = os.getenv("GRAPH_VERSION") or "v25.0"
BASE_URL = f"https://graph.facebook.com/{GRAPH_VERSION}"
IMAGE_DIR = os.getenv("IMAGE_DIR") or "insta_news_cards"


def poll_status(container_id, max_wait=300):
    """Poll /<container_id>?fields=status_code until FINISHED."""
    start = time.time()
    while time.time() - start < max_wait:
        url = f"{BASE_URL}/{container_id}?fields=status_code,status&access_token={ACCESS_TOKEN}"
        resp = requests.get(url=url, timeout=30).json()
        status = resp.get("status_code")
        if status == "FINISHED":
            return True
        elif status in ["ERROR", "EXPIRED"]:
            raise ValueError(f"Container {container_id} failed: {resp}")
        time.sleep(5)
    raise TimeoutError(f"Polling timeout for container {container_id}")


def create_image_container(image_filename):
    """Create carousel child container for one image."""
    image_url = image_filename
    url = f"{BASE_URL}/{IG_USER_ID}/media"
    payload = {
        "image_url": image_url,
        "is_carousel_item": "true",
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.post(url, data=payload, timeout=60).json()
    if "id" not in resp:
        raise ValueError(f"Failed to create image container for {image_filename}: {resp}")
    container_id = resp["id"]
    poll_status(container_id)
    print(f"Image child born: {container_id}")
    return container_id


def create_video_carousel_container(video_url: str):
    """Create carousel child container for the final video (`final-1.mp4`)."""
    url = f"{BASE_URL}/{IG_USER_ID}/media"
    payload = {
        "media_type": "VIDEO",
        "video_url": video_url,
        "is_carousel_item": "true",
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.post(url, data=payload, timeout=60).json()
    if "id" not in resp:
        raise ValueError(f"Failed to create video carousel container for {video_url}: {resp}")
    container_id = resp["id"]
    poll_status(container_id, max_wait=600)
    print(f"Video child born: {container_id}")
    return container_id


def create_carousel_child_container(media_url: str, media_type: str | None = None):
    """Create either a VIDEO or IMAGE carousel child container based on media type/extension."""
    is_video = (str(media_type or "").upper() == "VIDEO") or str(media_url).lower().split("?")[0].endswith(".mp4")
    if is_video:
        return create_video_carousel_container(media_url)
    return create_image_container(media_url)


def create_carousel(children_ids, caption):
    """Create parent carousel container from ordered child container IDs (1 video + 10 images)."""
    url = f"{BASE_URL}/{IG_USER_ID}/media"
    payload = {
        "media_type": "CAROUSEL",
        "children": ",".join(children_ids),
        "caption": caption,
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.post(url, data=payload, timeout=60).json()
    # shortcut: Meta Graph API /media CAROUSEL caps children at 10 on some API versions, upgrade when Meta raises Graph API CAROUSEL limit to 20
    if "id" not in resp and len(children_ids) > 10:
        print(f"⚠️ Graph API rejected {len(children_ids)} carousel items ({resp}); retrying with top 10 items (1 video + 9 cards)...")
        payload["children"] = ",".join(children_ids[:10])
        resp = requests.post(url, data=payload, timeout=60).json()
    if "id" not in resp:
        raise ValueError(f"Failed carousel: {resp}")
    carousel_id = resp["id"]
    poll_status(carousel_id, max_wait=600)
    return carousel_id


def publish(carousel_id):
    """Publish carousel container once."""
    url = f"{BASE_URL}/{IG_USER_ID}/media_publish"
    payload = {"creation_id": carousel_id, "access_token": ACCESS_TOKEN}
    resp = requests.post(url, data=payload, timeout=60).json()
    if "id" not in resp:
        raise ValueError(f"Publish failed: {resp}")
    print(f"Published! IG Media ID: {resp['id']}")
    return resp["id"]


def read_caption():
    with open(f"{IMAGE_DIR}/description.txt", "r", encoding="utf-8") as f:
        return f.read()


def _resolve_staged_carousel_items(
    staged_items: list[dict] | None = None,
    task_dir: str | None = None,
    video_path: str | None = None,
) -> list[dict]:
    """
    Resolve the ordered list of staged carousel items:
      Item 1: `final-1.mp4` (VIDEO)
      Items 2..11: `story_card_1.png` .. `story_card_10.png` (IMAGE)
    """
    if staged_items:
        return staged_items

    cached = get_last_staged_carousel_items()
    if cached:
        return cached

    try:
        remote_files = get_images()
    except Exception:
        remote_files = []

    if remote_files:
        video_items = [
            {"type": "VIDEO", "name": f.get("name", ""), "url": f["url"]}
            for f in remote_files
            if str(f.get("name") or f.get("url") or "").lower().endswith(".mp4")
        ]
        story_card_items = [
            {"type": "IMAGE", "name": f.get("name", ""), "url": f["url"]}
            for f in remote_files
            if "story_card_" in str(f.get("name") or f.get("url") or "").lower()
        ]
        if not story_card_items:
            story_card_items = [
                {"type": "IMAGE", "name": f.get("name", ""), "url": f["url"]}
                for f in remote_files
                if not str(f.get("name") or f.get("url") or "").lower().endswith(".mp4")
            ]
        combined = (video_items[:1] + story_card_items[:10]) if video_items else story_card_items[:10]
        if len(combined) >= 2 and video_items:
            return combined

    return upload_carousel_to_stage(task_dir=task_dir, video_path=video_path)


def post_to_instagram(
    staged_items: list[dict] | None = None,
    caption: str | None = None,
    task_dir: str | None = None,
    video_path: str | None = None,
):
    """
    Publish a SINGLE Instagram Carousel post containing 11 items:
      1. `final-1.mp4` (the rendered video with captions & voiceover)
      2. `story_card_1.png` through `story_card_10.png`
    """
    if ACCESS_TOKEN is None or IG_USER_ID is None or GRAPH_VERSION is None:
        raise ValueError("Access Token or UserID or Graph Version is missing, Check your .env file")

    items = _resolve_staged_carousel_items(
        staged_items=staged_items,
        task_dir=task_dir,
        video_path=video_path,
    )

    if len(items) > 11 or len(items) < 2:
        raise ValueError(f"Need 2-11 carousel items (1 video + up to 10 story cards), got {len(items)}")

    resolved_caption = caption if caption is not None else read_caption()
    print(f"Publishing single carousel with {len(items)} items ({[i.get('name') or i.get('type') for i in items]})")
    print(f"Caption - {resolved_caption}")

    try:
        children = [
            create_carousel_child_container(item["url"], item.get("type"))
            for item in items
        ]
        carousel_id = create_carousel(children, resolved_caption.strip())
        print(f"Carousel ID created - {carousel_id}")
        publish(carousel_id)
        print("Post is Live!")
        return True
    except Exception as e:
        print(f"Error while uploading - {e}")
        return False


def post_video_to_instagram(
    video_url: str,
    caption: str = "",
    card_urls: list[str] | None = None,
):
    """
    Publish `video_url` along with `card_urls` (`story_card_1..10`) together in a single Carousel post.
    Falls back to a standalone Reel only if no `card_urls` are provided.
    """
    if ACCESS_TOKEN is None or IG_USER_ID is None or GRAPH_VERSION is None:
        raise ValueError("Access Token or UserID or Graph Version is missing, Check your .env file")

    if card_urls:
        children = [create_video_carousel_container(video_url)]
        for img_url in card_urls[:10]:
            children.append(create_image_container(img_url))
        carousel_id = create_carousel(children, (caption or "").strip())
        return publish(carousel_id)

    url = f"{BASE_URL}/{IG_USER_ID}/media"
    payload = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.post(url, data=payload, timeout=60).json()
    if "id" not in resp:
        raise ValueError(f"Failed to create reel container: {resp}")
    container_id = resp["id"]
    poll_status(container_id, max_wait=600)
    media_id = publish(container_id)
    return media_id


if __name__ == "__main__":
    post_to_instagram()