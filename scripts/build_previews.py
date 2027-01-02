"""Build small preview images for the site's heavy pictures.

Pages show the preview; clicking it opens the original at full resolution
(the lightbox reads the tag's data-full address).  Previews never sit next to
the originals: they live in their own tree, Previews/, which mirrors the
folder layout of the originals, e.g.

    Parappa Site/Magazine/myc/pp-1.png            (original, untouched)
    Previews/Parappa Site/Magazine/myc/pp-1.webp  (what the page shows)

Run from the site folder after adding or replacing pictures:

    python scripts/build_previews.py           build previews, update pages
    python scripts/build_previews.py --list    only report what would change

The script is safe to re-run: it reuses previews that are still up to date,
skips pictures that would not get meaningfully smaller, and removes previews
that no page uses any more (inside Previews/ only).
"""
import functools
import html
import json
import os
import re
import sys
import urllib.parse
from html.parser import HTMLParser

from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = None

PREVIEW_DIR = "Previews"
# Pictures tried before that did not get meaningfully smaller (not retried
# until the original changes).
NO_GAIN_FILE = PREVIEW_DIR + "/_no-gain.json"

# A picture gets a preview when its file is at least this big ...
MIN_BYTES = 300 * 1024
# ... and the preview comes out at most this fraction of the original's size.
KEEP_RATIO = 0.6

# Ordinary pictures: never wider than the page column, so the page lays out
# exactly as it did with the original (the site column is 1300 CSS px wide).
MAX_WIDTH = 1300
# Pictures in a hover "folder" stack are shown 326px tall; twice that keeps
# them sharp on high-density screens.
FOLDER_HEIGHT = 652
FOLDER_MIN_BYTES = 150 * 1024

QUALITY = 82

# Pictures that must keep their own file: scripts swap or measure these.
SKIP_CLASSES = {"region-img"}
SKIP_ATTRS = {"data-lightbox-scale", "data-default"}

# Stylesheets that may single out a picture by its file address, e.g.
# img[src$="open.png"].  A picture such a rule would stop matching once the
# page shows a preview keeps its original instead.
STYLESHEETS = ("parappa.css", "vib.css")

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr"}
REDIRECT = re.compile(r'http-equiv="refresh"', re.I)
OLD_COPY = re.compile(r"\.(thumb|web|full)\.webp$", re.I)
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff")


def to_url(path):
    return urllib.parse.quote(path.replace("\\", "/"), safe="/,()!'~-_.")


def from_url(value):
    return urllib.parse.unquote(value)


def is_local(value):
    return bool(value) and not re.match(r"(?:[a-z][a-z0-9+.-]*:|//)", value, re.I)


class Finder(HTMLParser):
    """Collects the <img> tags of a page with their position and ancestors."""

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.text = text
        self.starts = [0]
        for m in re.finditer("\n", text):
            self.starts.append(m.end())
        self.stack = []      # (tag, set of classes)
        self.images = []
        self.feed(text)

    def tag_offset(self):
        line, col = self.getpos()
        return self.starts[line - 1] + col

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = set((a.get("class") or "").split())
        if tag == "img":
            raw = self.get_starttag_text()
            start = self.tag_offset()
            self.images.append({
                "start": start, "raw": raw, "attrs": a, "classes": classes,
                "ancestors": [t for t, _ in self.stack],
                "ancestor_classes": set().union(*[c for _, c in self.stack]) if self.stack else set(),
            })
        if tag not in VOID:
            self.stack.append((tag, classes))

    def handle_startendtag(self, tag, attrs):
        if tag == "img":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def src_rules():
    """[(page id or None, operator, value)] for every [src...] selector."""
    rules = []
    for sheet in STYLESHEETS:
        try:
            with open(sheet, encoding="utf-8") as f:
                css = re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), f.read(), flags=re.S)
        except OSError:
            continue
        for m in re.finditer(r'\[src([*$^]?)=["\']?([^"\'\]]+)["\']?\]', css):
            # The one selector (between commas) this [src...] belongs to.
            lo = max(css.rfind("}", 0, m.start()), css.rfind("{", 0, m.start())) + 1
            hi = css.find("{", m.end())
            hi = len(css) if hi < 0 else hi
            depth, piece_lo, piece_hi = 0, lo, hi
            for i in range(lo, hi):
                c = css[i]
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                elif c == "," and depth == 0:
                    if i < m.start():
                        piece_lo = i + 1
                    else:
                        piece_hi = i
                        break
            pages = re.findall(r"#(page-[\w-]+)", css[piece_lo:piece_hi])
            for page_id in pages or [None]:
                rules.append((page_id, m.group(1) or "=", m.group(2)))
    return rules


def rule_matches(url, op, value):
    if op == "*":
        return value in url
    if op == "$":
        return url.endswith(value)
    if op == "^":
        return url.startswith(value)
    return url == value


def pinned_by_style(rules, page_id, orig, dest):
    """True if a stylesheet rule targets the original's address but would
    not match the preview's."""
    old = {to_url(orig), orig}
    new = to_url(dest)
    for rule_page, op, value in rules:
        if rule_page and rule_page != page_id:
            continue
        if any(rule_matches(u, op, value) for u in old) and not rule_matches(new, op, value):
            return True
    return False


def content_range(text):
    """Where the page's own content sits (leaves out header, menus, footer)."""
    m = re.search(r'class="page active"', text)
    if m:
        end = text.find('<div class="footer"', m.end())
        return m.start(), end if end > 0 else len(text)
    m = re.search(r"<main\b", text)
    if m:
        end = text.find("</main>", m.end())
        return m.start(), end if end > 0 else len(text)
    return 0, 0


@functools.lru_cache(maxsize=None)
def folder_names(folder):
    """What is in a folder (read once per run: pages share the same few)."""
    return os.listdir(folder)


def real_path(path):
    """The path as spelled on disk (exact case), or None if it is missing."""
    parts = path.replace("\\", "/").split("/")
    cur = "."
    out = []
    for part in parts:
        try:
            names = folder_names(cur)
        except OSError:
            return None
        if part in names:
            hit = part
        else:
            low = [n for n in names if n.lower() == part.lower()]
            if not low:
                return None
            hit = low[0]
        out.append(hit)
        cur = os.path.join(cur, hit)
    return "/".join(out)


def original_of(img):
    """The original picture behind an <img> tag, as a path on disk."""
    a = img["attrs"]
    src, full = a.get("src"), a.get("data-full")
    if not is_local(src):
        return None
    pick = from_url(full) if is_local(full) else from_url(src)
    if pick.replace("\\", "/").startswith(PREVIEW_DIR + "/"):
        return None
    m = OLD_COPY.search(pick)
    if m:   # an old side-by-side copy: find the picture it was made from
        stem = pick[:m.start()]
        for ext in IMAGE_EXTS:
            hit = real_path(stem + ext)
            if hit:
                return hit
        return None
    return real_path(pick)


def inspect(path):
    """(width, height) as a browser shows it, or None if it can't be previewed."""
    try:
        with Image.open(path) as im:
            if getattr(im, "n_frames", 1) > 1:
                return None          # animations stay as they are
            orient = (im.getexif() or {}).get(0x0112, 1)
            w, h = im.size
            return (h, w) if orient in (5, 6, 7, 8) else (w, h)
    except Exception:
        return None


def target_size(size, tier):
    w, h = size
    if tier == "folder":
        if h <= FOLDER_HEIGHT:
            return w, h
        return max(1, round(w * FOLDER_HEIGHT / h)), FOLDER_HEIGHT
    if w <= MAX_WIDTH:
        return w, h
    return MAX_WIDTH, max(1, round(h * MAX_WIDTH / w))


def preview_path(orig, tier, clash):
    folder, name = os.path.split(orig)
    stem, ext = os.path.splitext(name)
    if clash:
        stem = stem + "-" + ext.lstrip(".").lower()
    tail = ".small.webp" if tier == "folder" else ".webp"
    return "/".join([PREVIEW_DIR, folder.replace("\\", "/"), stem + tail]).replace("//", "/")


def make_preview(orig, dest, size):
    with Image.open(orig) as im:
        icc = im.info.get("icc_profile")
        im = ImageOps.exif_transpose(im)
        if im.mode in ("P", "LA") or (im.mode == "RGBA"):
            im = im.convert("RGBA")
            if im.getextrema()[3][0] == 255:
                im = im.convert("RGB")
        elif im.mode != "RGB":
            im = im.convert("RGB")
        if im.size != size:
            im = im.resize(size, Image.LANCZOS)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        extra = {"icc_profile": icc} if icc else {}
        im.save(dest, "WEBP", quality=QUALITY, method=4, **extra)


def set_attr(raw, name, value):
    """Set (or add after src) one attribute in an <img ...> tag's text."""
    value = html.escape(value, quote=True)
    pat = re.compile(r'(\s' + re.escape(name) + r')="[^"]*"')
    if pat.search(raw):
        return pat.sub(lambda m: m.group(1) + '="' + value + '"', raw, count=1)
    return re.sub(r'(\ssrc="[^"]*")', lambda m: m.group(1) + " " + name + '="' + value + '"', raw, count=1)


def drop_attr(raw, name):
    return re.sub(r'\s' + re.escape(name) + r'="[^"]*"', "", raw, count=1)


def main():
    listing = "--list" in sys.argv
    pages = sorted(p for p in os.listdir(".") if p.endswith(".html"))

    found = []          # (page, img dict, original path, tier)
    missing = []        # (page, address) of pictures that are not on disk
    orphans = set()     # previews a page still shows although the original is gone
    texts = {}
    page_ids = {}
    rules = src_rules()
    for page in pages:
        with open(page, encoding="utf-8", newline="") as f:
            text = f.read()
        if REDIRECT.search(text):
            continue
        texts[page] = text
        m = re.search(r'id="(page-[\w-]+)"[^>]*class="page active"', text)
        page_ids[page] = m.group(1) if m else None
        lo, hi = content_range(text)
        for img in Finder(text).images:
            if not (lo <= img["start"] < hi):
                continue
            if img["classes"] & SKIP_CLASSES or SKIP_ATTRS & set(img["attrs"]):
                continue
            orig = original_of(img)
            if not orig:
                if is_local(img["attrs"].get("src")):
                    missing.append((page, from_url(img["attrs"].get("data-full") or img["attrs"]["src"])))
                    shown = from_url(img["attrs"]["src"])
                    if shown.startswith(PREVIEW_DIR + "/"):
                        orphans.add(shown)
                continue
            tier = "folder" if "photo-folder" in img["ancestor_classes"] else "page"
            found.append((page, img, orig, tier))

    # Which (original, tier) pairs are worth a preview.
    wanted = sorted({(orig, tier) for _, _, orig, tier in found})
    by_folder = {}
    for orig, tier in wanted:
        folder, name = os.path.split(orig)
        by_folder.setdefault((folder.lower(), os.path.splitext(name)[0].lower()), set()).add(orig)

    def dest_of(orig, tier):
        folder, name = os.path.split(orig)
        clash = len(by_folder[(folder.lower(), os.path.splitext(name)[0].lower())]) > 1
        return preview_path(orig, tier, clash)

    # Pictures a stylesheet singles out by file name keep their original.
    pinned = {(orig, tier) for page, img, orig, tier in found
              if pinned_by_style(rules, page_ids.get(page), orig, dest_of(orig, tier))}

    try:
        with open(NO_GAIN_FILE, encoding="utf-8") as f:
            no_gain = json.load(f)
    except (OSError, ValueError):
        no_gain = {}
    no_gain_now = {}

    decided = {}        # (orig, tier) -> preview path, or None to use the original
    made = reused = skipped_small = skipped_gain = unreadable = 0
    bytes_orig = bytes_prev = 0
    for n, (orig, tier) in enumerate(wanted, 1):
        size_bytes = os.path.getsize(orig)
        limit = FOLDER_MIN_BYTES if tier == "folder" else MIN_BYTES
        if size_bytes < limit:
            decided[(orig, tier)] = None
            skipped_small += 1
            pinned.discard((orig, tier))
            continue
        if (orig, tier) in pinned:
            decided[(orig, tier)] = None
            continue
        stamp = [int(os.path.getmtime(orig)), size_bytes]
        key = tier + "|" + orig
        if no_gain.get(key) == stamp:
            no_gain_now[key] = stamp
            decided[(orig, tier)] = None
            skipped_gain += 1
            continue
        dest = dest_of(orig, tier)
        fresh = os.path.exists(dest) and os.path.getmtime(dest) >= os.path.getmtime(orig)
        # Opening a big picture is slow, so only look inside new or changed ones.
        size = None if fresh else inspect(orig)
        if not fresh and not size:
            decided[(orig, tier)] = None
            unreadable += 1
            continue
        if listing and not fresh:
            decided[(orig, tier)] = dest
            made += 1
            continue
        if not fresh:
            make_preview(orig, dest, target_size(size, tier))
            made += 1
            if made % 50 == 0:
                print(f"  ... {made} previews made ({n}/{len(wanted)} pictures checked)", flush=True)
        else:
            reused += 1
        if os.path.getsize(dest) > KEEP_RATIO * size_bytes:
            # Not enough gained: let the page keep using the original, and
            # remember the result so it is not tried again every run.
            os.remove(dest)
            no_gain_now[key] = stamp
            decided[(orig, tier)] = None
            skipped_gain += 1
            continue
        decided[(orig, tier)] = dest
        bytes_orig += size_bytes
        bytes_prev += os.path.getsize(dest)

    # Rewrite the tags.
    changed_pages = 0
    tags_preview = tags_original = 0
    for page in sorted(texts):
        text = texts[page]
        edits = []
        for pg, img, orig, tier in found:
            if pg != page:
                continue
            dest = decided.get((orig, tier))
            raw = img["raw"]
            if dest:
                new = set_attr(raw, "src", to_url(dest))
                new = set_attr(new, "data-full", to_url(orig))
                tags_preview += 1
            else:
                new = set_attr(raw, "src", to_url(orig))
                new = drop_attr(new, "data-full")
                tags_original += 1
                if from_url(img["attrs"].get("src", "")) == orig and "data-full" not in img["attrs"]:
                    new = raw            # already plain: leave the tag's text alone
            if new != raw:
                edits.append((img["start"], raw, new))
        if not edits:
            continue
        for start, raw, new in sorted(edits, reverse=True):
            assert text[start:start + len(raw)] == raw, (page, start)
            text = text[:start] + new + text[start + len(raw):]
        changed_pages += 1
        if not listing:
            with open(page, "w", encoding="utf-8", newline="") as f:
                f.write(text)

    # Remove previews nothing uses any more (only ever inside Previews/).
    keep = {os.path.normcase(os.path.normpath(d)) for d in decided.values() if d}
    keep.add(os.path.normcase(os.path.normpath(NO_GAIN_FILE)))
    # If an original has gone missing, its preview may be the last copy.
    keep |= {os.path.normcase(os.path.normpath(p)) for p in orphans}
    removed = 0
    if not listing and (no_gain_now or os.path.exists(NO_GAIN_FILE)):
        os.makedirs(PREVIEW_DIR, exist_ok=True)
        with open(NO_GAIN_FILE, "w", encoding="utf-8", newline="\n") as f:
            json.dump(no_gain_now, f, indent=0, sort_keys=True, ensure_ascii=False)
    if os.path.isdir(PREVIEW_DIR) and not listing:
        for root, dirs, files in os.walk(PREVIEW_DIR, topdown=False):
            for name in files:
                p = os.path.join(root, name)
                if os.path.normcase(os.path.normpath(p)) not in keep:
                    os.remove(p)
                    removed += 1
            if not os.listdir(root):
                os.rmdir(root)

    mb = 1024 * 1024
    print(f"pictures looked at: {len(wanted)}")
    print(f"  previews {'to make' if listing else 'made'}: {made}, reused: {reused}")
    print(f"  left as originals: {skipped_small} small files, {skipped_gain} with too little gain, {unreadable} animations or unreadable")
    if pinned:
        print(f"  kept as originals because a stylesheet rule names the file: {len(pinned)}")
        for orig, _ in sorted(pinned):
            print(f"    {orig}")
    if not listing:
        print(f"  originals behind the previews: {bytes_orig / mb:.0f} MB -> previews: {bytes_prev / mb:.0f} MB")
        print(f"  unused previews removed: {removed}")
    print(f"image tags showing a preview: {tags_preview}, showing the original: {tags_original}")
    print(f"pages {'that would change' if listing else 'updated'}: {changed_pages}")
    if missing:
        print(f"WARNING: {len(missing)} picture(s) on pages are missing from disk:")
        for page, address in missing:
            print(f"    {page}: {address}")


if __name__ == "__main__":
    main()
