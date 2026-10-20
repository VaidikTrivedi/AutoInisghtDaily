import json
import os, requests, feedparser
from pathlib import Path
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from .agent import AIAgent
# from agent import AIAgent
from .image_generator import create_image_ollama
import re

# --- CONFIGURATION ---
load_dotenv()
IMAGE_DIR = os.getenv("IMAGE_DIR") or "insta_news_cards"
OLLAMA_SUMMARY_MODEL = os.getenv("OLLAMA_SUMMARY_MODEL") or "llama3"
OLLAMA_TRANSLATION_MODEL = os.getenv("OLLAMA_TRANSLATION_MODEL") or "translategemma"
FONT_REG_PATH = Path(os.getenv("FONT_REG_PATH") or "backend/resources/Montserrat-Regular.ttf")
FONT_BOLD_PATH = Path(os.getenv("FONT_BOLD_PATH") or "backend/resources/Montserrat-Bold.ttf")
HINDI_FONT_REG_PATH = Path(os.getenv("HINDI_FONT_REG_PATH") or "backend/resources/Hindi-Regular.ttf")
HINDI_FONT_BOLD_PATH = Path(os.getenv("HINDI_FONT_BOLD_PATH") or "backend/resources/Hindi-Bold.ttf")

# Token tracking
stats = {
    "total_prompt_tokens": 0,
    "total_completion_tokens": 0,
    "total_duration_ns": 0
}

def log_ollama_usage(response):
    prompt_tokens = getattr(response, 'prompt_eval_count', 0)
    completion_tokens = getattr(response, 'eval_count', 0)
    duration = getattr(response, 'total_duration', 0)
    
    stats["total_prompt_tokens"] += prompt_tokens
    stats["total_completion_tokens"] += completion_tokens
    stats["total_duration_ns"] += duration
    
    print(f"📊 [Ollama Stats] Prompt: {prompt_tokens}, Eval: {completion_tokens}, Total: {prompt_tokens + completion_tokens} tokens")

HEADER = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
}
os.makedirs(IMAGE_DIR, exist_ok=True)

def log_token_usage(model:AIAgent):
    prompt_tokens, completion_tokens, total_tokens, duration = model.getAIUsageStats()
    print(f"Model: {model.ai_provider}, Prompt Tokens: {prompt_tokens}, Completion Tokens: {completion_tokens}, Total Tokens: {total_tokens}, Duration: {duration} ns")
    stats["total_prompt_tokens"] += prompt_tokens
    stats["total_completion_tokens"] += completion_tokens
    stats["total_duration_ns"] += duration # type: ignore


def get_headlines(limit=10):
    """Collects headlines using a browser-like User-Agent to avoid blocks."""
    headlines = []
    
    # Updated, more reliable RSS feeds
    sources = {
        'Sports-Football': 'https://worldsoccer.com/feed',
        'Finance/Trade': 'https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114',
        'Geo-Politics': 'https://feeds.bbci.co.uk/news/world/rss.xml',
        'Tech': 'https://techcrunch.com/feed/',
        'Sports-Cricket': 'https://crickettimes.com/feed',
        'India': 'https://indianexpress.com/feed',
        'AI': 'https://openai.com/blog/rss.xml',
        'Innovation': 'https://newatlas.com/index.rss',
        'Positive-News': 'https://www.goodnewsnetwork.org/feed'
    }
    if os.getenv("SINGLE_NEWS_TEST", "false").lower() == "true":
        first_category = next(iter(sources))
        sources = {first_category: sources[first_category]}
        limit = 1

    category_source_mapping = {
        'Finance/Trade': 'CNBC',
        'Geo-Politics': 'BBC',
        'Tech': 'TechCrunch',
        'Sports-Cricket': 'CricketTimes',
        'Sports-Football': 'WorldSoccer',
        'India': 'IndianExpress',
        'Trending': 'TrendHunter',
        'AI': 'OpenAI',
        'Innovation': 'NewAtlas',
        'Positive-News': 'GoodNewsNetwork'
    }

    for category, url in sources.items():
        try:
            print(f"🔍 Fetching {category}, {url}...")
            response = requests.get(url, headers=HEADER, timeout=10)
            
            # Check if the request was successful
            if response.status_code == 200:
                feed = feedparser.parse(response.content) # Parse the content of the response
                
                for entry in feed.entries[:1]: # Grab one from each category
                    headlines.append({
                        "title": entry.title,
                        "source": category_source_mapping[category],
                        "link": entry.link
                    })
            else:
                print(f"⚠️ Failed to fetch {category}: Status Code {response.status_code}")
                
        except Exception as e:
            print(f"❌ Error fetching {category}: {e}")

    return headlines[:limit]

def get_description(url, headline): 
    try:
        response = requests.get(url, headers=HEADER, timeout=10)
        
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            group_elem = soup.find('p') or soup.find(class_="group")
            if group_elem:
                text = group_elem.get_text(separator='', strip=True)
                if len(text.split(" ")) > 10:
                    return text
                else:
                    return soup.text.replace("\n", " ")
            else:
                main = soup.find("main") or soup.find(id="pcl-full-content") or soup.find(class_="td-post-content")
                article = []
                if main:
                    for p in main.find_all("p"):
                        text = p.get_text(" ", strip=True)
                        # Basic noise filter: skip empty, very short, or obvious footer/link blurbs
                        if not text:
                            continue
                        if text.startswith(("RELATED", "MORE FROM THE BBC")):
                            break
                        article.append(text)
                    return "".join(article)
                
                print("Not able to get description; returning headling")
                return headline
        else:
            print(f"⚠️ Failed to fetch {url}: Status Code {response.status_code}")
            
    except Exception as e:
        print(f"❌ Error fetching {url}: {e}")
        pass

    return headline

def summarize_news_for_image(agent:AIAgent, headline, news_description, model=None):
    """Summarizes headline using the provided agent and model.
    Model parameter is now required to ensure correct model is used.
    """
    if model is None:
        # Fallback to environment variable for backward compatibility
        model = OLLAMA_SUMMARY_MODEL

    prompt = f"""
    Summarize the news headline and description into a one-line, punchy Instagram caption (between 25 - 50 words) ending with a single hashtag. 
    Return your answer only inside <description> tags. 
    News Headline: {headline} 
    News Description: {news_description}
    Format: <description>your summary with hashtag here</description>
    """
    
    response = agent.getAIResponse(prompt=prompt, model=model)
    log_token_usage(agent)
    summary = response
    hashtag = "#news"
    try:
        summary = response.split('<description>')[1].split('</description>')[0].strip() # type: ignore
        if "one-line punchy" in summary:
            print("Found one-line punchy...")
            summary = summary.replace("Here is one-line punchy sentence for Instagram with one suitable hashtag: ", "").strip()
            summary = summary.replace("Here's a one-line punchy sentence for Instagram:", "").strip()
        hashtag = ""
        match = re.search(r'#[a-zA-Z0-9]+', summary)
        if match:
            hashtag = match.group(0)
            summary = summary.replace(hashtag.strip(), "")
            print(f"Hashtag: {hashtag}")
        if "I need the actual headline" in summary:
            summary = ""
        print(f"News summary for image: {summary}")
    except Exception as e:
        print(f"Error parsing summary response: {e}\nResponse was: {response}")
    return summary, hashtag.strip()

def _summary_word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text or ""))

def _is_invalid_summary_text(text: str) -> bool:
    summary = (text or "").strip()
    if not summary:
        return True
    if re.search(r"\b(safe\s*type|type\s*safe)\b", summary, flags=re.IGNORECASE):
        return True
    return _summary_word_count(summary) < 10

def filter_news_summaries(news_summaries):
    filtered = []
    removed = 0
    for item in news_summaries:
        if _is_invalid_summary_text(str(item.get("summary", ""))):
            removed += 1
            continue
        filtered.append(item)
    if removed:
        print(f"Filtered out {removed} invalid summaries")
    return filtered

def write_post_description(news_summaries):
    news_summaries = filter_news_summaries(news_summaries)
    metadata = generate_trending_reel_metadata(news_summaries)
    with open(f"{IMAGE_DIR}/description.txt", "w", encoding="utf-8") as f:
        f.write(metadata["caption"])
    with open(f"{IMAGE_DIR}/news_summaries.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(news_summaries, ensure_ascii=False, indent=2))
    return news_summaries

def _clean_script_text(raw_text: str) -> str:
    """Clean LLM script output into pure spoken narration suitable for TTS and live captions."""
    if not raw_text:
        return ""
    text = str(raw_text).strip()
    if "<script>" in text and "</script>" in text:
        text = text.split("<script>", 1)[1].split("</script>", 1)[0].strip()
    text = re.sub(r"<think\b[^>]*>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"</?[a-zA-Z][^>]*>", " ", text)
    text = re.sub(r"^```[a-zA-Z0-9]*\s*|\s*```$", "", text).strip()
    # Remove stage directions like [Intro], (upbeat music), and speaker labels like Anchor:
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
    text = re.sub(
        r"(?m)^\s*(?:anchor|narrator|voiceover|host|speaker|intro|outro|hook|cta|story\s*\d+|headline\s*\d+)\s*:\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    # Remove hashtags, markdown emphasis, and emojis
    text = re.sub(r"#[a-zA-Z0-9_]+", "", text)
    text = text.replace("*", "").replace("#", "").replace("_", "")
    text = re.sub(
        r"[\U0001F300-\U0001FAFF\u2600-\u26FF\u2700-\u27BF]+",
        "",
        text,
    )
    # Normalize Unicode hyphens/quotes and replace em/en-dashes with comma+space for clean caption breaks
    text = text.replace("\u2011", "-").replace("\u2010", "-").replace("’", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"\s*[—–]\s*", ", ", text)
    # Strip any accidental "Welcome to your daily news briefing" opening fluff if an LLM still outputs it
    text = re.sub(
        r"^(?:welcome(?:\s+back)?\s+to\s+[^.!?]+[.!?]\s*|here\s+are\s+the\s+top\s+stories[^.!?]*[.!?]\s*)+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text

def _score_story_for_trending_reel(item: dict) -> float:
    """Score a news summary for Instagram Reels viral hook & retention potential."""
    headline = str(item.get("headline") or "").lower()
    summary = str(item.get("summary") or "").lower()
    combined = f"{headline} {summary}"

    score = 10.0

    # High-curiosity / viral entities & power words on Instagram Reels
    viral_boosters = (
        "tesla", "spacex", "openai", "gpt", "ai ", "artificial intelligence",
        "netflix", "disney", "apple", "google", "meta", "nvidia", "amazon",
        "million", "billion", "breakthrough", "reveals", "unveils", "secret",
        "first", "history", "solar storm", "space", "flying", "roadster",
        "stalled", "blockbuster", "ipl", "trade", "stepping down", "replaced",
        "free access", "scientists", "discovery", "ban", "shock", "record",
    )
    for kw in viral_boosters:
        if kw in combined:
            score += 3.5

    # Concrete numbers/dates boost retention and credibility
    if re.search(r"\b\d+(?:\.\d+)?\b", headline):
        score += 2.0

    # Deprioritize low-stakes promotional polls, voting notices, or public questionnaires
    low_retention_patterns = (
        "voting", "vote now", "asks public", "share your feedback",
        "crown the legends", "survey", "questionnaire", "register now",
    )
    for pat in low_retention_patterns:
        if pat in combined:
            score -= 8.0

    # Avoid leading with graphic violence that triggers Instagram algorithmic suppression in first 3s
    sensitive_tragedy_patterns = (
        "killed", "murders", "gunman", "opened fire", "shooting", "dead",
    )
    for pat in sensitive_tragedy_patterns:
        if pat in combined:
            score -= 12.0

    return score

def rank_stories_for_trending_reel(news_summaries: list, max_stories: int = 5) -> list:
    """
    Curate and order stories for maximum Instagram Reels watch time:
    - #1 highest-curiosity story at index 0 (for the 3-second Cold Open Hook)
    - Fast-paced supporting stories in the middle
    - #2 highest-curiosity twist story at the very end (to close the Open Loop)
    """
    valid = filter_news_summaries(news_summaries)
    if not valid:
        return []

    scored = sorted(
        valid,
        key=lambda item: _score_story_for_trending_reel(item),
        reverse=True,
    )
    selected = scored[: max(1, min(int(max_stories or 5), len(scored)))]
    if len(selected) <= 2:
        return selected

    lead_story = selected[0]
    finale_twist_story = selected[1]
    middle_stories = selected[2:]
    return [lead_story, *middle_stories, finale_twist_story]

def _sanitize_fallback_story(item: dict, max_sentences: int = 1) -> str:
    """Turn a headline/summary pair into a tight, punchy spoken beat without promotional fluff."""
    headline = _clean_script_text(str(item.get("headline") or ""))
    summary = _clean_script_text(str(item.get("summary") or ""))

    # Strip promotional CTAs common in RSS summaries
    summary = re.sub(
        r"[,;]\s*while you['’]ve got until.*$",
        ".",
        summary,
        flags=re.IGNORECASE,
    )
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", summary) if s.strip()]
    filtered_sentences = [
        s for s in sentences
        if not re.search(
            r"\b(?:vote now|your voice shapes|share your feedback|shape the future of|ready to crown|click here|subscribe|register now|lock in \$?\d+ savings)\b",
            s,
            flags=re.IGNORECASE,
        )
        and not s.endswith("?")
    ]
    if filtered_sentences:
        story = " ".join(filtered_sentences[:max_sentences]).strip()
    else:
        story = re.sub(r"[,;]\s*while you['’]ve got until.*$", ".", headline, flags=re.IGNORECASE).strip()

    story = story.replace("!", ".")
    story = re.sub(r"\.+", ".", story)
    if story and not story.endswith((".", "!", "?")):
        story += "."
    return story

def _build_hook_headline(lead_item: dict) -> str:
    """Create a bold 3-5 word uppercase hook banner (<= 28 chars) for the top of the Reel."""
    headline = _clean_script_text(str(lead_item.get("headline") or "Breaking News Briefing"))
    cleaned = re.sub(r"[^A-Za-z0-9\s-]", "", headline).strip()
    skip_words = {
        "the", "a", "an", "that", "with", "and", "for", "from", "into", "over",
        "bringing", "introducing", "announces", "reveals", "unveils", "heres",
        "here", "what", "when", "where", "how", "why", "about", "after", "before",
    }
    words = [w for w in cleaned.split() if w.lower() not in skip_words]
    chosen = []
    for w in words:
        candidate = " ".join(chosen + [w]).upper()
        if len(candidate) <= 28 and len(chosen) < 4:
            chosen.append(w.upper())
        else:
            break
    short = " ".join(chosen)
    return short if short else "BREAKING NEWS BRIEFING"


_STORY_VISUAL_TERM_RULES = (
    (("openai", "gpt", "rosalind", "life sciences", "academic", "researchers", "scientist"), "scientist laboratory technology"),
    (("tesla", "roadster", "electric vehicle", "ev ", "supercar", "sports car"), "electric sports car driving"),
    (("spacex", "rocket", "starship", "falcon", "launch", "aerospace"), "rocket launch space"),
    (("solar storm", "solar flare", "sun ", "geomagnetic", "aurora", "space weather"), "solar flare space sun"),
    (("netflix", "streaming", "cinema", "hollywood", "movie studio", "television", "film"), "streaming television screen"),
    (("cricket", "ipl", "wicket", "batsman", "bowler", "pandya", "jaiswal", "bcci"), "cricket stadium match"),
    (("football", "soccer", "fifa", "premier league", "champions league", "goal"), "soccer stadium match"),
    (("apple", "iphone", "macbook", "smartphone", "android", "mobile"), "smartphone technology closeup"),
    (("ai ", "artificial intelligence", "machine learning", "neural", "chip", "nvidia", "semiconductor"), "futuristic artificial intelligence"),
    (("stock", "wall street", "market", "economy", "billion", "finance", "bank", "crypto"), "stock market trading screen"),
    (("court", "supreme court", "law", "legal", "judge", "parliament", "policy", "civil code"), "courthouse gavel law"),
    (("climate", "weather", "hurricane", "flood", "wildfire", "earthquake"), "extreme weather storm"),
)


def _build_story_visual_term(item: dict, used_terms: list[str] | None = None) -> str:
    """Map a news story to a concrete 2-4 word Pexels stock video search query."""
    used = set(used_terms or [])
    headline = str(item.get("headline") or "").lower()
    summary = str(item.get("summary") or "").lower()
    combined = f"{headline} {summary}"

    for keywords, visual_term in _STORY_VISUAL_TERM_RULES:
        if any(kw in combined for kw in keywords) and visual_term not in used:
            return visual_term

    # Fallback: extract concrete visual nouns while avoiding city/team proper names that confuse stock search
    words = [
        w.lower()
        for w in re.findall(r"[A-Za-z]{4,}", headline)
        if w.lower() not in {
            "bringing", "after", "before", "while", "under", "about", "their",
            "first", "second", "third", "mumbai", "indians", "rajasthan", "royals",
            "stepping", "down", "years", "nearly", "decade", "reveals", "unveils",
        }
    ]
    if words:
        candidate = " ".join(words[:2])
        if candidate not in used:
            return candidate
    return "breaking news studio"

def _build_fallback_video_script(news_summaries: list, max_stories: int = 5) -> str:
    """
    Build a high-retention trending Instagram Reels script when the LLM is unavailable.
    Follows the 3-second Pattern-Interrupt Hook + Open Loop + Rapid-Fire Pacing + Comment/Share CTA framework.
    """
    ranked = rank_stories_for_trending_reel(news_summaries, max_stories=max_stories)
    if not ranked:
        return ""

    stories = [_sanitize_fallback_story(item, max_sentences=1) for item in ranked]
    stories = [s for s in stories if s]
    if not stories:
        return ""

    if len(stories) == 1:
        return (
            f"Stop scrolling, because this just dropped. {stories[0]} "
            "What is your take on this? Drop a comment below and send this to a friend who needs to know."
        )

    lead = stories[0]
    lead_lower = lead[0].lower() + lead[1:] if len(lead) > 1 and not lead[:2].isupper() else lead
    parts = [
        f"Stop scrolling, because {lead_lower[:-1]}, and wait until you hear the final story on this list."
    ]

    transitions = [
        "Next up,",
        "Meanwhile,",
        "Over in sports,",
        "In another major shift,",
    ]
    middle = stories[1:-1]
    for i, story in enumerate(middle):
        prefix = transitions[i % len(transitions)]
        lowered = story[0].lower() + story[1:] if len(story) > 1 and not story[:2].isupper() else story
        parts.append(f"{prefix} {lowered}")

    finale = stories[-1]
    finale_lower = finale[0].lower() + finale[1:] if len(finale) > 1 and not finale[:2].isupper() else finale
    parts.append(f"And here is the wild twist at the end, {finale_lower}")
    parts.append(
        "Which of these stories shocked you the most? Drop your take in the comments and send this to a friend who needs to stay updated."
    )
    return " ".join(parts)

def generate_trending_reel_metadata(news_summaries: list, script: str = "", max_stories: int = 5) -> dict:
    """
    Generate trending Instagram Reels metadata (top hook banner, viral caption with bullets & CTA,
    hashtags, and estimated duration) designed to maximize watch time, comments, and DM shares.
    """
    ranked = rank_stories_for_trending_reel(news_summaries, max_stories=max_stories)
    if not ranked:
        return {
            "hook_headline": "BREAKING NEWS BRIEFING",
            "caption": "⚡ Today's biggest stories in under 45 seconds.\n\n👇 Which update surprised you most? Drop a comment & share with a friend!\n\n#breakingnews #dailybriefing #worldnews #technews #reelsviral",
            "hashtags": ["#breakingnews", "#dailybriefing", "#worldnews", "#technews", "#reelsviral"],
            "video_terms": ["breaking news studio", "futuristic artificial intelligence", "global city skyline", "stock market trading screen", "smartphone social media"],
            "curated_count": 0,
            "estimated_duration_seconds": 35,
        }

    hook_headline = _build_hook_headline(ranked[0])
    lead_clean = _sanitize_fallback_story(ranked[0], max_sentences=1)

    video_terms: list[str] = []
    for item in ranked:
        term = _build_story_visual_term(item, used_terms=video_terms)
        video_terms.append(term)

    bullets = []
    for item in ranked:
        hl = _clean_script_text(str(item.get("headline") or "")).rstrip(".")
        if hl:
            bullets.append(f"⚡ {hl}")

    story_tags = []
    for item in ranked:
        tag = str(item.get("hashtag") or "").strip()
        if tag and tag.startswith("#") and tag.lower() not in [t.lower() for t in story_tags]:
            story_tags.append(tag)

    trending_tags = [
        "#breakingnews",
        "#dailybriefing",
        "#technews",
        "#worldnews",
        "#viralreels",
        "#trendingnow",
        "#newsupdate",
        "#autoinsightdaily",
    ]
    for t in trending_tags:
        if t.lower() not in [x.lower() for x in story_tags]:
            story_tags.append(t)
    final_tags = story_tags[:12]

    caption_lines = [
        f"🚨 {lead_clean} (Wait for the last story 👀)",
        "",
        "Today's top fast-paced breakdown:",
        *bullets,
        "",
        "💬 Which of these stories shocked you the most? Drop your take in the comments & send this Reel to a friend who needs to stay in the loop!",
        "",
        " ".join(final_tags),
    ]
    word_count = _summary_word_count(script) if script else 95
    # At 1.15x TTS voice_rate, speaking rate is ~3.0 words/sec
    est_duration = max(20, min(60, int(round(word_count / 3.0))))

    return {
        "hook_headline": hook_headline,
        "caption": "\n".join(caption_lines),
        "hashtags": final_tags,
        "video_terms": video_terms,
        "curated_count": len(ranked),
        "estimated_duration_seconds": est_duration,
    }

def generate_video_script(agent: AIAgent, news_summaries: list, model=None, max_stories: int = 5) -> str:
    """
    Generate a high-retention, viral Instagram Reels news script using the 2026 News Reel Framework:
    - 0:00-0:03 Pattern-Interrupt Cold Open Hook + Open Loop
    - 0:03-0:32 Rapid-Fire Story Beats (top curated stories, 1 punchy sentence each)
    - 0:32-0:38 Comment + DM-Share Algorithmic Trigger CTA
    """
    ranked_summaries = rank_stories_for_trending_reel(news_summaries, max_stories=max_stories)
    if not ranked_summaries:
        return ""
    if model is None:
        model = OLLAMA_SUMMARY_MODEL

    stories_block = "\n".join(
        f"{i + 1}. Headline: {str(item.get('headline', '')).strip()}\n"
        f"   Summary: {_sanitize_fallback_story(item, max_sentences=2)}"
        for i, item in enumerate(ranked_summaries)
    )

    prompt = f"""You are an elite viral short-form video producer for a top Instagram Reels news channel (styled like Dylan Page, RocaNews, and BBC Minute).

Transform these {len(ranked_summaries)} curated news stories into a high-retention, fast-paced vertical Reel voiceover script (target length: 85 to 115 words, ~32 to 38 seconds spoken).

Curated Stories (in exact narrative order—Story 1 is your strongest hook, Story {len(ranked_summaries)} is your final twist payoff):
{stories_block}

Viral Instagram Reels Retention Rules:
1. THE 3-SECOND COLD OPEN + OPEN LOOP: NEVER say "Welcome to your daily news briefing" or "Here are today's top stories." Start IMMEDIATELY in the first sentence with a startling hook about Story 1 AND tease the final story as a mystery open loop WITHOUT naming its topic keyword yet (e.g., "Stop scrolling, because [Story 1 hook], and wait until you hear the wild twist in our final story.").
2. RAPID-FIRE PACING: Cover each remaining story in 1 tight, high-impact sentence (12 to 18 words max per sentence). Use active verbs, present tense, and concrete details.
3. KINETIC SIGNPOST TRANSITIONS: Use crisp 1-to-3 word transitions between stories (such as "Next up,", "Meanwhile,", "In entertainment,", "In tech,", "In sports,", "And for the final twist,") that accurately match the topic of the sentence that follows. NEVER say "Story 1" or "Headline 2", and NEVER use a company name in a transition unless that sentence is actually about that company.
4. ZERO AD FLUFF: Strip out all promotional blurbs, conference ticket ads, voting prompts, URLs, hashtags, or emojis.
5. CAPTION-FRIENDLY RHYTHM: Punctuate clauses cleanly with commas and periods so rapid-fire 3-word pop captions sync effortlessly with the voiceover.
6. ALGORITHMIC ENGAGEMENT & DM-SHARE CTA: End with a 1-sentence question that triggers comments and DM shares (e.g., "Which of these stories shocked you the most? Drop your take in the comments and send this to a friend who needs to stay updated.").
7. Output ONLY the raw spoken words inside <script>...</script> tags. No speaker labels, no stage directions, no markdown.

Format:
<script>Your high-retention Reels script here</script>"""

    for attempt in range(3):
        try:
            response = agent.getAIResponse(prompt=prompt, model=model)
            log_token_usage(agent)
            cleaned = _clean_script_text(response or "")
            word_count = _summary_word_count(cleaned)
            if (
                cleaned
                and 45 <= word_count <= 155
                and "Error:" not in cleaned
                and not cleaned.lower().startswith("user safety")
            ):
                return cleaned
        except Exception as e:
            print(f"Warning: LLM script generation attempt {attempt + 1} failed: {e}")

    return _build_fallback_video_script(ranked_summaries, max_stories=max_stories)

def translate_to_hindi(agent:AIAgent, text):
    prompt = f"""
        You are a professional English (en) to Hindi (hi) translator. Your goal is to accurately convey the meaning and nuances of the original English text while adhering to Hindi grammar, vocabulary, and cultural sensitivities.
        Produce only the Hindi translation, without any additional explanations or commentary. Please translate the following English text into Hindi: {text}
        """
    try:
        response = agent.getAIResponse(prompt=prompt, model=OLLAMA_TRANSLATION_MODEL)
        log_token_usage(agent)
        translation = response.strip() # type: ignore
        return translation
    except Exception as e:
        print(f"Error while translating text to Hindi: {e}")
        return None

def generate_post(agent:AIAgent, models):
    print("🚀 Collecting news...")
    news_list = get_headlines(10)
    news_summaries = []

    for i, news in enumerate(news_list):
        print(f"📝 Summarizing {i+1}/10: {news['title'][:50]}...")
        try:
            title = news["title"]
            news_description = get_description(news["link"], title)
            news_summary_for_image, hashtag = summarize_news_for_image(agent, title, news_description, model=models["summary_model"])
            # title_in_hindi = translate_to_hindi(agent, title)
            # news_summaries_for_image_in_hindi = translate_to_hindi(agent, news_summary_for_image)
            # language = "en"
            # if news_summaries_for_image_in_hindi and title_in_hindi:
            #     language = "hi"
            #     title = title_in_hindi
            #     news_summary_for_image = news_summaries_for_image_in_hindi
            # print(f"🎨 Generating Image {i+1}...")
            # create_pro_image(agent, i+1, title, news_summary_for_image, news["source"], language)
            news_summaries.append({
                "index": i,
                "original_title": news["title"],
                "headline": title,
                "summary": news_summary_for_image,
                "hashtag": hashtag,
                "source": news["link"],
            })
        except Exception as e:
            print(f"Error while summarizing story for headline: ${news} - {e}")

    news_summaries = write_post_description(news_summaries)

    print("\n" + "="*40)
    print("📈 FINAL AI MODEL TOKEN USAGE SUMMARY")
    print(f"Total Prompt Tokens:   {stats['total_prompt_tokens']}")
    print(f"Total Response Tokens: {stats['total_completion_tokens']}")
    print(f"Total Tokens Used:     {stats['total_prompt_tokens'] + stats['total_completion_tokens']}")
    print(f"Total Duration:        {stats['total_duration_ns'] / 1e9:.2f}s")
    print("="*40)

    return news_summaries

    # print(f"✅ Success! images are ready in the '{IMAGE_DIR}' folder.")

if __name__ == "__main__":
    models = {
        "summary_model": "llama3",
        "image_generator_model": "sourceful/riverflow-v2-max-preview",
    }
    api_key = None
    if os.getenv("RUN_LOCALLY", "False").lower() == "true":
        ai_provider = AIAgent.OLLAMA
    else:
        ai_provider = AIAgent.OPENROUTER
        api_key: str | None = os.getenv("OPENROUTER_API_KEY")
        models["summary_model"] = "operrouter/free"
    agent = AIAgent(ai_provider=ai_provider, api_key=api_key)
    generate_post(agent, models)