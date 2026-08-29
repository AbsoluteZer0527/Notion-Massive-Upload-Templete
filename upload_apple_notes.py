"""
Bulk-upload an Apple Notes (iCloud) Markdown export into a Notion database.

Companion to Upload.py (Google Keep JSON). This variant targets the folder
layout produced by the "Exporter" macOS app:

    Archive/
      4-11-22.md ...            one Markdown file per note, title = first "# " line
      Attachments/<uuid>.<ext>  images + videos referenced as ![..](Attachments/..)

What it does
  - collapses back-to-back duplicate lines (the export repeats media/'text)
  - title  -> Name (title) property
  - date parsed from the title  -> Date property (fallback: left empty)
  - body rebuilt as ordered Notion blocks (paragraphs / headings / bullets /
    to-dos / dividers) with media interleaved in document order
  - images: HEIC -> JPEG, anything over MAX_UPLOAD_MB re-compressed, then
    uploaded to Notion itself (Direct File Upload API) and placed as image blocks
  - videos: compressed with ffmpeg to <= MAX_UPLOAD_MB, uploaded, placed as
    video blocks (compressed copies cached under .media_cache/)
  - dedupes notes by title, chunks long text, rate-limits, resumable

Setup
  pip install requests pillow pillow-heif imageio-ffmpeg python-dateutil
  Put the token in secrets_local.py  ->  NOTION_TOKEN = "ntn_..."
  Set DATABASE_ID and NOTES_DIR below.
  DRY_RUN = True first to review, then flip to False.
"""

import io
import os
import re
import json
import time
import random
import hashlib
import mimetypes
import subprocess
from datetime import datetime

import requests
from PIL import Image

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pillow_heif = None

try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = "ffmpeg"

try:
    from dateutil import parser as _dateparser
except Exception:
    _dateparser = None

# -------------------------------
# CONFIG
# -------------------------------
NOTION_TOKEN = "YOUR_NOTION_INTEGRATION_TOKEN_HERE"
DATABASE_ID = "PLACEHOLDER"
NOTES_DIR = r"PLACEHOLDER"

DRY_RUN = True
ONLY_TITLES = []                    # non-empty = process only these titles (testing)
SOURCE_TAG = "Apple Notes"          # written to a "Source" select property if present
NOTION_VERSION = "2022-06-28"
MAX_UPLOAD_MB = 4.7                 # Notion free plan caps uploads at 5 MiB
VIDEO_TARGET_MB = 4.3
COLLAPSE_DUPLICATE_LINES = True
MEDIA_CACHE = os.path.join(NOTES_DIR, ".media_cache")
STATE_FILE = os.path.join(NOTES_DIR, ".upload_state.json")

try:
    from secrets_local import NOTION_TOKEN as _SECRET_TOKEN
    NOTION_TOKEN = _SECRET_TOKEN
except Exception:
    pass

HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": NOTION_VERSION,
}
UPLOAD_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": NOTION_VERSION,
}
NOTION_API = "https://api.notion.com/v1"

IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
HASHTAG_RE = re.compile(r"(?:^|\s)#([^\s#][^\s]*)")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".heic", ".heif"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".webm"}

DATE_FORMATS = [
    "%m/%d/%y", "%m/%d/%Y", "%m-%d-%y", "%m-%d-%Y",
    "%Y-%m-%d", "%Y/%m/%d",
    "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y",
]


# -------------------------------
# text helpers
# -------------------------------
def split_text(text, limit=2000):
    chunks, start = [], 0
    while start < len(text):
        end = min(start + limit, len(text))
        cut = text.rfind("\n", start, end)
        if cut <= start:
            cut = end
        chunks.append(text[start:cut])
        start = cut
    return chunks or [""]


def rich(text):
    """Inline rich_text with **bold** support, chunked to Notion's 2000 limit."""
    out = []
    for chunk in split_text(text):
        pos = 0
        for m in BOLD_RE.finditer(chunk):
            if m.start() > pos:
                out.append({"type": "text", "text": {"content": chunk[pos:m.start()]}})
            out.append({"type": "text", "text": {"content": m.group(1)},
                        "annotations": {"bold": True}})
            pos = m.end()
        if pos < len(chunk):
            out.append({"type": "text", "text": {"content": chunk[pos:]}})
    return out or [{"type": "text", "text": {"content": ""}}]


def collapse_dupes(lines):
    out, prev = [], object()
    for ln in lines:
        if COLLAPSE_DUPLICATE_LINES and ln.strip() and ln == prev:
            continue
        out.append(ln)
        prev = ln
    return out


def parse_title_date(title):
    t = title.strip().rstrip("\\").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt)
        except ValueError:
            pass
    if _dateparser is not None and re.search(r"\d", t):
        try:
            return _dateparser.parse(t, fuzzy=False)
        except Exception:
            pass
    return None


# -------------------------------
# media preparation
# -------------------------------
def _cache_path(src, tag, ext):
    h = hashlib.md5(f"{src}|{os.path.getmtime(src)}|{tag}".encode()).hexdigest()[:16]
    os.makedirs(MEDIA_CACHE, exist_ok=True)
    return os.path.join(MEDIA_CACHE, f"{h}{ext}")


def prepare_image(path):
    """Return (bytes, filename, content_type) ready for upload, or None."""
    ext = os.path.splitext(path)[1].lower()
    size_mb = os.path.getsize(path) / 1048576
    needs_convert = ext in (".heic", ".heif")
    if not needs_convert and size_mb <= MAX_UPLOAD_MB and ext != ".bmp":
        with open(path, "rb") as f:
            return (f.read(), os.path.basename(path),
                    mimetypes.guess_type(path)[0] or "image/jpeg")
    try:
        with Image.open(path) as im:
            im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
            w, h = im.size
            quality = 85
            scale = 1.0
            for _ in range(8):
                buf = io.BytesIO()
                work = im
                if scale < 1.0:
                    work = im.resize((max(1, int(w * scale)), max(1, int(h * scale))))
                work.save(buf, format="JPEG", quality=quality, optimize=True)
                if buf.tell() <= MAX_UPLOAD_MB * 1048576:
                    break
                if quality > 55:
                    quality -= 10
                else:
                    scale *= 0.8
            name = os.path.splitext(os.path.basename(path))[0] + ".jpg"
            return buf.getvalue(), name, "image/jpeg"
    except Exception as e:
        print(f"    image prepare failed: {os.path.basename(path)} - {e}")
        return None


def _ffprobe_duration(path):
    p = subprocess.run([FFMPEG, "-i", path], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", p.stderr)
    if not m:
        return None
    hh, mm, ss = m.groups()
    return int(hh) * 3600 + int(mm) * 60 + float(ss)


def prepare_video(path):
    """Compress to <= VIDEO_TARGET_MB. Return (path_to_file,) or None."""
    size_mb = os.path.getsize(path) / 1048576
    if size_mb <= MAX_UPLOAD_MB:          # Notion accepts .mov/.m4v/.mp4 directly
        return path
    out = _cache_path(path, f"v{VIDEO_TARGET_MB}", ".mp4")
    if os.path.exists(out) and os.path.getsize(out) <= MAX_UPLOAD_MB * 1048576:
        return out

    dur = _ffprobe_duration(path) or 60.0
    cap = MAX_UPLOAD_MB * 1048576
    target_bits = VIDEO_TARGET_MB * 8 * 1024 * 1024 * 0.90
    a_k = 64
    v_k = max(90, int(target_bits / dur / 1000) - a_k)
    attempts = [(1280, v_k, False), (854, int(v_k * 0.7), False),
                (640, int(v_k * 0.5), False), (480, max(64, int(v_k * 0.4)), True)]
    for scale, vk, hard in attempts:
        cmd = [FFMPEG, "-y", "-i", path,
               "-c:v", "libx264", "-b:v", f"{vk}k",
               "-maxrate", f"{int(vk*1.4)}k", "-bufsize", f"{vk*2}k",
               "-vf", f"scale='min({scale},iw)':-2",
               "-preset", "medium", "-c:a", "aac", "-b:a", f"{a_k}k",
               "-movflags", "+faststart"]
        if hard:
            cmd += ["-fs", str(int(cap * 0.97))]   # last resort: truncates video
        cmd.append(out)
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) <= cap:
            return out
    return out if os.path.exists(out) and os.path.getsize(out) <= cap else None


# -------------------------------
# Notion file upload
# -------------------------------
def notion_upload_file(data, filename, content_type, max_retries=3):
    for attempt in range(max_retries):
        try:
            c = requests.post(f"{NOTION_API}/file_uploads", headers=HEADERS,
                              json={"filename": filename, "content_type": content_type},
                              timeout=30)
            if c.status_code != 200:
                print(f"    file_uploads create {c.status_code}: {c.text[:200]}")
                time.sleep(3 + random.random() * 3)
                continue
            up = c.json()
            s = requests.post(up["upload_url"], headers=UPLOAD_HEADERS,
                              files={"file": (filename, data, content_type)},
                              timeout=300)
            if s.status_code == 200 and s.json().get("status") == "uploaded":
                return up["id"]
            print(f"    file send {s.status_code}: {s.text[:200]}")
        except Exception as e:
            print(f"    upload error ({attempt+1}): {e}")
        time.sleep(4 + random.random() * 4)
    return None


def media_block(abs_path):
    """Upload one local media file, return a Notion image/video block or None."""
    ext = os.path.splitext(abs_path)[1].lower()
    if ext in IMAGE_EXTS:
        prepped = prepare_image(abs_path)
        if not prepped:
            return None
        data, name, ctype = prepped
        fid = notion_upload_file(data, name, ctype)
        return ({"object": "block", "type": "image",
                 "image": {"type": "file_upload", "file_upload": {"id": fid}}}
                if fid else None)
    if ext in VIDEO_EXTS:
        vpath = prepare_video(abs_path)
        if not vpath:
            return None
        with open(vpath, "rb") as f:
            data = f.read()
        vext = os.path.splitext(vpath)[1].lower()
        name = os.path.splitext(os.path.basename(abs_path))[0] + vext
        ctype = "video/quicktime" if vext in (".mov", ".qt") else "video/mp4"
        fid = notion_upload_file(data, name, ctype)
        return ({"object": "block", "type": "video",
                 "video": {"type": "file_upload", "file_upload": {"id": fid}}}
                if fid else None)
    return None


# -------------------------------
# note parsing
# -------------------------------
def para(text):
    return {"object": "block", "type": "paragraph",
            "paragraph": {"rich_text": rich(text)}}


def parse_note(md_path, attach_dirs):
    with open(md_path, "r", encoding="utf-8") as f:
        lines = collapse_dupes(f.read().splitlines())

    # title = first non-empty "# " heading, else filename
    title, body_start = None, 0
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("# ") and s[2:].strip():
            title = s[2:].strip().rstrip("\\").strip()
            body_start = i + 1
            break
        if s:
            break
    if not title:
        title = os.path.splitext(os.path.basename(md_path))[0]
    mlink = re.match(r"^\[([^\]]+)\]\((https?://\S+)\)$", title)
    if mlink:
        title = mlink.group(1) if mlink.group(1) != mlink.group(2) else mlink.group(2)

    created = parse_title_date(title)
    if created is not None:
        # normalise to the DB's existing "M/D/YY" convention (no leading zeros)
        title = f"{created.month}/{created.day}/{created.strftime('%y')}"
    body_lines = lines[body_start:]
    body_text = "\n".join(body_lines)
    tags = sorted({t.strip("#") for t in HASHTAG_RE.findall(body_text) if t.strip("#")})

    # ordered items: {"kind":"block","block":..} or {"kind":"media","src":abspath,"ref":..}
    items, buf = [], []

    def flush():
        if buf:
            txt = "\n".join(buf).strip()
            if txt:
                for ck in split_text(txt):
                    items.append({"kind": "block", "block": para(ck)})
            buf.clear()

    for raw in body_lines:
        line = raw.rstrip()
        s = line.strip()

        if IMG_RE.search(line):
            flush()
            last = 0
            for m in IMG_RE.finditer(line):
                pre = line[last:m.start()].strip()
                if pre:
                    items.append({"kind": "block", "block": para(pre)})
                ref = m.group(1).strip()
                items.append({"kind": "media", "ref": ref,
                              "src": _resolve(ref, attach_dirs)})
                last = m.end()
            rest = line[last:].strip()
            if rest:
                buf.append(rest)
            continue

        if s in ("-", "--", "---", "***", "* * *", "___"):
            flush()
            items.append({"kind": "block",
                          "block": {"object": "block", "type": "divider", "divider": {}}})
            continue
        if not s:
            flush()
            continue

        h = re.match(r"^(#{1,3})\s+(.*)$", s)
        if h:
            flush()
            lvl = len(h.group(1))
            items.append({"kind": "block", "block": {
                "object": "block", "type": f"heading_{lvl}",
                f"heading_{lvl}": {"rich_text": rich(h.group(2))}}})
            continue
        td = re.match(r"^[-*]\s+\[([ xX])\]\s+(.*)$", s)
        if td:
            flush()
            items.append({"kind": "block", "block": {
                "object": "block", "type": "to_do",
                "to_do": {"rich_text": rich(td.group(2)),
                          "checked": td.group(1).lower() == "x"}}})
            continue
        b = re.match(r"^[-*+]\s+(.*)$", s)
        if b:
            flush()
            items.append({"kind": "block", "block": {
                "object": "block", "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": rich(b.group(1))}}})
            continue
        n = re.match(r"^\d+[.)]\s+(.*)$", s)
        if n:
            flush()
            items.append({"kind": "block", "block": {
                "object": "block", "type": "numbered_list_item",
                "numbered_list_item": {"rich_text": rich(n.group(1))}}})
            continue
        buf.append(s)
    flush()

    plain = "\n".join(
        it["block"][it["block"]["type"]]["rich_text"][0]["text"]["content"]
        for it in items
        if it["kind"] == "block" and it["block"]["type"] == "paragraph"
    ).strip()

    return {"title": title, "created_date": created, "tags": tags,
            "items": items, "plain": plain, "path": md_path}


def _resolve(ref, attach_dirs):
    ref = ref.split("?")[0].strip().strip("<>").strip('"')
    if ref.startswith(("http://", "https://")):
        return ref
    from urllib.parse import unquote
    ref = unquote(ref)
    for d in attach_dirs:
        for cand in (os.path.join(d, ref), os.path.join(d, os.path.basename(ref))):
            if os.path.isfile(cand):
                return os.path.abspath(cand)
    return None


# -------------------------------
# Notion database
# -------------------------------
def get_database_properties():
    r = requests.get(f"{NOTION_API}/databases/{DATABASE_ID}", headers=HEADERS)
    if r.status_code != 200:
        print(f"Cannot access database: {r.text}")
        return None
    return r.json().get("properties", {})


def get_existing_titles():
    titles, cursor = set(), None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        r = requests.post(f"{NOTION_API}/databases/{DATABASE_ID}/query",
                          headers=HEADERS, json=payload)
        if r.status_code != 200:
            print(f"Cannot list pages: {r.text}")
            break
        j = r.json()
        for res in j.get("results", []):
            for pd in res["properties"].values():
                if pd.get("type") == "title" and pd.get("title"):
                    titles.add("".join(t.get("plain_text", "") for t in pd["title"]))
                    break
        cursor = j.get("next_cursor")
        if not cursor:
            break
    return titles


def build_properties(note, db_props):
    props = {}
    for name, info in db_props.items():
        t = info["type"]
        low = name.lower()
        if t == "title":
            props[name] = {"title": [{"text": {"content": note["title"][:2000]}}]}
        elif t == "date" and note["created_date"]:
            props[name] = {"date": {"start": note["created_date"].date().isoformat()}}
        elif t == "multi_select" and low in ("tags", "labels") and note["tags"]:
            props[name] = {"multi_select": [{"name": x[:100]} for x in note["tags"]]}
        elif t == "select" and low == "source":
            props[name] = {"select": {"name": SOURCE_TAG}}
        elif t == "rich_text" and low in ("content", "description", "notes", "body"):
            props[name] = {"rich_text": rich(note["plain"][:2000])}
    return props


def resolve_children(note):
    """items -> concrete Notion blocks, uploading media along the way."""
    blocks = []
    for it in note["items"]:
        if it["kind"] == "block":
            blocks.append(it["block"])
            continue
        src = it["src"]
        if isinstance(src, str) and src.startswith(("http://", "https://")):
            blocks.append({"object": "block", "type": "image",
                           "image": {"type": "external", "external": {"url": src}}})
        elif src and os.path.isfile(src):
            blk = media_block(src)
            time.sleep(0.8 + random.random())
            blocks.append(blk or para(f"[media upload failed: {os.path.basename(src)}]"))
        else:
            blocks.append(para(f"[missing media: {it['ref']}]"))
    return blocks


def append_children(page_id, blocks):
    for i in range(0, len(blocks), 100):
        batch = blocks[i:i + 100]
        r = requests.patch(f"{NOTION_API}/blocks/{page_id}/children",
                           headers=HEADERS, json={"children": batch})
        if r.status_code != 200:
            print(f"    append batch {i//100} failed: {r.text[:300]}")
        time.sleep(1 + random.random())


def create_entry(note, db_props, existing, state):
    title = note["title"]
    if title in existing or title in state.get("done", []):
        print(f"  skip (exists): {title}")
        return
    blocks = resolve_children(note)
    payload = {"parent": {"database_id": DATABASE_ID},
               "properties": build_properties(note, db_props),
               "children": blocks[:100]}
    r = requests.post(f"{NOTION_API}/pages", headers=HEADERS, json=payload)
    if r.status_code != 200:
        print(f"  FAILED {title}: {r.text[:400]}")
        return
    page_id = r.json()["id"]
    if len(blocks) > 100:
        append_children(page_id, blocks[100:])
    state.setdefault("done", []).append(title)
    _save_state(state)
    print(f"  added: {title}  ({len(blocks)} blocks)")


def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"done": []}


def _save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# -------------------------------
# main
# -------------------------------
def main():
    if not NOTION_TOKEN or NOTION_TOKEN.startswith("YOUR_"):
        print("Set NOTION_TOKEN in secrets_local.py")
        return
    if not os.path.isdir(NOTES_DIR):
        print(f"NOTES_DIR not found: {NOTES_DIR}")
        return

    attach_dirs = [NOTES_DIR, os.path.join(NOTES_DIR, "Attachments"),
                   os.path.join(NOTES_DIR, "attachments")]
    md_files = sorted(f for f in os.listdir(NOTES_DIR) if f.lower().endswith(".md"))
    notes = [parse_note(os.path.join(NOTES_DIR, f), attach_dirs) for f in md_files]
    if ONLY_TITLES:
        notes = [n for n in notes if n["title"] in ONLY_TITLES]
    print(f"{len(notes)} notes. DRY_RUN={DRY_RUN}\n")

    if DRY_RUN:
        no_date = []
        for n in notes:
            media = [it for it in n["items"] if it["kind"] == "media"]
            miss = sum(1 for m in media if not m["src"])
            vids = sum(1 for m in media if m["src"] and os.path.splitext(m["src"])[1].lower() in VIDEO_EXTS)
            blocks = sum(1 for it in n["items"] if it["kind"] == "block")
            d = n["created_date"].date().isoformat() if n["created_date"] else "??? no date"
            if not n["created_date"]:
                no_date.append(n["title"])
            print(f"- {n['title'][:30]:30}  {d:12}  blocks={blocks:3} "
                  f"img={len(media)-vids} vid={vids} missing={miss} tags={n['tags']}")
        print(f"\n{len(no_date)} notes have no parseable date (Date left empty): {no_date}")
        print("Set DRY_RUN = False to upload.")
        return

    print("Fetching schema + existing pages...")
    db_props = get_database_properties()
    if not db_props:
        return
    existing = get_existing_titles()
    state = _load_state()
    print(f"{len(existing)} existing pages, {len(state.get('done', []))} in local state.\n")

    for i, n in enumerate(notes, 1):
        print(f"[{i}/{len(notes)}] {n['title']}")
        try:
            create_entry(n, db_props, existing, state)
        except Exception as e:
            print(f"  error: {e}")
        time.sleep(2 + random.random() * 2)
    print("\nDone.")


if __name__ == "__main__":
    main()
