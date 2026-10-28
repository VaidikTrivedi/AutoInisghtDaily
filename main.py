import os
import sys

# Add backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "backend"))

from dotenv import load_dotenv
from generate_trending_video import (
    build_trending_script_and_metadata,
    publish_trending_carousel,
    render_trending_video,
)

load_dotenv()

if __name__ == "__main__":
    payload = build_trending_script_and_metadata(max_stories=10, fetch_fresh=True)
    render_info = render_trending_video(
        script=payload["script"],
        subject=payload["hook_headline"],
        video_terms=payload.get("video_terms"),
        story_segments=payload.get("story_segments"),
    )
    res = render_info.get("result") or {}
    videos = res.get("videos") or []
    if not videos:
        print("Video generation failed.")
        sys.exit(1)

    success = publish_trending_carousel(
        task_id=render_info["task_id"],
        video_path=videos[0],
        caption=payload["caption"],
    )
    if not success:
        print("Post failed, please manually check the staging URL and post to Instagram.")