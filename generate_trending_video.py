#!/usr/bin/env python3
"""
Trending Instagram Reels Video & Script Generator for AutoInsightDaily.

Generates a high-retention vertical news Reel designed to maximize Instagram
3-second hold rate, average watch time / completion rate, comments, and DM shares:
  1. Ranks & curates top high-curiosity stories (avoids low-stakes polls or slow intros).
  2. Builds a 3-second Pattern-Interrupt Cold Open Hook + Open-Loop Payoff + Comment/Share CTA script.
  3. Generates a companion viral Instagram Reels caption + top broadcast hook banner.
  4. Renders a 9:16 vertical Reel with 3s fast cuts, full-bleed center-cropped B-roll,
     chronological topic-locked clip matching, 1.15x energetic voiceover, breaking-news
     top HUD banner, lower-third readability vignette, safe-zone pop captions (72% Y),
     and driving newsroom pulse BGM.
"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "backend"))
sys.path.insert(0, str(ROOT_DIR / "news_video_engine"))

load_dotenv()

from backend.agent import AIAgent
from backend.content import (
    extract_article_image,
    filter_news_summaries,
    generate_trending_reel_metadata,
    generate_video_script,
    get_description,
    get_headlines,
    summarize_news_for_image,
    write_post_description,
)
from backend.post import post_to_instagram
from backend.upload import cleanup_server, upload_to_stage
from news_video_engine.app.config import config as mpt_config
from news_video_engine.app.models.schema import VideoParams
from news_video_engine.app.services import task as mpt_task
from news_video_engine.app.utils import utils as mpt_utils


TRENDING_VIDEO_DEFAULTS = {
    "video_aspect": "9:16",
    "video_concat_mode": "sequential",
    "video_transition_mode": "FadeIn",
    "video_clip_duration": 3,
    "match_materials_to_script": True,
    "video_count": 1,
    "voice_name": "en-US-AndrewMultilingualNeural-Male",
    "voice_volume": 1.0,
    "voice_rate": 1.18,
    "bgm_type": "random",
    "bgm_volume": 0.12,
    "subtitle_enabled": True,
    "subtitle_position": "custom",
    "custom_position": 88.5,
    "font_name": "Montserrat-Bold.ttf",
    "text_fore_color": "#FFFFFF",
    "text_background_color": "#0F172A",
    "rounded_subtitle_background": True,
    "font_size": 52,
    "stroke_color": "#000000",
    "stroke_width": 2.5,
}


def _csv_env(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [v.strip() for v in raw.split(",") if v.strip()]


def configure_video_engine() -> None:
    """Configure news_video_engine with OpenRouter/Ollama and stock video API keys."""
    run_locally = os.getenv("RUN_LOCALLY", "False").lower() == "true"
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if run_locally or not api_key:
        mpt_config.app["llm_provider"] = "ollama"
        mpt_config.app["ollama_model_name"] = os.getenv("OLLAMA_SUMMARY_MODEL", "llama3")
    else:
        mpt_config.app["llm_provider"] = "openai"
        mpt_config.app["openai_api_key"] = api_key
        mpt_config.app["openai_base_url"] = "https://openrouter.ai/api/v1"
        mpt_config.app["openai_model_name"] = os.getenv("MPT_OPENROUTER_MODEL", "openrouter/free")

    mpt_config.app["pexels_api_keys"] = _csv_env("MPT_PEXELS_API_KEYS")
    mpt_config.app["twelvelabs_api_keys"] = _csv_env("MPT_TWELVELABS_API_KEYS")
    mpt_config.app["pixabay_api_keys"] = _csv_env("MPT_PIXABAY_API_KEYS")
    mpt_config.app["coverr_api_keys"] = _csv_env("MPT_COVERR_API_KEYS")
    mpt_config.app["video_codec"] = "h264_videotoolbox"


def load_or_fetch_summaries(agent: AIAgent, model: str, fetch_fresh: bool = False, limit: int = 10) -> list[dict]:
    image_dir = Path(os.getenv("IMAGE_DIR") or "insta_news_cards")
    summaries_file = image_dir / "news_summaries.json"

    existing_valid: list[dict] = []
    if not fetch_fresh and summaries_file.exists():
        try:
            with open(summaries_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            existing_valid = filter_news_summaries(
                data if isinstance(data, list) else [],
                fetch_missing_images=True,
            )
            if len(existing_valid) >= limit:
                write_post_description(existing_valid)
                return existing_valid[:limit]
        except Exception as e:
            print(f"Warning: could not read {summaries_file}: {e}")

    # Top up or fetch fresh headlines so we have a full `limit` (10) global stories
    needed = limit - len(existing_valid)
    print(f"Fetching fresh global headlines to reach {limit} stories (currently have {len(existing_valid)})...")
    headlines = get_headlines(max(limit, 12))
    seen_titles = {
        str(item.get("headline") or item.get("original_title") or "").strip().lower()
        for item in existing_valid
    }
    summaries = list(existing_valid)
    now_iso = datetime.now().isoformat()
    for item in headlines:
        if len(summaries) >= limit:
            break
        norm_title = item["title"].strip().lower()
        if norm_title in seen_titles:
            continue
        seen_titles.add(norm_title)
        desc = get_description(item["link"], item["title"])
        summary, hashtag = summarize_news_for_image(agent, item["title"], desc, model=model)
        image_url = item.get("image_url") or extract_article_image(item["link"], item["title"])
        summaries.append(
            {
                "index": len(summaries),
                "original_title": item["title"],
                "headline": item["title"],
                "summary": summary,
                "hashtag": hashtag,
                "source": item["link"],
                "source_name": item.get("source_name", item.get("source", "")),
                "category": item.get("category", "GLOBAL NEWS"),
                "image_url": image_url,
                "generated_at": now_iso,
            }
        )
    return write_post_description(summaries)


def build_trending_script_and_metadata(max_stories: int = 10, fetch_fresh: bool = False) -> dict:
    run_locally = os.getenv("RUN_LOCALLY", "False").lower() == "true"
    provider = AIAgent.OLLAMA if run_locally else os.getenv("AI_PROVIDER", AIAgent.OPENROUTER)
    model = (
        os.getenv("OLLAMA_SUMMARY_MODEL", "llama3")
        if provider == AIAgent.OLLAMA
        else os.getenv("SUMMARY_MODEL", "openrouter/free")
    )
    agent = AIAgent(ai_provider=provider, api_key=os.getenv("OPENROUTER_API_KEY"))

    summaries = load_or_fetch_summaries(agent, model=model, fetch_fresh=fetch_fresh, limit=max(10, max_stories))
    if not summaries:
        raise RuntimeError("No valid news summaries available to generate script.")

    script = generate_video_script(agent, summaries, model=model, max_stories=max_stories)
    metadata = generate_trending_reel_metadata(summaries, script=script, max_stories=max_stories)

    image_dir = Path(os.getenv("IMAGE_DIR") or "insta_news_cards")
    image_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "script": script,
        "hook_headline": metadata["hook_headline"],
        "caption": metadata["caption"],
        "hashtags": metadata["hashtags"],
        "video_terms": metadata["video_terms"],
        "story_segments": metadata["story_segments"],
        "curated_count": metadata["curated_count"],
        "total_available_items": len(summaries),
        "estimated_duration_seconds": metadata["estimated_duration_seconds"],
        "video_params": {
            "video_subject": metadata["hook_headline"],
            "video_terms": metadata["video_terms"],
            "story_segments": metadata["story_segments"],
            **TRENDING_VIDEO_DEFAULTS,
        },
        "generated_at": datetime.now().isoformat(),
    }

    with open(image_dir / "trending_video_script.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    with open(image_dir / "description.txt", "w", encoding="utf-8") as f:
        f.write(metadata["caption"])

    return payload


def render_trending_video(
    script: str,
    subject: str,
    video_terms: list[str] | None = None,
    story_segments: list[dict] | None = None,
    voice_name: str = TRENDING_VIDEO_DEFAULTS["voice_name"],
    voice_rate: float = TRENDING_VIDEO_DEFAULTS["voice_rate"],
    clip_duration: int = TRENDING_VIDEO_DEFAULTS["video_clip_duration"],
    bgm_type: str = TRENDING_VIDEO_DEFAULTS["bgm_type"],
    bgm_volume: float = TRENDING_VIDEO_DEFAULTS["bgm_volume"],
) -> dict:
    configure_video_engine()
    task_id = mpt_utils.get_uuid()
    params = VideoParams(
        video_subject=subject or "TOP 10 GLOBAL NEWS",
        video_script=script,
        video_terms=video_terms or [],
        story_segments=story_segments,
        video_aspect=TRENDING_VIDEO_DEFAULTS["video_aspect"],
        video_concat_mode=TRENDING_VIDEO_DEFAULTS["video_concat_mode"],
        video_transition_mode=TRENDING_VIDEO_DEFAULTS["video_transition_mode"],
        video_clip_duration=clip_duration,
        match_materials_to_script=True,
        video_count=1,
        voice_name=voice_name,
        voice_volume=1.0,
        voice_rate=voice_rate,
        bgm_type="" if bgm_type in ("none", "off") else bgm_type,
        bgm_volume=bgm_volume,
        subtitle_enabled=True,
        subtitle_position=TRENDING_VIDEO_DEFAULTS["subtitle_position"],
        custom_position=TRENDING_VIDEO_DEFAULTS["custom_position"],
        font_name=TRENDING_VIDEO_DEFAULTS["font_name"],
        text_fore_color=TRENDING_VIDEO_DEFAULTS["text_fore_color"],
        text_background_color=TRENDING_VIDEO_DEFAULTS["text_background_color"],
        rounded_subtitle_background=True,
        font_size=TRENDING_VIDEO_DEFAULTS["font_size"],
        stroke_color=TRENDING_VIDEO_DEFAULTS["stroke_color"],
        stroke_width=TRENDING_VIDEO_DEFAULTS["stroke_width"],
        n_threads=8,
    )
    result = mpt_task.start(task_id=task_id, params=params, stop_at="video")
    return {"task_id": task_id, "result": result}


def publish_trending_carousel(
    task_id: str | None = None,
    video_path: str | None = None,
    caption: str | None = None,
) -> bool:
    """
    Stage and publish a SINGLE 11-item Instagram Carousel post containing:
      1. `final-1.mp4` (rendered video with captions & voiceover)
      2. `story_card_1.png` through `story_card_10.png`
    """
    task_dir = str(Path(mpt_utils.task_dir()) / task_id) if task_id else None
    staged_items = upload_to_stage(task_dir=task_dir, video_path=video_path)
    success = post_to_instagram(
        staged_items=staged_items,
        caption=caption,
        task_dir=task_dir,
        video_path=video_path,
    )
    if success:
        cleanup_server(task_dir=task_dir, video_path=video_path)
    else:
        print("⚠️ Publish did not complete; keeping staged and local files intact for retry.")
    return success


def main():
    parser = argparse.ArgumentParser(description="Generate a Trending Instagram Reels news script and video.")
    parser.add_argument("--max-stories", type=int, default=10, help="Number of top high-curiosity stories to curate (default: 10)")
    parser.add_argument("--fetch", action="store_true", help="Fetch fresh RSS headlines before generating")
    parser.add_argument("--script-only", action="store_true", help="Only generate the trending script and caption without rendering MP4")
    parser.add_argument("--publish", action="store_true", help="Publish the 11-item Carousel (final-1.mp4 + story_card_1..10) to Instagram")
    parser.add_argument("--publish-only", action="store_true", help="Publish the most recently rendered 11-item Carousel without re-rendering")
    parser.add_argument("--task-id", type=str, default=None, help="Specific video task ID to publish when using --publish-only")
    parser.add_argument("--voice", type=str, default=TRENDING_VIDEO_DEFAULTS["voice_name"], help="TTS voice name")
    parser.add_argument("--rate", type=float, default=TRENDING_VIDEO_DEFAULTS["voice_rate"], help="Voice speed multiplier (default: 1.18)")
    parser.add_argument("--clip-duration", type=int, default=TRENDING_VIDEO_DEFAULTS["video_clip_duration"], help="Max seconds per B-roll cut (default: 3)")
    args = parser.parse_args()

    if args.publish_only:
        print("\n🚀 Publishing 11-item Carousel (1 Video + 10 Story Cards) to Instagram...")
        ok = publish_trending_carousel(task_id=args.task_id)
        if not ok:
            sys.exit(1)
        return

    payload = build_trending_script_and_metadata(max_stories=args.max_stories, fetch_fresh=args.fetch)
    print("\n" + "=" * 70)
    print(f"🔥 TOP HOOK BANNER : {payload['hook_headline']}")
    print(f"📰 CURATED STORIES : {payload['curated_count']} stories with editorial hero photos")
    print(f"⏱️  EST. DURATION   : ~{payload['estimated_duration_seconds']}s ({len(payload['script'].split())} words at {args.rate}x speed)")
    print("=" * 70)
    print("\n🎙️  TRENDING REELS VOICEOVER SCRIPT:\n")
    print(payload["script"])
    print("\n📱 VIRAL INSTAGRAM REELS CAPTION:\n")
    print(payload["caption"])
    print("=" * 70)

    if args.script_only:
        print("\n✅ Saved script & metadata to insta_news_cards/trending_video_script.json and insta_news_cards/description.txt")
        return

    print("\n🎬 Rendering Trending 9:16 Instagram Reel MP4...")
    render_info = render_trending_video(
        script=payload["script"],
        subject=payload["hook_headline"],
        video_terms=payload.get("video_terms"),
        story_segments=payload.get("story_segments"),
        voice_name=args.voice,
        voice_rate=args.rate,
        clip_duration=args.clip_duration,
    )
    res = render_info.get("result") or {}
    videos = res.get("videos") or []
    if not videos:
        print(f"❌ Video generation failed for task {render_info['task_id']}")
        sys.exit(1)
    print(f"\n✅ Trending Reel rendered successfully!")
    print(f"   Task ID    : {render_info['task_id']}")
    print(f"   Video Path : {videos[0]}")

    if args.publish:
        print("\n🚀 Publishing 11-item Carousel (1 Video + 10 Story Cards) to Instagram...")
        ok = publish_trending_carousel(
            task_id=render_info["task_id"],
            video_path=videos[0],
            caption=payload["caption"],
        )
        if not ok:
            sys.exit(1)


if __name__ == "__main__":
    main()
