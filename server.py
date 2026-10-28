"""
AutoInsightDaily - FastAPI Backend Server
Provides REST API endpoints for the news automation pipeline.
"""

import os
import sys
import json
import asyncio
from datetime import datetime
from typing import List, Optional, Dict, Any
from pathlib import Path

from fastapi import FastAPI, HTTPException, BackgroundTasks, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.requests import Request
from pydantic import BaseModel
from dotenv import load_dotenv

# Add backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
MPT_DIR = Path(__file__).resolve().parent / "news_video_engine"
if MPT_DIR.exists():
    sys.path.insert(0, str(MPT_DIR))

from backend.agent import AIAgent
from backend.content import (
    GLOBAL_NEWS_SOURCES,
    extract_article_image,
    get_headlines,
    summarize_news_for_image,
    get_description,
    write_post_description,
    filter_news_summaries,
    generate_video_script,
    generate_trending_reel_metadata,
    rank_stories_for_trending_reel,
    stats,
)
from backend.image_generator import generate_images, generate_background_image_prompt, generate_background_image, print_news_on_image, save_image
from backend.upload import upload_all_images, get_images, cleanup_server, upload_to_stage, upload_file_to_stage, upload_carousel_to_stage
from backend.post import post_to_instagram, post_video_to_instagram, read_caption
from generate_trending_video import render_trending_video
from news_video_engine.app.controllers.v1.video import create_task as mpt_create_task, sm as mpt_state
from news_video_engine.app.models.schema import TaskVideoRequest
from news_video_engine.app.config import config as mpt_config
from news_video_engine.app.utils import utils as mpt_utils
from news_video_engine.app.services.voice import (
    get_all_azure_voices,
    get_chatterbox_voices,
    get_elevenlabs_voices,
    get_gemini_voices,
    get_mimo_voices,
    get_siliconflow_voices,
)

load_dotenv()

# --- App Settings ---
# Centralized, runtime-configurable settings
app_settings = {
    "ai_provider": os.getenv("AI_PROVIDER", AIAgent.OPENROUTER),
    "summary_model": os.getenv("SUMMARY_MODEL", "openrouter/free"),
    "image_model": os.getenv("IMAGE_MODEL", "sourceful/riverflow-v2-fast"),
    "translation_model": os.getenv("TRANSLATION_MODEL", "translategemma"),
    "run_locally": os.getenv("RUN_LOCALLY", "False").lower() == "true",
}

# --- State Persistence ---
STATE_FILE = Path("pipeline_state.json")

def _load_today_summaries_from_file() -> List[Dict]:
    """Load today's summaries from news_summaries.json if available."""
    return _load_summaries_from_file(require_today=True)

def _load_summaries_from_file(require_today: bool = False) -> List[Dict]:
    """Load summaries from news_summaries.json, optionally requiring today's timestamp."""
    image_dir = os.getenv("IMAGE_DIR") or "insta_news_cards"
    summaries_file = Path(image_dir) / "news_summaries.json"
    if not summaries_file.exists():
        return []
    try:
        with open(summaries_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list) or not data:
            return []

        if require_today:
            ts_raw = data[0].get("generated_at") if isinstance(data[0], dict) else None
            if not ts_raw:
                return []
            ts_str = str(ts_raw).replace("Z", "+00:00")
            if datetime.fromisoformat(ts_str).date() != datetime.now().date():
                return []

        return [item for item in data if isinstance(item, dict) and item.get("headline") and item.get("summary")]
    except Exception:
        return []

def save_state():
    """Save current pipeline state to disk for persistence across restarts."""
    state_data = {
        "pipeline_state": pipeline_state,
        "activity_log": activity_log[-50:],  # Keep last 50 activities
        "news_cache": news_cache,
        "summaries_cache": summaries_cache,
        "saved_at": datetime.now().isoformat()
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state_data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Warning: Could not save state: {e}")

def load_state():
    """Load pipeline state from disk on startup."""
    global pipeline_state, activity_log, news_cache, summaries_cache
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            
            # Restore state (but reset status to idle on restart)
            pipeline_state.update(state_data.get("pipeline_state", {}))
            pipeline_state["status"] = "idle"  # Always start idle
            pipeline_state["current_step"] = ""
            pipeline_state["progress"] = 0
            
            activity_log.extend(state_data.get("activity_log", []))
            news_cache.extend(state_data.get("news_cache", []))
            summaries_cache.extend(state_data.get("summaries_cache", []))
            
            saved_at = state_data.get("saved_at", "unknown")
            print(f"✅ Restored state from {saved_at}")
            print(f"   - {len(news_cache)} headlines cached")
            print(f"   - {len(summaries_cache)} summaries cached")
            print(f"   - {len(activity_log)} activity entries")
        except Exception as e:
            print(f"Warning: Could not load state: {e}")

# --- App Configuration ---
app = FastAPI(
    title="AutoInsightDaily",
    description="AI-powered Instagram News Automation",
    version="1.0.0"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Static files and templates
app.mount("/static", StaticFiles(directory="frontend/static"), name="static")
templates = Jinja2Templates(directory="frontend/templates")

# --- Global State ---
pipeline_state = {
    "status": "idle",  # idle, running, completed, error
    "current_step": "",
    "progress": 0,
    "message": "",
    "last_run": None,
    "error": None,
    "images_completed": 0,
    "images_total": 0
}

activity_log: List[Dict] = []
news_cache: List[Dict] = []
summaries_cache: List[Dict] = []
connected_websockets: List[WebSocket] = []

# Load saved state on startup
load_state()

# --- Pydantic Models ---
class NewsSource(BaseModel):
    category: str
    url: str
    source_name: str

class HeadlineItem(BaseModel):
    title: str
    source: str
    link: str
    selected: bool = True

class SummarizeRequest(BaseModel):
    headline: str
    description: Optional[str] = None

class GenerateImageRequest(BaseModel):
    index: int
    headline: str
    summary: str
    hashtag: str = ""

class SettingsUpdate(BaseModel):
    run_locally: Optional[bool] = None
    openrouter_api_key: Optional[str] = None
    headline_limit: Optional[int] = None
    auto_cleanup: Optional[bool] = None

class AIProviderUpdate(BaseModel):
    provider: str
    models: Optional[Dict[str, str]] = None

class AISettingsUpdate(BaseModel):
    ai_provider: Optional[str] = None
    summary_model: Optional[str] = None
    image_model: Optional[str] = None

class GenerateVideoRequest(BaseModel):
    script: str
    subject: str = "TOP 10 GLOBAL NEWS"
    video_terms: Optional[List[str]] = None
    story_segments: Optional[List[Dict[str, Any]]] = None
    video_aspect: str = "9:16"
    video_count: int = 1
    voice_name: str = "en-US-AndrewMultilingualNeural-Male"
    voice_rate: float = 1.18
    video_clip_duration: int = 3
    video_transition_mode: Optional[str] = "FadeIn"
    bgm_type: str = "random"
    bgm_volume: float = 0.12
    subtitle_position: str = "custom"
    custom_position: float = 88.5
    font_name: str = "Montserrat-Bold.ttf"
    font_size: int = 52
    text_fore_color: str = "#FFFFFF"
    text_background_color: str = "#0F172A"
    stroke_color: str = "#000000"
    stroke_width: float = 2.5

class PublishVideoRequest(BaseModel):
    task_id: str
    caption: Optional[str] = None

def _csv_env(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [v.strip() for v in raw.split(",") if v.strip()]

# --- Helper Functions ---
def log_activity(action: str, status: str = "success", details: Optional[Dict[str, Any]] = None, step: Optional[str] = None):
    """Add entry to activity log with rich details."""
    entry = {
        "timestamp": datetime.now().isoformat(),
        "action": action,
        "status": status,
        "step": step,
        "details": details or {}
    }
    activity_log.insert(0, entry)
    if len(activity_log) > 100:
        activity_log.pop()
    
    if status in ["success", "error"]:
        save_state()

async def broadcast_state():
    """Broadcast pipeline state to all connected WebSocket clients."""
    for ws in connected_websockets:
        try:
            await ws.send_json(pipeline_state)
        except:
            pass

def get_agent():
    """Initialize AI agent based on current application settings."""
    global app_settings
    
    if app_settings["run_locally"] and app_settings["ai_provider"] == AIAgent.OPENROUTER:
        if os.getenv("AI_PROVIDER") is None:
             app_settings["ai_provider"] = AIAgent.OLLAMA

    if app_settings["ai_provider"] == AIAgent.OLLAMA:
        if "openrouter" in app_settings["summary_model"] or "/" in app_settings["summary_model"]:
            app_settings["summary_model"] = os.getenv("OLLAMA_SUMMARY_MODEL", "llama3")

    api_key = os.getenv("OPENROUTER_API_KEY")
    return AIAgent(ai_provider=app_settings["ai_provider"], api_key=api_key)

# --- Page Routes ---
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Render main dashboard."""
    return templates.TemplateResponse(request=request, name="index.html")

# --- API Routes ---

# Pipeline Status
@app.get("/api/status")
async def get_status():
    """Get current pipeline status."""
    return {
        "pipeline": pipeline_state,
        "stats": stats,
        "activity": activity_log[:10]
    }

@app.websocket("/ws/status")
async def websocket_status(websocket: WebSocket):
    """WebSocket endpoint for real-time status updates."""
    await websocket.accept()
    connected_websockets.append(websocket)
    try:
        while True:
            await websocket.send_json(pipeline_state)
            await asyncio.sleep(1)
    except WebSocketDisconnect:
        connected_websockets.remove(websocket)

# News Sources
@app.get("/api/sources")
async def get_sources():
    """Get all configured RSS sources."""
    sources = {
        key: {"url": val["url"], "name": val["name"], "category": val["category"]}
        for key, val in GLOBAL_NEWS_SOURCES.items()
    }
    return {"sources": sources}

# Headlines
@app.post("/api/headlines/fetch")
async def fetch_headlines(limit: int = 10):
    """Fetch headlines from all sources."""
    global news_cache, pipeline_state
    
    pipeline_state["status"] = "running"
    pipeline_state["current_step"] = "Fetching headlines"
    pipeline_state["progress"] = 10
    await broadcast_state()
    
    log_activity("Starting headline fetch", "running", {"limit": limit}, step="fetch")
    
    try:
        headlines = get_headlines(limit)
        news_cache = [
            {
                "title": h["title"],
                "source": h["source"],
                "source_name": h.get("source_name", h["source"]),
                "category": h.get("category", "GLOBAL NEWS"),
                "link": h["link"],
                "image_url": h.get("image_url", ""),
                "selected": True,
            }
            for h in headlines
        ]
        
        sources = {}
        for h in headlines:
            src = h["source"]
            sources[src] = sources.get(src, 0) + 1
        
        pipeline_state["status"] = "idle"
        pipeline_state["current_step"] = ""
        pipeline_state["progress"] = 0
        log_activity(
            f"Fetched {len(headlines)} headlines", 
            "success", 
            {"count": len(headlines), "sources": sources},
            step="fetch"
        )
        await broadcast_state()
        
        return {"headlines": news_cache, "count": len(news_cache)}
    except Exception as e:
        pipeline_state["status"] = "error"
        pipeline_state["error"] = str(e)
        log_activity(f"Failed to fetch headlines: {e}", "error", {"error": str(e)}, step="fetch")
        await broadcast_state()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/headlines")
async def get_cached_headlines():
    """Get cached headlines."""
    return {"headlines": news_cache}

@app.put("/api/headlines/{index}/toggle")
async def toggle_headline(index: int):
    """Toggle headline selection."""
    if 0 <= index < len(news_cache):
        news_cache[index]["selected"] = not news_cache[index]["selected"]
        return {"success": True, "headline": news_cache[index]}
    raise HTTPException(status_code=404, detail="Headline not found")

# Summarization
@app.post("/api/summarize")
async def summarize_single(request: SummarizeRequest):
    """Summarize a single headline."""
    try:
        agent = get_agent()
        description = request.description or request.headline
        summary, hashtag = summarize_news_for_image(agent, request.headline, description, model=app_settings["summary_model"])
        return {"summary": summary, "hashtag": hashtag}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/summarize/batch")
async def summarize_batch():
    """Summarize all selected headlines."""
    global summaries_cache, pipeline_state
    
    selected = [h for h in news_cache if h.get("selected", True)]
    if not selected:
        raise HTTPException(status_code=400, detail="No headlines selected")
    
    pipeline_state["status"] = "running"
    pipeline_state["current_step"] = "Summarizing headlines"
    pipeline_state["progress"] = 20
    await broadcast_state()
    
    log_activity(f"Starting AI summarization of {len(selected)} headlines", "running", {"count": len(selected)}, step="summarize")
    
    try:
        agent = get_agent()
        summaries_cache = []
        run_timestamp = datetime.now().isoformat()
        
        for i, news in enumerate(selected):
            pipeline_state["progress"] = 20 + int((i / len(selected)) * 40)
            pipeline_state["message"] = f"Summarizing {i+1}/{len(selected)}"
            await broadcast_state()
            
            description = get_description(news["link"], news["title"])
            summary, hashtag = summarize_news_for_image(agent, news["title"], description, model=app_settings["summary_model"])
            image_url = news.get("image_url") or extract_article_image(news["link"], news["title"])
            
            summaries_cache.append({
                "index": i,
                "original_title": news["title"],
                "headline": news["title"],
                "summary": summary,
                "hashtag": hashtag,
                "source": news["link"],
                "source_name": news.get("source_name", news.get("source", "")),
                "category": news.get("category", ""),
                "image_url": image_url,
                "generated_at": run_timestamp,
            })
            
            log_activity(
                f"Summarized: {news['title'][:50]}...", 
                "success", 
                {"index": i+1, "total": len(selected)},
                step="summarize"
            )
        
        pipeline_state["status"] = "idle"
        pipeline_state["current_step"] = ""
        pipeline_state["progress"] = 0
        pipeline_state["message"] = ""
        summaries_cache = filter_news_summaries(summaries_cache)
        write_post_description(summaries_cache)
        log_activity(
            f"Completed summarization of {len(summaries_cache)} headlines", 
            "success", 
            {
                "count": len(summaries_cache),
                "ai_provider": agent.ai_provider,
                "model": app_settings["summary_model"]
            },
            step="summarize"
        )
        await broadcast_state()
        
        return {"summaries": summaries_cache, "count": len(summaries_cache)}
    except Exception as e:
        pipeline_state["status"] = "error"
        pipeline_state["error"] = str(e)
        log_activity(f"Summarization failed: {e}", "error", {"error": str(e)}, step="summarize")
        await broadcast_state()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/summaries")
async def get_summaries():
    """Get cached summaries."""
    return {"summaries": summaries_cache}

@app.put("/api/summaries/{index}")
async def update_summary(index: int, summary: str, hashtag: str = ""):
    """Update a summary manually."""
    if 0 <= index < len(summaries_cache):
        summaries_cache[index]["summary"] = summary
        if hashtag:
            summaries_cache[index]["hashtag"] = hashtag
        return {"success": True, "summary": summaries_cache[index]}
    raise HTTPException(status_code=404, detail="Summary not found")

@app.post("/api/script/generate")
async def generate_script_from_summaries(max_stories: int = 10):
    """Generate a high-retention trending Instagram Reels script and caption from cached/file summaries."""
    global summaries_cache
    summaries = summaries_cache or _load_today_summaries_from_file() or _load_summaries_from_file(require_today=False)
    summaries = filter_news_summaries(summaries, fetch_missing_images=True)
    if summaries:
        summaries_cache = summaries
        write_post_description(summaries_cache)
    if not summaries:
        raise HTTPException(status_code=400, detail="No summaries found in cache or news_summaries.json")

    agent = get_agent()
    script = await asyncio.to_thread(
        generate_video_script,
        agent,
        summaries,
        app_settings["summary_model"],
        max_stories,
    )
    if not script:
        raise HTTPException(status_code=500, detail="Failed to generate narration script")

    metadata = generate_trending_reel_metadata(summaries, script=script, max_stories=max_stories)
    image_dir = os.getenv("IMAGE_DIR") or "insta_news_cards"
    os.makedirs(image_dir, exist_ok=True)
    try:
        with open(Path(image_dir) / "trending_video_script.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "script": script,
                    "hook_headline": metadata["hook_headline"],
                    "caption": metadata["caption"],
                    "hashtags": metadata["hashtags"],
                    "video_terms": metadata["video_terms"],
                    "story_segments": metadata["story_segments"],
                    "curated_count": metadata["curated_count"],
                    "total_available_items": len(summaries),
                    "estimated_duration_seconds": metadata["estimated_duration_seconds"],
                    "generated_at": datetime.now().isoformat(),
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
        with open(Path(image_dir) / "description.txt", "w", encoding="utf-8") as f:
            f.write(metadata["caption"])
    except Exception as e:
        print(f"Warning: could not persist trending_video_script.json: {e}")

    log_activity(
        f"Generated trending Reel script ({metadata['curated_count']} stories, ~{metadata['estimated_duration_seconds']}s)",
        "success",
        {
            "items": metadata["curated_count"],
            "words": len(script.split()),
            "duration_seconds": metadata["estimated_duration_seconds"],
        },
        step="video",
    )
    return {
        "script": script,
        "items": metadata["curated_count"],
        "total_items": len(summaries),
        "hook_headline": metadata["hook_headline"],
        "caption": metadata["caption"],
        "hashtags": metadata["hashtags"],
        "video_terms": metadata["video_terms"],
        "story_segments": metadata["story_segments"],
        "estimated_duration_seconds": metadata["estimated_duration_seconds"],
    }

def _configure_money_printer_openrouter():
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if app_settings.get("ai_provider") == AIAgent.OLLAMA or not api_key:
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


@app.post("/api/video/generate")
async def generate_video_with_money_printer(http_request: Request, request: GenerateVideoRequest):
    """Generate trending Instagram Reel video using embedded MoneyPrinterTurbo logic."""
    script = request.script.strip()
    if not script:
        raise HTTPException(status_code=400, detail="script is required")
    try:
        _configure_money_printer_openrouter()
        transition_mode = request.video_transition_mode
        if transition_mode in ("", "None", "none"):
            transition_mode = None
        bgm_type = "" if request.bgm_type in ("none", "None", "off", "false") else (request.bgm_type or "random")
        resolved_terms = request.video_terms
        resolved_segments = request.story_segments
        if not resolved_terms or not resolved_segments:
            try:
                summaries = summaries_cache or _load_today_summaries_from_file() or _load_summaries_from_file(require_today=False)
                if summaries:
                    meta = generate_trending_reel_metadata(summaries, script=script, max_stories=10)
                    if not resolved_terms:
                        resolved_terms = meta.get("video_terms")
                    if not resolved_segments:
                        resolved_segments = meta.get("story_segments")
            except Exception:
                pass
        payload = mpt_create_task(
            http_request,
            TaskVideoRequest(
                video_subject=request.subject.strip() or "TOP 10 GLOBAL NEWS",
                video_script=script,
                video_terms=resolved_terms,
                story_segments=resolved_segments,
                video_aspect=request.video_aspect, # type: ignore
                video_count=request.video_count,
                voice_name=request.voice_name.strip() or "en-US-AndrewMultilingualNeural-Male",
                voice_rate=max(0.8, min(1.5, float(request.voice_rate or 1.18))),
                video_clip_duration=max(2, min(8, int(request.video_clip_duration or 3))),
                video_transition_mode=transition_mode, # type: ignore
                bgm_type=bgm_type,
                bgm_volume=max(0.0, min(0.5, float(request.bgm_volume if request.bgm_volume is not None else 0.12))),
                match_materials_to_script=True,
                subtitle_enabled=True,
                subtitle_position=request.subtitle_position or "custom",
                custom_position=float(request.custom_position or 88.5),
                font_name=request.font_name or "Montserrat-Bold.ttf",
                font_size=int(request.font_size or 52),
                text_fore_color=request.text_fore_color or "#FFFFFF",
                text_background_color=request.text_background_color or "#0F172A",
                rounded_subtitle_background=True,
                stroke_color=request.stroke_color or "#000000",
                stroke_width=float(request.stroke_width or 2.5),
            ),
            stop_at="video",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if isinstance(payload, dict):
        task_id = (payload.get("data") or {}).get("task_id") # type: ignore
    else:
        # Handle cases where payload might not be a dictionary
        task_id = None
    return {
        "success": True,
        "task_id": task_id,
        "money_printer_response": payload,
    }

def _video_url_from_task_output(task_id: str, file_path: str) -> Optional[str]:
    task_dir = (Path(mpt_utils.task_dir()) / task_id).resolve()
    p = Path(file_path).resolve()
    if not p.exists():
        return None
    if task_dir not in p.parents and p != task_dir:
        return None
    return f"/api/video/file/{task_id}/{p.name}"

def _get_or_restore_video_task(task_id: str) -> Optional[Dict[str, Any]]:
    task = mpt_state.state.get_task(task_id)
    if task:
        return task
    tasks_root = Path(mpt_utils.task_dir()).resolve()
    task_dir = (tasks_root / task_id).resolve()
    if tasks_root not in task_dir.parents or not task_dir.is_dir():
        return None
    final_videos = [
        str(p.resolve())
        for p in sorted(task_dir.glob("final-*.mp4"))
        if p.is_file() and p.stem.removeprefix("final-").isdigit()
    ]
    if final_videos:
        combined_videos = [
            str(p.resolve())
            for p in sorted(task_dir.glob("combined-*.mp4"))
            if p.is_file() and p.stem.removeprefix("combined-").isdigit()
        ]
        mpt_state.state.update_task(
            task_id,
            state=1,
            progress=100,
            videos=final_videos,
            combined_videos=combined_videos,
        )
        return mpt_state.state.get_task(task_id)
    return None

@app.get("/api/video/task/{task_id}")
async def get_video_task(task_id: str):
    task = _get_or_restore_video_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Video task not found")
    videos = task.get("videos", []) or []
    video_urls = []
    for v in videos: # type: ignore
        if isinstance(v, str):
            u = _video_url_from_task_output(task_id, v)
            if u:
                video_urls.append(u)
    return {
        "task_id": task_id,
        "state": task.get("state"),
        "progress": task.get("progress", 0),
        "videos": video_urls,
        "raw_videos": videos,
    }

@app.get("/api/video/file/{task_id}/{filename}")
async def get_video_file(task_id: str, filename: str):
    task_dir = (Path(mpt_utils.task_dir()) / task_id).resolve()
    file_path = (task_dir / filename).resolve()
    if task_dir not in file_path.parents:
        raise HTTPException(status_code=403, detail="Invalid file path")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Video file not found")
    return FileResponse(str(file_path))

@app.post("/api/video/publish")
async def publish_video_to_instagram(request: PublishVideoRequest):
    task = _get_or_restore_video_task(request.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Video task not found")
    videos = task.get("videos", []) or []
    if not videos:
        raise HTTPException(status_code=400, detail="No generated video found for this task")
    if task.get("state") != 1:
        raise HTTPException(status_code=400, detail="Video task is not complete yet")

    first_video = videos[0] # type: ignore
    if not isinstance(first_video, str):
        raise HTTPException(status_code=400, detail="Invalid video output path")
    try:
        task_dir = str((Path(mpt_utils.task_dir()) / request.task_id).resolve())
        staged_items = await asyncio.to_thread(
            upload_carousel_to_stage,
            task_dir,
            first_video,
        )
        caption = request.caption if request.caption is not None else read_caption().strip()
        success = await asyncio.to_thread(
            post_to_instagram,
            staged_items,
            caption or "",
            task_dir,
            first_video,
        )
        if not success:
            raise RuntimeError("Carousel publication failed; staged and local files kept for retry")
        await asyncio.to_thread(cleanup_server, task_dir, first_video)
        return {
            "success": True,
            "items_count": len(staged_items),
            "video_url": staged_items[0]["url"] if staged_items else None,
            "carousel_urls": [item["url"] for item in staged_items],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/video/voices")
async def get_video_voices():
    default_voice = "en-US-AndrewMultilingualNeural-Male"
    featured_voices = [
        "en-US-AndrewMultilingualNeural-Male",
        "en-US-AvaMultilingualNeural-Female",
        "en-US-BrianMultilingualNeural-Male",
        "en-US-EmmaMultilingualNeural-Female",
        "en-US-GuyNeural-Male",
        "en-US-AriaNeural-Female",
        "en-US-ChristopherNeural-Male",
        "en-GB-RyanNeural-Male",
        "en-GB-SoniaNeural-Female",
        "en-US-JennyNeural-Female",
    ]
    voices = list(featured_voices)
    voices.extend(get_all_azure_voices())
    voices.extend(get_siliconflow_voices())
    voices.extend(get_gemini_voices())
    voices.extend(get_mimo_voices())
    voices.extend(get_chatterbox_voices())
    voices.extend(get_elevenlabs_voices(mpt_config.elevenlabs.get("api_key", "")))
    deduped = sorted(set(v for v in voices if v and v not in featured_voices))
    return {"default_voice": default_voice, "voices": [*featured_voices, *deduped]}

# Image Generation
async def _generate_images_background():
    """Background task for image generation."""
    global pipeline_state
    
    try:
        agent = get_agent()
        image_dir = os.getenv("IMAGE_DIR") or "insta_news_cards"
        os.makedirs(image_dir, exist_ok=True)
        generated_images = []
        total = len(summaries_cache)
        
        for i, news in enumerate(summaries_cache):
            pipeline_state["images_total"] = total
            pipeline_state["progress"] = 60 + int((i / total) * 30)
            pipeline_state["message"] = f"Generating image {i+1}/{total}"
            await broadcast_state()
            
            for attempt in range(3):
                try:
                    image_bg_prompt = generate_background_image_prompt(agent, news["headline"])
                    background_image = generate_background_image(agent, image_bg_prompt, model=app_settings["image_model"])
                    
                    if background_image:
                        news_post = print_news_on_image(background_image, news["headline"], news["summary"])
                        image_path = f"{image_dir}/post_{news['index']}.png"
                        save_image(news_post, image_path)
                        generated_images.append(image_path)
                        
                        log_activity(
                            f"Generated image {i+1}/{total}", 
                            "success", 
                            {"index": i+1, "attempt": attempt+1, "file": f"post_{news['index']}.png"},
                            step="generate"
                        )
                        break
                except Exception as e:
                    if attempt == 2:
                        log_activity(f"Failed image {i+1} after 3 attempts", "error", {"error": str(e)}, step="generate")
            pipeline_state["images_completed"] = i + 1
            pipeline_state["progress"] = 60 + int(((i + 1) / total) * 30)
            await broadcast_state()
        
        write_post_description(summaries_cache)
        
        pipeline_state["status"] = "idle"
        pipeline_state["current_step"] = ""
        pipeline_state["progress"] = 0
        pipeline_state["message"] = ""
        pipeline_state["images_completed"] = total
        log_activity(
            f"Completed image generation", 
            "success", 
            {"count": len(generated_images), "image_dir": image_dir},
            step="generate"
        )
        await broadcast_state()
        
    except Exception as e:
        pipeline_state["status"] = "error"
        pipeline_state["error"] = str(e)
        log_activity(f"Image generation failed: {e}", "error", {"error": str(e)}, step="generate")
        await broadcast_state()

@app.post("/api/images/generate")
async def generate_all_images(background_tasks: BackgroundTasks):
    """Start image generation in background."""
    global pipeline_state, summaries_cache
    
    summaries_cache = filter_news_summaries(summaries_cache)
    if summaries_cache:
        write_post_description(summaries_cache)
    if not summaries_cache:
        raise HTTPException(status_code=400, detail="No summaries to generate images for")
    
    pipeline_state["status"] = "running"
    pipeline_state["current_step"] = "Generating images"
    pipeline_state["progress"] = 60
    pipeline_state["images_completed"] = 0
    pipeline_state["images_total"] = len(summaries_cache)
    await broadcast_state()
    
    log_activity(f"Starting image generation for {len(summaries_cache)} summaries", "running", {"count": len(summaries_cache)}, step="generate")
    
    background_tasks.add_task(_generate_images_background)
    
    return {"success": True, "status": "started", "total": len(summaries_cache)}

@app.get("/api/images")
async def list_images():
    """List all generated images."""
    image_dir = os.getenv("IMAGE_DIR") or "insta_news_cards"
    images = []
    
    if os.path.exists(image_dir):
        for f in sorted(os.listdir(image_dir)):
            if f.endswith(('.png', '.jpg', '.jpeg')):
                images.append({
                    "name": f,
                    "path": f"/api/images/file/{f}",
                    "size": os.path.getsize(os.path.join(image_dir, f))
                })
    
    return {"images": images}

@app.get("/api/images/file/{filename}")
async def get_image_file(filename: str):
    """Serve an image file."""
    image_dir = os.getenv("IMAGE_DIR") or "insta_news_cards"
    file_path = os.path.join(image_dir, filename)
    
    if os.path.exists(file_path):
        return FileResponse(file_path)
    raise HTTPException(status_code=404, detail="Image not found")

# Staging & Upload
@app.post("/api/staging/upload")
async def upload_to_staging():
    """Upload images to staging server."""
    global pipeline_state
    
    pipeline_state["status"] = "running"
    pipeline_state["current_step"] = "Uploading to staging"
    pipeline_state["progress"] = 90
    await broadcast_state()
    
    log_activity("Starting upload to staging server", "running", step="upload")
    
    try:
        urls = upload_all_images()
        
        pipeline_state["status"] = "idle"
        pipeline_state["current_step"] = ""
        pipeline_state["progress"] = 0
        log_activity(
            f"Uploaded {len(urls)} images to staging", 
            "success", 
            {"count": len(urls)},
            step="upload"
        )
        await broadcast_state()
        
        return {"success": True, "urls": urls, "count": len(urls)}
    except Exception as e:
        pipeline_state["status"] = "error"
        pipeline_state["error"] = str(e)
        log_activity(f"Upload failed: {e}", "error", {"error": str(e)}, step="upload")
        await broadcast_state()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/staging/images")
async def get_staging_images():
    """Get images currently on staging server."""
    try:
        images = get_images()
        return {"images": images}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/staging/cleanup")
async def cleanup_staging():
    """Clean up staging server."""
    try:
        cleanup_server()
        log_activity("Cleaned up staging server", "success", step="cleanup")
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# Instagram Publishing
@app.post("/api/instagram/post")
async def publish_to_instagram():
    """Publish carousel to Instagram."""
    global pipeline_state
    
    pipeline_state["status"] = "running"
    pipeline_state["current_step"] = "Publishing to Instagram"
    pipeline_state["progress"] = 95
    await broadcast_state()
    
    log_activity("Starting Instagram publication", "running", step="post")
    
    try:
        success = post_to_instagram()
        
        if success:
            cleanup_server()
            pipeline_state["status"] = "completed"
            pipeline_state["last_run"] = datetime.now().isoformat()
            log_activity("Posted to Instagram successfully", "success", step="post")
        else:
            pipeline_state["status"] = "error"
            pipeline_state["error"] = "Post failed"
            log_activity("Instagram post failed", "error", step="post")
        
        pipeline_state["current_step"] = ""
        pipeline_state["progress"] = 0
        await broadcast_state()
        
        return {"success": success}
    except Exception as e:
        pipeline_state["status"] = "error"
        pipeline_state["error"] = str(e)
        log_activity(f"Instagram post failed: {e}", "error", {"error": str(e)}, step="post")
        await broadcast_state()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/instagram/status")
async def get_instagram_status():
    """Check Instagram connection status."""
    access_token = os.getenv("ACCESS_TOKEN")
    ig_user_id = os.getenv("IG_USER_ID")
    
    return {
        "connected": bool(access_token and ig_user_id),
        "user_id": ig_user_id[:10] + "..." if ig_user_id else None
    }

# Settings
@app.get("/api/settings")
async def get_settings():
    """Get current settings."""
    global app_settings
    
    return {
        "run_locally": app_settings["run_locally"],
        "ai_provider": app_settings["ai_provider"],
        "summary_model": app_settings["summary_model"],
        "image_model": app_settings["image_model"],
        "has_openrouter_key": bool(os.getenv("OPENROUTER_API_KEY")),
        "image_dir": os.getenv("IMAGE_DIR") or "insta_news_cards",
        "staging_url": os.getenv("STAGING_URL") or "",
        "has_instagram": bool(os.getenv("ACCESS_TOKEN") and os.getenv("IG_USER_ID")),
    }

@app.post("/api/ai/settings")
async def set_ai_settings(settings: AISettingsUpdate):
    """Update AI provider and models."""
    global app_settings
    
    if settings.ai_provider:
        if settings.ai_provider not in [AIAgent.OLLAMA, AIAgent.OPENROUTER]:
            raise HTTPException(status_code=400, detail=f"Invalid provider: {settings.ai_provider}")
        if settings.ai_provider == AIAgent.OPENROUTER and not os.getenv("OPENROUTER_API_KEY"):
            raise HTTPException(status_code=400, detail="OpenRouter API key not configured")
        app_settings["ai_provider"] = settings.ai_provider

    if settings.summary_model:
        app_settings["summary_model"] = settings.summary_model
    
    if settings.image_model:
        app_settings["image_model"] = settings.image_model

    if settings.ai_provider and settings.summary_model is None:
        if settings.ai_provider == AIAgent.OLLAMA:
            app_settings["summary_model"] = os.getenv("OLLAMA_SUMMARY_MODEL", "llama3")
        else:
            app_settings["summary_model"] = "openrouter/free"

    log_activity(
        f"AI settings updated", 
        "success", 
        {"provider": app_settings['ai_provider'], "summary_model": app_settings['summary_model'], "image_model": app_settings['image_model']}
    )
    
    return {"success": True, "settings": app_settings}

@app.post("/api/ai/provider")
async def set_ai_provider(config: AIProviderUpdate):
    """(DEPRECATED) Update AI provider and models."""
    update = AISettingsUpdate(ai_provider=config.provider)
    if config.models:
        if "summary" in config.models:
            update.summary_model = config.models.get("summary")
        if "image" in config.models:
            update.image_model = config.models.get("image")
            
    return await set_ai_settings(update)

@app.get("/api/ai/status")
async def get_ai_status():
    """Check AI provider status."""
    global app_settings
    
    get_agent()
    
    current_provider = app_settings["ai_provider"]
    
    if current_provider == AIAgent.OLLAMA:
        try:
            import requests
            response = requests.get("http://localhost:11434/api/tags", timeout=5)
            models = response.json().get("models", [])
            return {
                "provider": "ollama",
                "status": "connected",
                "models": [m["name"] for m in models],
                "current_models": {
                    "summary": app_settings["summary_model"],
                    "image": app_settings["image_model"]
                }
            }
        except:
            return {
                "provider": "ollama", 
                "status": "disconnected", 
                "models": [],
                "current_models": {
                    "summary": app_settings["summary_model"],
                    "image": app_settings["image_model"]
                }
            }
    else:
        has_key = bool(os.getenv("OPENROUTER_API_KEY"))
        return {
            "provider": "openrouter",
            "status": "connected" if has_key else "no_api_key",
            "models": [
                "openrouter/free",
                "google/gemma-2-9b-it:free",
                "qwen/qwen-2-7b-instruct:free",
                "mistralai/mistral-7b-instruct:free"
            ] if has_key else [],
            "current_models": {
                "summary": app_settings["summary_model"],
                "image": app_settings["image_model"]
            }
        }

# Full Pipeline
@app.post("/api/pipeline/run")
async def run_full_pipeline(background_tasks: BackgroundTasks, headline_limit: int = 10):
    """Run the full pipeline: fetch → summarize → render trending video + 10 story cards → upload 11 items → post single carousel."""
    global pipeline_state
    
    pipeline_state["status"] = "running"
    pipeline_state["current_step"] = "Starting pipeline"
    pipeline_state["progress"] = 0
    await broadcast_state()
    
    start_time = datetime.now()
    log_activity("🚀 Starting full pipeline run", "running", {"headline_limit": headline_limit}, step="pipeline")
    
    try:
        # Reuse today's summaries if available
        cached_summaries = _load_today_summaries_from_file()
        if cached_summaries:
            summaries_cache.clear()
            summaries_cache.extend(cached_summaries)
            log_activity(
                f"♻️ Reusing {len(summaries_cache)} summaries from today",
                "success",
                {"count": len(summaries_cache)},
                step="summarize"
            )
        else:
            # Step 1: Fetch headlines
            await fetch_headlines(headline_limit)
            while pipeline_state["status"] == "running":
                await asyncio.sleep(0.1)
            if pipeline_state["status"] == "error":
                raise Exception(pipeline_state.get("error", "Fetch failed"))
            
            # Step 2: Summarize
            await summarize_batch()
            while pipeline_state["status"] == "running":
                await asyncio.sleep(0.1)
            if pipeline_state["status"] == "error":
                raise Exception(pipeline_state.get("error", "Summarize failed"))
        
        # Step 3: Generate Trending Video (`final-1.mp4`) + 10 Story Cards (`story_card_1..10.png`)
        pipeline_state["status"] = "running"
        pipeline_state["current_step"] = "Rendering video & story cards"
        pipeline_state["progress"] = 60
        await broadcast_state()
        script_meta = await generate_script_from_summaries(max_stories=min(10, max(2, headline_limit)))
        render_info = await asyncio.to_thread(
            render_trending_video,
            script_meta["script"],
            script_meta["hook_headline"],
            script_meta.get("video_terms"),
            script_meta.get("story_segments"),
        )
        videos = (render_info.get("result") or {}).get("videos") or []
        if not videos:
            raise Exception("Video generation failed")

        # Step 4: Upload 11 items (1 video + 10 story cards) to staging
        await upload_to_staging()
        while pipeline_state["status"] == "running":
            await asyncio.sleep(0.1)
        if pipeline_state["status"] == "error":
            raise Exception(pipeline_state.get("error", "Upload failed"))
        
        # Step 5: Publish single 11-item Carousel to Instagram
        await publish_to_instagram()
        while pipeline_state["status"] == "running":
            await asyncio.sleep(0.1)
        if pipeline_state["status"] == "error":
            raise Exception(pipeline_state.get("error", "Post failed"))
        
        end_time = datetime.now()
        duration = (end_time - start_time).total_seconds()
        
        pipeline_state["status"] = "completed"
        pipeline_state["last_run"] = datetime.now().isoformat()
        log_activity(
            "✅ Full pipeline completed successfully", 
            "success", 
            {"duration_seconds": round(duration, 2)},
            step="pipeline"
        )
        await broadcast_state()
        
        return {"success": True, "message": "Pipeline completed successfully", "duration": duration}
    except Exception as e:
        pipeline_state["status"] = "error"
        pipeline_state["error"] = str(e)
        log_activity(f"❌ Pipeline failed: {e}", "error", {"error": str(e)}, step="pipeline")
        await broadcast_state()
        raise HTTPException(status_code=500, detail=str(e))

# Token Stats
@app.get("/api/stats")
async def get_token_stats():
    """Get token usage statistics."""
    return {
        "prompt_tokens": stats["total_prompt_tokens"],
        "completion_tokens": stats["total_completion_tokens"],
        "total_tokens": stats["total_prompt_tokens"] + stats["total_completion_tokens"],
        "duration_seconds": stats["total_duration_ns"] / 1e9
    }

@app.get("/api/activity")
async def get_activity_log():
    """Get recent activity log."""
    return {"activity": activity_log}

# State Management
@app.get("/api/state")
async def get_cached_state():
    """Get current cached state (headlines, summaries, etc.)."""
    return {
        "headlines_count": len(news_cache),
        "summaries_count": len(summaries_cache),
        "headlines": news_cache,
        "summaries": summaries_cache,
        "pipeline_state": pipeline_state,
        "can_resume_from": {
            "fetch": True,
            "summarize": len(news_cache) > 0,
            "generate": len(summaries_cache) > 0,
            "upload": len(summaries_cache) > 0,
            "post": len(summaries_cache) > 0
        }
    }

@app.delete("/api/state/clear")
async def clear_state():
    """Clear all cached state and start fresh."""
    global news_cache, summaries_cache, activity_log, pipeline_state
    
    news_cache = []
    summaries_cache = []
    activity_log = []
    pipeline_state = {
        "status": "idle",
        "current_step": "",
        "progress": 0,
        "message": "",
        "last_run": None,
        "error": None
    }
    
    if STATE_FILE.exists():
        STATE_FILE.unlink()
    
    log_activity("🗑️ Cleared all cached state", "success", step="cleanup")
    return {"success": True, "message": "State cleared"}

@app.post("/api/state/save")
async def manual_save_state():
    """Manually save current state to disk."""
    save_state()
    return {"success": True, "message": "State saved"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000, reload=True)
