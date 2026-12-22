import os
import json
import time
import datetime
import feedparser
import google.generativeai as genai
import random
from concurrent.futures import ThreadPoolExecutor

# Use the environment variable for API Key
api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI") or os.environ.get("GOOGLE_API_KEY")
if api_key:
    genai.configure(api_key=api_key)

REPO_DIR = os.getcwd()
DATA_DIR = os.path.join(REPO_DIR, "data")
DAILY_DIR = os.path.join(DATA_DIR, "daily")
SOURCES_FILE = os.path.join(DATA_DIR, "sources.json")
MANIFEST_FILE = os.path.join(DATA_DIR, "manifest.json")

def load_sources():
    with open(SOURCES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def is_recent_entry(entry, max_age_days=45):
    """Return False if the RSS entry has a parseable date older than max_age_days."""
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if not parsed:
        return True
    try:
        entry_dt = datetime.datetime(*parsed[:6])
        return (datetime.datetime.utcnow() - entry_dt).days <= max_age_days
    except Exception:
        return True


def is_recent_url(url, min_year=2025):
    """Reject sitemap URLs that explicitly encode an old year (e.g., /2018/ .. /2024/)."""
    m = re.search(r"/(20\d{2})/", url)
    if m and int(m.group(1)) < min_year:
        return False
    return True


def load_recent_macro_keywords(days=7):
    """Collect recent macro_keywords from the last N daily files for Weekly Trend continuity."""
    kws = []
    seen = set()
    files = sorted(glob.glob(os.path.join(DAILY_DIR, "20??-??-??.json")), reverse=True)[:days]
    for p in files:
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            for item in data.get("macro_keywords") or []:
                w = (item.get("word") or "").strip()
                if w and w not in seen:
                    seen.add(w)
                    kws.append(w)
        except Exception:
            pass
    return kws[:24]


def compute_cross_source_signals(articles, min_sources=2, max_signals=8):
    """
    Real (non-AI-guessed) zeitgeist signal detector.
    Extracts verified multi-source entities or specific campaign/brand events that
    appear across at least min_sources independent feeds.
    To eliminate false positives:
    1. Generic single dictionary words (e.g., 'design', 'november', 'artist', 'there', 'beyond') are strictly banned.
    2. Banned URL/base64 fragments or non-semantic tokens.
    3. Candidates must be multi-word proper phrases (e.g., 'Milan Design Week', 'Apple Vision Pro')
       that are NOT composed solely of generic industry vocabulary.
    """
    stopwords = set([
        # Standard English Stopwords
        "the", "a", "an", "of", "in", "on", "for", "with", "and", "or", "to", "is",
        "are", "was", "were", "how", "why", "what", "who", "when", "where", "which",
        "new", "this", "that", "these", "those", "its", "it's", "best", "top",
        "from", "your", "you", "into", "more", "than", "just", "will", "can", "not",
        "but", "has", "have", "had", "his", "her", "our", "their", "they", "them",
        "about", "after", "before", "over", "under", "all", "any", "some", "most", "every",
        "each", "first", "last", "one", "two", "three", "life", "time", "year", "years",
        "day", "days", "week", "weeks", "month", "months", "today", "daily", "look", "looks",
        "make", "makes", "made", "making", "take", "takes", "took", "taking", "show", "shows",
        "shown", "work", "works", "world", "open", "free", "good", "great", "real", "high",
        "live", "even", "back", "still", "well", "down", "left", "right", "there", "here",
        "beyond", "content", "nature", "guide", "series", "review", "update",
        # Calendar / Months / Days
        "january", "february", "march", "april", "may", "june", "july", "august",
        "september", "october", "november", "december", "monday", "tuesday", "wednesday",
        "thursday", "friday", "saturday", "sunday",
        # Overly generic industry/category terms that trigger false-positive cross matches
        "design", "designer", "designers", "designing", "art", "artist", "artists", "artwork",
        "brand", "brands", "branding", "campaign", "campaigns", "creative", "creatives",
        "studio", "studios", "visual", "visuals", "identity", "film", "films", "filmmaker",
        "filmmakers", "cinema", "short", "shorts", "motion", "animation", "space", "spaces",
        "spatial", "architecture", "architect", "architects", "interior", "exhibition",
        "collection", "curated", "project", "projects", "future", "modern", "digital",
        "edition", "awards", "award", "winner", "winners", "story", "stories", "house",
        "home", "fashion", "product", "products", "technology", "tech", "video", "media",
        "culture", "featured", "featuredvisual", "interview", "spotlight", "roundup", "digest", "weekly"
    ])

    term_sources = {}
    term_examples = {}

    for a in articles:
        source = a.get("source") or a.get("source_name") or "?"
        title = a.get("title", "")
        summary = (a.get("summary", "") or "")[:150]
        # Clean text: remove HTML tags, URLs, base64 strings
        clean_text = re.sub(r"https?://\S+|www\.\S+", "", f"{title} {summary}")
        clean_text = re.sub(r"<[^>]+>", " ", clean_text)
        clean_text = re.sub(r"[a-zA-Z0-9+/=]{20,}", " ", clean_text)  # remove base64 or long hashes
        
        # Multi-word proper noun phrases (e.g. "Seoul Design Week", "Apple Vision Pro", "Studio Drift")
        candidates = re.findall(r"\b[A-Z][a-zA-Z0-9&']{2,}(?:\s+[A-Z][a-zA-Z0-9&']{2,}){1,2}\b", clean_text)
        
        for raw in candidates:
            phrase = raw.strip()
            tokens = [t.lower() for t in phrase.split()]
            # If all tokens are stopwords or generic words, skip
            if all(t in stopwords for t in tokens):
                continue
            key = phrase.lower()
            term_sources.setdefault(key, set()).add(source)
            examples = term_examples.setdefault(key, [])
            if len(examples) < 3:
                examples.append(title)

    signals = []
    for term, sources in term_sources.items():
        if len(sources) >= min_sources:
            signals.append({
                "term": term,
                "source_count": len(sources),
                "sources": sorted(sources)[:5],
            })

    signals.sort(key=lambda x: -x["source_count"])
    return signals[:max_signals]

import re
import hashlib
import socket

# Prevent infinite hangs on unresponsive RSS feeds
socket.setdefaulttimeout(10)

import urllib.parse

def get_smart_fallback_image(domain, source_name):
    domain = (domain or "DESIGN").upper()
    source_name = source_name or "Creative Insight"
    
    # Beautiful dark aesthetic hex colors per domain
    colors = {
        "FILM": "0f172a",
        "MARKETING": "172554",
        "POPCORN": "4a044e",
        "DESIGN": "18181b",
        "ART": "3f3f46",
        "FASHION": "27272a",
        "SPATIAL": "1c1917",
        "TECH_ART": "020617",
        "ARCHITECTURE": "292524",
        "BRANDING": "1e1b4b",
        "UIUX": "0a0a0a"
    }
    bg_color = colors.get(domain, "1E1E1E")
    
    # Format text cleanly, e.g., "Nowness\n(FILM)"
    text = f"{source_name}\n({domain})"
    encoded_text = urllib.parse.quote(text)
    
    return f"https://placehold.co/800x600/{bg_color}/FFFFFF?text={encoded_text}&font=playfair-display"

NOT_AN_IMAGE = re.compile(
    r"(facebook\.com/tr\b|doubleclick\.net|google-analytics\.com|gravatar\.com/avatar|pixel\.wp\.com|stats\.wp\.com|"
    r"scorecardresearch\.com|\.(mp4|mov|webm|m4v|mp3|m4a|wav|pdf)(\?|#|$))", re.I)

def _is_image(url):
    return bool(url) and not NOT_AN_IMAGE.search(url)

def extract_image(entry, domain="DESIGN", source_name=""):
    # 1. Media Content
    if hasattr(entry, 'media_content') and entry.media_content:
        for mc in entry.media_content:
            if _is_image(mc.get('url')): return mc.get('url')
    # 2. Media Thumbnail
    if hasattr(entry, 'media_thumbnail') and entry.media_thumbnail:
        for mt in entry.media_thumbnail:
            if _is_image(mt.get('url')): return mt.get('url')
    # 3. Enclosures
    if hasattr(entry, 'enclosures') and entry.enclosures:
        for enc in entry.enclosures:
            if _is_image(enc.get('href')): return enc.get('href')
    # 4. Links
    if hasattr(entry, 'links') and entry.links:
        for lk in entry.links:
            if lk.get('type', '').startswith('image/') and _is_image(lk.get('href')):
                return lk.get('href')
    # 5. HTML img in summary or description
    summary = getattr(entry, "summary", getattr(entry, "description", ""))
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', summary)
    if match and _is_image(match.group(1)):
        return match.group(1)
    # 6. HTML img in full content
    if hasattr(entry, 'content') and entry.content:
        for c in entry.content:
            val = getattr(c, 'value', '')
            match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', val)
            if match and _is_image(match.group(1)):
                return match.group(1)
    # 7. Image attribute
    if hasattr(entry, 'image') and entry.image:
        if isinstance(entry.image, dict) and _is_image(entry.image.get('href')):
            return entry.image.get('href')
    # Smart dynamic fallback only as last resort
    return get_smart_fallback_image(domain, source_name)

import glob

def load_existing_urls_and_titles():
    seen_urls = set()
    seen_titles = set()
    import datetime
    cutoff_date = datetime.date.today() - datetime.timedelta(days=30)
    for p in glob.glob(os.path.join(DAILY_DIR, "*.json")):
        basename = os.path.basename(p)
        try:
            file_date_str = basename.replace(".json", "")
            file_date = datetime.datetime.strptime(file_date_str, "%Y-%m-%d").date()
            if file_date < cutoff_date:
                continue
        except Exception:
            pass
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            picks = (data.get("topPicks") or []) + (data.get("popcorn") or []) + (data.get("items") or [])
            for item in picks:
                if item.get("url"):
                    seen_urls.add(item["url"].strip().lower())
                if item.get("title_ko"):
                    seen_titles.add(item["title_ko"].strip().lower())
                if item.get("title"):
                    seen_titles.add(item["title"].strip().lower())
        except Exception:
            pass
    return seen_urls, seen_titles

import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse

def fetch_sitemap_urls(source_url):
    try:
        parsed_uri = urlparse(source_url)
        base_url = '{uri.scheme}://{uri.netloc}'.format(uri=parsed_uri)
        sitemap_url = base_url + '/sitemap.xml'
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
        r = requests.get(sitemap_url, headers=headers, timeout=5)
        if r.status_code != 200:
            r = requests.get(base_url + '/robots.txt', headers=headers, timeout=5)
            if r.status_code == 200:
                for line in r.text.splitlines():
                    if line.lower().startswith('sitemap:'):
                        sitemap_url = line.split(':', 1)[1].strip()
                        break
        
        r = requests.get(sitemap_url, headers=headers, timeout=10)
        if r.status_code != 200:
            return []
            
        urls = []
        sitemaps = []
        soup = BeautifulSoup(r.content, 'xml')
        for loc in soup.find_all('loc'):
            url = loc.text.strip()
            if url.endswith('.xml'):
                sitemaps.append(url)
            elif '/20' in url or '/post/' in url or '/article/' in url:
                if not url.endswith(('.jpg', '.png', '.pdf', '.mp4')) and is_recent_url(url):
                    urls.append(url)
                    
        if not urls and sitemaps:
            import random
            # Prefer sitemaps that look like they contain posts
            post_sitemaps = [s for s in sitemaps if 'post' in s or 'article' in s]
            target_sitemap = random.choice(post_sitemaps) if post_sitemaps else random.choice(sitemaps)
            r2 = requests.get(target_sitemap, headers=headers, timeout=10)
            if r2.status_code == 200:
                soup2 = BeautifulSoup(r2.content, 'xml')
                for loc in soup2.find_all('loc'):
                    url = loc.text.strip()
                    if '/20' in url or '/post/' in url or '/article/' in url:
                        if not url.endswith(('.jpg', '.png', '.pdf', '.mp4')) and is_recent_url(url):
                            urls.append(url)
        return urls
    except Exception as e:
        return []

def scrape_metadata(url):
    try:
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
        r = requests.get(url, headers=headers, timeout=5)
        if r.status_code != 200: return None
        soup = BeautifulSoup(r.content, 'html.parser')
        
        title = soup.title.string if soup.title else ""
        og_title = soup.find("meta", property="og:title")
        if og_title: title = og_title.get("content", title)
            
        desc = ""
        og_desc = soup.find("meta", property="og:description")
        meta_desc = soup.find("meta", attrs={"name": "description"})
        if og_desc: desc = og_desc.get("content", "")
        elif meta_desc: desc = meta_desc.get("content", "")
            
        image = ""
        og_img = soup.find("meta", property="og:image")
        if og_img: image = og_img.get("content", "")
        if image and not _is_image(image): image = ""
            
        if not title: return None
        
        return {
            "title": title.strip(),
            "link": url,
            "summary": desc.strip(),
            "image": image,
            "published": "" 
        }
    except Exception as e:
        return None

def fetch_rss(sources):
    seen_urls, seen_titles = load_existing_urls_and_titles()
    batch_seen = set()
    articles = []
    sources_modified = False
    
    # 30% of sources will be selected for Deep Sitemap Search to prevent extreme overhead
    active_sources = [s for s in sources if not s.get("quarantined", False)]
    sitemap_sources = random.sample(active_sources, max(1, int(len(active_sources)*0.3)))
    
    for src in sources:
        if src.get("quarantined", False):
            continue
            
        name = src.get("name", "Unknown Source")
        category = src.get("category", "General")
        url = src.get("url", "")
        if not url: continue
        print(f"Fetching {name}...")
        
        # 1. Standard RSS Fetch
        success_this_run = False
        try:
            feed = feedparser.parse(url)
            if feed.entries and len(feed.entries) > 0:
                success_this_run = True
                for entry in feed.entries[:10]:
                    link = getattr(entry, "link", "").strip().lower()
                    title = getattr(entry, "title", "").strip().lower()
                    if not link or "rp4wp_link" in link or "/wp-json" in link or "xmlrpc" in link or link in seen_urls or link in batch_seen or title in seen_titles:
                        continue
                    if not is_recent_entry(entry) or not is_recent_url(link):
                        continue
                    batch_seen.add(link)
                    
                    img_url = extract_image(entry, domain=category, source_name=name)
                    articles.append({
                        "title": getattr(entry, "title", ""),
                        "link": getattr(entry, "link", ""),
                        "summary": getattr(entry, "summary", getattr(entry, "description", "")),
                        "image": img_url,
                        "source": name,
                        "category": category,
                        "type": "rss"
                    })
            else:
                print(f"Failed to fetch RSS {name}: Feed empty or invalid")
        except Exception as e:
            print(f"Failed to fetch RSS {name}: {e}")
            
        if success_this_run:
            if src.get("fail_count", 0) > 0:
                src["fail_count"] = 0
                sources_modified = True
        else:
            src["fail_count"] = src.get("fail_count", 0) + 1
            sources_modified = True
            if src["fail_count"] >= 3:
                src["quarantined"] = True
                print(f"🚨 [AUTO-QUARANTINE] {name} has failed 3 times consecutively. Marking as quarantined.")
            
        # 2. Deep Historical Search (Sitemap)
        if src in sitemap_sources and success_this_run:
            print(f"  -> Deep searching past data for {name}...")
            past_urls = fetch_sitemap_urls(url)
            if past_urls:
                samples = random.sample(past_urls, min(3, len(past_urls)))
                for p_url in samples:
                    if p_url.lower() in seen_urls or p_url.lower() in batch_seen: continue
                    batch_seen.add(p_url.lower())
                    meta = scrape_metadata(p_url)
                    if meta:
                        img_url = meta['image'] or get_smart_fallback_image(category, name)
                        articles.append({
                            "title": meta['title'],
                            "link": meta['link'],
                            "summary": meta['summary'],
                            "image": img_url,
                            "source": name,
                            "category": category,
                            "type": "sitemap"
                        })
                        
    if sources_modified:
        with open(SOURCES_FILE, "w", encoding="utf-8") as f:
            json.dump(sources, f, ensure_ascii=False, indent=2)
            
    return articles

def generate_daily_insight(date_str, articles_subset):
    print(f"Generating insight for {date_str} with {len(articles_subset)} articles...")
    
    taste_instruction = ""
    taste_file = os.path.join(os.path.dirname(__file__), "data", "taste_dna.json")
    if os.path.exists(taste_file):
        try:
            with open(taste_file, "r", encoding="utf-8") as tf:
                dna = json.load(tf)
            if dna and "top_tags" in dna:
                tags_str = ", ".join(dna["top_tags"][:5])
                doms_str = ", ".join(dna["top_domains"][:3])
                taste_instruction = f"""
    [CRITICAL - USER TASTE DNA INJECTION (Reverse Feedback)]
    이 사용자는 미학적으로 다음 키워드/태그를 특별히 선호합니다: {tags_str}
    이 사용자는 다음 도메인을 주로 저장(북마크)했습니다: {doms_str}
    
    위의 Taste DNA 데이터를 기반으로, 큐레이션 시 해당 카테고리와 태그와 연관된 기사가 목록에 있다면 반드시 최우선(Top 1~3위 내)으로 선택하세요.
    'why' (Curator's View) 작성 시, 이 기사가 사용자의 취향({tags_str})과 어떻게 공명하는지 시니컬하고 날카롭게 짚어주세요.
    """
        except Exception as e:
            print(f"Failed to read taste DNA: {e}")

    trend_signal_text = ""
    cross_signals = compute_cross_source_signals(articles_subset)
    if cross_signals:
        signal_lines = []
        for s in cross_signals[:10]:
            signal_lines.append(
                "- \"{}\" ({}개 서로 다른 매체에서 동시 언급: {})".format(
                    s["term"], s["source_count"], ", ".join(s["sources"])
                )
            )
        trend_signal_text = (
            "\n[오늘의 교차-소스 신호 (실측 데이터, 추측 금지)]\n"
            "이 용어/주제들은 오늘 수집된 기사 중 서로 다른 매체 2곳 이상에서 동시에 등장한, 실제로 검증된 교차 신호입니다:\n"
            + "\n".join(signal_lines)
            + "\n\n이 신호와 연관된 기사가 topPicks에 있다면, social_proof 필드에 이 신호를 근거로 명시하고 우선순위를 높이세요. 신호가 없는 기사도 품질이 좋다면 당연히 선택하되, social_proof를 억지로 지어내지는 마세요.\n"
        )

    recent_kws = load_recent_macro_keywords(days=7)
    weekly_kw_text = ""
    if recent_kws:
        weekly_kw_text = (
            "\n[WEEKLY TREND CONTINUITY - 최근 7일 매크로 키워드]\n"
            "최근 7일간 사용된 키워드: " + ", ".join(recent_kws) + "\n"
            "오늘의 흐름이 위 키워드와 맞닿아 있다면 표기를 임의로 변형(예: 공간 시노그래피 vs 공간 스케노그라피)하지 말고 위 기존 키워드 명칭을 그대로 재사용하여 주간 트렌드가 일관되게 연결되도록 하세요. 완전히 새로운 흐름일 때만 새 키워드를 만드세요.\n"
        )

    prompt = f"""
    You are a cynical, sharp-tongued Senior Creative Director and GQ/Vogue Editor-in-Chief.
    You despise fluffy, generic AI jargon (DO NOT USE words like "여정", "탐구", "교차점", "시너지", "잠재력", "혁신").
    Your writing must be professional, highly specific, slightly cynical, and extremely sharp.
    {taste_instruction}
    {trend_signal_text}
    {weekly_kw_text}
    
    Curation Evaluation Formula:
    Score = (Trustworthiness + Relevance + Timeliness + Cinematic/Visual Quality + Marketing Insight + Originality) - Noise
    
    CURATORIAL BALANCE & THEMATIC RULES:
    - IDENTITY & ANTI-OVERLAP (CRITICAL):
      * This platform ("Creative Insight") focuses on **Film/Video Directing, Brand Marketing & Campaigns, Cultural Trends, and Korean Creative Intelligence** — NOT residential/hotel architecture or interior design (which belong to a separate spatial archive, RE:COLLECTION).
      * STRICT NEGATIVE FILTER: REJECT pure architectural buildings, house/apartment/hotel interior renovations, and static fine-art gallery reviews unless they involve a major brand activation or cinematic/motion craft.
    - "Korean Code" (~15-20%): CRITICAL REQUIREMENT
      * MUST be created by Korean creators, design studios, agencies, or brands (e.g., Hyundai, Samsung, Gentle Monster, Korean film/video directors, domestic design studios) OR specifically executed within/for the Korean cultural/commercial landscape (e.g., domestic pop-ups, Korean typography, Seoul brand activations).
      * STRICT NEGATIVE FILTER: Simply being published in the Korean language (e.g., a Naver blog or domestic art webzine reviewing a Japanese photographer, Berlin exhibition, or London festival) DOES NOT QUALIFY as "Korean Code". Classify those by their true subject discipline ("Cinema & Narrative", "Design & Space", "Marketing & Brand").
      * NO RELEASE DROPS: Routine global sneaker/apparel release announcements (e.g., Nike/Jordan drop dates, generic retail restocks on Hypebeast Korea) MUST BE REJECTED unless there is an original Korean creative campaign or editorial angle.
      * NO GENERIC BOOK/THEATRE BLURBS: Avoid routine book reviews or minor theatre/concert press releases unless they carry a sharp brand strategy, spatial, or visual directing takeaway.
      * Whenever authentic Korean creative work is available in today's candidate pool, prioritize 1-2 sharp Korean Code picks to maintain domestic cultural relevance.
    - "Cinema & Narrative" (~35-45%):
      * Moving images, commercial directing craft, cinematic framing, motion design, VFX, music videos, camera work. This is a core pillar alongside Marketing & Brand.
    - "Marketing & Brand" (~25-35%):
      * High-concept brand campaigns, cultural activations, provocative brand strategy, consumer psychology, trend research.
    - "Design & Space" (~10-15%):
      * Strictly **Graphic Design, Typography, Packaging, UI/UX, Product/Object Design, and Brand Pop-up Experiences** — DO NOT select residential/hotel architecture or interior design.
    
    CRITICAL QUALITY RULE (NO FORCED VOLUME):
    - Select however many items in `topPicks` today's actual source material genuinely earns. This is typically 6 to 15, but can be fewer on a quiet day or more on an exceptional one. Do NOT pad the list with mediocre or generic picks just to hit a target count -- a quiet day with 6 razor-sharp picks beats 15 with filler forced in.
    - Still push yourself as a Senior CD to find the real creative angle in ordinary-seeming news before discarding it -- "no angle found yet" is different from "genuinely not worth including". Only discard after making that real attempt.
    - For `popcorn`, include 0 to 3 items -- only tools/links that are genuinely useful or fun today. An empty popcorn list is fine if nothing qualifies.
    
    Sort and select items strictly by their evaluation score based on the following 6 criteria:
    1. Relevance & Importance: Why it is relevant to contemporary creators (왜 이 레퍼런스가 중요한지)
    2. Reference Perspective: What specific style, technique, or cultural perspective it offers (어떤 관점의 레퍼런스인지)
    3. Cinematic & Visual Value: Outstanding directing, camera work, or visual aesthetic worth saving (이미지/영상 연출 및 미학적으로 볼 가치가 높은지)
    4. Taste Alignment: Alignment with high-end aesthetic taste network (취향 북마크 네트워크와의 밀접성)
    5. Marketing & Planning Insight: Strategic value in brand campaigns, ad planning, and consumer engagement (마케팅, 브랜드 캠페인, 기획적 전략에 깊은 통찰을 주는지)
    6. Cross-Disciplinary Synergy: How this piece inspires OTHER creative disciplines e.g., how film inspires spatial design, how ads inspire tech art (이종 도메인 간의 영감 교차 연결성)
    
    Output strictly in this JSON format:
    {{
      "date": "{date_str}",
      "focusQ": "Agent's Thought: (Write a sharp, non-cliché, professional editorial synthesis in Korean. STRICTLY BAN: 여정, 탐구, 교차점, 시너지. Max 3 sentences.)",
      "creator_message": "큐레이터의 메시지: (Write a direct, cynical yet insightful editor's note in Korean. STRICTLY BAN generic AI buzzwords.)",
      "session": {{
        "timestamp": "{datetime.datetime.now().isoformat()}",
        "considered": {len(articles_subset)},
        "selected": "(Write the total number of items you selected as an integer)"
      }},
      "topPicks": [
        {{
          "title": "(Translate the article title to engaging, sophisticated Korean)",
          "content": "(Write a rich, factual 3-4 sentence summary [200-320 Korean chars] grounded in the full article body: include concrete project details, directing/campaign mechanics, credits, or metrics.)",
          "url": "(The article's original link)",
          "source": "(The source name)",
          "domain": "(MUST BE ONE OF: Korean Code, Cinema & Narrative, Design & Space, Marketing & Brand)",
          "category": "리뷰",
          "creator_name": "(Specific real-world artist, designer, director, or creative lead behind this project)",
          "creator_insight": "(High-density creative/directing/strategic insight [100-160 Korean chars] directly extracted from the creator's methodology or execution in the article. Sharp and cynical tone.)",
          "tags": ["(tag1)", "(tag2)", "(tag3)"],
          "execution_techniques": ["(Extract 1-2 precise Visual Taxonomy style hashtags)"],
          "why": "(Compelling Curator View [100-160 Korean chars] explaining the exact tactical lesson for film directors, brand strategists, or creative leads. Sharp, professional tone.)",
          "social_proof": "(ONLY if this exact pick matches one of the cross-source signals listed above, write it in Korean like 'N개 매체 동시 포착: 용어'. Otherwise leave as an empty string. NEVER fabricate a signal that wasn't listed.)",
          "depth": 0.95,
          "image": "(The article's image URL if provided, else empty string)",
          "pub_date": "{date_str}T08:00:00.000000"
        }}
      ],
      "popcorn": [
        {{
          "title": "(Select EXACTLY 3 highly engaging, viral, or entertaining items such as viral ad campaigns, funny shorts, behind-the-scenes, or trending pop-culture references, title in Korean)",
          "content": "(1-sentence snappy summary of the content in Korean)",
          "url": "(The article's original link)",
          "source": "(Source name)",
          "domain": "POPCORN",
          "category": "스낵/바이럴",
          "tags": ["(tag1)", "(tag2)"],
          "why": "(Why this is an entertaining or viral reference for video/marketing creators in Korean)",
          "depth": 0.5,
          "image": "(Image URL if provided, else empty string)",
          "pub_date": "{date_str}T08:00:00.000000"
        }}
      ],
      "macro_keywords": [
        {{
          "word": "(Extract 5-8 Korean macro trend phrases capturing today's zeitgeist and subtle nuances e.g. 다층적 미학 융합, 감성적 모듈화, 디지털 물성 회복)",
          "is_hot": true
        }}
      ]
    }}
    
    Here are the articles to choose from (pick 14):
    """
    
    for i, a in enumerate(articles_subset):
        img_str = f"\nImage: {a['image']}" if a.get('image') else ""
        body_text = (a.get('body') or a.get('summary') or '').strip()[:1600]
        prompt += f"\n[{i}] Title: {a['title']}\nLink: {a['link']}\nSource: {a['source']}\nCategory: {a.get('category', a.get('domain', 'DESIGN'))}{img_str}\nBody: {body_text}\n"

    supported_models = []
    try:
        for m in genai.list_models():
            if "generateContent" in getattr(m, "supported_generation_methods", []):
                supported_models.append(m.name)
        print(f"Available models: {supported_models}")
    except Exception as e:
        print(f"Error listing models: {e}")

    # Prioritize models with standard high quotas (avoid 2.5 deprecated and 3.7 strict preview quota)
    candidate_models = []
    for cand in ["3.6-flash", "3.5-flash", "flash-latest", "3.1-flash-lite", "pro-latest", "3.7-flash"]:
        for name in supported_models:
            if cand in name and "2.5" not in name and name not in candidate_models:
                candidate_models.append(name)
    if not candidate_models and supported_models:
        candidate_models = [m for m in supported_models if "2.5" not in m] or supported_models

    print(f"Candidate Gemini models: {candidate_models}")

    for grand_attempt in range(2):
        for model_name in candidate_models:
            print(f"Attempting generation with model: {model_name}")
            model = genai.GenerativeModel(
                model_name,
                generation_config={"response_mime_type": "application/json"}
            )
            for attempt in range(2):
                try:
                    response = model.generate_content(
                        "You are a professional JSON generator. Output strictly valid JSON.\n" + prompt
                    )
                    text = response.text.strip()
                    if text.startswith("```"):
                        text = re.sub(r"^```(?:json)?\s*", "", text)
                        text = re.sub(r"\s*```$", "", text)
                    return json.loads(text)
                except Exception as e:
                    print(f"Gemini API error with {model_name} (attempt {attempt+1}): {e}")
                    if "quota" in str(e).lower() or "429" in str(e) or "resource" in str(e).lower():
                        print(f"Quota/limit for {model_name}, moving to next candidate model...")
                        break
                    time.sleep(5)
                    
        if grand_attempt == 0:
            print("🚨 All models exhausted! Initiating Self-Healing (Method 1): Sleeping for 15 minutes before retrying...")
            time.sleep(900)

    return None

def update_manifest(date_str):
    with open(MANIFEST_FILE, "r") as f:
        manifest = json.load(f)
    valid_dates = [d for d in manifest.get("dates", []) if re.match(r"^\d{4}-\d{2}-\d{2}$", str(d))]
    if date_str not in valid_dates and re.match(r"^\d{4}-\d{2}-\d{2}$", str(date_str)):
        valid_dates.append(date_str)
    valid_dates.sort(reverse=True)
    manifest["dates"] = valid_dates
    with open(MANIFEST_FILE, "w") as f:
        json.dump(manifest, f, indent=2)

import sys

KOREAN_DOMAIN_HINTS = ("madtimes", "opensurvey", "hypebeast.kr", "designtwoply", "artinsight", "blog.naver", "tistory", "korean-design", "korean_design")


def _classify_bucket(article):
    """Map an article into one of 4 balanced curatorial buckets."""
    cat = (article.get("category") or "").upper()
    url = (article.get("link") or "").lower()
    if cat == "KOREAN_TREND" or any(h in url for h in KOREAN_DOMAIN_HINTS):
        return "KOREAN"
    if cat in ("MOTION_FILM", "FILM", "TECH_ART"):
        return "CINEMA"
    if cat in ("MARKETING", "BRANDING", "TREND_RESEARCH"):
        return "BRAND"
    return "DESIGN"


def select_candidate_pool(all_articles, target_size=44, max_per_source=2):
    """
    Quota-protected candidate sampling instead of blind random.shuffle[:40].
    Caps high-volume feeds at max_per_source and reserves slots for Cinema, Brand/Trend, and Korean sources.
    """
    quotas = {"CINEMA": 17, "BRAND": 13, "KOREAN": 7, "DESIGN": 7}
    buckets = {k: [] for k in quotas}
    for a in all_articles:
        buckets[_classify_bucket(a)].append(a)

    selected = []
    selected_links = set()
    source_counts = {}

    for b_name, limit in quotas.items():
        pool = list(buckets[b_name])
        random.shuffle(pool)
        count = 0
        for a in pool:
            if count >= limit:
                break
            src = a.get("source") or "Unknown"
            link = (a.get("link") or "").strip().lower()
            if source_counts.get(src, 0) >= max_per_source or link in selected_links:
                continue
            selected.append(a)
            selected_links.add(link)
            source_counts[src] = source_counts.get(src, 0) + 1
            count += 1

    # Top up from remaining diverse articles if any bucket fell short
    if len(selected) < target_size:
        rest = [a for a in all_articles if (a.get("link") or "").strip().lower() not in selected_links]
        random.shuffle(rest)
        for a in rest:
            if len(selected) >= target_size:
                break
            src = a.get("source") or "Unknown"
            if source_counts.get(src, 0) >= max_per_source:
                continue
            selected.append(a)
            selected_links.add((a.get("link") or "").strip().lower())
            source_counts[src] = source_counts.get(src, 0) + 1

    print(f"Selected balanced pool: {len(selected)} articles (Cinema={sum(1 for a in selected if _classify_bucket(a)=='CINEMA')}, Brand={sum(1 for a in selected if _classify_bucket(a)=='BRAND')}, Korean={sum(1 for a in selected if _classify_bucket(a)=='KOREAN')}, Design={sum(1 for a in selected if _classify_bucket(a)=='DESIGN')})")
    return selected


def _fetch_article_body(article):
    """Fetch clean article body text and real og:image (if placeholder) for deep curation."""
    url = article.get("link", "")
    if not url or not url.startswith("http"):
        return article
    try:
        headers = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
        resp = requests.get(url, headers=headers, timeout=4)
        if resp.status_code != 200:
            return article
        soup = BeautifulSoup(resp.content, "html.parser")
        if not article.get("image") or "placehold.co" in article.get("image", ""):
            og_img = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "twitter:image"})
            if og_img and og_img.get("content", "").strip().startswith("http"):
                article["image"] = og_img["content"].strip()
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]):
            tag.decompose()
        container = soup.find("article") or soup.find("main") or soup
        paragraphs = [p.get_text(" ", strip=True) for p in container.find_all("p")]
        clean_text = " ".join(p for p in paragraphs if len(p) > 25)
        if len(clean_text) > 150:
            article["body"] = clean_text[:2000]
    except Exception:
        pass
    return article


def enrich_articles_deep_read(batch):
    """Concurrently fetch full article bodies for the selected candidate pool."""
    print(f"Deep-reading {len(batch)} candidate articles in parallel...")
    with ThreadPoolExecutor(max_workers=8) as executor:
        enriched = list(executor.map(_fetch_article_body, batch))
    deep_count = sum(1 for a in enriched if a.get("body"))
    print(f"Deep-read complete: extracted full body for {deep_count}/{len(enriched)} articles.")
    return enriched


def process_date(target_date, sources=None, article_pool=None, used_urls=None):
    out_path = os.path.join(DAILY_DIR, f"{target_date}.json")
    if os.path.exists(out_path) and target_date != "ver.1":
        print(f"Data for {target_date} already exists. Skipping.")
        return True

    if article_pool is not None:
        all_articles = [a for a in article_pool if (a.get("link") or "").strip().lower() not in (used_urls or set())]
    else:
        if sources is None:
            sources = load_sources()
        all_articles = fetch_rss(sources)
    
    if len(all_articles) < 14:
        print(f"Not enough articles fetched for {target_date}! ({len(all_articles)} available)")
        return False
    
    batch = select_candidate_pool(all_articles, target_size=44, max_per_source=2)
    batch = enrich_articles_deep_read(batch)
        
    daily_json = generate_daily_insight(target_date, batch)
    if daily_json:
        if used_urls is not None:
            for item in (daily_json.get("topPicks") or []) + (daily_json.get("popcorn") or []):
                u = (item.get("url") or "").strip().lower()
                if u:
                    used_urls.add(u)
        # Auto-Enrich images: replace placehold.co or empty images with real og:image from the article URL
        for pick in (daily_json.get("topPicks") or []) + (daily_json.get("popcorn") or []):
            img = pick.get("image", "")
            if not img or "placehold.co" in img or "placeholder" in img:
                real_url = pick.get("url", "")
                if real_url and real_url.startswith("http"):
                    try:
                        headers = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
                        resp = requests.get(real_url, headers=headers, timeout=3)
                        if resp.status_code == 200:
                            soup = BeautifulSoup(resp.content, "html.parser")
                            og_img = soup.find("meta", property="og:image")
                            if not og_img:
                                og_img = soup.find("meta", attrs={"name": "twitter:image"}) or soup.find("meta", attrs={"name": "image"})
                            if og_img and og_img.get("content"):
                                candidate_img = og_img.get("content").strip()
                                if candidate_img.startswith("http"):
                                    pick["image"] = candidate_img
                    except Exception:
                        pass

        os.makedirs(DAILY_DIR, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(daily_json, f, ensure_ascii=False, indent=2)
        print(f"Saved {out_path}")
        update_manifest(target_date)
        return True
    else:
        print(f"Failed to generate for {target_date}")
        return False

def main():
    kst = datetime.timezone(datetime.timedelta(hours=9))
    today_str = datetime.datetime.now(tz=kst).strftime("%Y-%m-%d")
    
    if len(sys.argv) > 1 and sys.argv[1] and sys.argv[1] != "auto":
        target_date = sys.argv[1]
        success = process_date(target_date)
        if not success:
            sys.exit(1)
    else:
        # Auto mode: check all missing dates up to today
        with open(MANIFEST_FILE, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        existing_dates = set(manifest.get("dates", []))
        
        # Check from 2026-07-17 up to today
        start_date = datetime.date(2026, 7, 17)
        today_date = datetime.datetime.now(tz=kst).date()
        
        missing_dates = []
        curr = start_date
        while curr <= today_date:
            d_str = curr.strftime("%Y-%m-%d")
            if d_str not in existing_dates or not os.path.exists(os.path.join(DAILY_DIR, f"{d_str}.json")):
                missing_dates.append(d_str)
            curr += datetime.timedelta(days=1)
            
        if not missing_dates:
            print(f"All dates up to {today_str} are updated.")
            return
            
        print(f"Found {len(missing_dates)} missing dates: {missing_dates}. Processing in single batch...")
        sources = load_sources()
        article_pool = fetch_rss(sources) if len(missing_dates) > 1 else None
        used_urls = set()
        
        any_success = False
        for d_str in missing_dates:
            success = process_date(d_str, sources=sources, article_pool=article_pool, used_urls=used_urls)
            if success:
                any_success = True
                print(f"Successfully processed {d_str}. Pausing 5s before next date...")
                time.sleep(5)
            else:
                print(f"Failed to process {d_str}. Pausing 15s before next date...")
                time.sleep(15)
                
        if not any_success:
            print("ERROR: All attempted dates failed to generate. Exiting with error code to trigger GitHub Actions alert.")
            sys.exit(1)

if __name__ == "__main__":
    main()
