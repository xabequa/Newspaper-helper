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

app = Flask(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
JSONBIN_URL = "https://api.jsonbin.io/v3/b"
JSONBIN_KEY = os.environ.get("JSONBIN_KEY")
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

# In-memory index: { "2026-12-05": "bin_id", ... }
archive_index = {}
index_bin_id = None


def jsonbin_headers():
    return {
        "Content-Type": "application/json",
        "X-Master-Key": os.environ.get("JSONBIN_KEY"),
    }


def load_index():
    global archive_index, index_bin_id
    # index bin id stored as env var after first run
    bid = os.environ.get("JSONBIN_INDEX_BIN_ID")
    if bid:
        index_bin_id = bid
        try:
            res = requests.get(f"{JSONBIN_URL}/{bid}/latest", headers=jsonbin_headers(), timeout=10)
            archive_index = res.json().get("record", {})
        except Exception:
            archive_index = {}
    else:
        archive_index = {}


def save_index():
    global index_bin_id
    try:
        if index_bin_id:
            requests.put(f"{JSONBIN_URL}/{index_bin_id}", headers=jsonbin_headers(),
                         json=archive_index, timeout=10)
        else:
            res = requests.post(JSONBIN_URL, headers={**jsonbin_headers(), "X-Bin-Name": "newspaper-index"},
                                json=archive_index, timeout=10)
            index_bin_id = res.json()["metadata"]["id"]
            print(f"INDEX BIN ID: {index_bin_id} — add this as JSONBIN_INDEX_BIN_ID on Render!")
    except Exception as e:
        print(f"Failed to save index: {e}")


def save_day_to_jsonbin(date_str, data):
    try:
        if date_str in archive_index:
            bin_id = archive_index[date_str]
            requests.put(f"{JSONBIN_URL}/{bin_id}", headers=jsonbin_headers(), json=data, timeout=15)
        else:
            res = requests.post(JSONBIN_URL, headers={**jsonbin_headers(), "X-Bin-Name": f"newspaper-{date_str}"},
                                json=data, timeout=15)
            bin_id = res.json()["metadata"]["id"]
            archive_index[date_str] = bin_id
            save_index()
    except Exception as e:
        print(f"Failed to save to JSONBin: {e}")


def load_day_from_jsonbin(date_str):
    if date_str not in archive_index:
        return None
    try:
        bin_id = archive_index[date_str]
        res = requests.get(f"{JSONBIN_URL}/{bin_id}/latest", headers=jsonbin_headers(), timeout=10)
        return res.json().get("record")
    except Exception:
        return None


def cleanup_old_archive():
    cutoff = datetime.now() - timedelta(days=30)
    to_delete = []
    for date_str in list(archive_index.keys()):
        try:
            if datetime.strptime(date_str, "%Y-%m-%d") < cutoff:
                to_delete.append(date_str)
        except ValueError:
            pass
    for date_str in to_delete:
        try:
            bin_id = archive_index.pop(date_str)
            requests.delete(f"{JSONBIN_URL}/{bin_id}", headers=jsonbin_headers(), timeout=10)
        except Exception:
            pass
    if to_delete:
        save_index()


def get_today_str():
    return datetime.now().strftime("%Y-%m-%d")


def get_available_dates():
    return sorted(archive_index.keys(), reverse=True)


def is_today_cached():
    data = load_day_from_jsonbin(get_today_str())
    if not data:
        return False
    cached_time = datetime.fromisoformat(data.get("timestamp", "2000-01-01"))
    diff = (datetime.now() - cached_time).total_seconds() / 3600
    return diff < CACHE_EXPIRY_HOURS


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
        # collect all articles first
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

        # summarize in parallel with 5 workers
        results = {section: [] for section in RSS_FEEDS}

        def process(item):
            section, title, description, link, published = item
            print(f"Summarizing: {title[:60]}...")
            summary = summarize_article(title, description)
            return section, {"title": title, "link": link, "published": published, "summary": summary}

        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = {executor.submit(process, item): item for item in all_articles}
            for future in as_completed(futures):
                section, article = future.result()
                results[section].append(article)

        # preserve section order
        for section in RSS_FEEDS:
            sections[section] = results[section]

        today = get_today_str()
        cache_data = {
            "timestamp": datetime.now().isoformat(),
            "date": today,
            "sections": sections,
        }
        save_day_to_jsonbin(today, cache_data)
        cleanup_old_archive()
    finally:
        is_refreshing = False

    return sections


# Load index on startup
load_index()


@app.route("/")
def index():
    today = get_today_str()
    available_dates = get_available_dates()
    data = load_day_from_jsonbin(today)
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
    data = load_day_from_jsonbin(date_str)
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
        "index_bin_id": index_bin_id,
        "available_dates": get_available_dates(),
        "api_test": api_response
    })


@app.route("/api/news")
def api_news():
    data = load_day_from_jsonbin(get_today_str())
    if data:
        return jsonify(data)
    return jsonify({"error": "No data yet. Click Refresh."})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
