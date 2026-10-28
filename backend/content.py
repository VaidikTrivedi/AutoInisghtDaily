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


GLOBAL_NEWS_SOURCES = {
    "Geo-Politics": {
        "url": "https://feeds.bbci.co.uk/news/world/rss.xml",
        "name": "BBC World",
    },
    "Tech": {
        "url": "https://techcrunch.com/feed/",
        "name": "TechCrunch",
    },
    "Finance/Trade": {
        "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
        "name": "CNBC",
    },
    "Sports-Cricket": {
        "url": "https://crickettimes.com/feed",
        "name": "CricketTimes",
    },
    "Sports-Football": {
        "url": "https://feeds.bbci.co.uk/sport/football/rss.xml",
        "name": "BBC Sport",
    },
    "AI": {
        "url": "https://openai.com/blog/rss.xml",
        "name": "OpenAI",
    },
    "Innovation": {
        "url": "https://newatlas.com/index.rss",
        "name": "NewAtlas",
    },
    "India": {
        "url": "https://indianexpress.com/feed",
        "name": "IndianExpress",
    },
    "Entertainment": {
        "url": "https://variety.com/feed/",
        "name": "Variety",
    },
    "Space": {
        "url": "https://www.space.com/feeds/all",
        "name": "Space.com",
    },
    "Tech-Culture": {
        "url": "https://www.theverge.com/rss/index.xml",
        "name": "TheVerge",
    },
    "Positive-News": {
        "url": "https://www.goodnewsnetwork.org/feed",
        "name": "GoodNewsNetwork",
    },
}

_DOMAIN_SOURCE_MAP = {
    "bbci.co.uk": ("BBC", "World"),
    "bbc.com": ("BBC", "World"),
    "cnbc.com": ("CNBC", "Finance/Trade"),
    "techcrunch.com": ("TechCrunch", "Tech"),
    "crickettimes.com": ("CricketTimes", "Sports-Cricket"),
    "indianexpress.com": ("IndianExpress", "India"),
    "openai.com": ("OpenAI", "AI"),
    "newatlas.com": ("NewAtlas", "Innovation"),
    "variety.com": ("Variety", "Entertainment"),
    "space.com": ("Space.com", "Space"),
    "theverge.com": ("TheVerge", "Tech"),
    "goodnewsnetwork.org": ("GoodNewsNetwork", "Positive-News"),
    "worldsoccer.com": ("WorldSoccer", "Sports-Football"),
}


def _normalize_editorial_image_url(url: str, base_url: str = "") -> str:
    from urllib.parse import urljoin
    u = (url or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/") and base_url:
        u = urljoin(base_url, u)
    if not u.startswith("http"):
        return ""
    # Upgrade BBC low-res thumbnail URLs to high-res 1024px
    u = re.sub(r"/ace/standard/\d+/", "/ace/standard/1024/", u)
    return u


def _extract_rss_entry_image(entry) -> str:
    """Extract media image URL directly from an RSS feedparser entry if present."""
    if not entry:
        return ""
    for key in ("media_content", "media_thumbnail", "enclosures"):
        items = entry.get(key) or []
        for it in items:
            if isinstance(it, dict):
                u = str(it.get("url") or it.get("href") or "")
                if u.startswith("http"):
                    return _normalize_editorial_image_url(u)
    return ""


def _search_wikipedia_pageimage(query: str) -> str:
    """Fuzzy entity image lookup via Wikipedia MediaWiki pageimages search API."""
    q = (query or "").strip()
    if len(q) < 3:
        return ""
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
            headers=HEADER,
            timeout=4,
        )
        if resp.status_code == 200:
            pages = (resp.json().get("query") or {}).get("pages") or {}
            for page in sorted(pages.values(), key=lambda x: x.get("index", 99)):
                src = (page.get("original") or {}).get("source") or (page.get("thumbnail") or {}).get("source")
                if src and str(src).startswith("http") and not str(src).lower().endswith(".svg"):
                    return str(src)
    except Exception:
        pass
    return ""


def _search_wikipedia_entity_image(headline: str) -> str:
    """Fallback entity portrait lookup via Wikipedia REST API when an article lacks og:image."""
    candidates = re.findall(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})\b", headline or "")
    skip = {"Why", "How", "What", "When", "Where", "The", "This", "That", "Full", "Watch", "New", "First", "Top", "Early"}
    for cand in candidates:
        if cand in skip or len(cand) < 4:
            continue
        slug = cand.strip().replace(" ", "_")
        try:
            resp = requests.get(
                f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}",
                headers=HEADER,
                timeout=4,
            )
            if resp.status_code == 200:
                data = resp.json()
                orig = (data.get("originalimage") or {}).get("source") or (data.get("thumbnail") or {}).get("source")
                if orig and str(orig).startswith("http") and not str(orig).lower().endswith(".svg"):
                    return str(orig)
        except Exception:
            pass
        fuzzy = _search_wikipedia_pageimage(cand)
        if fuzzy:
            return fuzzy
    return ""


def extract_article_image(url: str, rss_image_url: str = "", headline: str = "") -> str:
    """Extract the high-resolution editorial og:image / twitter:image from a news article URL."""
    if rss_image_url and not rss_image_url.strip().startswith(("http", "//", "/")) and not headline:
        headline = rss_image_url
        rss_image_url = ""
    link = (url or "").strip()
    if link.startswith("http"):
        try:
            resp = requests.get(link, headers=HEADER, timeout=8)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.content, "html.parser")
                for meta in (
                    soup.find("meta", property="og:image"),
                    soup.find("meta", attrs={"name": "twitter:image"}),
                    soup.find("meta", property="og:image:url"),
                    soup.find("meta", attrs={"name": "twitter:image:src"}),
                ):
                    if meta and meta.get("content"):
                        candidate = _normalize_editorial_image_url(str(meta.get("content")))
                        if candidate:
                            return candidate
        except Exception:
            pass
    if rss_image_url:
        return _normalize_editorial_image_url(rss_image_url)
    return _search_wikipedia_entity_image(headline)


def _is_low_value_headline(title: str) -> bool:
    """Filter out promotional polls, voting notices, crossword/wordle, or newsletter signup posts."""
    t = (title or "").strip().lower()
    if not t or len(t.split()) < 4:
        return True
    junk_patterns = (
        "voting is open",
        "awards voting",
        "vote now",
        "panelpicker",
        "asks public to share",
        "share your feedback",
        "daily crossword",
        "wordle hint",
        "horoscope",
        "coupon code",
        "promo code",
    )
    return any(p in t for p in junk_patterns)


def _infer_source_and_category(
    url_or_source: str,
    headline: str = "",
    source_hint: str = "",
    category_hint: str = "",
) -> tuple[str, str]:
    raw = (url_or_source or "").strip()
    lower = raw.lower()
    for domain, (src_name, cat_name) in _DOMAIN_SOURCE_MAP.items():
        if domain in lower:
            return (source_hint or src_name), (category_hint or cat_name)
    if source_hint:
        return source_hint, (category_hint or "GLOBAL NEWS")
    if not raw.startswith("http") and raw:
        return raw, (category_hint or "GLOBAL NEWS")
    hl_lower = (headline or "").lower()
    if any(k in hl_lower for k in ("ipl", "cricket", "pandya", "jaiswal")):
        return "CricketTimes", "Sports-Cricket"
    return "GlobalNews", (category_hint or "GLOBAL NEWS")


def get_headlines(limit=10):
    """Collects top global trending headlines (with editorial image URLs) across 12 authoritative sources."""
    import html as _html

    headlines = []
    seen_titles = set()
    sources = dict(GLOBAL_NEWS_SOURCES)

    if os.getenv("SINGLE_NEWS_TEST", "false").lower() == "true":
        first_category = next(iter(sources))
        sources = {first_category: sources[first_category]}
        limit = 1

    # Pass 1: Grab 1 top valid trending headline from each global source
    overflow_entries = []
    for category, meta in sources.items():
        url = meta["url"]
        source_name = meta["name"]
        try:
            print(f"🔍 Fetching {category} ({source_name}), {url}...")
            response = requests.get(url, headers=HEADER, timeout=10)
            if response.status_code == 200:
                feed = feedparser.parse(response.content)
                candidates = []
                for entry in feed.entries[:5]:
                    raw_title = _html.unescape(str(getattr(entry, "title", "") or "")).strip()
                    link = str(getattr(entry, "link", "") or "").strip()
                    if not raw_title or not link or _is_low_value_headline(raw_title):
                        continue
                    norm_title = re.sub(r"\W+", "", raw_title.lower())
                    if norm_title in seen_titles:
                        continue
                    item = {
                        "title": raw_title,
                        "headline": raw_title,
                        "source": source_name,
                        "category": category,
                        "link": link,
                        "image_url": _extract_rss_entry_image(entry),
                    }
                    candidates.append((norm_title, item))
                candidates.sort(key=lambda pair: _score_story_for_trending_reel(pair[1]), reverse=True)
                for idx_cand, (norm_title, item) in enumerate(candidates):
                    if idx_cand == 0:
                        headlines.append(item)
                        seen_titles.add(norm_title)
                    else:
                        overflow_entries.append((norm_title, item))
            else:
                print(f"⚠️ Failed to fetch {category}: Status Code {response.status_code}")
        except Exception as e:
            print(f"❌ Error fetching {category}: {e}")

    # Pass 2: Top up from overflow entries if any feed was unreachable so we always reach `limit` (10)
    for norm_title, item in overflow_entries:
        if len(headlines) >= limit:
            break
        if norm_title not in seen_titles:
            headlines.append(item)
            seen_titles.add(norm_title)

    return headlines[:limit]

def get_description(url, headline):
    try:
        response = requests.get(url, headers=HEADER, timeout=10)

        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            for meta in (
                soup.find("meta", property="og:description"),
                soup.find("meta", attrs={"name": "description"}),
                soup.find("meta", attrs={"name": "twitter:description"}),
            ):
                if meta and meta.get("content"):
                    meta_desc = re.sub(r"\s+", " ", str(meta.get("content"))).strip()
                    if len(meta_desc.split()) >= 8 and "skip to main" not in meta_desc.lower():
                        return meta_desc

            for p in soup.find_all("p"):
                text = p.get_text(" ", strip=True)
                if len(text.split()) >= 12 and not re.search(r"skip to main|skip navigation|cookie|privacy policy", text, re.I):
                    return text

            return headline
        else:
            print(f"⚠️ Failed to fetch {url}: Status Code {response.status_code}")

    except Exception as e:
        print(f"❌ Error fetching {url}: {e}")

    return headline

def _derive_default_hashtag(headline: str, category: str = "") -> str:
    """Generate a relevant hashtag from a headline or category when the LLM omits one."""
    text = f"{headline} {category}".lower()
    hashtag_rules = (
        (("ipl", "pandya", "jaiswal", "bcci", "cricket"), "#IPL"),
        (("openai", "chatgpt", "gpt"), "#OpenAI"),
        (("tesla", "roadster", "spacex", "musk"), "#Tesla"),
        (("solar", "nasa", "space", "orbit", "astronomy", "moon", "mars"), "#SpaceNews"),
        (("netflix", "hollywood", "movie", "film", "box office", "disney"), "#Entertainment"),
        (("premier league", "champions league", "fifa", "football", "soccer"), "#Football"),
        (("apple", "iphone", "google", "microsoft", "nvidia", "meta", "ai "), "#TechNews"),
        (("stock", "market", "economy", "wall street", "billion", "trade"), "#Markets"),
        (("supreme court", "india", "parliament", "policy"), "#IndiaNews"),
    )
    for keywords, tag in hashtag_rules:
        if any(kw in text for kw in keywords):
            return tag
    words = [w.capitalize() for w in re.findall(r"[A-Za-z]{4,}", headline) if w.lower() not in {"what", "when", "where", "why", "from", "with", "that", "this", "have", "will", "after", "before", "about", "into"}]
    if words:
        return f"#{''.join(words[:2])[:18]}"
    return "#BreakingNews"


def _build_fallback_summary_and_hashtag(headline: str, news_description: str, category: str = "") -> tuple[str, str]:
    """Deterministically build a clean, informative 18-42 word summary if the LLM fails or returns invalid output."""
    clean_hl = re.sub(r"\s+", " ", (headline or "").strip()).rstrip(".")
    clean_desc = re.sub(r"\s+", " ", (news_description or "").strip())

    # Remove noisy boilerplate sentences from scraped description
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean_desc) if s.strip()]
    good_sentences: list[str] = []
    for sent in sentences:
        wc = len(re.findall(r"\b[\w'-]+\b", sent))
        if wc < 6:
            continue
        if re.search(
            r"\b(?:cookie|privacy policy|subscribe|newsletter|sign up|all rights reserved|read more|click here|follow us|advertisement)\b",
            sent,
            flags=re.IGNORECASE,
        ):
            continue
        good_sentences.append(sent)
        if len( re.findall(r"\b[\w'-]+\b", " ".join(good_sentences)) ) >= 22:
            break

    if good_sentences:
        candidate = " ".join(good_sentences)
        words = candidate.split()
        if len(words) > 44:
            candidate = " ".join(words[:42]).rstrip(",;:") + "."
    else:
        candidate = f"{clean_hl}, marking a major development following the latest official updates and global reports."

    if len(re.findall(r"\b[\w'-]+\b", candidate)) < 12:
        candidate = f"{clean_hl}. {candidate}".strip()
    if len(re.findall(r"\b[\w'-]+\b", candidate)) < 12:
        candidate = f"{clean_hl}, drawing widespread attention across global news outlets today."

    hashtag = _derive_default_hashtag(clean_hl, category)
    return candidate, hashtag


def summarize_news_for_image(agent: AIAgent, headline, news_description, model=None):
    """Summarizes headline using the provided agent and model, with deterministic fallback so no story is ever dropped."""
    if model is None:
        model = OLLAMA_SUMMARY_MODEL

    prompt = f"""
    Summarize the news headline and description into a one-line, punchy Instagram caption (between 22 - 42 words) ending with a single hashtag.
    Focus on the concrete facts, key people/organizations, and why it matters. Do NOT include promotional voting prompts or ticket ads.
    Return your answer only inside <description> tags.
    News Headline: {headline}
    News Description: {news_description}
    Format: <description>your summary with hashtag here</description>
    """

    response = agent.getAIResponse(prompt=prompt, model=model)
    log_token_usage(agent)
    summary = str(response or "").strip()
    hashtag = ""
    try:
        if "<description>" in summary and "</description>" in summary:
            summary = summary.split("<description>", 1)[1].split("</description>", 1)[0].strip()
        if "one-line punchy" in summary:
            summary = summary.replace("Here is one-line punchy sentence for Instagram with one suitable hashtag: ", "").strip()
            summary = summary.replace("Here's a one-line punchy sentence for Instagram:", "").strip()
        match = re.search(r"#[a-zA-Z0-9_]+", summary)
        if match:
            hashtag = match.group(0)
            summary = summary.replace(hashtag, "").strip()
        if "I need the actual headline" in summary:
            summary = ""
    except Exception as e:
        print(f"Error parsing summary response: {e}\nResponse was: {response}")
        summary = ""

    if _is_invalid_summary_text(summary):
        fallback_summary, fallback_tag = _build_fallback_summary_and_hashtag(str(headline or ""), str(news_description or ""))
        summary = fallback_summary
        if not hashtag:
            hashtag = fallback_tag
        print(f"ℹ️ Used deterministic fallback summary for: {str(headline)[:60]}")
    elif not hashtag:
        hashtag = _derive_default_hashtag(str(headline or ""))

    return summary.strip(), hashtag.strip()


def _summary_word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text or ""))


def _is_invalid_summary_text(text: str) -> bool:
    summary = (text or "").strip()
    if not summary:
        return True
    if re.search(r"\b(safe\s*type|type\s*safe)\b", summary, flags=re.IGNORECASE):
        return True
    return _summary_word_count(summary) < 10


def enrich_news_summaries(news_summaries: list, fetch_missing_images: bool = True) -> list:
    """
    Ensure every news summary item has:
    - A valid summary (>= 10 words; repaired deterministically from its article/headline if needed)
    - `source_name` and `category`
    - `image_url` (extracted from article `og:image` or Wikipedia entity fallback)
    - `hashtag`
    """
    enriched = []
    for idx, raw_item in enumerate(news_summaries or []):
        if not isinstance(raw_item, dict):
            continue
        item = dict(raw_item)
        headline = str(item.get("headline") or item.get("original_title") or "").strip()
        if not headline or _is_low_value_headline(headline):
            continue

        source_url = str(item.get("source") or "").strip()
        inferred_source, inferred_category = _infer_source_and_category(
            source_url,
            headline,
            str(item.get("source_name") or ""),
            str(item.get("category") or ""),
        )
        item["source_name"] = inferred_source
        item["category"] = inferred_category
        item["headline"] = headline
        if "original_title" not in item or not item["original_title"]:
            item["original_title"] = headline

        summary = str(item.get("summary") or "").strip()
        if _is_invalid_summary_text(summary):
            desc = get_description(source_url, headline) if source_url.startswith("http") else headline
            repaired_summary, repaired_tag = _build_fallback_summary_and_hashtag(headline, desc, inferred_category)
            item["summary"] = repaired_summary
            if not item.get("hashtag"):
                item["hashtag"] = repaired_tag
        elif not item.get("hashtag"):
            item["hashtag"] = _derive_default_hashtag(headline, inferred_category)

        existing_img = _normalize_editorial_image_url(str(item.get("image_url") or ""), source_url)
        if not existing_img and fetch_missing_images:
            existing_img = extract_article_image(source_url, headline)
        item["image_url"] = existing_img
        item["index"] = idx
        enriched.append(item)
    return enriched


def filter_news_summaries(news_summaries, fetch_missing_images: bool = False):
    enriched = enrich_news_summaries(news_summaries, fetch_missing_images=fetch_missing_images)
    filtered = []
    removed = 0
    for item in enriched:
        if _is_invalid_summary_text(str(item.get("summary", ""))):
            removed += 1
            continue
        filtered.append(item)
    if removed:
        print(f"Filtered out {removed} invalid summaries")
    return filtered


def write_post_description(news_summaries):
    news_summaries = filter_news_summaries(news_summaries, fetch_missing_images=True)
    metadata = generate_trending_reel_metadata(news_summaries, max_stories=10)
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
        "netflix", "disney", "apple", "google", "meta", "nvidia", "amazon", "anthropic",
        "million", "billion", "breakthrough", "reveals", "unveils", "secret",
        "first", "history", "solar storm", "space", "flying", "roadster",
        "stalled", "blockbuster", "ipl", "pandya", "jaiswal", "kohli", "iyer", "sharma",
        "trade", "stepping down", "vs ", "vs.", "breaks", "century", "upset", "arsenal",
        "putin", "free access", "scientists", "discovery", "ban", "shock", "record", "champions",
    )
    for kw in viral_boosters:
        if kw in combined:
            score += 3.5

    # Deprioritize generic listicles when live breaking matchups exist
    if re.search(r"\btop\s+\d+\s+highest\b", headline):
        score -= 4.0

    # Concrete numbers/dates boost retention and credibility
    if re.search(r"\b\d+(?:\.\d+)?\b", headline):
        score += 2.0

    # Bonus if story has a verified editorial hero photo
    if item.get("image_url"):
        score += 2.5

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


def rank_stories_for_trending_reel(news_summaries: list, max_stories: int = 10, fetch_missing_images: bool = False) -> list:
    """
    Curate and order up to `max_stories` (default 10) stories for maximum Instagram Reels watch time:
    - #1 highest-curiosity story at index 0 (for the 3-second Cold Open Hook)
    - Fast-paced supporting stories in the middle
    - #2 highest-curiosity twist story at the very end (to close the Open Loop)
    """
    valid = filter_news_summaries(news_summaries, fetch_missing_images=fetch_missing_images)
    if not valid:
        return []

    scored = sorted(
        valid,
        key=lambda item: _score_story_for_trending_reel(item),
        reverse=True,
    )
    target_count = max(1, min(int(max_stories or 10), len(scored)))
    selected = scored[:target_count]
    if len(selected) <= 2:
        return selected

    lead_story = selected[0]
    finale_twist_story = selected[1]
    middle_stories = selected[2:]
    return [lead_story, *middle_stories, finale_twist_story]


def _sanitize_fallback_story(item: dict, max_sentences: int = 1, max_words: int = 20) -> str:
    """Turn a headline/summary pair into a tight, punchy spoken beat without promotional fluff."""
    headline = _clean_script_text(str(item.get("headline") or "")).replace("U.S.", "US").replace("U.K.", "UK").replace('"', "")
    summary = _clean_script_text(str(item.get("summary") or "")).replace("U.S.", "US").replace("U.K.", "UK").replace('"', "")

    # Strip promotional CTAs and site suffixes
    summary = re.sub(r"\s*\|\s*[^.!?]+", "", summary)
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
            r"\b(?:vote now|your voice shapes|share your feedback|shape the future of|ready to crown|click here|subscribe|register now|lock in \$?\d+ savings|i've seen many)\b",
            s,
            flags=re.IGNORECASE,
        )
        and not s.endswith("?")
    ]
    if filtered_sentences and (not max_words or len(filtered_sentences[0].split()) <= max_words + 2):
        story = " ".join(filtered_sentences[:max_sentences]).strip()
    elif headline and len(headline.split()) >= 6:
        story = re.sub(r"[,;]\s*while you['’]ve got until.*$", ".", headline, flags=re.IGNORECASE).strip()
    elif filtered_sentences:
        story = " ".join(filtered_sentences[:max_sentences]).strip()
    else:
        story = headline

    # Keep rapid-fire beat concise (~14-20 words) without dangling conjunctions
    words = story.split()
    if max_words and len(words) > max_words:
        clauses = [c.strip() for c in re.split(r"[,;:]\s+", story) if c.strip()]
        acc: list[str] = []
        for clause in clauses:
            candidate = ", ".join(acc + [clause])
            if len(candidate.split()) <= max_words:
                acc.append(clause)
            else:
                break
        if acc and len(" ".join(acc).split()) >= 8:
            story = ", ".join(acc)
        elif headline and len(headline.split()) <= max_words + 2:
            story = headline
        else:
            trimmed = words[:max_words]
            while trimmed and trimmed[-1].lower().strip(".,;:") in {"and", "or", "to", "of", "in", "for", "with", "by", "at", "from", "that", "as", "but", "the", "a", "an"}:
                trimmed.pop()
            story = " ".join(trimmed).rstrip(",;:")

    story = story.replace("!", ".").rstrip("?")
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
    return short if short else "TOP 10 GLOBAL NEWS"


_STORY_VISUAL_TERM_RULES = (
    (("cricket", "ipl", "t20", "wicket", "batsman", "bowler", "pandya", "jaiswal", "kohli", "sharma", "iyer", "bcci"), "cricket stadium match"),
    (("football", "soccer", "fifa", "premier league", "champions league", "arsenal", "arteta", "goal", "cup upset"), "soccer stadium match"),
    (("spacewalk", "astronaut", "underwater", "iss ", "space station"), "astronaut spacewalk earth"),
    (("solar storm", "solar flare", "sun ", "geomagnetic", "aurora", "space weather"), "solar flare space sun"),
    (("spacex", "rocket", "starship", "falcon", "launch", "aerospace"), "rocket launch space"),
    (("tesla", "roadster", "electric vehicle", "ev ", "supercar", "sports car"), "electric sports car driving"),
    (("openai", "gpt", "rosalind", "life sciences", "academic", "researchers", "scientist"), "scientist laboratory technology"),
    (("anthropic", "ai ", "artificial intelligence", "machine learning", "neural", "chip", "nvidia", "semiconductor", "retell"), "futuristic artificial intelligence"),
    (("putin", "norway", "finland", "summit", "leaders", "diplomat", "president", "prime minister", "nato"), "world leaders flags summit"),
    (("tiny house", "housing", "mortgage", "real estate", "architecture", "home", "apartment"), "modern house architecture"),
    (("tokyo", "japanese", "netflix", "streaming", "cinema", "hollywood", "movie", "television", "film", "director"), "cinema movie stage lights"),
    (("stock", "wall street", "market", "economy", "billion", "ipo", "earnings", "consumer", "finance", "bank"), "stock market trading screen"),
    (("court", "supreme court", "law", "legal", "judge", "parliament", "policy", "civil code", "ias ", "chief secretary", "delhi"), "courthouse government building"),
    (("climate", "weather", "hurricane", "flood", "wildfire", "earthquake"), "extreme weather storm"),
)


_ENTITY_STOP_WORDS = {
    "Why", "How", "What", "When", "Where", "Who", "Which", "The", "This", "That", "These", "Those",
    "Full", "Watch", "New", "First", "Early", "Top", "Rare", "More", "Most", "Much", "Some", "Many",
    "From", "With", "Into", "Over", "Under", "After", "Before", "Between", "Ahead", "Inside", "While",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "Today",
    "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December",
    "Chief", "Officer", "Director", "Secretary", "Speaker", "Leader", "Leaders", "Parents", "Investors",
    "Culture", "Used", "Wide", "Open", "Now", "Become", "Narrower", "Protest", "Roots", "Global", "Opener",
}


def extract_story_scene_spec(item: dict) -> dict:
    """
    Analyze a story's headline & summary to determine its visual storytelling nature:
      - `scene_mode`: `"vs_matchup"` (2 competing/comparing/interacting subjects side-by-side in an arena)
                      or `"action_split"` (dynamic multi-cut live B-roll + animated hero card + stat badge)
      - `entities`: up to 2 clean uppercase subject names (e.g. `["ABHISHEK SHARMA", "VIRAT KOHLI"]`)
      - `secondary_image_url`: Wikipedia portrait URL for the second subject in a `"vs_matchup"`
      - `action_badge`: punchy 2-4 word visual badge explaining the conflict/stakes
    """
    headline = str(item.get("headline") or item.get("original_title") or "").strip()
    summary = str(item.get("summary") or "").strip()
    category = str(item.get("category") or "NEWS").strip().upper()
    combined = f"{headline}. {summary}"
    hl_lower = headline.lower()
    comb_lower = combined.lower()

    entities: list[str] = []

    # 1. Explicit head-to-head / duo / rivalry patterns
    m_vs = re.search(
        r"\b([A-Z][A-Za-z0-9'.&-]+(?:\s+[A-Z][A-Za-z0-9'.&-]+){0,2})\s+(?:vs\.?|versus|competing\s+with|beats|beating)\s+([A-Z][A-Za-z0-9'.&-]+(?:\s+[A-Z][A-Za-z0-9'.&-]+){0,2})",
        headline,
    )
    m_hyphen_duo = re.search(
        r"\b([A-Z][a-z]+\s+[A-Z][a-z]+)\s*[-–]\s*([A-Z][a-z]+\s+[A-Z][a-z]+)\b",
        headline,
    )
    m_breaks = re.search(
        r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})\s+breaks\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})",
        headline,
    )
    m_call = re.search(
        r"\b([A-Z][a-z]+(?:\s+and\s+[A-Z][a-z]+)?)\s+leaders\s+hold\s+[^.]+?\s+with\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)",
        headline,
    )
    m_but = re.search(
        r"\bon\s+([A-Z][A-Za-z0-9]+)['’]s\s+[A-Z]+,\s+but\s+([A-Z][A-Za-z0-9]+)\b",
        headline,
    )

    for match_obj in (m_breaks, m_hyphen_duo, m_call, m_but, m_vs):
        if match_obj:
            e1, e2 = match_obj.group(1).strip(), match_obj.group(2).strip()
            if e1 and e2 and e1.lower() != e2.lower():
                entities = [e1, e2]
                break

    # 2. General proper-noun entity extraction from headline if not already matched
    if len(entities) < 2:
        raw_cands = re.findall(r"\b([A-Z][a-zA-Z0-9&'.]+(?:\s+[A-Z][a-zA-Z0-9&'.]+){0,2})\b", headline)
        for cand in raw_cands:
            words = [w for w in cand.strip(" '’\".,;:!?").split() if w not in _ENTITY_STOP_WORDS]
            if not words:
                continue
            clean_cand = " ".join(words[:3]).strip()
            if len(clean_cand) < 3 or clean_cand in _ENTITY_STOP_WORDS:
                continue
            if not any(clean_cand.lower() in ex.lower() or ex.lower() in clean_cand.lower() for ex in entities):
                entities.append(clean_cand)
            if len(entities) >= 3:
                break

    # Determine whether story is a 2-entity matchup/interaction ("vs_matchup")
    matchup_cues = (
        "vs", "versus", "competing", "trade", "breaks", "record", "challenging", "attacking",
        "beating", "beats", "dumped out", "replaced by", "call with", "but ", "sue ", "sues ",
        "stronghold", "auction", "negotiations", "rival", "clash",
    )
    has_matchup_cue = any(cue in comb_lower for cue in matchup_cues)
    is_vs_matchup = len(entities) >= 2 and (has_matchup_cue or "SPORTS" in category or "GEO-POLITICS" in category)

    # Extract a crisp 2-4 word visual nature / stakes badge
    num_match = re.search(
        r"\b(\$?\d+(?:\.\d+)?\s*(?:billion|million|B|M|%|ball\s+century|ft-long|monthly\s+calls|years?|questions|shops|officers))\b",
        combined,
        flags=re.IGNORECASE,
    )
    if "breaks" in hl_lower and "record" in hl_lower:
        action_badge = "RECORD BROKEN • 35-BALL 100" if "35-ball" in hl_lower else "ALL-TIME RECORD CLASH"
    elif "competing" in comb_lower or "vs" in hl_lower:
        action_badge = "HEAD-TO-HEAD STADIUM CLASH"
    elif "trade" in hl_lower or "auction" in hl_lower:
        action_badge = "IPL BLOCKBUSTER TRADE"
    elif "dumped out" in hl_lower or "upset" in comb_lower:
        action_badge = "SHOCK CUP UPSET"
    elif "call with" in hl_lower:
        action_badge = "RARE DIPLOMATIC CALL"
    elif "ipo" in hl_lower and "billion" in hl_lower:
        action_badge = "BILLION-$ AI IPO RIVALRY"
    elif num_match:
        action_badge = f"KEY STAT • {num_match.group(1).upper()}"
    else:
        action_badge = f"{category[:16]} FLASHPOINT"

    secondary_image_url = ""
    primary_img = str(item.get("image_url") or "").strip()
    if is_vs_matchup and len(entities) >= 2:
        sport_suffix = " FC" if "FOOTBALL" in category else (" cricketer" if "CRICKET" in category else "")
        for ent in (entities[1], entities[0]):
            query = f"{ent}{sport_suffix}" if len(ent.split()) == 1 and sport_suffix else ent
            cand_img = _search_wikipedia_pageimage(query) or _search_wikipedia_entity_image(ent)
            if cand_img and cand_img != primary_img:
                secondary_image_url = cand_img
                break

    return {
        "scene_mode": "vs_matchup" if is_vs_matchup else "action_split",
        "entities": [e.upper()[:22] for e in entities[:2]],
        "secondary_image_url": secondary_image_url,
        "action_badge": action_badge[:28],
    }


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


def _transition_prefix_for_story(item: dict, index: int) -> str:
    """Choose a brisk, topic-appropriate transition phrase for middle story `index`."""
    cat = str(item.get("category") or "").upper()
    hl = str(item.get("headline") or "").lower()
    if "CRICKET" in cat or "IPL" in cat or "pandya" in hl or "cricket" in hl:
        return "In cricket,"
    if "FOOTBALL" in cat or "premier league" in hl or "football" in hl or "soccer" in hl:
        return "In football,"
    if "SPACE" in cat or "solar" in hl or "nasa" in hl or "orbit" in hl:
        return "Out in space,"
    if "AI" in cat or "openai" in hl or "gpt" in hl or "nvidia" in hl:
        return "In AI news,"
    if "TECH" in cat:
        return "In tech,"
    if "FINANCE" in cat or "BUSINESS" in cat or "MARKET" in cat or "stock" in hl or "fed " in hl or "housing" in hl:
        return "In business,"
    if "ENTERTAINMENT" in cat or "netflix" in hl or "film" in hl:
        return "In entertainment,"
    if "INNOVATION" in cat or "SCIENCE" in cat:
        return "In innovation,"
    if "GEO-POLITICS" in cat or "WORLD" in cat:
        return "In world news,"
    if "INDIA" in cat:
        return "In India,"
    fallback_transitions = [
        "Next up,",
        "Meanwhile,",
        "Around the world,",
        "In another major update,",
        "Also making headlines,",
        "Plus,",
    ]
    return fallback_transitions[index % len(fallback_transitions)]


def _normalize_middle_story_transition(sentence: str, item: dict, index: int) -> str:
    """Ensure a middle story sentence starts with an accurate category transition prefix."""
    s = (sentence or "").strip()
    if not s:
        return s
    # Strip any existing leading transition clause(s) idempotently
    stripped = re.sub(
        r"^(?:(?:in\s+[a-zA-Z\s-]+|out\s+in\s+space|over\s+in\s+[a-zA-Z\s-]+|around\s+the\s+world|on\s+the\s+global\s+stage|meanwhile(?:\s+in\s+[a-zA-Z\s-]+)?|next\s+up|plus|also\s+making\s+headlines),\s*)+",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    if not stripped:
        return s
    prefix = _transition_prefix_for_story(item, index)
    first_word = stripped.split()[0] if stripped.split() else ""
    lowercase_starters = {
        "the", "a", "an", "this", "that", "these", "those", "both", "with",
        "while", "after", "before", "under", "over", "amid", "pending",
        "housing", "turns", "tragedy", "three", "two", "four", "five",
        "academic", "researchers", "scientists", "earliest", "first", "new",
    }
    if first_word.lower() in lowercase_starters and len(stripped) > 1:
        lowered = stripped[0].lower() + stripped[1:]
    else:
        lowered = stripped
    return f"{prefix} {lowered}"


def _build_story_narration_beat(item: dict, index: int, total: int) -> str:
    """Build the spoken narration beat for a single story in the Top-N countdown/briefing."""
    max_words = 17 if total >= 8 else 20
    story = _sanitize_fallback_story(item, max_sentences=1, max_words=max_words)
    if not story:
        return ""
    lowered = story[0].lower() + story[1:] if len(story) > 1 and not story[:2].isupper() else story

    if total == 1:
        return (
            f"Stop scrolling, because {lowered} "
            "Drop your take in the comments and share this with a friend."
        )
    if index == 0:
        return f"Starting today's top {total} global news countdown, {lowered}"
    if index == total - 1:
        return (
            f"And finally at number {total}, {lowered} "
            "Which of these stories shocked you the most? Drop a comment and share this Reel."
        )
    prefix = _transition_prefix_for_story(item, index)
    return f"{prefix} {lowered}"


def _story_sentence_matches_item(sentence: str, item: dict) -> bool:
    """Verify that a candidate script sentence actually talks about `item`'s headline/summary."""
    sent_lower = (sentence or "").lower()
    if not sent_lower or len(sent_lower.split()) < 6:
        return False
    stop_words = {
        "here", "today", "trending", "stories", "starting", "major", "headlines",
        "next", "meanwhile", "finally", "number", "which", "these", "shocked",
        "most", "drop", "comment", "share", "reel", "from", "with", "that",
        "this", "after", "before", "into", "over", "under", "about", "their",
        "will", "have", "been", "were", "what", "when", "where", "full", "details",
    }
    headline_tokens = [
        w.lower()
        for w in re.findall(r"[A-Za-z0-9]{4,}", str(item.get("headline") or ""))
        if w.lower() not in stop_words
    ]
    if not headline_tokens:
        return True
    return any(tok in sent_lower for tok in headline_tokens)


def _build_fallback_video_script(news_summaries: list, max_stories: int = 10) -> str:
    """
    Build a high-retention trending Instagram Reels script covering all `max_stories` (default 10) headlines.
    Each story gets a tight, high-impact spoken beat synchronized with its visual story card.
    """
    ranked = rank_stories_for_trending_reel(news_summaries, max_stories=max_stories)
    if not ranked:
        return ""

    beats = [
        _build_story_narration_beat(item, i, len(ranked))
        for i, item in enumerate(ranked)
    ]
    beats = [b for b in beats if b]
    return " ".join(beats)


def build_story_segments(ranked_summaries: list, script: str = "") -> list[dict]:
    """
    Build structured per-story visual & narration segments for `news_video_engine`.
    Each segment represents one story in the exact spoken order of the Reel so the video
    renderer can display that story's real editorial image (`image_url`), headline card,
    source badge, and story counter (`STORY #k OF N`) during the exact timestamps it is spoken.
    """
    total = len(ranked_summaries)
    if total == 0:
        return []

    raw_sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?])\s+", (script or "").strip())
        if s.strip()
    ]
    # Drop any generic intro sentence that doesn't match Story 1 if the LLM prepended one
    if len(raw_sentences) > total and not _story_sentence_matches_item(raw_sentences[0], ranked_summaries[0]):
        raw_sentences = raw_sentences[1:]

    used_terms: list[str] = []
    segments: list[dict] = []
    for idx, item in enumerate(ranked_summaries):
        visual_term = _build_story_visual_term(item, used_terms=used_terms)
        used_terms.append(visual_term)

        default_beat = _build_story_narration_beat(item, idx, total)
        narration = default_beat
        if len(raw_sentences) >= total:
            if idx < total - 1:
                cand = raw_sentences[idx]
            else:
                cand = " ".join(raw_sentences[idx:])
            if _story_sentence_matches_item(cand, item):
                narration = _normalize_middle_story_transition(cand, item, idx) if 0 < idx < total - 1 else cand

        headline_clean = _clean_script_text(str(item.get("headline") or "")).rstrip(".")
        summary_clean = _sanitize_fallback_story(item, max_sentences=1, max_words=24)
        source_name, category = _infer_source_and_category(
            str(item.get("source") or ""),
            headline_clean,
            str(item.get("source_name") or ""),
            str(item.get("category") or ""),
        )
        image_url = _normalize_editorial_image_url(
            str(item.get("image_url") or ""),
            str(item.get("source") or ""),
        )
        hashtag = str(item.get("hashtag") or "").strip() or _derive_default_hashtag(headline_clean, category)
        scene_spec = extract_story_scene_spec({
            **item,
            "headline": headline_clean,
            "summary": summary_clean,
            "category": category,
            "image_url": image_url,
        })

        segments.append({
            "story_number": idx + 1,
            "total_stories": total,
            "headline": headline_clean,
            "summary": summary_clean,
            "narration": narration,
            "source_name": source_name,
            "category": category,
            "hashtag": hashtag,
            "image_url": image_url,
            "secondary_image_url": scene_spec["secondary_image_url"],
            "scene_mode": scene_spec["scene_mode"],
            "entities": scene_spec["entities"],
            "action_badge": scene_spec["action_badge"],
            "source_url": str(item.get("source") or ""),
            "visual_term": visual_term,
        })
    return segments


def generate_trending_reel_metadata(news_summaries: list, script: str = "", max_stories: int = 10) -> dict:
    """
    Generate trending Instagram Reels metadata (top hook banner, viral caption with bullets & CTA,
    hashtags, estimated duration, and per-story visual segments) for up to 10 global stories.
    """
    ranked = rank_stories_for_trending_reel(
        news_summaries,
        max_stories=max_stories,
        fetch_missing_images=True,
    )
    if not ranked:
        return {
            "hook_headline": "TOP 10 GLOBAL NEWS",
            "caption": "⚡ Today's top 10 global stories in 50 seconds.\n\n👇 Which update surprised you most? Drop a comment & share with a friend!\n\n#breakingnews #dailybriefing #worldnews #technews #reelsviral",
            "hashtags": ["#breakingnews", "#dailybriefing", "#worldnews", "#technews", "#reelsviral"],
            "video_terms": ["breaking news studio", "futuristic artificial intelligence", "global city skyline", "stock market trading screen", "smartphone social media"],
            "story_segments": [],
            "curated_count": 0,
            "estimated_duration_seconds": 45,
        }

    if not script:
        script = _build_fallback_video_script(ranked, max_stories=max_stories)

    hook_headline = _build_hook_headline(ranked[0])
    lead_clean = _sanitize_fallback_story(ranked[0], max_sentences=1, max_words=22)

    story_segments = build_story_segments(ranked, script=script)
    video_terms = [seg["visual_term"] for seg in story_segments]

    bullets = []
    for idx, item in enumerate(ranked):
        hl = _clean_script_text(str(item.get("headline") or "")).rstrip(".")
        if hl:
            bullets.append(f"{idx + 1}. {hl}")

    story_tags = []
    for item in ranked:
        tag = str(item.get("hashtag") or "").strip()
        if tag and tag.startswith("#") and tag.lower() not in [t.lower() for t in story_tags]:
            story_tags.append(tag)

    trending_tags = [
        "#breakingnews",
        "#top10news",
        "#dailybriefing",
        "#worldnews",
        "#technews",
        "#viralreels",
        "#trendingnow",
        "#newsupdate",
    ]
    for t in trending_tags:
        if t.lower() not in [x.lower() for x in story_tags]:
            story_tags.append(t)
    final_tags = story_tags[:12]

    caption_lines = [
        f"🚨 {lead_clean} (Plus {max(0, len(ranked) - 1)} more trending global stories 👀)",
        "",
        f"🌍 Today's Top {len(ranked)} Global News Breakdown:",
        *bullets,
        "",
        "💬 Which of these stories shocked you the most? Drop your take in the comments & send this Reel to a friend who needs to stay updated!",
        "",
        " ".join(final_tags),
    ]
    word_count = _summary_word_count(script) if script else (len(ranked) * 16)
    # At 1.18x TTS voice_rate, speaking rate is ~3.1 words/sec
    est_duration = max(25, min(75, int(round(word_count / 3.1))))

    return {
        "hook_headline": hook_headline,
        "caption": "\n".join(caption_lines),
        "hashtags": final_tags,
        "video_terms": video_terms,
        "story_segments": story_segments,
        "curated_count": len(ranked),
        "estimated_duration_seconds": est_duration,
    }


def generate_video_script(agent: AIAgent, news_summaries: list, model=None, max_stories: int = 10) -> str:
    """
    Generate a high-retention, viral Instagram Reels news script covering up to `max_stories` (default 10)
    global stories in exact narrative order so every story aligns with its visual broadcast card.
    """
    ranked_summaries = rank_stories_for_trending_reel(news_summaries, max_stories=max_stories)
    if not ranked_summaries:
        return ""
    if model is None:
        model = OLLAMA_SUMMARY_MODEL

    story_count = len(ranked_summaries)
    stories_block = "\n".join(
        f"{i + 1}. [{str(item.get('category') or 'NEWS')}] Headline: {str(item.get('headline', '')).strip()}\n"
        f"   Key Fact: {_sanitize_fallback_story(item, max_sentences=1, max_words=20)}"
        for i, item in enumerate(ranked_summaries)
    )

    min_words = max(45, story_count * 11)
    max_words = max(145, story_count * 21)

    prompt = f"""You are an elite viral short-form video producer for a top Instagram Reels news channel (styled like Dylan Page, RocaNews, and BBC Minute).

Transform ALL {story_count} curated global news stories below into a high-retention, fast-paced vertical Reel voiceover script ({min_words} to {max_words} words total).

CRITICAL REQUIREMENT: You MUST include EVERY SINGLE ONE of the {story_count} stories in the exact order listed (1 through {story_count}), dedicarating exactly ONE punchy sentence (11 to 16 words) to each story so our video engine can synchronize each spoken sentence with that story's photo and headline card!

Curated Stories (in exact narrative order 1 to {story_count}):
{stories_block}

Viral Instagram Reels Retention Rules:
1. SENTENCE 1 (STORY 1 HOOK): Start immediately with Story 1 ("Here are today's top {story_count} trending stories, starting with..."). Never say "Welcome back".
2. SENTENCES 2 TO {max(2, story_count - 1)} (STORIES 2 TO {max(2, story_count - 1)}): Cover each story in exact order with 1 tight, energetic sentence (11 to 16 words) starting with a crisp transition ("Next up,", "In cricket,", "In tech,", "Out in space,", "Meanwhile,", "In sports,", "In business,"). Mention the specific people, teams, or companies named in the headline (e.g. Hardik Pandya and Yashasvi Jaiswal, OpenAI, Tesla, etc.).
3. SENTENCE {story_count} (STORY {story_count} FINALE + CTA): Cover Story {story_count} ("And finally at number {story_count}, ...") followed by a 1-sentence comment/share CTA ("Which of these stories shocked you the most? Drop a comment and share this Reel.").
4. Output ONLY the raw spoken words inside <script>...</script> tags. No speaker labels, no bullet numbers, no stage directions, no hashtags, no emojis.

Format:
<script>Your high-retention Reels script covering all {story_count} stories here</script>"""

    for attempt in range(2):
        try:
            response = agent.getAIResponse(prompt=prompt, model=model)
            log_token_usage(agent)
            cleaned = _clean_script_text(response or "")
            word_count = _summary_word_count(cleaned)
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
            if (
                cleaned
                and min_words <= word_count <= (max_words + 25)
                and len(sentences) >= story_count
                and "Error:" not in cleaned
                and not cleaned.lower().startswith("user safety")
            ):
                # Ensure every single story (1..N) is genuinely spoken in its slot
                aligned_segments = build_story_segments(ranked_summaries, script=cleaned)
                return " ".join(seg["narration"] for seg in aligned_segments)
        except Exception as e:
            print(f"Warning: LLM script generation attempt {attempt + 1} failed: {e}")

    return _build_fallback_video_script(ranked_summaries, max_stories=max_stories)


def translate_to_hindi(agent: AIAgent, text):
    prompt = f"""
        You are a professional English (en) to Hindi (hi) translator. Your goal is to accurately convey the meaning and nuances of the original English text while adhering to Hindi grammar, vocabulary, and cultural sensitivities.
        Produce only the Hindi translation, without any additional explanations or commentary. Please translate the following English text into Hindi: {text}
        """
    try:
        response = agent.getAIResponse(prompt=prompt, model=OLLAMA_TRANSLATION_MODEL)
        log_token_usage(agent)
        translation = response.strip()  # type: ignore
        return translation
    except Exception as e:
        print(f"Error while translating text to Hindi: {e}")
        return None


def generate_post(agent: AIAgent, models):
    print("🚀 Collecting top 10 global trending news headlines...")
    news_list = get_headlines(10)
    news_summaries = []

    for i, news in enumerate(news_list):
        print(f"📝 Summarizing {i+1}/{len(news_list)}: {news['title'][:60]}...")
        try:
            title = news["title"]
            news_description = get_description(news["link"], title)
            news_summary_for_image, hashtag = summarize_news_for_image(
                agent, title, news_description, model=models["summary_model"]
            )
            image_url = news.get("image_url") or extract_article_image(news["link"], title)
            source_name, category = _infer_source_and_category(
                news["link"],
                title,
                str(news.get("source_name") or ""),
                str(news.get("category") or ""),
            )
            news_summaries.append({
                "index": i,
                "original_title": news["title"],
                "headline": title,
                "summary": news_summary_for_image,
                "hashtag": hashtag,
                "source": news["link"],
                "source_name": source_name,
                "category": category,
                "image_url": image_url,
            })
        except Exception as e:
            print(f"Error while summarizing story for headline: {news} - {e}")

    news_summaries = write_post_description(news_summaries)

    print("\n" + "=" * 40)
    print("📈 FINAL AI MODEL TOKEN USAGE SUMMARY")
    print(f"Total Prompt Tokens:   {stats['total_prompt_tokens']}")
    print(f"Total Response Tokens: {stats['total_completion_tokens']}")
    print(f"Total Tokens Used:     {stats['total_prompt_tokens'] + stats['total_completion_tokens']}")
    print(f"Total Duration:        {stats['total_duration_ns'] / 1e9:.2f}s")
    print("=" * 40)

    return news_summaries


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
        api_key = os.getenv("OPENROUTER_API_KEY")
        models["summary_model"] = "operrouter/free"
    agent = AIAgent(ai_provider=ai_provider, api_key=api_key)
    generate_post(agent, models)
