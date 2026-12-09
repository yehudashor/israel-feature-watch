"""Deterministic watcher for official availability pages.

For each page: ask the server whether it changed (ETag / Last-Modified). If it did, download it,
turn it into text lines, and compare only the lines that mention Israel or Hebrew with last time.
No model is involved. Every change is written to docs/data/changes.json and sent to Telegram.
"""
import sys
from common import (DATA, ROOT, STATE, allowed, fetch, html_to_lines, load_json, now_iso, save_json, sha, telegram)


def hits(lines, terms):
    low = [t.lower() for t in terms]
    return sorted({ln[:400] for ln in lines if any(t in ln.lower() for t in low)})


def run():
    src = load_json(ROOT / "sources.json", {})
    terms = src["terms"]
    changes = load_json(DATA / "changes.json", [])
    health = load_json(DATA / "health.json", {})
    prev_ok = {k: v.get("ok", True) for k, v in health.items()}
    alerts = []
    pages = list(src["pages"])
    known = {p["url"] for p in pages}
    for d in load_json(DATA / "discovered.json", []):  # pages the daily discovery found
        u = d.get("availability_url")
        if u and u not in known and allowed(u, src.get("allowed_domains", [])):
            known.add(u)
            pages.append({"id": "disc-" + sha(u), "company": d.get("company") or "", "product": d.get("feature") or u, "url": u})
    for pg in pages:
        st_path = STATE / "pages" / f"{pg['id']}.json"
        st = load_json(st_path, {})
        try:
            status, body, etag, lm = fetch(pg["url"], st.get("etag"), st.get("last_modified"))
        except Exception as e:  # a broken source is reported, never silently skipped
            health[pg["id"]] = {"ok": False, "at": now_iso(), "error": str(e)[:200], "url": pg["url"]}
            continue
        health[pg["id"]] = {"ok": True, "at": now_iso(), "url": pg["url"], "status": status}
        if status == 304:
            continue
        lines = html_to_lines(body)
        full = sha("\n".join(lines))
        if full == st.get("hash"):
            st.update(etag=etag, last_modified=lm)
            save_json(st_path, st)
            continue
        new_hits = hits(lines, terms)
        old_hits = st.get("hits")
        st.update(etag=etag, last_modified=lm, hash=full, hits=new_hits, checked=now_iso())
        save_json(st_path, st)
        if old_hits is None:  # first time we see this page: record a baseline, no alert
            continue
        added = [h for h in new_hits if h not in old_hits]
        removed = [h for h in old_hits if h not in new_hits]
        if not added and not removed:
            continue
        ev = {"at": now_iso(), "kind": "page", "source": pg["id"], "company": pg["company"],
              "product": pg["product"], "url": pg["url"], "added": added, "removed": removed}
        changes.insert(0, ev)
        msg = [f"שינוי בדף רשמי: {pg['product']} ({pg['company']})"]
        msg += [f"+ {a}" for a in added[:8]] + [f"- {r}" for r in removed[:8]]
        msg.append(pg["url"])
        alerts.append("\n".join(msg))
    save_json(DATA / "changes.json", changes[:500])
    save_json(DATA / "health.json", health)
    broken = [k for k, v in health.items() if not v.get("ok")]
    newly = [k for k in broken if prev_ok.get(k, True)]
    if newly:  # tell only when a source stops working, not on every run
        alerts.append("מקור הפסיק לעבוד:\n" + "\n".join(f"• {k}: {health[k].get('error', '')} {health[k]['url']}" for k in newly))
    if alerts:
        telegram("\n\n".join(alerts))
    print(f"pages={len(pages)} alerts={len(alerts)} broken={broken}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
