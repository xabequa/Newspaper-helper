import os
import json
import re
import feedparser
import requests
from flask import Flask, render_template, jsonify
from datetime import datetime, timedelta
import time
import threading

app = Flask(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
ARCHIVE_DIR = "archive"
CACHE_EXPIRY_HOURS = 6
is_refreshing = False

RSS_FEEDS = {
    "Top Stories": "https://indianexpress.com/feed/",
    "India": "https://indianexpress.com/section/india/feed/",
    "World": "https://indianexpress.com/section/world/feed/",
    "Business": "https://indianexpress.com/section/business/feed/",
    "Sports": "https://indianexpress.com/section/sports/feed/",
    "Technology": "https://indianexpress.com/section/technology/feed/",
    "Entertainment": "https://indianexpress.com/section/entertainment/feed/",
    "Opinion": "https://indianexpress.com/section/opinion/feed/",
}


def get_archive_path(date_str):
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    return os.path.join(ARCHIVE_DIR, f"{date_str}.json")


def get_today_str():
    return datetime.now().strftime("%Y-%m-%d")


def is_today_cached():
    path = get_archive_path(get_today_str())
    if not os.path.exists(path):
        return False
    with open(path) as f:
        data = json.load(f)
    cached_time = datetime.fromisoformat(data.get("timestamp", "2000-01-01"))
    diff = (datetime.now() - cached_time).total_seconds() / 3600
    return diff < CACHE_EXPIRY_HOURS


def get_available_dates():
    if not os.path.exists(ARCHIVE_DIR):
        return []
    dates = []
    for fname in os.listdir(ARCHIVE_DIR):
        if fname.endswith(".json"):
            dates.append(fname.replace(".json", ""))
    return sorted(dates, reverse=True)


def cleanup_old_archive():
    cutoff = datetime.now() - timedelta(days=30)
    if not os.path.exists(ARCHIVE_DIR):
        return
    for fname in os.listdir(ARCHIVE_DIR):
        if fname.endswith(".json"):
            date_str = fname.replace(".json", "")
            try:
                file_date = datetime.strptime(date_str, "%Y-%m-%d")
                if file_date < cutoff:
                    os.remove(os.path.join(ARCHIVE_DIR, fname))
            except ValueError:
                pass


def summarize_article(title, description):
    prompt = f"""Summarize the following news article in exactly 10-15 lines.
Be clear, factual, and cover all key points.

Title: {title}
Content: {description}

Summary:"""
    api_key = os.environ.get("GROQ_API_KEY")
    try:
        response = requests.post(
            GROQ_URL,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json={
                "model": "qwen/qwen3.8-27b",
                "messages": [{"role": "user", "content": prompt}]
            },
            timeout=30
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"Summary unavailable: {str(e)}"


def fetch_and_summarize():
    global is_refreshing
    is_refreshing = True
    sections = {}
    try:
        for section, url in RSS_FEEDS.items():
            feed = feedparser.parse(url)
            articles = []
            for entry in feed.entries[:5]:
                title = entry.get("title", "No title")
                description = entry.get("summary", entry.get("description", ""))
                link = entry.get("link", "#")
                published = entry.get("published", "")
                description = re.sub(r"<[^>]+>", "", description)

                print(f"Summarizing: {title[:60]}...")
                summary = summarize_article(title, description)
                time.sleep(1)

                articles.append({
                    "title": title,
                    "link": link,
                    "published": published,
                    "summary": summary,
                })

            sections[section] = articles

        today = get_today_str()
        cache_data = {
            "timestamp": datetime.now().isoformat(),
            "date": today,
            "sections": sections,
        }
        with open(get_archive_path(today), "w") as f:
            json.dump(cache_data, f, indent=2)

        cleanup_old_archive()
    finally:
        is_refreshing = False

    return sections


@app.route("/")
def index():
    today = get_today_str()
    available_dates = get_available_dates()
    path = get_archive_path(today)
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
        sections = data["sections"]
        last_updated = data["timestamp"]
    else:
        sections = {}
        last_updated = None
    return render_template("index.html",
                           sections=sections,
                           last_updated=last_updated,
                           is_refreshing=is_refreshing,
                           available_dates=available_dates,
                           selected_date=today)


@app.route("/date/<date_str>")
def view_date(date_str):
    today = get_today_str()
    available_dates = get_available_dates()
    path = get_archive_path(date_str)
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
        sections = data["sections"]
        last_updated = data["timestamp"]
    else:
        sections = {}
        last_updated = None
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
                "model": "qwen/qwen3.8-27b",
                "messages": [{"role": "user", "content": "Say hello"}]
            },
            timeout=15
        )
        api_response = response.json()
    except Exception as e:
        api_response = str(e)
    return jsonify({
        "key_set": api_key != "NOT FOUND",
        "key_preview": api_key[:10] if api_key != "NOT FOUND" else "NOT FOUND",
        "api_test": api_response
    })


@app.route("/api/news")
def api_news():
    path = get_archive_path(get_today_str())
    if os.path.exists(path):
        with open(path) as f:
            return jsonify(json.load(f))
    return jsonify({"error": "No data yet. Click Refresh."})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
