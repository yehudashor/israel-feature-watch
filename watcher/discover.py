"""Daily discovery of new features from announcement channels.

Deterministic part: read every feed or release-notes page, keep only items never seen before,
and cut each one down to title, a short excerpt and its links. If nothing is new, stop here:
no model call, zero tokens. Otherwise one model call classifies the whole batch at once.
The model never changes a status. It only proposes new official pages to watch, which
watch.py then checks deterministically like any other page.
"""
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from common import (DATA, ROOT, STATE, allowed, fetch, html_to_lines, load_json, now_iso, save_json, sha, telegram)

MAX_ITEMS = 80
EXCERPT = 300


def _txt(el):
    return "".join(el.itertext()).strip() if el is not None else ""


def parse_feed(body):
    """RSS 2.0 or Atom -> list of {id,title,link,text}."""
    root = ET.fromstring(body.encode("utf-8"))
    out = []
    for it in root.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        get = {c.tag.split("}")[-1]: c for c in it}
        link = ""
        for c in it:
            if c.tag.split("}")[-1] == "link":
                link = c.get("href") or (c.text or "").strip()
                if c.get("rel") in (None, "alternate"):
                    break
        desc = _txt(get.get("description") or get.get("summary") or get.get("content"))
        desc = " ".join(html_to_lines(desc))[:EXCERPT]
        title = _txt(get.get("title"))
        uid = _txt(get.get("guid") or get.get("id")) or link or title
        out.append({"id": sha(uid), "title": title, "link": link, "text": desc})
    return out


def page_items(body, prev_lines):
    """Release-notes pages without a feed: new lines since last time, grouped into chunks."""
    lines = html_to_lines(body)
    seen = set(prev_lines or [])
    new = [ln for ln in lines if ln not in seen] if prev_lines is not None else []
    chunks, cur = [], []
    for ln in new:
        cur.append(ln)
        if sum(len(x) for x in cur) > EXCERPT * 2:
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    items = [{"id": sha("|".join(c)), "title": c[0][:160], "link": "", "text": " ".join(c)[:EXCERPT * 2]} for c in chunks]
    links = re.findall(r'href="(https?://[^"#]+)"', body)
    return items, lines, links


PROMPT = """You get announcements from tech companies (one JSON per line). For each one decide:
type: "new_feature" (a feature or product launches), "expansion" (an existing feature opens to more countries or languages) or "other".
For new_feature/expansion also give: feature (short English name), company, israel ("yes" if Israel or Hebrew is explicitly included, "no" if explicitly excluded or only other countries are named, "unknown" otherwise),
availability_url (an official help/support/legal URL from the item's links that lists countries or languages, else ""),
he (one short Hebrew sentence: what it is and where it is available).
Answer with a JSON array only: [{"i":0,"type":"...","feature":"...","company":"...","israel":"...","availability_url":"...","he":"..."}]. Omit items of type "other".
"""


def call_model(batch):
    lines = "\n".join(json.dumps({"i": i, **{k: b[k] for k in ("source", "title", "text")}, "links": b.get("links", [])[:6]},
                                 ensure_ascii=False) for i, b in enumerate(batch))
    if os.environ.get("FAKE_MODEL_RESPONSE"):  # tests only
        return json.loads(open(os.environ["FAKE_MODEL_RESPONSE"], encoding="utf-8").read())
    if os.environ.get("GEMINI_API_KEY"):
        model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
        body = {"contents": [{"parts": [{"text": PROMPT + "\n" + lines}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=json.dumps(body).encode(), headers={"Content-Type": "application/json",
                                                       "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
        res = json.loads(urllib.request.urlopen(req, timeout=120).read())
        return json.loads(res["candidates"][0]["content"]["parts"][0]["text"])
    if os.environ.get("ANTHROPIC_API_KEY"):
        body = {"model": os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5"), "max_tokens": 4000,
                "messages": [{"role": "user", "content": PROMPT + "\n" + lines}]}
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "anthropic-version": "2023-06-01",
                                              "x-api-key": os.environ["ANTHROPIC_API_KEY"]})
        res = json.loads(urllib.request.urlopen(req, timeout=120).read())
        txt = res["content"][0]["text"]
        return json.loads(txt[txt.find("["):txt.rfind("]") + 1])
    return None  # no key: plain digest, no classification


def run():
    src = load_json(ROOT / "sources.json", {})
    seen = set(load_json(STATE / "seen.json", []))
    health = load_json(DATA / "health.json", {})
    fresh, first_run = [], not seen
    for fd in src["feeds"]:
        st_path = STATE / "feeds" / f"{fd['id']}.json"
        st = load_json(st_path, {})
        try:
            status, body, etag, lm = fetch(fd["url"], st.get("etag"), st.get("last_modified"))
            health["feed:" + fd["id"]] = {"ok": True, "at": now_iso(), "url": fd["url"]}
        except Exception as e:
            health["feed:" + fd["id"]] = {"ok": False, "at": now_iso(), "url": fd["url"], "error": str(e)[:200]}
            continue
        if status == 304:
            continue
        try:
            if fd["kind"] == "rss":
                items = parse_feed(body)
                links = []
            else:
                items, lines, links = page_items(body, st.get("lines"))
                st["lines"] = lines
        except ET.ParseError as e:
            health["feed:" + fd["id"]] = {"ok": False, "at": now_iso(), "url": fd["url"], "error": "parse: " + str(e)[:150]}
            continue
        st.update(etag=etag, last_modified=lm)
        save_json(st_path, st)
        for it in items:
            if it["id"] in seen:
                continue
            seen.add(it["id"])
            it["source"], it["company"] = fd["id"], fd["company"]
            it["links"] = [it["link"]] if it["link"] else links[:6]
            fresh.append(it)
    save_json(STATE / "seen.json", sorted(seen))
    save_json(DATA / "health.json", health)
    if first_run or not fresh:  # baseline run, or nothing new: no model call at all
        print(f"fresh={len(fresh)} first_run={first_run} -> no model call")
        return 0
    batch = fresh[:MAX_ITEMS]
    result = call_model(batch)
    found = load_json(DATA / "discovered.json", [])
    known_urls = {p["url"] for p in src["pages"]} | {d.get("availability_url") for d in found}
    lines = []
    if result is None:
        lines = [f"• {b['title']} ({b['source']}) {b['link']}" for b in batch[:30]]
        head = f"{len(batch)} פרסומים חדשים (בלי סיווג, אין מפתח למודל):"
    else:
        head = "פיצ'רים חדשים והרחבות שזוהו היום:"
        for r in result:
            if not isinstance(r, dict) or r.get("type") not in ("new_feature", "expansion"):
                continue
            i = r.get("i")
            b = batch[i] if isinstance(i, int) and 0 <= i < len(batch) else {}
            # The model read untrusted text, so its answer is treated as data: short strings only,
            # and a page it suggests is watched only if it sits on an official domain.
            url = str(r.get("availability_url") or "")
            rec = {"at": now_iso(), "type": r["type"], "feature": str(r.get("feature") or "")[:120],
                   "company": str(r.get("company") or "")[:60],
                   "israel": r.get("israel") if r.get("israel") in ("yes", "no", "unknown") else "unknown",
                   "he": str(r.get("he") or "")[:400], "link": b.get("link") or (b.get("links") or [""])[0],
                   "availability_url": url if allowed(url, src.get("allowed_domains", [])) else "",
                   "source": b.get("source")}
            new_page = rec["availability_url"] and rec["availability_url"] not in known_urls
            rec["watching"] = bool(rec["availability_url"])
            found.insert(0, rec)
            known_urls.add(rec["availability_url"])
            flag = {"yes": "🇮🇱 כולל ישראל/עברית", "no": "לא בישראל", "unknown": "ישראל לא צוינה"}.get(rec["israel"], "")
            tail = " · דף זמינות נוסף למעקב" if new_page else ("" if rec["availability_url"] else " · אין דף זמינות רשמי")
            lines.append(f"• {rec['feature']} ({rec['company']}): {rec['he']} [{flag}]{tail}\n  {rec['link']}")
        save_json(DATA / "discovered.json", found[:1000])
    if lines:
        telegram(head + "\n\n" + "\n".join(lines))
    print(f"fresh={len(fresh)} classified={0 if result is None else len(result)}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
