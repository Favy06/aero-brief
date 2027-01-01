import html
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsed_to_datetime
from urllib.parse import urlparse

FEEDS_PATH = os.environ.get("FEEDS_PATH", "data/feeds.json")
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "docs/news.json")
QA_REPORT_PATH = os.environ.get("QA_REPORT_PATH", "docs/qa_report.json")
SEEN_PATH = os.environ.get("SEEN_PATH", "data/seen_ids.json")
CACHE_PATH = os.environ.get("CACHE_PATH", "data/translation_cache.json")

USER_AGENT = os.environ.get("USER_AGENT", "FavKarmanBot/1.1 (+https://github.com/favy06/aero-brief)")
MAX_TOTAL_ITEMS = int(os.environ.get("MAX_TOTAL_ITEMS", "60"))
MAX_SUMMARY_CHARS = int(os.environ.get("MAX_SUMMARY_CHARS", "260"))
TRANSLATE_ENABLED = os.environ.get("TRANSLATE_INT", "1").strip() not in ("0", "false", "no")

NOISE_PATTERNS = re.compile(
    r"\b(ihale|burs|stajyer alımı|açık pozisyon|cookie policy|subscribe now)\b",
    re.IGNORECASE,
)
MOJIBAKE_RE = re.compile(r"[ÃÄÅÐÑ][a-zA-Z\u0080-\u00ff]")
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def clean_text(raw: str) -> str:
    if not raw:
        return ""
    text = html.unescape(str(raw))
    text = TAG_RE.sub(" ", text)
    text = SPACE_RE.sub(" ", text).strip()
    return text


def build_summary(title: str, raw_summary: str, source: str, category: str) -> str:
    title_clean = clean_text(title)
    summary = clean_text(raw_summary)

    # Başlıkla neredeyse birebir kopya veya çok kısa özetleri toparla
    norm_title = re.sub(r"\W+", "", title_clean.lower())
    norm_sum = re.sub(r"\W+", "", summary.lower())
    if not summary or len(summary) < 35 or (norm_title and norm_title == norm_sum[: len(norm_title)]):
        return f"{source} kaynağından {category.lower()} başlığı: {title_clean}."

    if len(summary) <= MAX_SUMMARY_CHARS:
        return summary

    cut = summary[:MAX_SUMMARY_CHARS]
    sentence_end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if sentence_end >= 110:
        return cut[: sentence_end + 1].strip()
    word_end = cut.rfind(" ")
    return (cut[:word_end] if word_end > 80 else cut).rstrip(" ,;:-") + "…"


def parse_date(raw: str) -> str:
    val = clean_text(raw)
    if not val:
        return ""
    try:
        dt = parsed_to_datetime(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return val[:25]


def normalize_key(item: dict) -> str:
    title = re.sub(r"\W+", "", (item.get("title") or "").lower())
    url = (item.get("url") or "").split("?")[0].lower().rstrip("/")
    return f"{title[:80]}|{url}"


def load_json_safe(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_atomic_json(target_path: str, payload) -> None:
    parent = os.path.dirname(target_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def fetch_xml(url: str, timeout: int = 18) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def first_text(elem: ET.Element, names: list[str]) -> str:
    for child in elem:
        local = child.tag.split("}")[-1].lower()
        if local in names:
            if local == "link":
                href = (child.attrib.get("href") or "").strip()
                if href:
                    return href
            txt = "".join(child.itertext()).strip()
            if txt:
                return txt
    return ""


def parse_feed_entries(xml_bytes: bytes, feed: dict) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    entries = root.findall(".//item")
    if not entries:
        entries = [el for el in root.iter() if el.tag.split("}")[-1].lower() == "entry"]

    max_items = int(feed.get("max_items") or 8)
    parsed = []

    for entry in entries[:max_items]:
        title = clean_text(first_text(entry, ["title"]))
        url = first_text(entry, ["link", "guid"]).strip()
        raw_summary = first_text(entry, ["description", "summary", "encoded", "content"])
        published = parse_date(first_text(entry, ["pubdate", "published", "updated", "date"]))

        if not title or not is_valid_url(url):
            continue

        category = feed.get("category") or "Havacılık"
        region = feed.get("region") or "INT"
        source = feed.get("name") or feed.get("id") or "Kaynak"

        parsed.append(
            {
                "id": feed.get("id", ""),
                "source": source,
                "category": category,
                "region": region,
                "title": title,
                "summary": build_summary(title, raw_summary, source, category),
                "url": url,
                "published": published,
                "translated": False,
            }
        )
    return parsed


def translate_to_tr(text: str, cache: dict) -> tuple[str, bool]:
    text = clean_text(text)
    if not text:
        return "", False
    if text in cache:
        return cache[text], True

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key or not TRANSLATE_ENABLED:
        return text, False

    model = os.environ.get("OPENAI_TRANSLATE_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    payload = json.dumps(
        {
            "model": model,
            "temperature": 0.15,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Sen havacılık ve uzay haberleri editörüsün. Verilen metni doğal, "
                        "kısa, telif kurallarına saygılı ve net Türkçeye çevir. Yalnızca çeviriyi döndür."
                    ),
                },
                {"role": "user", "content": text},
            ],
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=22) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        translated = clean_text(data["choices"][0]["message"]["content"])
        if translated and not MOJIBAKE_RE.search(translated):
            cache[text] = translated
            return translated, True
    except (urllib.error.URLError, KeyError, IndexError, ValueError, TimeoutError):
        pass
    return text, False


def quality_gate(items: list[dict], sources_health: list[dict]) -> tuple[bool, list[str]]:
    errors = []
    if len(items) < 2:
        errors.append("Yetersiz bülten sayısı")

    by_source: dict[str, int] = {}
    for item in items:
        if not (item.get("title") and is_valid_url(item.get("url", ""))):
            errors.append(f"Eksik veya bozuk kayıt: {item.get('url')}")
        text = f"{item.get('title') or ''} {item.get('summary') or ''}"
        if MOJIBAKE_RE.search(text):
            errors.append(f"Karakter bozulması şüphesi: {item.get('title')}")
        src = item.get("source") or "Bilinmeyen"
        by_source[src] = by_source.get(src, 0) + 1

    if len(items) >= 6 and len(by_source) > 1:
        top_share = max(by_source.values()) / len(items)
        if top_share > 0.80:
            errors.append(f"Tek kaynak hakimiyeti: %{top_share * 100:.0f}")

    ok_sources = sum(1 for s in sources_health if s.get("status") == "ok")
    if ok_sources == 0:
        errors.append("Hiç aktif kaynak yok")

    return len(errors) == 0, errors


def main() -> int:
    feeds = load_json_safe(FEEDS_PATH, [])
    if not isinstance(feeds, list) or not feeds:
        print(f"Feeds bulunamadı veya boş: {FEEDS_PATH}")
        return 1

    seen_raw = load_json_safe(SEEN_PATH, [])
    seen_ids = set(seen_raw) if isinstance(seen_raw, list) else set()
    cache = load_json_safe(CACHE_PATH, {})
    if not isinstance(cache, dict):
        cache = {}

    previous_news = load_json_safe(OUTPUT_PATH, {})
    previous_items = previous_news.get("items", []) if isinstance(previous_news, dict) else []
    previous_by_key = {normalize_key(x): x for x in previous_items if isinstance(x, dict)}

    collected: list[dict] = []
    sources_health: list[dict] = []

    for feed in feeds:
        feed_id = feed.get("id") or feed.get("name") or "kaynak"
        feed_name = feed.get("name") or feed_id
        enabled = bool(feed.get("enabled", True))
        url = (feed.get("url") or "").strip()

        if not enabled:
            sources_health.append({"id": feed_id, "name": feed_name, "status": "disabled", "count": 0})
            continue

        if not is_valid_url(url):
            sources_health.append({"id": feed_id, "name": feed_name, "status": "error", "count": 0})
            continue

        try:
            xml_bytes = fetch_xml(url)
            entries = parse_feed_entries(xml_bytes, feed)
            filtered = []
            for item in entries:
                if NOISE_PATTERNS.search(f"{item['title']} {item['summary']}"):
                    continue
                key = normalize_key(item)
                if key in previous_by_key:
                    # Önceden işlenmiş ve çevrilmiş kaydı koru
                    filtered.append(previous_by_key[key])
                    continue
                if item.get("region") == "INT":
                    title_tr, t_ok = translate_to_tr(item["title"], cache)
                    summary_tr, s_ok = translate_to_tr(item["summary"], cache)
                    item["title"] = title_tr
                    item["summary"] = summary_tr
                    item["translated"] = bool(t_ok or s_ok)
                seen_ids.add(key)
                filtered.append(item)

            collected.extend(filtered)
            status = "ok" if filtered else "empty"
            sources_health.append({"id": feed_id, "name": feed_name, "status": status, "count": len(filtered)})
        except Exception as exc:
            print(f"Kaynak hatası [{feed_id}]: {exc}")
            sources_health.append({"id": feed_id, "name": feed_name, "status": "error", "count": 0})

    # En yeni kayıtları öne al ve tekilleştir
    deduped: list[dict] = []
    seen_batch = set()
    for item in sorted(collected, key=lambda x: x.get("published") or "", reverse=True):
        key = normalize_key(item)
        if key in seen_batch:
            continue
        seen_batch.add(key)
        deduped.append(item)
        if len(deduped) >= MAX_TOTAL_ITEMS:
            break

    passed, errors = quality_gate(deduped, sources_health)
    qa_report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "passed": passed,
        "item_count": len(deduped),
        "errors": errors,
    }
    write_atomic_json(QA_REPORT_PATH, qa_report)

    if not passed:
        print("QA GATE FAILED:", "; ".join(errors))
        # Yine de kaynak sağlığı boş kalmasın diye önbelleği kaydet
        write_atomic_json(CACHE_PATH, dict(list(cache.items())[-1200:]))
        return 1

    counts = {
        "Havacılık": sum(1 for x in deduped if x.get("category") == "Havacılık"),
        "Uzay": sum(1 for x in deduped if x.get("category") == "Uzay"),
    }
    payload = {
        "brand": "FavKarman",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "counts": counts,
        "sources_health": sources_health,
        "items": deduped,
    }
    write_atomic_json(OUTPUT_PATH, payload)
    write_atomic_json(SEEN_PATH, list(seen_ids)[-900:])
    write_atomic_json(CACHE_PATH, dict(list(cache.items())[-1200:]))
    print(f"OK: {len(deduped)} haber yazıldı -> {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
