import os
import json
import feedparser
import requests
from flask import Flask, render_template, jsonify
from datetime import datetime
import time

app = Flask(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={GEMINI_API_KEY}"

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
        response = requests.post(GEMINI_URL, json={
            "contents": [{"parts": [{"text": prompt}]}]
        }, timeout=30)
        response.raise_for_status()
        return response.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        return f"Summary unavailable: {str(e)}"


def fetch_and_summarize():
    sections = {}
    for section, url in RSS_FEEDS.items():
        feed = feedparser.parse(url)
        articles = []
        # limit to 5 articles per section to stay within free API limits
        for entry in feed.entries[:5]:
            title = entry.get("title", "No title")
            description = entry.get("summary", entry.get("description", ""))
            link = entry.get("link", "#")
            published = entry.get("published", "")

            # strip HTML tags from description
            import re
            description = re.sub(r"<[^>]+>", "", description)

            print(f"Summarizing: {title[:60]}...")
            summary = summarize_article(title, description)
            time.sleep(1)  # stay within rate limits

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
    return render_template("index.html", sections=sections, last_updated=last_updated)


@app.route("/refresh")
def refresh():
    sections = fetch_and_summarize()
    return jsonify({"status": "done", "sections_count": len(sections)})


@app.route("/api/news")
def api_news():
    if is_cache_valid():
        with open(CACHE_FILE) as f:
            return jsonify(json.load(f))
    sections = fetch_and_summarize()
    with open(CACHE_FILE) as f:
        return jsonify(json.load(f))


if __name__ == "__main__":
    app.run(debug=True, port=5000)
