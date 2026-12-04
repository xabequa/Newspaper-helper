import os
import json
import re
import feedparser
import requests
from flask import Flask, render_template, jsonify
from datetime import datetime, timedelta
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import pytz

app = Flask(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
UPSTASH_URL = os.environ.get("UPSTASH_URL", "https://precious-urchin-124710.upstash.io")
UPSTASH_TOKEN = os.environ.get("UPSTASH_TOKEN")
CACHE_EXPIRY_HOURS = 6
is_refreshing = False

RSS_FEEDS = {
    "India": "https://indianexpress.com/section/india/feed/",
    "World": "https://indianexpress.com/section/world/feed/",
    "Business & Economy": "https://indianexpress.com/section/business/feed/",
    "Science & Technology": "https://indianexpress.com/section/technology/feed/",
    "Environment": "https://indianexpress.com/section/environment/feed/",
    "Defence": "https://indianexpress.com/section/defence/feed/",
    "Opinion": "https://indianexpress.com/section/opinion/feed/",
    "Education & Social": "https://indianexpress.com/section/education/feed/",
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
    cutoff = datetime.now() - timedelta(days=20)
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
        res = requests.get(url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        html = res.text
        # Grab all <p> tag text — most reliable across IE page layouts
        paragraphs = re.findall(r'<p[^>]*>(.*?)</p>', html, re.DOTALL)
        text = " ".join(paragraphs)
        # Strip all HTML tags
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        # Filter out very short paragraphs (nav/footer noise)
        words = text.split()
        if len(words) < 50:
            return ""
        return " ".join(words[:600])  # ~2000 chars, enough for a good summary
    except Exception as e:
        print(f"Failed to fetch article text: {e}")
        return ""
    except Exception as e:
        print(f"Failed to fetch article text: {e}")
        return ""


def summarize_article(title, description):
    content = description.strip() if description.strip() else "No additional content available."
    prompt = f"""You are a news summarizer for UPSC exam preparation.

Based on the title and any available content below, write a detailed summary of exactly 10-15 lines.
Cover: what happened, who is involved, where and when, why it matters, and its broader implications for India or the world.
Write confidently using the information provided. Do not ask for more content.

Title: {title}
Content: {content}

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
                wait = 5 * (attempt + 1)
                print(f"Rate limited, waiting {wait}s (attempt {attempt+1})...")
                time.sleep(wait)
                continue
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            if attempt == 3:
                return f"Summary unavailable: {str(e)}"
            time.sleep(5)
    return "Summary unavailable: rate limit exceeded"


def fetch_and_summarize():
    global is_refreshing
    is_refreshing = True
    sections = {}
    try:
        all_articles = []
        for section, url in RSS_FEEDS.items():
            feed = feedparser.parse(url)
            for entry in feed.entries[:15]:
                title = entry.get("title", "No title")
                description = entry.get("summary", entry.get("description", ""))
                link = entry.get("link", "#")
                published = entry.get("published", "")
                description = re.sub(r"<[^>]+>", "", description)
                all_articles.append((section, title, description, link, published))

        results = {section: [] for section in RSS_FEEDS}

        def process(item):
            section, title, description, link, published = item
            print(f"Summarizing: {title[:60]}...")
            summary = summarize_article(title, description)
            return section, {"title": title, "link": link, "published": published, "summary": summary}

        for i, item in enumerate(all_articles):
            if i > 0:
                time.sleep(3)
            section, article = process(item)
            results[section].append(article)

        for section in RSS_FEEDS:
            sections[section] = results[section]

        today = get_today_str()
        IST = pytz.timezone("Asia/Kolkata")
        cache_data = {
            "timestamp": datetime.now(IST).strftime("%Y-%m-%d %I:%M %p IST"),
            "date": today,
            "sections": sections,
        }

        redis_set(f"news:{today}", cache_data)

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
    today = get_today_str()
    available_dates = get_available_dates()
    data = redis_get(f"news:{today}")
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


@app.route("/status")
def status():
    return jsonify({
        "is_refreshing": is_refreshing,
        "cache_valid": is_today_cached()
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
