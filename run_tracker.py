import smtplib
from email.message import EmailMessage
import os
import re
import time
import yaml
import json
import feedparser
from datetime import datetime
from pathlib import Path
from google import genai
from google.genai import types
from google.genai.errors import ServerError

OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(exist_ok=True)
OUTPUT_FILE = OUTPUT_DIR / "latest.html"
SELECTED_FILE = OUTPUT_DIR / "selected_articles.json"

SEEN_FILE = Path("seen_items.json")
FILTER_FILE = Path("config/filtreler.json")


def send_email(results):
    body_lines = []
    for journal, articles in results.items():
        if articles:
            body_lines.append(f"\n{journal}")
            for art in articles:
                body_lines.append(f"- {art['title']}")
                body_lines.append(f"  {art['link']}")

    if not body_lines:
        return

    msg = EmailMessage()
    msg["Subject"] = "Weekly Academic Updates"
    msg["From"] = os.environ["MAIL_USER"]
    msg["To"] = os.environ["MAIL_RECEIVER"]
    msg.set_content("\n".join(body_lines))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(os.environ["MAIL_USER"], os.environ["MAIL_PASSWORD"])
        smtp.send_message(msg)


def load_journals():
    with open("journals.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_seen():
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
    return set()


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(sorted(seen), indent=2), encoding="utf-8")


def clean_html(raw_html):
    return re.sub(r"<[^>]+>", " ", raw_html or "").strip()[:1000]


def fetch_rss(url):
    feed = feedparser.parse(url)
    items = []
    for entry in feed.entries:
        title = entry.get("title", "").strip()
        link = entry.get("link", "").strip()
        summary = clean_html(entry.get("summary", "") or entry.get("description", ""))
        if title and link:
            items.append({"title": title, "link": link, "summary": summary})
    return items


def build_html(results):
    now = datetime.now().strftime("%d %B %Y, %H:%M")
    html = [
        "<html><head><meta charset='utf-8'><title>Academic Monitoring</title></head><body>",
        "<h1>Academic Journal Monitoring</h1>",
        f"<p><em>Last scan: {now}</em></p>",
    ]
    for journal, articles in results.items():
        html.append(f"<h2>{journal}</h2>")
        if not articles:
            html.append("<p>No new items since last scan.</p>")
        else:
            html.append("<ul>")
            for art in articles:
                html.append(f'<li><a href="{art["link"]}" target="_blank">{art["title"]}</a></li>')
            html.append("</ul>")
    html.append("</body></html>")
    return "\n".join(html)


def filter_with_gemini(new_articles):
    if not new_articles or not os.environ.get("GEMINI_API_KEY") or not FILTER_FILE.exists():
        return []

    filters = json.loads(FILTER_FILE.read_text(encoding="utf-8"))
    min_score = filters.get("min_puan", 4)

    prompt = f"""
Aşağıdaki akademik makale listesini, verilen araştırma profiline göre 1 ile 5 arasında puanla.
5: Doğrudan öncelikli odak alanlarıyla ilgili.
4: Öncelikli odak alanlarına güçlü biçimde temas ediyor.
3: Sadece genel iş hukuku/endüstri ilişkileri çerçevesinde kalıyor.
1-2: Alakasız veya hariç tutulan türde (editöryal, kitap incelemesi vb.).

ARAŞTIRMA PROFİLİ:
{json.dumps(filters, ensure_ascii=False, indent=2)}

MAKALELER:
{json.dumps(new_articles, ensure_ascii=False, indent=2)}

Yalnızca JSON formatında şu yapıda liste döndür:
[
  {{
    "link": "makale linki",
    "puan": 5,
    "gerekce": "Kısa Türkçe gerekçe (1 cümle)"
  }}
]
"""
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    max_retries = 4
    response = None
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            break
        except ServerError as e:
            if attempt < max_retries - 1:
                wait_sec = 15 * (2 ** attempt)  # 15s, 30s, 60s
                print(f"Gemini sunucu yoğunluğu (503). {wait_sec} sn sonra tekrar deneniyor...")
                time.sleep(wait_sec)
            else:
                raise e

    scored = json.loads(response.text)
    score_map = {item["link"]: item for item in scored}

    selected = []
    today = datetime.now().strftime("%Y-%m-%d")
    for art in new_articles:
        info = score_map.get(art["link"])
        if info and info.get("puan", 0) >= min_score:
            selected.append({
                "journal": art["journal"],
                "title": art["title"],
                "link": art["link"],
                "puan": info["puan"],
                "gerekce": info.get("gerekce", ""),
                "tarih": today,
            })
    return selected


def update_selected_file(newly_selected):
    existing = []
    if SELECTED_FILE.exists():
        existing = json.loads(SELECTED_FILE.read_text(encoding="utf-8"))

    existing_links = {item["link"] for item in existing}
    for item in newly_selected:
        if item["link"] not in existing_links:
            existing.append(item)
            existing_links.add(item["link"])

    # Son 100 seçili makaleyi arşivde tut
    SELECTED_FILE.write_text(
        json.dumps(existing[-100:], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main():
    journals = load_journals()
    seen = load_seen()
    new_seen = set(seen)
    results = {}
    flat_new_articles = []

    for journal in journals:
        journal_name = journal["name"]
        results[journal_name] = []

        for section in journal["sections"]:
            rss_url = section.get("rss")
            if not rss_url:
                continue

            for item in fetch_rss(rss_url):
                if item["link"] not in seen:
                    results[journal_name].append(item)
                    new_seen.add(item["link"])
                    flat_new_articles.append({
                        "journal": journal_name,
                        "title": item["title"],
                        "link": item["link"],
                        "summary": item["summary"],
                    })

    # Akıllı filtreleme ve JSON kaydı
    if flat_new_articles:
        newly_selected = filter_with_gemini(flat_new_articles)
        update_selected_file(newly_selected)

    save_seen(new_seen)

    html = build_html(results)
    OUTPUT_FILE.write_text(html, encoding="utf-8")

    send_email(results)


if __name__ == "__main__":
    main()
