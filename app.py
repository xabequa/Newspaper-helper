import os
import json
import re
import feedparser
import requests
from zoneinfo import ZoneInfo
from flask import Flask, render_template, jsonify
from datetime import datetime, timedelta
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
IST = ZoneInfo("Asia/Kolkata")

app = Flask(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
UPSTASH_URL = os.environ.get("UPSTASH_URL", "https://precious-urchin-124710.upstash.io")
UPSTASH_TOKEN = os.environ.get("UPSTASH_TOKEN")
CACHE_EXPIRY_HOURS = 6
is_refreshing = False
progress_current = 0
progress_total = 0

RSS_FEEDS = {
    "India": "https://indianexpress.com/section/india/feed/",
    "World": "https://indianexpress.com/section/world/feed/",
    "Business & Economy": "https://indianexpress.com/section/business/feed/",
    "Science & Technology": "https://indianexpress.com/section/technology/feed/",
    "Opinion": "https://indianexpress.com/section/opinion/feed/",
    "Education & Social": "https://indianexpress.com/section/education/feed/",
    "Explained": "https://indianexpress.com/section/explained/feed/",
    "UPSC Current Affairs": "https://indianexpress.com/section/upsc-current-affairs/feed/",
    "Health": "https://indianexpress.com/section/health/feed/",
}

SECTION_LIMITS = {
    "India": 40,
    "UPSC Current Affairs": 10,
    "Health": 10,
}


def upstash_headers():
    return {"Authorization": f"Bearer {UPSTASH_TOKEN}"}


def redis_set(key, value):
    try:
        data = json.dumps(value)
        res = requests.post(f"{UPSTASH_URL}/set/{key}/{requests.utils.quote(data, safe='')}",
                            headers=upstash_headers(),
                            timeout=15)
        return res.json()
    except Exception as e:
        print(f"Redis SET error: {e}")
        return None


def redis_get(key):
    try:
        res = requests.get(f"{UPSTASH_URL}/get/{key}",
                           headers=upstash_headers(),
                           timeout=15)
        result = res.json().get("result")
        if not result:
            return None
        return json.loads(result)
    except Exception as e:
        print(f"Redis GET error: {e}")
        return None


def redis_delete(key):
    try:
        requests.get(f"{UPSTASH_URL}/del/{key}",
                     headers=upstash_headers(),
                     timeout=10)
    except Exception as e:
        print(f"Redis DEL error: {e}")


def get_today_str():
    return datetime.now().strftime("%Y-%m-%d")


def get_available_dates():
    data = redis_get("available_dates")
    if not data:
        return []
    # Fix old {"value": "..."} wrapper format left from previous redis_set bug
    if isinstance(data, dict) and "value" in data:
        try:
            data = json.loads(data["value"])
            redis_set("available_dates", data)
        except Exception:
            return []
    return data if isinstance(data, list) else []


def set_available_dates(dates):
    redis_set("available_dates", dates)


def is_today_cached():
    if is_refreshing:
        return False
    data = redis_get(f"news:{get_today_str()}")
    return data is not None


def cleanup_old_archive(dates):
    cutoff = datetime.now() - timedelta(days=30)
    new_dates = []
    for d in dates:
        try:
            if datetime.strptime(d, "%Y-%m-%d") < cutoff:
                redis_delete(f"news:{d}")
            else:
                new_dates.append(d)
        except ValueError:
            new_dates.append(d)
    return new_dates


def fetch_article_text(url):
    try:
        res = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        html = res.text
        json_ld = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.DOTALL)
        for j in json_ld:
            if "articleBody" in j:
                data = json.loads(j)
                body = data.get("articleBody", "")
                if len(body) > 100:
                    return body[:3000]
        return ""
    except Exception as e:
        print(f"Failed to fetch article text: {e}")
        return ""
    except Exception as e:
        print(f"Failed to fetch article text: {e}")
        return ""


def summarize_article(title, description):
    prompt = f"""Summarize the following news article in exactly 10-15 lines.
Be clear, factual, and cover all key points including what happened, who is involved, and why it matters.

Title: {title}
Content: {description}

Summary:"""
    api_key = os.environ.get("GROQ_API_KEY")
    for attempt in range(4):
        try:
            response = requests.post(
                GROQ_URL,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                json={
                    "model": "openai/gpt-oss-20b",
                    "messages": [{"role": "user", "content": prompt}]
                },
                timeout=30
            )
            if response.status_code == 429:
                retry_after = float(response.headers.get("retry-after", 0))
                error_msg = response.json().get("error", {}).get("message", "")
                match = re.search(r"try again in (\d+\.?\d*)s", error_msg)
                if match:
                    retry_after = float(match.group(1)) + 1
                elif retry_after == 0:
                    retry_after = 10
                # Cap at 60s — if Groq says wait longer, we've hit daily limit, skip article
                if retry_after > 60:
                    return "Summary unavailable: daily rate limit reached"
                print(f"Rate limited, waiting {retry_after:.1f}s (attempt {attempt+1})...")
                time.sleep(retry_after)
                continue
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            if attempt == 3:
                return f"Summary unavailable: {str(e)}"
            time.sleep(5)
    return "Summary unavailable: rate limit exceeded"


def fetch_and_summarize():
    global is_refreshing, progress_current, progress_total
    is_refreshing = True
    progress_current = 0
    progress_total = 0
    sections = {}
    today = get_today_str()
    try:
        all_articles = []
        for section, url in RSS_FEEDS.items():
            feed = feedparser.parse(url)
            limit = SECTION_LIMITS.get(section, 15)
            for entry in feed.entries[:limit]:
                title = entry.get("title", "No title")
                description = entry.get("summary", entry.get("description", ""))
                link = entry.get("link", "#")
                published = entry.get("published", "")
                description = re.sub(r"<[^>]+>", "", description)
                all_articles.append((section, title, description, link, published))

        progress_total = len(all_articles)

        # Load any previously saved partial results to resume from
        existing = redis_get(f"news:{today}")
        results = {section: [] for section in RSS_FEEDS}
        already_done_links = set()
        if existing and "sections" in existing:
            for section, articles in existing["sections"].items():
                for article in articles:
                    if article.get("summary") and "unavailable" not in article["summary"].lower():
                        results[section].append(article)
                        already_done_links.add(article["link"])
            progress_current = len(already_done_links)
            print(f"Resuming from {progress_current} already-summarized articles.")

        def process(item):
            section, title, description, link, published = item
            if link != "#":
                full_text = fetch_article_text(link)
                if full_text:
                    description = full_text
            print(f"Summarizing: {title[:60]}...")
            summary = summarize_article(title, description)
            return section, {"title": title, "link": link, "published": published, "summary": summary}

        first = True
        for i, item in enumerate(all_articles):
            link = item[3]
            if link in already_done_links:
                continue
            if not first:
                time.sleep(4)
            first = False
            section, article = process(item)
            results[section].append(article)
            progress_current += 1

            # Save progress to Redis after every article so partial data is always available
            IST = ZoneInfo("Asia/Kolkata")
            cache_data = {
                "timestamp": datetime.now(IST).strftime("%Y-%m-%d %I:%M %p IST"),
                "date": today,
                "sections": {s: results[s] for s in RSS_FEEDS},
            }
            redis_set(f"news:{today}", cache_data)

        for section in RSS_FEEDS:
            sections[section] = results[section]

        dates = get_available_dates()
        if today not in dates:
            dates.append(today)
        dates = sorted(set(dates), reverse=True)
        dates = cleanup_old_archive(dates)
        set_available_dates(dates)

        print(f"Saved {today} to Redis successfully.")
    finally:
        is_refreshing = False

    return sections


@app.route("/")
def index():
    global is_refreshing
    today = get_today_str()
    available_dates = get_available_dates()
    data = redis_get(f"news:{today}")
    # Auto-trigger if past 7:30pm IST and today's data not cached
    if not data and not is_refreshing:
        IST = ZoneInfo("Asia/Kolkata")
        now = datetime.now(IST)
        if now.hour >= 19 and now.minute >= 30:
            thread = threading.Thread(target=fetch_and_summarize)
            thread.daemon = True
            thread.start()
    sections = data.get("sections", {}) if data else {}
    last_updated = data.get("timestamp") if data else None
    return render_template("index.html",
                           sections=sections,
                           last_updated=last_updated,
                           is_refreshing=is_refreshing,
                           available_dates=available_dates,
                           selected_date=today)


@app.route("/date/<date_str>")
def view_date(date_str):
    available_dates = get_available_dates()
    data = redis_get(f"news:{date_str}")
    sections = data.get("sections", {}) if data else {}
    last_updated = data.get("timestamp") if data else None
    return render_template("index.html",
                           sections=sections,
                           last_updated=last_updated,
                           is_refreshing=is_refreshing,
                           available_dates=available_dates,
                           selected_date=date_str)


@app.route("/refresh")
def refresh():
    global is_refreshing
    if is_refreshing:
        return jsonify({"status": "already_running"})
    thread = threading.Thread(target=fetch_and_summarize)
    thread.daemon = True
    thread.start()
    return jsonify({"status": "started"})


@app.route("/delete-today")
def delete_today():
    today = get_today_str()
    redis_delete(f"news:{today}")
    dates = get_available_dates()
    if today in dates:
        dates.remove(today)
        set_available_dates(dates)
    return jsonify({"status": "deleted", "date": today})


@app.route("/status")
def status():
    pct = int((progress_current / progress_total) * 100) if progress_total > 0 else 0
    return jsonify({
        "is_refreshing": is_refreshing,
        "cache_valid": is_today_cached(),
        "progress_current": progress_current,
        "progress_total": progress_total,
        "progress_pct": pct
    })


@app.route("/debug")
def debug():
    api_key = os.environ.get("GROQ_API_KEY", "NOT FOUND")
    try:
        response = requests.post(
            GROQ_URL,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json={
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": "Say hello"}]
            },
            timeout=15
        )
        api_response = response.json()
    except Exception as e:
        api_response = str(e)
    return jsonify({
        "key_set": api_key != "NOT FOUND",
        "upstash_url": UPSTASH_URL,
        "available_dates": get_available_dates(),
        "today_cached": is_today_cached(),
        "api_test": api_response
    })


@app.route("/api/news")
def api_news():
    data = redis_get(f"news:{get_today_str()}")
    if data:
        return jsonify(data)
    return jsonify({"error": "No data yet. Click Refresh."})


def scheduler_loop():
    IST = pytz.timezone("Asia/Kolkata")
    while True:
        now = datetime.now(IST)
        # Trigger at 7:30 PM IST every day
        if now.hour == 19 and now.minute == 30:
            if not is_today_cached() and not is_refreshing:
                print("Scheduled 6AM IST refresh starting...")
                thread = threading.Thread(target=fetch_and_summarize)
                thread.daemon = True
                thread.start()
            time.sleep(60)
        else:
            time.sleep(30)


# Start background scheduler
_scheduler = threading.Thread(target=scheduler_loop, daemon=True)
_scheduler.start()


if __name__ == "__main__":
    app.run(debug=True, port=5000)
