import os
import json
import re
import feedparser
import requests
from flask import Flask, render_template, jsonify
from datetime import datetime
import time
import threading

app = Flask(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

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

CACHE_FILE = "cache.json"
CACHE_EXPIRY_HOURS = 6
is_refreshing = False


def is_cache_valid():
    if not os.path.exists(CACHE_FILE):
        return False
    with open(CACHE_FILE) as f:
        data = json.load(f)
    cached_time = datetime.fromisoformat(data.get("timestamp", "2000-01-01"))
    diff = (datetime.now() - cached_time).total_seconds() / 3600
    return diff < CACHE_EXPIRY_HOURS


def summarize_article(title, description):
    prompt = f"""Summarize the following news article in exactly 10-15 lines.
Be clear, factual, and cover all key points.

Title: {title}
Content: {description}

Summary:"""
    try:
        api_key = os.environ.get("OPENROUTER_API_KEY")
        response = requests.post(
            OPENROUTER_URL,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json={
                "model": "google/gemini-2.0-flash-exp:free",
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

        cache_data = {
            "timestamp": datetime.now().isoformat(),
            "sections": sections,
        }
        with open(CACHE_FILE, "w") as f:
            json.dump(cache_data, f, indent=2)
    finally:
        is_refreshing = False

    return sections


@app.route("/")
def index():
    if is_cache_valid():
        with open(CACHE_FILE) as f:
            data = json.load(f)
        sections = data["sections"]
        last_updated = data["timestamp"]
    else:
        sections = {}
        last_updated = None
    return render_template("index.html", sections=sections, last_updated=last_updated, is_refreshing=is_refreshing)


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
        "cache_valid": is_cache_valid()
    })


@app.route("/debug")
def debug():
    api_key = os.environ.get("OPENROUTER_API_KEY", "NOT FOUND")
    try:
        response = requests.post(
            OPENROUTER_URL,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json={
                "model": "google/gemini-2.0-flash-exp:free",
                "messages": [{"role": "user", "content": "Say hello"}]
            },
            timeout=15
        )
        api_response = response.json()
    except Exception as e:
        api_response = str(e)
    return jsonify({
        "key_set": api_key != "NOT FOUND",
        "key_preview": api_key[:15] if api_key != "NOT FOUND" else "NOT FOUND",
        "api_test": api_response
    })


@app.route("/api/news")
def api_news():
    if is_cache_valid():
        with open(CACHE_FILE) as f:
            return jsonify(json.load(f))
    return jsonify({"error": "No cache yet. Click Refresh."})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
